"""Safe network contract tests. Only fake commands or local child processes.
Never invoke nmcli, connect a network, or alter system services.
"""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skorionos/airootfs/usr/local/lib'))
from installer.network.core import (Cancelled, CommandRunner, NetworkError,
    NetworkService, NmcliBackend, WifiNetwork, split_escaped)
from installer.network.manager import NetworkManager
from installer.tui.wifi import WifiService


class FixtureRunner:
    def __init__(self, fail_scan=False, fail_connect=False):
        self.calls = []
        self.fail_scan = fail_scan
        self.fail_connect = fail_connect

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        out, code = '', 0
        if 'list' in argv:
            out = r'yes:Lab\:5G\\Room:88:WPA2:5180 MHz:wlan0' + '\n'
            code = 1 if self.fail_scan else 0
        elif 'status' in argv:
            out = 'wlan0:wifi:connected\nenp0:ethernet:connected\n'
        elif 'CONNECTIVITY' in argv:
            out = 'limited\n'
        elif '--active' in argv:
            out = 'active-uuid:802-11-wireless:wlan0\n'
        elif '802-11-wireless.ssid' in argv:
            out = 'Lab:5G\\Room\n'
        elif 'show' in argv and 'uuid' in argv:
            code = 10
        elif 'up' in argv and self.fail_connect:
            code, out = 4, 'password supersecret appears in nmcli error'
        return subprocess.CompletedProcess(argv, code, out, out if code else '')


class NetworkCoreTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'INSTALLER_SIMULATION': '0', 'INSTALLER_SIM_WIFI': '0', 'OFFLINE_MODE': 'false'}, clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_escaped_ssid_and_backslash(self):
        self.assertEqual(split_escaped(r'yes:Lab\:5G\\Room:88'), ['yes', 'Lab:5G\\Room', '88'])
        snap = NetworkService(NmcliBackend(FixtureRunner())).refresh()
        self.assertEqual(snap.connected_ssid, 'Lab:5G\\Room')
        self.assertEqual(snap.networks[0].band, '5G')
        self.assertTrue(snap.attached)
        self.assertFalse(snap.internet)

    def test_scan_failure_preserves_attachment_and_connectivity(self):
        snap = NetworkService(NmcliBackend(FixtureRunner(fail_scan=True))).refresh()
        self.assertTrue(snap.attached)
        self.assertEqual(snap.ethernet_devices, ('enp0',))
        self.assertFalse(snap.internet)
        self.assertIsNotNone(snap.error)

    def test_cache_and_invalidation(self):
        runner = FixtureRunner()
        service = NetworkService(NmcliBackend(runner))
        service.refresh()
        calls = len(runner.calls)
        service.refresh()
        self.assertEqual(len(runner.calls), calls)
        service.invalidate()
        self.assertIsNone(service.snapshot.internet)
        service.refresh()
        self.assertGreater(len(runner.calls), calls)

    def test_source_failure_does_not_clear_attachment(self):
        backend = NmcliBackend(FixtureRunner())
        backend.probe = lambda *a: (_ for _ in ()).throw(NetworkError('timeout'))
        snap = NetworkService(backend, source_url='http://localhost/fixture').refresh()
        self.assertTrue(snap.attached)
        self.assertFalse(snap.source_reachable)

    def test_two_adapters_same_service_no_gui_dependency(self):
        service = NetworkService(NmcliBackend(FixtureRunner()))
        service.refresh()
        gui = NetworkManager(service, dispatch=lambda callback, *args: callback(*args))
        tui = WifiService(service)
        self.assertIs(gui.core, tui.core)
        self.assertEqual(gui.get_connected_wifi_ssid(), tui.connected_ssid())
        self.assertEqual(gui.is_online(), tui.is_online())
        self.assertEqual([ssid for ap, ssid in gui.scan_networks()], [n.ssid for n in tui.scan()])
        self.assertNotIn('gi', sys.modules)

    def test_two_entrypoints_connect_contract_and_secret_stdin(self):
        for kind in ('gui', 'tui'):
            with self.subTest(kind=kind):
                runner = FixtureRunner()
                service = NetworkService(NmcliBackend(runner))
                net = service.refresh().networks[0]
                event, results = threading.Event(), []
                def callback(*args):
                    results.append(args)
                    event.set()
                if kind == 'gui':
                    adapter = NetworkManager(service, dispatch=lambda cb, *a: cb(*a))
                    adapter.connect_to_wifi(net, net.ssid, 'supersecret', callback)
                else:
                    WifiService(service).connect(net, 'supersecret', callback)
                self.assertTrue(event.wait(2))
                self.assertEqual(results, [(True, None, net.ssid)])
                self.assertNotIn('supersecret', repr([argv for argv, kw in runner.calls]))
                up = next((a, k) for a, k in runner.calls if 'up' in a)
                self.assertEqual(up[1]['input_text'], '802-11-wireless-security.psk:supersecret\n')
                self.assertIn('/dev/stdin', up[0])
                self.assertIsNone(service.snapshot.internet)

    def test_failure_does_not_leak_secret(self):
        runner = FixtureRunner(fail_connect=True)
        backend = NmcliBackend(runner)
        with self.assertRaises(NetworkError) as cm:
            backend.connect(WifiNetwork('Lab', 50, True, False, device='wlan0'), 'supersecret')
        self.assertNotIn('supersecret', str(cm.exception))

    def test_newline_password_rejected_without_command(self):
        runner = FixtureRunner()
        with self.assertRaises(NetworkError):
            NmcliBackend(runner).connect(WifiNetwork('Lab', 50, True, False), 'line\ninjection')
        self.assertEqual(runner.calls, [])

    def test_refresh_async_does_not_block_caller(self):
        backend = NmcliBackend(FixtureRunner())
        original = backend.read
        def slow(cancel):
            time.sleep(.2)
            return original(cancel)
        backend.read = slow
        service = NetworkService(backend)
        event = threading.Event()
        start = time.monotonic()
        service.refresh_async(lambda *a: event.set())
        self.assertLess(time.monotonic() - start, .1)
        self.assertTrue(event.wait(2))

    def test_runner_timeout(self):
        start = time.monotonic()
        with self.assertRaises(NetworkError):
            CommandRunner()([sys.executable, '-c', 'import time;time.sleep(10)'], timeout=.15)
        self.assertLess(time.monotonic() - start, 1)

    def test_runner_bounds_inherited_pipe_after_parent_exit(self):
        # Inert child process only; no network/tool commands involved.
        code = "import subprocess,sys;subprocess.Popen([sys.executable,'-c','import time;time.sleep(10)'])"
        start = time.monotonic()
        with self.assertRaises(NetworkError):
            CommandRunner()([sys.executable, '-c', code], timeout=.15)
        self.assertLess(time.monotonic() - start, 1)

    def test_runner_cancel(self):
        cancel = threading.Event()
        timer = threading.Timer(.1, cancel.set)
        timer.start()
        with self.assertRaises(Cancelled):
            CommandRunner()([sys.executable, '-c', 'import time;time.sleep(10)'], timeout=5, cancel=cancel)
        timer.join()

    def test_runner_pipe_secret(self):
        r = CommandRunner()([sys.executable, '-c', 'import sys;print(len(sys.stdin.read()))'],
                            input_text='secret', timeout=1)
        self.assertEqual(r.stdout.strip(), '6')

    def test_cancelled_connect_never_reports_success(self):
        service = NetworkService(NmcliBackend(FixtureRunner()))
        def slow(net, password, cancel):
            cancel.wait(1)
            # Even a backend ignoring cancellation must not publish success.
        service.backend.connect = slow
        event, results = threading.Event(), []
        def callback(*args):
            results.append(args)
            event.set()
        cancel = service.connect_async(WifiNetwork('Lab', 50, True, False), 'secret', callback)
        cancel.set()
        self.assertTrue(event.wait(2))
        self.assertFalse(results[0][0])
        self.assertIn('取消', results[0][1])

    def test_sim_failed_password_does_not_mutate_attachment(self):
        with patch.dict(os.environ, {'INSTALLER_SIM_WIFI': '1', 'INSTALLER_SIM_WIFI_SSID': 'Old', 'INSTALLER_SIM_ONLINE': '0'}):
            service = NetworkService()
            done = threading.Event()
            service.connect_async(WifiNetwork('New', 50, True, False), 'bad', lambda *a: done.set())
            self.assertTrue(done.wait(2))
            self.assertEqual(service.refresh().connected_ssid, 'Old')
            self.assertFalse(service.snapshot.internet)

    def test_disconnect_uses_verified_uuid_not_profile_name(self):
        runner = FixtureRunner()
        service = NetworkService(NmcliBackend(runner))
        snap = service.refresh()
        service.backend.disconnect(snap.connected_ssid, snap)
        self.assertEqual(runner.calls[-1][0][-3:], ['down', 'uuid', 'active-uuid'])

    def test_disconnect_refuses_stale_target(self):
        runner = FixtureRunner()
        service = NetworkService(NmcliBackend(runner))
        snap = service.refresh()
        original = runner.__call__
        def changed(argv, **kwargs):
            if '802-11-wireless.ssid' in argv:
                return subprocess.CompletedProcess(argv, 0, 'Different-network\n', '')
            return original(argv, **kwargs)
        service.backend.run = changed
        with self.assertRaises(NetworkError):
            service.backend.disconnect(snap.connected_ssid, snap)
        self.assertFalse(any('down' in argv for argv, kwargs in runner.calls))

    def test_concurrent_refresh_is_coalesced(self):
        backend = NmcliBackend(FixtureRunner())
        original = backend.read
        count = []
        def slow(cancel):
            count.append(1)
            time.sleep(.1)
            return original(cancel)
        backend.read = slow
        service = NetworkService(backend)
        events = [threading.Event(), threading.Event()]
        for event in events:
            service.refresh_async(lambda *args, e=event: e.set(), force=True)
        self.assertTrue(all(event.wait(2) for event in events))
        self.assertEqual(len(count), 1)

    def test_inflight_refresh_cannot_restore_invalidated_snapshot(self):
        backend = NmcliBackend(FixtureRunner())
        original = backend.read
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        def delayed(cancel):
            started.set()
            release.wait(2)
            return original(cancel)
        backend.read = delayed
        service = NetworkService(backend)
        service.refresh_async(lambda *a: done.set())
        self.assertTrue(started.wait(1))
        service.invalidate()
        release.set()
        self.assertTrue(done.wait(1))
        self.assertEqual(service.snapshot.observed_at, 0)

    def test_new_operation_supersedes_old_callback(self):
        service = NetworkService(NmcliBackend(FixtureRunner()))
        first_started = threading.Event()
        def slow(net, password, cancel):
            if net.ssid == 'old':
                first_started.set()
                cancel.wait(2)
        service.backend.connect = slow
        events, results = [threading.Event(), threading.Event()], []
        def callback(i):
            def cb(*args):
                results.append((i, args))
                events[i].set()
            return cb
        service.connect_async(WifiNetwork('old', 1, False, False), '', callback(0))
        self.assertTrue(first_started.wait(1))
        service.connect_async(WifiNetwork('new', 1, False, False), '', callback(1))
        self.assertTrue(all(e.wait(2) for e in events))
        self.assertFalse(dict(results)[0][0])
        self.assertTrue(dict(results)[1][0])

    def test_gui_dispatch_is_explicit(self):
        service = NetworkService(NmcliBackend(FixtureRunner()))
        queued, ready, seen = [], threading.Event(), []
        def dispatch(callback, *args):
            queued.append((callback, args))
            ready.set()
        gui = NetworkManager(service, dispatch=dispatch)
        gui.refresh_async(lambda *args: seen.append(args))
        self.assertTrue(ready.wait(2))
        self.assertEqual(seen, [])
        callback, args = queued.pop()
        callback(*args)
        self.assertEqual(len(seen), 1)

    def test_read_failures_report_unknown_not_disconnected(self):
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, '', 'private diagnostic')
        snap = NetworkService(NmcliBackend(runner)).refresh()
        self.assertIsNone(snap.internet)
        self.assertIn('连接状态未知', snap.error)
        self.assertIn('互联网状态', snap.error)
        self.assertNotIn('private', snap.error)

    def test_autoconnect_failure_is_visible(self):
        fixture = FixtureRunner()
        def runner(argv, **kwargs):
            if 'modify' in argv:
                return subprocess.CompletedProcess(argv, 1, '', 'secret')
            return fixture(argv, **kwargs)
        with self.assertRaises(NetworkError) as cm:
            NmcliBackend(runner).connect(WifiNetwork('Lab', 50, True, False), 'secret')
        self.assertIn('已激活', str(cm.exception))
        self.assertNotIn('secret', str(cm.exception))

    def test_existing_profile_identity_is_verified(self):
        calls = []
        def runner(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, 'other-network\n', '')
        with self.assertRaises(NetworkError):
            NmcliBackend(runner).connect(WifiNetwork('Lab', 50, True, False), 'secret')
        self.assertFalse(any('up' in argv or 'modify' in argv for argv in calls))

    def test_offline_choice_preserved(self):
        service = NetworkService(NmcliBackend(FixtureRunner()))
        service.set_offline(True)
        self.assertTrue(service.refresh().offline)

if __name__ == '__main__':
    unittest.main()
