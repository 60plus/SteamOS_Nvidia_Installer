import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).parents[1]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder=load('native_release_builder',ROOT/'tools/build-installer-release.py')
migration=load('legacy_ui_migration',ROOT/'scripts/legacy-ui-migration.py')
manager=load('native_release_manager',ROOT/'scripts/native-compositor.py')


def artifact(directory):
    directory.mkdir()
    files={'steamwebhelper-nv-tfp-vk.so':b'shim fixture','nvtfp-helper':b'helper fixture'}
    for name,data in files.items():
        (directory/name).write_bytes(data)
    (directory/'native-compositor-build.json').write_text(json.dumps({
        'commit':'ec0bc2c6665f3b34d5ffe8150102463219050130',
        'files':{name:hashlib.sha256(data).hexdigest() for name,data in files.items()}}))
    (directory/'steam-nvtfp-LICENSE').write_text('License fixture')


class NativeReleaseTests(unittest.TestCase):
    def test_build_preflight_can_run_before_the_native_artifact_exists(self):
        text=(ROOT/'steamos-nvidia-installer.sh').read_text()
        block=text.split('if [[ -n "$NATIVE_COMPOSITOR_DIR" ]]; then',1)[1].split('if [[ -n "$GAMESCOPE_DIR" ]]; then',1)[0]
        block='if [[ -n "$NATIVE_COMPOSITOR_DIR" ]]; then'+block
        for preflight,wanted in (('1',0),('0',9)):
            result=subprocess.run(['bash','-s'],input='set -eu; die() { exit 9; }; NATIVE_COMPOSITOR_DIR=""; PREFLIGHT='+preflight+'\n'+block,text=True,capture_output=True)
            self.assertEqual(result.returncode,wanted,result.stderr)

    def test_bundle_installs_complete_gpu_and_retires_old_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/'artifact';artifact(src)
            support=root/'support.sh';support.write_bytes(builder.bundled_support(src))
            subprocess.run(['bash','-n',str(support)],check=True)
            base=root/'usr/lib/steamos-nvidia';base.mkdir(parents=True)
            for name in ('notification-renderer.py','embedded-theme-bridge.py','embedded-theme-bridge.js','css-loader-snapshot.py'):
                (base/name).write_text('retired')
            units=root/'usr/lib/systemd/user';(units/'default.target.wants').mkdir(parents=True)
            for name in ('steamos-nvidia-notifications.service','steamos-nvidia-theme-bridge.service'):
                (units/name).write_text('retired')
            (units/'default.target.wants/steamos-nvidia-theme-bridge.service').symlink_to('../steamos-nvidia-theme-bridge.service')
            source=base/'installer-update-source.json';source.write_text('{"custom":"unchanged"}')
            theme=root/'home/deck/homebrew/themes/Float/theme.css';theme.parent.mkdir(parents=True);theme.write_text('unchanged')
            for _ in range(2):
                subprocess.run(['bash','-c','set -e; source "$1"; chroot() { return 0; }; pc_install_bundled_native_compositor "$2"; pc_install_native_compositor "$2"','test',str(support),str(root)],check=True)
            self.assertFalse((base/'notification-renderer.py').exists())
            self.assertFalse((base/'embedded-theme-bridge.py').exists())
            self.assertFalse((units/'steamos-nvidia-theme-bridge.service').exists())
            self.assertTrue((units/'default.target.wants/steamos-nvidia-native-compositor.service').is_symlink())
            self.assertIn('gpu-launcher.sh',(units/'steam-launcher.service.d/60-nvidia-native-compositor.conf').read_text())
            for name in ('native-compositor.py','legacy-ui-migration.py','gpu-helper.sh','gpu-launcher.sh'):
                self.assertEqual((base/name).read_bytes(),(ROOT/'scripts'/name).read_bytes())
            self.assertTrue((base/'gpu-helper.sh').stat().st_mode & 0o100)
            self.assertEqual((base/'native-compositor/nvtfp-helper').read_bytes(),(src/'nvtfp-helper').read_bytes())
            self.assertEqual(source.read_text(),'{"custom":"unchanged"}')
            self.assertEqual(theme.read_text(),'unchanged')

    def test_corrupt_artifact_is_rejected_before_bundling(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)/'artifact';artifact(directory)
            (directory/'nvtfp-helper').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                builder.bundled_support(directory)

    def test_downgrade_disables_gpu_launcher(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(manager,'BASE',Path(tmp)):
            path=Path(tmp)/'integration-version.json'
            for version,expected in (('0.3.1',False),('0.3.2',True),('0.3.2-test.1',True),('0.4.0',True),('broken',False)):
                path.write_text(json.dumps({'version':version}))
                self.assertEqual(manager.enabled(),expected,version)


class LegacyMigrationTests(unittest.TestCase):
    def test_restores_notification_only_and_both_edits_without_backup(self):
        original=b'prefix NOTIFICATION MENU suffix'
        edits=((b'NOTIFICATION',b'EMBEDDED!!!!'),(b'MENU',b'BODY'))
        expected=hashlib.sha256(original).hexdigest()
        for count in (0,1,2):
            with self.subTest(count=count),tempfile.TemporaryDirectory() as tmp:
                steam=Path(tmp);ui=steam/'steamui';ui.mkdir();path=ui/'sp.js'
                data=original
                for before,after in edits[:count]:data=data.replace(before,after)
                path.write_bytes(data)
                with patch.object(migration,'PROFILES',[('sp.js',expected,edits,None)]):
                    result=migration.restore(steam)
                    self.assertEqual(bool(result),bool(count))
                    self.assertEqual(path.read_bytes(),original)
                    self.assertEqual(migration.restore(steam),[])

    def test_unknown_future_bundle_is_not_replaced_by_old_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            steam=Path(tmp);ui=steam/'steamui';ui.mkdir();path=ui/'sp.js'
            path.write_bytes(b'future unrelated UI')
            before=path.read_bytes()
            self.assertEqual(migration.restore(steam),[])
            self.assertEqual(path.read_bytes(),before)

    def test_partial_menu_only_edit_is_left_untouched(self):
        original=b'NOTIFICATION MENU'
        with tempfile.TemporaryDirectory() as tmp:
            steam=Path(tmp);ui=steam/'steamui';ui.mkdir();path=ui/'sp.js';path.write_bytes(b'NOTIFICATION BODY')
            profile=('sp.js',hashlib.sha256(original).hexdigest(),((b'NOTIFICATION',b'EMBEDDED!!!!'),(b'MENU',b'BODY')),None)
            with patch.object(migration,'PROFILES',[profile]):
                self.assertEqual(migration.restore(steam),[])
            self.assertEqual(path.read_bytes(),b'NOTIFICATION BODY')


if __name__=='__main__':unittest.main()
