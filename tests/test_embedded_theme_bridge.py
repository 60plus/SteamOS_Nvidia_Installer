"""Boundaries and delivery checks for the temporary Steam theme adapter."""
import asyncio
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT=Path(__file__).resolve().parents[1]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


bridge=load('theme_bridge',ROOT/'scripts/embedded-theme-bridge.py')
adapter=load('theme_snapshot',ROOT/'scripts/css-loader-snapshot.py')


class Writer:
    def __init__(self): self.data=bytearray();self.closed=False
    def write(self,data): self.data.extend(data)
    async def drain(self): pass
    def close(self): self.closed=True
    async def wait_closed(self): pass


def frame(payload,opcode=1,final=True):
    length=len(payload)
    header=bytes([(0x80 if final else 0)|opcode])
    header+=bytes([length]) if length<126 else b'\x7e'+struct.pack('!H',length)
    return header+payload


class DebugTransport(unittest.IsolatedAsyncioTestCase):
    def socket(self,data=b''):
        reader=asyncio.StreamReader();reader.feed_data(data);reader.feed_eof()
        return bridge.DebugSocket(reader,Writer())
    async def test_fragmented_json_with_interleaved_ping(self):
        socket=self.socket(frame(b'{"result":',final=False)+frame(b'alive',9)+frame(b'42}',0))
        self.assertEqual(await socket.receive_json(),{'result':42})
        self.assertEqual(socket.writer.data[0],0x8a)
        self.assertTrue(socket.writer.data[1]&0x80)
    async def test_large_client_frame_is_masked_and_decodes_exactly(self):
        socket=self.socket();payload=json.dumps({'css':'x'*70000}).encode()
        await socket.send(payload)
        data=socket.writer.data
        self.assertEqual(data[:2],b'\x81\xff')
        self.assertEqual(struct.unpack('!Q',data[2:10])[0],len(payload))
        mask=data[10:14]
        self.assertEqual(bytes(b^mask[i%4] for i,b in enumerate(data[14:])),payload)
    async def test_rejects_masked_compressed_and_unexpected_continuation(self):
        for data in [b'\x81\x80',b'\xc1\x00',b'\x80\x00']:
            with self.subTest(data=data),self.assertRaises(ValueError):
                await self.socket(data).receive_json()
    async def test_rejects_huge_frame_before_reading_payload(self):
        socket=self.socket(b'\x81\x7f'+struct.pack('!Q',bridge.DebugSocket.LIMIT+1))
        with self.assertRaisesRegex(ValueError,'limit'): await socket.receive_json()
    async def test_close_frame_stops_connection(self):
        socket=self.socket(frame(b'',8))
        with self.assertRaises(ConnectionError): await socket.receive_json()
        self.assertTrue(socket.closed and socket.writer.closed)
    async def test_handshake_verifies_server_accept(self):
        nonce=b'0'*16;key=base64.b64encode(nonce).decode()
        accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        for value,valid in [(accept,True),('wrong',False)]:
            reader=asyncio.StreamReader();reader.feed_data(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: keep-alive,Upgrade\r\nSec-WebSocket-Accept: '+value+'\r\n\r\n').encode())
            writer=Writer()
            with patch.object(bridge.os,'urandom',return_value=nonce),patch.object(bridge.asyncio,'open_connection',new=AsyncMock(return_value=(reader,writer))):
                if valid:
                    socket=await bridge.DebugSocket.connect('/devtools/page/ABC')
                    self.assertFalse(socket.closed);await socket.close()
                else:
                    with self.assertRaises(ValueError): await bridge.DebugSocket.connect('/devtools/page/ABC')
                    self.assertTrue(writer.closed)
    async def test_cdp_rejects_nonlocal_or_unrelated_debugger_target(self):
        for url in ['ws://example.com:8080/devtools/page/ABC','ws://localhost:1337/devtools/page/ABC','ws://localhost:8080/other','ws://localhost:8080/devtools/page/ABC?auth=x']:
            targets=[{'type':'page','title':'Steam Big Picture Mode','id':'ABC','webSocketDebuggerUrl':url}]
            with self.subTest(url=url),patch.object(bridge,'debugger_targets',return_value=targets):
                with self.assertRaises(ValueError): await bridge.Cdp('function(){}').connect()
    async def test_cdp_skips_events_and_checks_evaluation_errors(self):
        socket=self.socket();socket.send_json=AsyncMock()
        socket.receive_json=AsyncMock(side_effect=[{'method':'Page.event'},{'id':1,'result':{'result':{'value':{'active':True}}}}])
        cdp=bridge.Cdp('function(){}');cdp.ws=socket
        self.assertEqual(await cdp.evaluate({}),{'active':True})
        socket.receive_json=AsyncMock(return_value={'id':2,'result':{'exceptionDetails':{'text':'error'}}})
        with self.assertRaises(ValueError): await cdp.evaluate({})


class ThemeBoundaries(unittest.TestCase):
    def test_resolved_destinations_do_not_duplicate_main_or_target_desktop(self):
        self.assertEqual(adapter.targets(['QuickAccess.*']),(['quick'],False))
        self.assertEqual(adapter.targets(['MainMenu.*','notificationtoasts.*']),(['main','toast'],False))
        self.assertEqual(adapter.targets(['~Valve Steam Gamepad/default~','QuickAccess.*']),([],True))
        self.assertEqual(adapter.targets(['SteamLibraryWindow','VRNotificationToasts']),([],False))
    def test_unknown_entry_cannot_select_a_stale_reviewed_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for name,data in {'index.html':b'new entry','library.js':b'old loader','sp.js':b'old patched'}.items(): (root/name).write_bytes(data)
            known={'stable':{name:hashlib.sha256(data).hexdigest() for name,data in {'index.html':b'old entry','library.js':b'old loader','sp.js':b'old patched'}.items()}}
            with patch.object(bridge,'PROFILES',known): self.assertIsNone(bridge.identify(root))
    def test_profile_checks_ownership_and_no_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'asset';path.write_bytes(b'checked')
            link=Path(tmp)/'link';link.symlink_to(path)
            with self.assertRaises(OSError): bridge.read_owned(link)
            with patch.object(bridge.os,'getuid',return_value=path.stat().st_uid+1):
                with self.assertRaises(ValueError): bridge.read_owned(path)


class ReleaseDelivery(unittest.TestCase):
    def shell(self,script,root):
        return subprocess.run(['bash','-c',script,'test',str(root)],cwd=ROOT,capture_output=True,text=True)
    def test_legacy_support_hook_delivers_every_helper_without_source_migration(self):
        builder=load('theme_release_builder',ROOT/'tools/build-installer-release.py')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);support=root/'support.sh';support.write_bytes(builder.bundled_support())
            dest=root/'usr/lib/steamos-nvidia';dest.mkdir(parents=True)
            config=dest/'installer-update-source.json';config.write_bytes(b'custom source and key\n')
            result=self.shell('set -e; source "$1/support.sh"; pc_install_bundled_notification_renderer "$1"; pc_install_theme_bridge "$1"',root)
            self.assertEqual(result.returncode,0,result.stderr)
            for name in ['notification-renderer.py','embedded-theme-bridge.py','embedded-theme-bridge.js','css-loader-snapshot.py']:
                self.assertEqual((dest/name).read_bytes(),(ROOT/'scripts'/name).read_bytes())
                self.assertEqual((dest/name).stat().st_mode&0o777,0o644)
            unit=root/'usr/lib/systemd/user/steamos-nvidia-theme-bridge.service'
            self.assertIn('/usr/bin/python3 -I /usr/lib/steamos-nvidia/embedded-theme-bridge.py',unit.read_text())
            self.assertEqual((unit.parent/'default.target.wants'/unit.name).readlink(),Path('..')/unit.name)
            self.assertEqual(config.read_bytes(),b'custom source and key\n')
    def test_partial_delivery_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);dest=root/'usr/lib/steamos-nvidia';dest.mkdir(parents=True)
            (dest/'embedded-theme-bridge.py').write_text('partial')
            result=self.shell('source lib/pc-support.sh; pc_install_theme_bridge "$1"',root)
            self.assertNotEqual(result.returncode,0)
    def test_inventory_detects_missing_bridge_and_activation_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);dest=root/'usr/lib/steamos-nvidia';dest.mkdir(parents=True)
            for name in ['hdr-defaults.py','safe-graphics.py','bluetooth-resume.py','install-target.py','notification-renderer.py','embedded-theme-bridge.py','embedded-theme-bridge.js','css-loader-snapshot.py']:
                shutil.copyfile(ROOT/'scripts'/name,dest/name)
            (root/'usr/lib/steamos').mkdir();(root/'usr/lib/steamos/gamescope-session').write_text('# stock\n')
            (root/'usr/bin').mkdir();shutil.copyfile(ROOT/'scripts/steamos-nvidia-diagnostics',root/'usr/bin/steamos-nvidia-diagnostics')
            result=self.shell('set -e; source lib/pc-support.sh; chroot() { return 0; }; pc_install_display_policy "$1"; pc_install_bluetooth_resume "$1"; pc_write_addon_manifest "$1"; pc_check_addons "$1"',root)
            self.assertEqual(result.returncode,0,result.stderr)
            js=dest/'embedded-theme-bridge.js';original=js.read_bytes();js.write_bytes(b'changed')
            self.assertNotEqual(self.shell('source lib/pc-support.sh; pc_check_addons "$1"',root).returncode,0)
            js.write_bytes(original)
            (root/'usr/lib/systemd/user/default.target.wants/steamos-nvidia-theme-bridge.service').unlink()
            self.assertNotEqual(self.shell('source lib/pc-support.sh; pc_check_addons "$1"',root).returncode,0)


if __name__=='__main__': unittest.main()
