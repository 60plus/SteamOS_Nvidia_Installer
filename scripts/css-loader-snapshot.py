#!/usr/bin/python3
"""Read-only adapter for the reviewed CSS Loader 2.1.3 theme compiler.

Runs in a separate, short-lived process. The installed plugin is not changed,
its browser hooks are replaced with inert stubs, and filesystem writes are denied.
"""
import argparse
import asyncio
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import sys
import types

PINNED = {
    'css_loader.py':'da651fa7d8c73628d8adec9ae39f4e2bfcf12cee66e4af26baf99d1f101809ee',
    'css_inject.py':'6bf08b8580b8d298f529b09afcb878180072f1f4983fa6222c2f153b15f9da42',
    'css_theme.py':'8fb5cd0981ff83e7a217bb3c4634a5862216558191615257c7c5c041ebc02975',
    'css_themepatch.py':'5a914b960fb97b7226dda44ea0edba202e415b262355635b67ca419a946fb863',
    'css_themepatchcomponent.py':'1a2b20e1d904d32e562cc9db9844d0a4f737342d7e1e5882ed8afb1e3797aca2',
    'css_sfp_compat.py':'5086a022572613d5287e4f9957bcb2198cd8af58ab1201e6192f1b1df3de4b9c',
}
MAIN_URLS = {'~Valve Steam Gamepad/default~','~Valve%20Steam%20Gamepad~'}
SURFACES = {'main':['MainMenu','MainMenu_1'], 'quick':['QuickAccess','QuickAccess_1'],
            'toast':['notificationtoasts','notificationtoasts_1']}


def fnv1a(text):
    result=2166136261
    for byte in text.encode('utf-8'):
        result=((result ^ byte)*16777619)&0xffffffff
    return f'{result:08x}'


def targets(patterns):
    """Expand only already-resolved CSS Loader destinations, never desktop/VR."""
    if any(p in MAIN_URLS or (not p.startswith(('~','!')) and
           re.fullmatch(p,'Steam Big Picture Mode')) for p in patterns):
        return [],True
    selected=[]
    for surface,names in SURFACES.items():
        if any(not p.startswith(('~','!')) and any(re.fullmatch(p,n) for n in names) for p in patterns):
            selected.append(surface)
    return selected,False


def deny_mutation(event,args):
    if event=='open':
        mode=args[1] or ''
        flags=args[2] or 0
        if any(c in mode for c in 'wax+') or flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND):
            raise PermissionError('Theme snapshot is read-only')
    if event in {'os.remove','os.rmdir','os.rename','os.mkdir','os.chmod','os.chown',
                 'os.link','os.symlink','os.truncate','os.system','subprocess.Popen','socket.connect','socket.bind'}:
        raise PermissionError('Mutation or network is forbidden in theme snapshot')


async def snapshot(plugin,themes):
    plugin=plugin.resolve(strict=True)
    themes=themes.resolve(strict=True)
    for name,sha in PINNED.items():
        p=plugin/name
        if p.is_symlink() or hashlib.sha256(p.read_bytes()).hexdigest()!=sha:
            raise ValueError('Unsupported CSS Loader source: '+name)
    # Validate the tree before calling the plugin's JSON-only theme compiler.
    count=0
    for p in themes.rglob('*'):
        if p.is_symlink():
            raise ValueError('Theme snapshot does not follow symlinks')
        count+=1
        if count>20000:
            raise ValueError('Theme tree is too large')
    sys.dont_write_bytecode=True
    class Result:
        def __init__(self,success,message='Success',log=True):
            self.success,self.message=success,message
        def raise_on_failure(self):
            if not self.success: raise ValueError(self.message)
        def to_dict(self): return {'success':self.success,'message':self.message}
    async def inert(*args,**kwargs): return Result(True)
    def no_write(*args,**kwargs): raise PermissionError('Theme snapshot is read-only')
    def module(name,**values):
        mod=types.ModuleType(name)
        mod.__dict__.update(values)
        sys.modules[name]=mod
    module('css_utils',Result=Result,Log=lambda *args:None,USER='deck',
           get_theme_path=lambda:str(themes),create_dir=no_write,store_read=lambda *args:'',
           FLAG_KEEP_DEPENDENCIES='KEEP_DEPENDENCIES',FLAG_PRESET='PRESET')
    module('css_browserhook',BrowserTabHook=object,inject=inert,remove=inert,
           remove_all=inert,commit_all=inert)
    module('css_remoteinstall',upload=no_write)
    # css_inject imports aiohttp but uses none of it in the reviewed compiler.
    module('aiohttp')
    sys.path.insert(0,str(plugin))
    sys.addaudithook(deny_mutation)
    inject=importlib.import_module('css_inject')
    theme=importlib.import_module('css_theme')
    loader=importlib.import_module('css_loader')
    theme.Theme.save=inert
    inject.initialize_class_mappings()
    manager=loader.Loader()
    await manager.load(False)
    entries=[]
    witnesses={}
    errors=[]
    total=0
    for position,item in enumerate(inject.ALL_INJECTS):
        if not item.enabled:
            continue
        if any(not isinstance(p,str) or len(p)>256 for p in item.tabs):
            raise ValueError('Invalid destination pattern')
        surfaces,direct=targets(item.tabs)
        if not surfaces and not direct:
            continue
        if item.css is None:
            source=Path(item.cssPath).resolve(strict=True)
            if not source.is_relative_to(themes) or source.stat().st_size>2*1024*1024:
                raise ValueError('Theme stylesheet outside supported scope')
            result=await item.load()
            result.raise_on_failure()
        css=item.css
        total+=len(css.encode('utf-8'))
        if total>8*1024*1024:
            raise ValueError('Active theme CSS is too large')
        if direct:
            witnesses.setdefault(item.theme.name,[]).append(fnv1a(css))
        else:
            identity=f'{item.theme.name}/{position}/{",".join(surfaces)}'
            entries.append({'id':hashlib.sha256(identity.encode()).hexdigest()[:20],
                            'theme':item.theme.name,'surfaces':surfaces,'css':css})
    for name,message in manager.last_load_errors:
        errors.append({'theme':name,'error':str(message)[:160]})
    return {'schema':1,'engine':'CSS Loader 2.1.3 (read-only)',
            'activeThemes':[t.name for t in manager.themes if t.enabled],
            'entries':entries,'witnesses':witnesses,'errors':errors}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--plugin',type=Path,default=Path.home()/'homebrew/plugins/SDH-CssLoader')
    parser.add_argument('--themes',type=Path,default=Path.home()/'homebrew/themes')
    args=parser.parse_args()
    try:
        print(json.dumps(asyncio.run(snapshot(args.plugin,args.themes)),ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({'schema':1,'error':f'{type(exc).__name__}: {exc}'}))
        sys.exit(1)
