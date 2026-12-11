#!/usr/bin/python3
"""Reconnectable, user-session bridge from CSS Loader to embedded Steam UI."""
import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import struct
import sys
import time
from urllib.parse import urlparse
from urllib.request import ProxyHandler, build_opener

ROOT=Path(__file__).resolve().parent
PROFILES={
    'stable':{
        'index.html':'3d2b6d1a585c7d4e45057e8e0297aabd248ca7f2765c2eef72f3662e4444277d',
        'library.js':'8539538428b2c7373f6a46c89b1f0c3b792cba3e3ce06505dea3cb5cc25f6c64',
        'sp.js':'9a441ea233234527cdbfdc90f82b1cff6cec194eb690fc107182d9b3d583cb8b',
    },
    'beta':{
        'index.html':'9c94d705dfe7b4c258bf2e5470a0008c84e23c347bd078876734be9399236553',
        'library.js':'20afe2ac63003ffd0af855dbabdb1198346afcf173466b8b1f4aa074b70e6b30',
        'chunk~5ad53110ba.js':'9aba4291521f12c2a011f8fbb9f06f48a4ace71822cb326e4c89daaed9bbeceb',
    },
}


def read_owned(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid():
            raise ValueError('Steam asset is not an owned regular file')
        return stream.read()


def identify(ui):
    try:
        entry=hashlib.sha256(read_owned(ui/'index.html')).hexdigest()
        loader=hashlib.sha256(read_owned(ui/'library.js')).hexdigest()
        for name,files in PROFILES.items():
            if entry!=files['index.html'] or loader!=files['library.js']:
                continue
            asset=next(k for k in files if k not in ('index.html','library.js'))
            if hashlib.sha256(read_owned(ui/asset)).hexdigest()==files[asset]:
                return name
    except (OSError,ValueError):
        pass
    return None


def fingerprint(ui,themes,plugin):
    paths=[ui/name for name in set().union(*(set(x) for x in PROFILES.values()))]
    if plugin.is_dir():
        paths.extend(plugin.glob('css_*.py'))
    if themes.is_dir():
        for p in themes.rglob('*'):
            if p.suffix.lower() in ('.css','.json') or p.name=='PRIORITY': paths.append(p)
            if len(paths)>12000: raise ValueError('Theme fingerprint exceeds limit')
    result=[]
    for p in sorted(set(paths)):
        try:
            s=p.lstat();result.append((str(p),s.st_size,s.st_mtime_ns,s.st_ino,s.st_mode))
        except FileNotFoundError: result.append((str(p),None))
    return tuple(result)


async def compile_snapshot(plugin,themes):
    process=await asyncio.create_subprocess_exec(sys.executable,'-I',str(ROOT/'css-loader-snapshot.py'),
        '--plugin',str(plugin),'--themes',str(themes),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    try:
        stdout,stderr=await asyncio.wait_for(process.communicate(),12)
    except BaseException:
        process.kill();await process.wait();raise
    if len(stdout)>16*1024*1024: raise ValueError('Theme snapshot exceeds limit')
    value=json.loads(stdout)
    if process.returncode or value.get('error'):
        raise ValueError(value.get('error','CSS Loader snapshot failed'))
    return value


class DebugSocket:
    """Small, bounded RFC 6455 client for Steam's loopback debugging endpoint.

    Uses only Python's standard library. No compression or extensions are
    negotiated. The only caller validates the host, port and page path first.
    """
    LIMIT=4*1024*1024
    def __init__(self,reader,writer):
        self.reader=reader;self.writer=writer;self.closed=False
    @classmethod
    async def connect(cls,path):
        reader,writer=await asyncio.wait_for(asyncio.open_connection('127.0.0.1',8080),5)
        socket=cls(reader,writer)
        try:
            key=base64.b64encode(os.urandom(16)).decode()
            writer.write((f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1:8080\r\n'
                          'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                          f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n').encode('ascii'))
            await writer.drain()
            header=await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'),5)
            if len(header)>16384: raise ValueError('Debugger handshake too large')
            lines=header.decode('ascii').split('\r\n')
            fields={k.lower():v.strip() for k,v in (line.split(':',1) for line in lines[1:] if ':' in line)}
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            if (lines[0].split()[1]!='101' or fields.get('sec-websocket-accept')!=accept or
                fields.get('upgrade','').lower()!='websocket' or
                'upgrade' not in [part.strip().lower() for part in fields.get('connection','').split(',')] or
                fields.get('sec-websocket-extensions')):
                raise ValueError('Invalid debugger WebSocket handshake')
            return socket
        except BaseException:
            await socket.close();raise
    async def send(self,payload,opcode=1):
        if self.closed or len(payload)>self.LIMIT: raise ValueError('Debugger message unavailable or too large')
        mask=os.urandom(4);length=len(payload)
        header=bytes([0x80|opcode])
        header+=bytes([0x80|length]) if length<126 else (b'\xfe'+struct.pack('!H',length) if length<65536 else b'\xff'+struct.pack('!Q',length))
        self.writer.write(header+mask+bytes(b^mask[i%4] for i,b in enumerate(payload)))
        await self.writer.drain()
    async def send_json(self,value):
        await self.send(json.dumps(value,ensure_ascii=False).encode())
    async def receive_json(self):
        fragments=bytearray();started=False
        while True:
            a,b=await self.reader.readexactly(2)
            final=bool(a&0x80);opcode=a&0x0f;length=b&0x7f
            if a&0x70 or b&0x80: raise ValueError('Unsupported debugger frame')
            if length==126: length=struct.unpack('!H',await self.reader.readexactly(2))[0]
            elif length==127: length=struct.unpack('!Q',await self.reader.readexactly(8))[0]
            if length>self.LIMIT or (opcode<8 and len(fragments)+length>self.LIMIT):
                raise ValueError('Debugger frame exceeds limit')
            if opcode>=8 and (not final or length>125): raise ValueError('Invalid debugger control frame')
            data=await self.reader.readexactly(length)
            if opcode==8:
                await self.close();raise ConnectionError('Steam debugging connection closed')
            if opcode==9:
                await self.send(data,10);continue
            if opcode==10: continue
            if opcode not in (0,1) or (opcode==0 and not started) or (opcode==1 and started):
                raise ValueError('Unexpected debugger message type')
            started=True;fragments.extend(data)
            if final: return json.loads(fragments.decode('utf-8'))
    async def close(self):
        self.closed=True;self.writer.close()
        try: await asyncio.wait_for(self.writer.wait_closed(),2)
        except (OSError,asyncio.TimeoutError): pass


def debugger_targets():
    # A configured proxy must never receive this local debugging request.
    with build_opener(ProxyHandler({})).open('http://127.0.0.1:8080/json/list',timeout=4) as response:
        data=response.read(1024*1024+1)
    if len(data)>1024*1024: raise ValueError('Debugger target list too large')
    return json.loads(data)


class Cdp:
    def __init__(self,runtime):
        self.runtime=runtime;self.ws=None;self.seq=0;self.target=None
    async def connect(self):
        items=await asyncio.to_thread(debugger_targets)
        matches=[t for t in items if t.get('type')=='page' and t.get('title')=='Steam Big Picture Mode']
        if len(matches)!=1: raise ValueError('Waiting for main Steam page')
        target=matches[0]
        url=target['webSocketDebuggerUrl'];parts=urlparse(url)
        if (parts.scheme!='ws' or parts.hostname not in ('localhost','127.0.0.1') or parts.port!=8080 or
            parts.username or parts.password or parts.query or parts.fragment or
            parts.path!='/devtools/page/'+target['id'] or not target['id'].isalnum()):
            raise ValueError('Unexpected debugger endpoint')
        self.ws=await DebugSocket.connect(parts.path)
        self.target=target['id']
    async def evaluate(self,command):
        if self.ws is None or self.ws.closed: await self.connect()
        self.seq+=1
        expression='('+self.runtime+')('+json.dumps(command,ensure_ascii=False)+')'
        await asyncio.wait_for(self.ws.send_json({'id':self.seq,'method':'Runtime.evaluate','params':{
            'expression':expression,'returnByValue':True,'awaitPromise':True}}),5)
        async def receive():
            while True:
                msg=await self.ws.receive_json()
                if msg.get('id')!=self.seq: continue
                if msg.get('error') or msg.get('result',{}).get('exceptionDetails'):
                    raise ValueError('Steam rejected the theme bridge expression')
                return msg['result']['result'].get('value')
        return await asyncio.wait_for(receive(),5)
    async def close(self,cleanup=True):
        if self.ws and not self.ws.closed:
            if cleanup:
                try: await self.evaluate({'action':'remove'})
                except Exception: pass
            await self.ws.close()
        self.ws=None;self.target=None


def save_json(path,data):
    temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data,indent=2)+'\n')
    temporary.replace(path)


