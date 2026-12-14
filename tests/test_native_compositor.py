import importlib.util
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('native', Path(__file__).parents[1] / 'scripts/native-compositor.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.patches = []
        for key, value in {'BASE': self.base, 'STATE': self.base / 'state', 'WRAPPER': self.base / 'steamwebhelper.sh',
                           'STEAM': self.base / 'Steam', 'ARTIFACT': self.base / 'artifact',
                           'RUNTIME': self.base / 'home-runtime'}.items():
            p = patch.object(m, key, value); p.start(); self.patches.append(p)
        m.STATE.mkdir(); (m.STATE / 'health').mkdir(mode=0o700)
        m.WRAPPER.write_bytes(m.ORIGINAL_WRAPPER)
        (self.base/'integration-version.json').write_text('{"version":"0.3.2"}')
        m.ARTIFACT.mkdir()
        binaries = {'steamwebhelper-nv-tfp-vk.so': b'library', 'nvtfp-helper': b'helper'}
        for name, data in binaries.items():
            (m.ARTIFACT / name).write_bytes(data)
        (m.ARTIFACT / 'native-compositor-build.json').write_text(json.dumps({
            'files': {name: hashlib.sha256(data).hexdigest() for name, data in binaries.items()}}))
        (m.BASE / 'gpu-helper.sh').write_bytes((Path(__file__).parents[1] / 'scripts/gpu-helper.sh').read_bytes())
        (m.BASE / 'legacy-ui-migration.py').write_bytes((Path(__file__).parents[1] / 'scripts/legacy-ui-migration.py').read_bytes())
    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        self.tmp.cleanup()
    def test_repeated_launches_never_write_vendor_wrapper(self):
        original = m.WRAPPER.stat()
        for _ in range(3):
            self.assertTrue(m.prepare_launch())
            self.assertEqual(m.WRAPPER.read_bytes(), m.ORIGINAL_WRAPPER)
            self.assertEqual(m.WRAPPER.stat().st_ino, original.st_ino)
            self.assertEqual(m.WRAPPER.stat().st_mtime_ns, original.st_mtime_ns)
    def test_034_file_migrated_once_even_if_runtime_then_fails(self):
        m.WRAPPER.write_bytes(m.wrapper_bytes())
        m.WRAPPER.chmod(0o751)
        self.assertTrue(m.prepare_launch())
        self.assertEqual(m.WRAPPER.read_bytes(), m.ORIGINAL_WRAPPER)
        self.assertEqual(m.WRAPPER.stat().st_mode & 0o777, 0o751)
        inode = m.WRAPPER.stat().st_ino
        (m.ARTIFACT / 'nvtfp-helper').write_bytes(b'bad')
        with self.assertRaises(ValueError): m.prepare_launch()
        self.assertEqual(m.WRAPPER.stat().st_ino, inode)
        self.assertFalse(m.session_id())
    def test_updated_script_wins_if_it_changes_during_legacy_check(self):
        m.WRAPPER.write_bytes(b'changed')
        with patch.object(m, 'read_owned', side_effect=[(m.wrapper_bytes(), 0o755), (b'changed', 0o755)]):
            self.assertFalse(m.restore_vendor_wrapper())
        self.assertEqual(m.WRAPPER.read_bytes(), b'changed')
    def test_bootstrap_does_not_create_a_steam_script(self):
        m.WRAPPER.unlink()
        self.assertTrue(m.prepare_launch())
        self.assertFalse(m.WRAPPER.exists())
    def test_unknown_future_wrapper_is_not_overwritten(self):
        changed = m.ORIGINAL_WRAPPER + b'# future vendor change\n'
        m.WRAPPER.write_bytes(changed)
        self.assertFalse(m.prepare_launch())
        self.assertFalse(m.session_id())
        self.assertEqual(m.WRAPPER.read_bytes(), changed)
    def test_released_host_path_wrapper_is_migrated(self):
        stub = b'#!/bin/bash\nexec /usr/lib/steamos-nvidia/gpu-helper.sh "$@"\n'
        old = stub + b'#' + b' ' * (84 - len(stub) - 2) + b'\n'
        m.WRAPPER.write_bytes(old)
        self.assertTrue(m.prepare_launch())
        self.assertEqual(m.WRAPPER.read_bytes(), m.ORIGINAL_WRAPPER)
    def test_runtime_is_complete_before_wrapper_is_changed(self):
        m.ensure_runtime()
        self.assertEqual(m.WRAPPER.read_bytes(), m.ORIGINAL_WRAPPER)
        self.assertEqual((m.RUNTIME / 'webhelper-env.bash').read_bytes(), (m.BASE / 'gpu-helper.sh').read_bytes())
        for name in ('nvtfp-helper', 'steamwebhelper-nv-tfp-vk.so'):
            self.assertEqual((m.RUNTIME / name).read_bytes(), (m.ARTIFACT / name).read_bytes())
        self.assertEqual((m.RUNTIME / 'webhelper-env.bash').stat().st_mode & 0o777, 0o600)
        self.assertFalse((m.RUNTIME / 'launch').exists())
        self.assertEqual(m.RUNTIME.stat().st_mode & 0o777, 0o700)
    def test_changed_runtime_copy_is_repaired_from_verified_source(self):
        m.ensure_runtime()
        (m.RUNTIME / 'nvtfp-helper').write_bytes(b'changed')
        m.ensure_runtime()
        self.assertEqual((m.RUNTIME / 'nvtfp-helper').read_bytes(), b'helper')
    def test_unverified_payload_does_not_replace_runtime(self):
        m.ensure_runtime()
        (m.ARTIFACT / 'nvtfp-helper').write_bytes(b'bad root payload')
        with self.assertRaises(ValueError):
            m.ensure_runtime()
        self.assertEqual((m.RUNTIME / 'nvtfp-helper').read_bytes(), b'helper')
    def test_failed_preparation_restores_known_wrapper(self):
        m.WRAPPER.write_bytes(m.wrapper_bytes())
        with patch.object(m, '_prepare_launch', side_effect=ValueError('bad payload')):
            with self.assertRaises(ValueError):
                m.prepare_launch()
        self.assertEqual(m.WRAPPER.read_bytes(), m.ORIGINAL_WRAPPER)
    def test_failed_preparation_leaves_unknown_wrapper_unchanged(self):
        m.WRAPPER.write_bytes(b'future vendor wrapper')
        with patch.object(m, '_prepare_launch') as prepare:
            self.assertFalse(m.prepare_launch())
            prepare.assert_not_called()
        self.assertEqual(m.WRAPPER.read_bytes(), b'future vendor wrapper')
    def test_symlink_wrapper_is_rejected_without_touching_target(self):
        target = self.base / 'target'; target.write_bytes(m.ORIGINAL_WRAPPER)
        m.WRAPPER.unlink(); m.WRAPPER.symlink_to(target)
        with self.assertRaises(OSError): m.prepare_launch()
        self.assertEqual(target.read_bytes(), m.ORIGINAL_WRAPPER)
    def test_mismatched_health_pid_is_ignored(self):
        (m.STATE / 'health/12.json').write_text(json.dumps({'pid':13,'gpu':1,'cpu':0,'gpu_fail':0,'updated':1}))
        self.assertIsNone(m.health_for(12))
    def test_negative_health_counter_is_ignored(self):
        (m.STATE / 'health/12.json').write_text(json.dumps({'pid':12,'gpu':1,'cpu':-1,'gpu_fail':0,'updated':1}))
        self.assertIsNone(m.health_for(12))
    def test_valid_health_counters_are_accepted(self):
        d={'pid':12,'gpu':33,'cpu':0,'gpu_fail':0,'updated':1}
        (m.STATE / 'health/12.json').write_text(json.dumps(d))
        self.assertEqual(m.health_for(12),d)
    def test_pid_reuse_does_not_reload_new_browser(self):
        expected={'pid':12,'start':'10','type':'main'}
        with patch.object(m,'process_snapshot',return_value=[{'pid':12,'start':'11','type':'main'}]), patch.object(m.os,'pidfd_open') as opened:
            self.assertFalse(m.browser_reload(expected)); opened.assert_not_called()
    def watch_browser(self, mapped):
        self.assertTrue(m.prepare_launch())
        clock = [0]
        proc = {'pid':100, 'start':'10', 'parent':'50', 'type':'main', 'managed_session':True,
                'shim': mapped, 'launch':m.session_id()}
        def sleep(seconds):
            clock[0] += seconds
            if clock[0] > 10:
                self.fail('an unhealthy browser was not handled')
        def restart(p):
            self.assertFalse(m.session_id(), 'must revoke selection before the browser restarts')
            self.assertEqual(p['pid'], 100)
            return True
        health = {'pid':100,'gpu':0,'cpu':0,'gpu_fail':1,'updated':int(m.time.time())}
        with patch.object(m,'process_snapshot',return_value=[proc]), \
             patch.object(m,'health_for',return_value=health), \
             patch.object(m,'browser_reload',side_effect=restart) as reload, \
             patch.object(m.time,'monotonic',side_effect=lambda:clock[0]), \
             patch.object(m.time,'sleep',side_effect=sleep):
            m.watch()
        self.assertEqual(reload.call_count,int(mapped))
        self.assertFalse(m.session_id())
        self.assertEqual(m.startup_state()['failures'],1)
        self.assertEqual(m.WRAPPER.read_bytes(),m.ORIGINAL_WRAPPER)
    def test_stock_browser_is_not_reloaded_when_selector_is_missing(self):
        self.watch_browser(False)
    def test_broken_gpu_revokes_before_one_browser_reload(self):
        self.watch_browser(True)
    def test_late_fallback_cannot_disarm_a_newer_session(self):
        self.assertTrue(m.prepare_launch())
        old = m.session_id()
        self.assertTrue(m.prepare_launch())
        active = m.session_id()
        self.assertNotEqual(old,active)
        m.fallback('delayed',launch=old)
        self.assertEqual(m.session_id(),active)
        self.assertEqual(m.startup_state()['failures'],0)
    def test_late_success_cannot_clear_a_newer_attempt(self):
        self.assertTrue(m.prepare_launch())
        old = m.session_id()
        self.assertTrue(m.prepare_launch())
        pending = m.startup_state()['attempt']
        m.startup_succeeded(old)
        self.assertEqual(m.startup_state()['attempt'], pending)

    def test_repeated_failed_sessions_restore_vendor_and_hold_next_launch(self):
        for attempt in range(m.FAILURE_LIMIT):
            self.assertTrue(m.prepare_launch())
            m.fallback('missing-gpu-health')
            self.assertEqual(m.WRAPPER.read_bytes(), m.ORIGINAL_WRAPPER)
        with patch.object(m, '_prepare_launch') as prepare:
            self.assertFalse(m.prepare_launch())
            prepare.assert_not_called()
        self.assertEqual(m.startup_state()['failures'], m.FAILURE_LIMIT)

    def test_one_attempt_is_not_counted_twice(self):
        with patch.object(m, '_prepare_launch'):
            m.prepare_launch()
        m.fallback('first failure'); m.fallback('repeated diagnostic')
        self.assertEqual(m.startup_state()['failures'], 1)

    def test_changed_helper_allows_retry_but_same_configuration_stays_held(self):
        value = m.startup_state(); value['failures'] = m.FAILURE_LIMIT
        m.save('startup.json', value)
        with patch.object(m, '_prepare_launch') as prepare:
            self.assertFalse(m.prepare_launch())
            (m.BASE / 'gpu-helper.sh').write_bytes(b'new reviewed helper')
            self.assertTrue(m.prepare_launch())
            self.assertEqual(prepare.call_count, 1)

    def test_changed_steam_browser_allows_retry(self):
        browser = m.STEAM / 'steamrt64/steamwebhelper'
        browser.parent.mkdir(parents=True); browser.write_bytes(b'old browser')
        value = m.startup_state(); value['failures'] = m.FAILURE_LIMIT
        m.save('startup.json', value)
        browser.write_bytes(b'updated Steam browser')
        with patch.object(m, '_prepare_launch'):
            self.assertTrue(m.prepare_launch())
        self.assertEqual(m.startup_state()['failures'], 0)

    def test_unpacking_browser_keeps_pending_start_with_one_new_deadline(self):
        browser = m.STEAM / 'steamrt64/steamwebhelper'
        browser.parent.mkdir(parents=True); browser.write_bytes(b'old browser')
        with patch.object(m.time, 'monotonic', return_value=100), patch.object(m, 'process_start', return_value='boot:42'):
            with patch.object(m, '_prepare_launch'):
                m.prepare_launch()
        browser.write_bytes(b'new browser downloaded during startup')
        with patch.object(m.time, 'monotonic', return_value=250), patch.object(m, 'process_start', return_value='boot:42'):
            value = m.startup_state()
        self.assertEqual(value['attempt']['started'], 250)
        with patch.object(m.time, 'monotonic', return_value=400), patch.object(m, 'process_start', return_value='boot:42'):
            self.assertEqual(m.startup_state()['attempt']['started'], 250)
            self.assertFalse(m.no_browser_deadline(value))
        with patch.object(m.time, 'monotonic', return_value=250 + m.START_TIMEOUT + 1), patch.object(m, 'process_start', return_value='boot:42'):
            self.assertTrue(m.no_browser_deadline(value))

    def test_normal_bootstrap_wait_and_finished_session_do_not_count_as_failures(self):
        value = m.startup_state()
        with patch.object(m.time, 'monotonic', return_value=100), patch.object(m, 'process_start', return_value='boot:42'):
            m.begin_attempt(value)
        with patch.object(m.time, 'monotonic', return_value=100 + m.START_TIMEOUT - 1), patch.object(m, 'process_start', return_value='boot:42'):
            self.assertFalse(m.no_browser_deadline(value))
        with patch.object(m.time, 'monotonic', return_value=100 + m.START_TIMEOUT + 1):
            with patch.object(m, 'process_start', return_value=''):
                self.assertFalse(m.no_browser_deadline(value))
            with patch.object(m, 'process_start', return_value='new-boot:42'):
                self.assertFalse(m.no_browser_deadline(value))
            with patch.object(m, 'process_start', return_value='boot:42'):
                self.assertTrue(m.no_browser_deadline(value))

    def test_fallback_never_overwrites_unrecognised_vendor_wrapper(self):
        m.WRAPPER.write_bytes(b'future Valve wrapper')
        m.fallback('test failure')
        self.assertEqual(m.WRAPPER.read_bytes(), b'future Valve wrapper')

    def test_stable_browser_clears_previous_failure(self):
        value = m.startup_state(); value['failures'] = 1
        m.save('startup.json', value)
        clock = [0.0]
        self.assertTrue(m.prepare_launch())
        p = {'pid':100,'start':'10','parent':'50','type':'main','managed_session':True,'shim':True, 'launch':m.session_id()}
        def sleep(seconds):
            clock[0] += seconds
            if clock[0] > m.STABLE_SECONDS + 8:
                (self.base/'integration-version.json').write_text('{"version":"0.3.1"}')
        with patch.object(m, 'ensure_runtime'), patch.object(m, 'process_snapshot', return_value=[p]), \
             patch.object(m, 'health_for', side_effect=lambda pid: {'pid':pid,'gpu':5,'cpu':0,'gpu_fail':0,'updated':int(m.time.time())}), \
             patch.object(m.time, 'monotonic', side_effect=lambda:clock[0]), patch.object(m.time, 'sleep', side_effect=sleep):
            m.watch()
        self.assertEqual(m.startup_state()['failures'], 0)

    def test_corrupt_guard_fails_preparation_without_leaving_managed_wrapper(self):
        m.WRAPPER.write_bytes(m.wrapper_bytes()); (m.STATE/'startup.json').write_text('{broken')
        with self.assertRaises(ValueError):
            m.prepare_launch()
        self.assertEqual(m.WRAPPER.read_bytes(), m.ORIGINAL_WRAPPER)

if __name__=='__main__':unittest.main(verbosity=2)
