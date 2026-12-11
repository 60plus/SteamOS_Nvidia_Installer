"""Restore exact known pre-0.3.2 UI edits; never apply an embedded renderer."""
import hashlib
import os
import stat
import tempfile

PROFILES = [('chunk~2dcc5aaf7.js',
  'f9606b111203c9140dcdd6fc016a0ee00e4c8406aeb786187c42873f08d071fb',
  ((b'l=s&&a,c=(0,ee.wv)();return o?.IsVRGamepadUIOverlayWindow()',
    b'l=s&&a,c=!0         ;return o?.IsVRGamepadUIOverlayWindow()'),),
  b'l=s&&a,c=!0;return o?.IsVRGamepadUIOverlayWindow()'),
 ('chunk~2dcc5aaf7.js',
  '1da08ac81e2ad5c56e868bc7b18cd940d0e990a142fa26bc2445dd9ec7813c98',
  ((b've=Tt&&Lt,ht=(0,Ce.wv)();return Wt?.IsVRGamepadUIOverlayWindow()',
    b've=Tt&&Lt,ht=!0         ;return Wt?.IsVRGamepadUIOverlayWindow()'),),
  None),
 ('sp.js',
  '5a28c25041d07e69cf591a414519e0cf970b6884c1a0106659dcd9f1fb9586f9',
  ((b'be=Tt&&Ct,it=(0,ke.wv)();return Lt?.IsVRGamepadUIOverlayWindow()',
    b'be=Tt&&Ct,it=!0         ;return Lt?.IsVRGamepadUIOverlayWindow()'),),
  None),
 ('sp.js',
  '692083495994d2b2cf686effd89c11fa987aefa45787cbfa212627c37eda9c7a',
  ((b'be=Tt&&Ct,it=(0,ke.wv)();return Lt?.IsVRGamepadUIOverlayWindow()',
    b'be=Tt&&Ct,it=!0         ;return Lt?.IsVRGamepadUIOverlayWindow()'),),
  None),
 ('sp.js',
  '4b818cd371388e06c66fe8c0bb592b7dfd4a6fb55eb56844d1b360b64aec3046',
  ((b'gt=Ut&&Et,kt=(0,xe.wv)();return Tt?.IsVRGamepadUIOverlayWindow()',
    b'gt=Ut&&Et,kt=!0         ;return Tt?.IsVRGamepadUIOverlayWindow()'),
   (b'if(Kr.IN_VR)return Wi?void 0:(0,e.jsx)(z2.v_,{loggedIn:Er,ModalManager:xt});if(ri){const en=fr=='
    b'o1.Ez.Main||fr==o1.Ez.QuickAccess&&!_r;',
    b'if(Kr.IN_VR)return Wi?void 0:(0,e.jsx)(z2.v_,{loggedIn:Er,ModalManager:xt});if(!0){const en=fr=='
    b'o1.Ez.Main||fr==o1.Ez.QuickAccess&&!_r;')),
  None),
 ('chunk~5ad53110ba.js',
  '236eb69d8ca45e386b57b7813d3aed5177a2f887f8faa83c4b59028494aa69c8',
  ((b's=i&&a,c=x6();return o?.IsVRGamepadUIOverlayWindow()',
    b's=i&&a,c=!0  ;return o?.IsVRGamepadUIOverlayWindow()'),
   (b'if(i.IN_VR)return c||!l?void 0:(0,Y.jsx)(eIi,{loggedIn:r,ModalManager:t});if(a){let e=n==NR.Main'
    b'||n==NR.QuickAccess&&!o;',
    b'if(i.IN_VR)return c||!l?void 0:(0,Y.jsx)(eIi,{loggedIn:r,ModalManager:t});if(1){let e=n==NR.Main'
    b'||n==NR.QuickAccess&&!o;')),
  None)]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError('Expected a regular file owned by the current user')
        return stream.read(), stat.S_IMODE(info.st_mode)


def replace(path, data, mode):
    fd, name = tempfile.mkstemp(prefix='.notification-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def original_for_profile(data, expected, edits, old_after):
    """Accept only an original, a known earlier patch, or the complete patch."""
    if digest(data) == expected:
        return data, 0, False
    # Known earlier releases applied the notification edit alone. Reverse only
    # these ordered prefixes, never arbitrary combinations or menu-only edits.
    for count in range(1, len(edits) + 1):
        restored = data
        for before, after in edits[:count]:
            if restored.count(after) != 1:
                break
            restored = restored.replace(after, before)
        else:
            if digest(restored) == expected:
                return restored, count, False
    if old_after and data.count(old_after) == 1:
        restored = data.replace(old_after, edits[0][0])
        if digest(restored) == expected:
            return restored, 1, True
    return None


def restore(steam):
    restored = []
    for name in dict.fromkeys(p[0] for p in PROFILES):
        path = steam / 'steamui' / name
        if not path.exists() and not path.is_symlink():
            continue
        data, mode = read_regular(path)
        for filename, expected, edits, old_after in PROFILES:
            if filename != name:
                continue
            match = original_for_profile(data, expected, edits, old_after)
            if match is None:
                continue
            original, count, _ = match
            if count:
                if read_regular(path)[0] != data:
                    raise ValueError('Steam UI changed during migration')
                replace(path, original, mode)
                restored.append({'asset': name, 'sha256': expected})
            break
    return restored