async def serve(args):
    args.state.mkdir(parents=True,exist_ok=True,mode=0o700)
    lock=(args.state/'lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    stop=asyncio.Event()
    loop=asyncio.get_running_loop()
    for sig in (signal.SIGTERM,signal.SIGINT): loop.add_signal_handler(sig,stop.set)
    runtime=(ROOT/'embedded-theme-bridge.js').read_text()
    previous=None;profile=None;snapshot=None;signature=None;applied=None;last_report=None;last_saved=0
    idle_reason='waiting-for-reviewed-patched-steam'
    cdp=Cdp(runtime)
    try:
        while not stop.is_set():
            try:
                current=fingerprint(args.steam/'steamui',args.themes,args.plugin)
                if current!=previous:
                    profile=identify(args.steam/'steamui')
                    applied=None
                    idle_reason='waiting-for-reviewed-patched-steam'
                    if profile and not args.plugin.is_dir():
                        snapshot=None;signature=None;idle_reason='css-loader-not-installed'
                    elif profile and not args.themes.is_dir():
                        snapshot=None;signature=None;idle_reason='theme-store-not-installed'
                    elif profile:
                        snapshot=await compile_snapshot(args.plugin,args.themes)
                        if current!=fingerprint(args.steam/'steamui',args.themes,args.plugin):
                            raise ValueError('Theme or Steam files changed during snapshot')
                        signature=hashlib.sha256(json.dumps([profile,snapshot],sort_keys=True).encode()).hexdigest()
                    else:
                        snapshot=None;signature=None
                    previous=current
                if not profile or snapshot is None:
                    await cdp.close()
                    result={'active':False,'reason':idle_reason}
                else:
                    if cdp.ws is None or cdp.ws.closed:
                        await cdp.connect();applied=None
                    if applied==signature:
                        result=await cdp.evaluate({'action':'heartbeat','signature':signature})
                        if result.get('signature')!=signature: applied=None
                    if applied!=signature:
                        result=await cdp.evaluate({'action':'sync','signature':signature,
                                                  'profile':profile,'snapshot':snapshot})
                        applied=signature if result.get('signature')==signature else None
                report={'profile':profile,'themes':snapshot['activeThemes'] if snapshot else [],
                        'result':result,'target':cdp.target}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await cdp.close()
                applied=None;previous=None
                report={'profile':profile,'result':{'active':False,'reason':f'{type(exc).__name__}: {exc}'[:240]}}
            now=time.monotonic()
            if report!=last_report or now-last_saved>30:
                save_json(args.state/'status.json',{'updatedAt':time.time(),**report})
                if report!=last_report: print(json.dumps(report),flush=True)
                last_report=report;last_saved=now
            try: await asyncio.wait_for(stop.wait(),args.interval)
            except asyncio.TimeoutError: pass
    finally:
        await cdp.close()
        save_json(args.state/'status.json',{'updatedAt':time.time(),'result':{'active':False,'reason':'service-stopped'}})
        lock.close()


def arguments():
    p=argparse.ArgumentParser()
    p.add_argument('--steam',type=Path,default=Path.home()/'.local/share/Steam')
    p.add_argument('--themes',type=Path,default=Path.home()/'homebrew/themes')
    p.add_argument('--plugin',type=Path,default=Path.home()/'homebrew/plugins/SDH-CssLoader')
    p.add_argument('--state',type=Path,default=Path.home()/'.local/state/steamos-nvidia/themes')
    p.add_argument('--interval',type=float,default=2)
    return p.parse_args()


if __name__=='__main__':
    if os.getuid()==0:
        raise SystemExit('Run as the Steam user, without sudo')
    asyncio.run(serve(arguments()))
