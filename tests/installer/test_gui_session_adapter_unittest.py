"""Headless GTK adapter contracts; no GTK runtime or machine side effects."""
import ast
import importlib
from pathlib import Path
import sys
import threading
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / 'skorionos/airootfs/usr/local/lib'

class Widget:
    def __init__(self, *args, **kwargs):
        self.visible = True
        self.sensitive = True
        self.text = ''
        self.fractions = []
        self.pulses = 0
        self.children = []
        self.active = False
        self.handlers = {}
        self.tooltip = ''
    def set_text(self, text): self.text = text
    def set_markup(self, text): self.text = text
    def set_fraction(self, fraction): self.fractions.append(fraction)
    def pulse(self): self.pulses += 1
    def set_visible(self, visible): self.visible = visible
    def set_sensitive(self, sensitive): self.sensitive = sensitive
    def get_child(self): return None
    def append(self, child): self.children.append(child)
    def set_halign(self, align): pass
    def set_xalign(self, align): pass
    def set_size_request(self, width, height): pass
    def set_wrap(self, wrap): pass
    def set_group(self, group): self.group = group
    def set_active(self, active): self.active = active
    def get_active(self): return self.active
    def set_tooltip_text(self, text): self.tooltip = text
    def connect(self, signal, callback): self.handlers[signal] = callback

class FakeGLib:
    pending = []
    timers = {}
    source = 0
    @classmethod
    def idle_add(cls, callback, *args):
        cls.pending.append((callback, args))
        return len(cls.pending)
    @classmethod
    def timeout_add(cls, delay, callback, *args):
        cls.source += 1
        cls.timers[cls.source] = (callback, args)
        return cls.source
    @classmethod
    def source_remove(cls, source): cls.timers.pop(source, None)
    @classmethod
    def flush(cls):
        while cls.pending:
            callback, args = cls.pending.pop(0)
            callback(*args)

_saved_modules = {}
_saved_path = []

def _is_isolated_module(name):
    return name in ('installer', 'gi') or name.startswith(('installer.', 'gi.'))

def setUpModule():
    """Do not leak fake GI/config modules into other pytest/unittest modules."""
    global _saved_modules, _saved_path
    global base, bootstrap, install, version, complete, EventKind, ProgressEvent, MainGuard
    _saved_modules = {name: module for name, module in sys.modules.items() if _is_isolated_module(name)}
    _saved_path = sys.path[:]
    for name in _saved_modules:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(LIB))
    gi = ModuleType('gi')
    gi.require_version = lambda *args: None
    repo = ModuleType('gi.repository')
    repo.GLib = FakeGLib
    repo.Gtk = SimpleNamespace(**{name: type(name, (Widget,), {}) for name in (
        'Widget', 'Label', 'ProgressBar', 'ScrolledWindow', 'TextView', 'TextBuffer',
        'Button', 'Box', 'CheckButton',
    )})
    repo.Gtk.WrapMode = SimpleNamespace(WORD_CHAR=0)
    repo.Gtk.Align = SimpleNamespace(CENTER=0)
    repo.Gtk.Orientation = SimpleNamespace(VERTICAL=0, HORIZONTAL=1)
    gi.repository = repo
    sys.modules['gi'] = gi
    sys.modules['gi.repository'] = repo
    config_mod = ModuleType('installer.config')
    config_mod.config = SimpleNamespace(log_file='/tmp/no-real-installer.log', min_disk_size=55, scaled=lambda n: n)
    sys.modules['installer.config'] = config_mod
    logger_mod = ModuleType('installer.logger')
    logger_mod.get_logger = lambda name: Mock()
    sys.modules['installer.logger'] = logger_mod
    complete_mod = ModuleType('installer.ui.pages.complete')
    complete_mod.CompletePage = SimpleNamespace(STATUS_SUCCESS='success', STATUS_FAILED='failed', STATUS_CANCELLED='cancelled')
    sys.modules['installer.ui.pages.complete'] = complete_mod

    base = importlib.import_module('installer.ui.components.base')
    bootstrap = importlib.import_module('installer.ui.pages.bootstrap')
    install = importlib.import_module('installer.ui.pages.install')
    version = importlib.import_module('installer.ui.pages.version')
    sys.modules.pop('installer.ui.pages.complete', None)
    complete = importlib.import_module('installer.ui.pages.complete')
    from installer.engine.events import EventKind, ProgressEvent

    # Compile only navigation guards; importing main.py would initialize unrelated
    # GTK page dependencies. These are the actual production method bodies.
    tree = ast.parse((LIB / 'installer/main.py').read_text())
    app_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'InstallerApp')
    guard_names = {'_request_active_cancellation', 'on_close_request', 'go_back'}
    guard = ast.ClassDef(name='MainGuard', bases=[], keywords=[], decorator_list=[],
                         body=[node for node in app_class.body if isinstance(node, ast.FunctionDef) and node.name in guard_names])
    namespace = {}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[guard], type_ignores=[])),
                 str(LIB / 'installer/main.py'), 'exec'), namespace)
    MainGuard = namespace['MainGuard']

def tearDownModule():
    for name in list(sys.modules):
        if _is_isolated_module(name):
            sys.modules.pop(name, None)
    sys.modules.update(_saved_modules)
    sys.path[:] = _saved_path


class AdapterTests(unittest.TestCase):
    def setUp(self):
        FakeGLib.pending.clear()
        FakeGLib.timers.clear()
        base.ExecutionPage._execution_lock = threading.Lock()
        self.app = SimpleNamespace(selected_disk='testdisk', install_mode='fresh',
                                   show_complete_page=Mock(), show_page=Mock(), go_back=Mock())
    def page(self, cls=None):
        cls = cls or install.InstallPage
        page = cls(self.app)
        page.progress_bar = Widget()
        page.status_label = Widget()
        page.cancel_btn = Widget()
        page.back_btn = Widget()
        page.exit_btn = Widget()
        page.start_btn = Widget()
        page.append_log = Mock()
        page.is_executing = True
        page.session = Mock()
        return page

    def test_cancel_is_request_only_for_all_session_statuses(self):
        for status in ('requested', 'deferred', 'succeeded', 'failed', 'cancelled'):
            with self.subTest(status=status):
                page = self.page()
                page.session.cancel.return_value = status
                page.on_cancel_clicked(None)
                page.on_cancel_clicked(None)
                self.assertTrue(page.is_executing)
                self.assertFalse(page.execution_cancelled)
                self.assertFalse(page.execution_completed)
                self.assertFalse(page.execution_failed)
                self.assertFalse(page.cancel_btn.sensitive)
                page.session.cancel.assert_called_once_with()
                self.app.show_complete_page.assert_not_called()
                self.assertEqual(page.progress_bar.fractions, [])

    def test_navigation_stays_blocked_while_running(self):
        page = self.page()
        page.on_back_clicked(None)
        page.on_exit_clicked(None)
        page.on_continue_clicked(None)
        self.app.go_back.assert_not_called()
        self.app.show_page.assert_not_called()
        self.app.show_complete_page.assert_not_called()

    def test_progress_and_state_never_invent_measurement(self):
        page = self.page()
        for event in (ProgressEvent.log('downloading 77%...'),
                      ProgressEvent.stage('extracting', 'Extracting'),
                      ProgressEvent(kind=EventKind.STATE, message='Waiting', stage='cancel_pending'),
                      ProgressEvent.progress(None, 'Working')):
            page._render_engine_event(event)
        self.assertEqual(page.progress_bar.fractions, [])
        self.assertGreater(page.progress_bar.pulses, 0)
        self.assertTrue(page.is_executing)
        page._render_engine_event(ProgressEvent.progress(.42, 'Measured'))
        self.assertEqual(page.progress_bar.fractions, [.42])
        self.assertIsNone(page._progress_pulse_id)
        self.assertEqual(page.status_label.text, 'Measured')

    def test_finished_event_cannot_finish_worker_early(self):
        page = self.page()
        page._render_engine_event(ProgressEvent.finished(True))
        page._render_engine_event(ProgressEvent.finished(False, cancelled=True))
        self.assertTrue(page.is_executing)
        self.assertFalse(page.execution_completed)
        self.assertFalse(page.execution_cancelled)

    def test_bootstrap_success_uses_shared_session_holder(self):
        page = self.page(bootstrap.BootstrapPage)
        def run(plan, *, holder, log_file):
            self.assertIs(holder, self.app)
            self.assertTrue(page.is_executing)
            self.assertFalse(getattr(self.app, 'bootstrap_completed', False))
            return SimpleNamespace(returncode=0, cancelled=False)
        page.session.run_bootstrap.side_effect = run
        page.execute()
        page.session.run_bootstrap.assert_called_once()
        self.assertTrue(self.app.bootstrap_completed)
        self.assertTrue(page.execution_completed)
        self.assertFalse(page.is_executing)
        FakeGLib.flush()
        self.assertEqual(page.progress_bar.fractions, [1.0])

    def test_install_success_waits_for_session_return(self):
        page = self.page()
        def run(plan, *, log_file):
            self.assertTrue(page.is_executing)
            self.assertFalse(getattr(self.app, 'install_completed', False))
            self.app.show_complete_page.assert_not_called()
            return SimpleNamespace(returncode=0, cancelled=False)
        page.session.run_deploy.side_effect = run
        page.execute()
        page.session.run_deploy.assert_called_once()
        self.assertTrue(self.app.install_completed)
        self.assertTrue(page.execution_completed)
        self.app.show_complete_page.assert_not_called()
        FakeGLib.flush()
        self.assertEqual(self.app.show_complete_page.call_args.args[0], 'success')

    def test_explicit_cancelled_result_beats_zero_returncode(self):
        for cls, method, flag in ((bootstrap.BootstrapPage, 'run_bootstrap', 'bootstrap_completed'),
                                  (install.InstallPage, 'run_deploy', 'install_completed')):
            with self.subTest(page=cls.__name__):
                page = self.page(cls)
                getattr(page.session, method).return_value = SimpleNamespace(returncode=0, cancelled=True)
                page.execute()
                self.assertFalse(getattr(self.app, flag))
                self.assertTrue(page.execution_cancelled)
                self.assertFalse(page.is_executing)
                self.assertFalse(page.execution_completed)
                FakeGLib.flush()
                self.assertNotIn(1.0, page.progress_bar.fractions)

    def test_failed_result_is_not_cancelled(self):
        page = self.page()
        page.session.run_deploy.return_value = SimpleNamespace(returncode=42, cancelled=False)
        page.execute()
        self.assertTrue(page.execution_failed)
        self.assertFalse(page.execution_cancelled)
        FakeGLib.flush()
        self.assertEqual(self.app.show_complete_page.call_args.args[0], 'failed')

    def test_session_exists_before_worker_and_early_cancel_is_retained(self):
        page = self.page()
        page.is_executing = False
        session = Mock()
        session.cancel.return_value = 'requested'
        session.run_deploy.return_value = SimpleNamespace(returncode=130, cancelled=True)
        with patch.object(base, 'InstallerSession', return_value=session) as factory, \
             patch.object(base.threading, 'Thread') as thread:
            page.start_execution()
            self.assertIs(page.session, session)
            self.assertIs(self.app._active_execution_page, page)
            thread.return_value.start.assert_called_once_with()
            page.on_cancel_clicked(None)
            self.assertTrue(page.is_executing)
            page.start_execution()
            factory.assert_called_once()
            thread.call_args.kwargs['target']()
        session.cancel.assert_called_once_with()
        self.assertTrue(page.execution_cancelled)
        self.assertFalse(base.ExecutionPage._execution_lock.locked())
        FakeGLib.flush()

    def test_window_close_requests_cancel_without_closing_until_result(self):
        page = self.page()
        page.session.cancel.return_value = 'deferred'
        window = MainGuard()
        window._active_execution_page = page
        self.assertTrue(window.on_close_request(window))
        self.assertTrue(page.is_executing)
        self.assertTrue(window.on_close_request(window))
        page.session.cancel.assert_called_once_with()
        page.on_execution_cancelled()
        self.assertFalse(window.on_close_request(window))

    def test_escape_does_not_pop_history_while_execution_is_active(self):
        page = self.page()
        page.session.cancel.return_value = 'requested'
        window = MainGuard()
        window._active_execution_page = page
        window.page_history = [5]
        window.show_page = Mock()
        window.go_back()
        self.assertEqual(window.page_history, [5])
        window.show_page.assert_not_called()
        page.on_execution_cancelled()
        window.go_back()
        window.show_page.assert_called_once_with(5, add_to_history=False)

    def test_page_auto_start_is_registered_without_delayed_navigation_race(self):
        for cls in (bootstrap.BootstrapPage, install.InstallPage):
            page = self.page(cls)
            page.start_execution = Mock()
            with patch.object(base.ExecutionPage, 'create', return_value=object()):
                page.create()
            page.start_execution.assert_called_once_with()
            self.assertEqual(FakeGLib.timers, {})

    def test_window_connects_close_request_guard(self):
        tree = ast.parse((LIB / 'installer/main.py').read_text())
        app_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'InstallerApp')
        init = next(node for node in app_class.body if isinstance(node, ast.FunctionDef) and node.name == '__init__')
        self.assertTrue(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr == 'connect' and node.args
                            and isinstance(node.args[0], ast.Constant)
                            and node.args[0].value == 'close-request'
                            for node in ast.walk(init)))

    def test_adapters_do_not_own_backend_or_cleanup_operations(self):
        for filename in ('bootstrap.py', 'install.py'):
            tree = ast.parse((LIB / 'installer/ui/pages' / filename).read_text())
            forbidden = {'terminate', 'kill', '_cleanup_mounts', '_cleanup_partial_deployment',
                         '_cleanup_temp_files', '_apply_advanced_options', '_post_install_steps',
                         '_scan_frzr_update_files', 'BootstrapService', 'DeployService'}
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute): self.assertNotIn(node.attr, forbidden)
                if isinstance(node, ast.Name): self.assertNotIn(node.id, forbidden)
                if isinstance(node, ast.Import):
                    self.assertNotIn('subprocess', [name.name for name in node.names])

class VersionNetworkAdapterTests(unittest.TestCase):
    def setUp(self):
        FakeGLib.pending.clear()
        FakeGLib.timers.clear()
        self.app = SimpleNamespace(
            use_advanced_options=False, local_frzr_files=[],
            show_complete_page=Mock(), show_page=Mock(), go_back=Mock(),
            nm=SimpleNamespace(is_online=Mock(side_effect=AssertionError("No synchronous network checks on GTK"))),
        )

    def page(self, *, internet=None, source_reachable=None, offline=False):
        snapshot = SimpleNamespace(internet=internet, source_reachable=source_reachable, offline=offline)
        service = Mock(snapshot=snapshot)
        service.refresh_async.return_value = threading.Event()
        service.set_offline.side_effect = lambda value: setattr(snapshot, 'offline', value)
        with patch.object(version, 'get_network_service', return_value=service):
            page = version.VersionPage(self.app)
        page.network_status_label = Widget()
        return page, service

    def test_unknown_cache_keeps_online_selected_and_selectable(self):
        page, service = self.page()
        page._create_top_section()
        self.assertTrue(page.online_btn.sensitive)
        self.assertTrue(page.online_btn.active)
        self.assertEqual(self.app.version_selections['install_mode'], 'online')
        self.assertIn("尚未确认", page.network_status_label.text)
        self.app.nm.is_online.assert_not_called()
        service.set_offline.assert_not_called()

    def test_negative_cache_does_not_silently_choose_local(self):
        page, service = self.page(internet=False)
        self.app.local_frzr_files = [{'path': '/mock/image.tar.xz'}]
        page._create_top_section()
        self.assertTrue(page.online_btn.sensitive)
        self.assertTrue(page.online_btn.active)
        self.assertEqual(self.app.version_selections['install_mode'], 'online')
        service.refresh_async.assert_not_called()

    def test_explicit_online_selection_clears_offline_and_refreshes_async(self):
        page, service = self.page(offline=True)
        page._update_dynamic_content = Mock()
        page._update_config_display = Mock()
        page._on_install_mode_changed('online')
        service.set_offline.assert_called_once_with(False)
        service.refresh_async.assert_called_once()
        self.assertTrue(service.refresh_async.call_args.kwargs['force'])
        self.assertFalse(service.snapshot.offline)
        self.app.nm.is_online.assert_not_called()

    def test_offline_page_preserves_intent_without_automatic_probes(self):
        page, service = self.page(offline=True)
        page._create_top_section()
        page._refresh_network_status()
        service.set_offline.assert_not_called()
        service.refresh_async.assert_not_called()
        self.assertTrue(page.online_btn.sensitive)
        self.assertIn("已选择离线", page.network_status_label.text)

    def test_continue_online_clears_offline_without_cache_gate(self):
        for internet in (None, False, True):
            with self.subTest(internet=internet):
                page, service = self.page(internet=internet, offline=True)
                page._on_continue()
                service.set_offline.assert_called_once_with(False)
                self.assertEqual(self.app.show_page.call_args.args, ('install',))
                service.refresh_async.assert_not_called()
                self.app.nm.is_online.assert_not_called()

    def test_refresh_callback_is_dispatched_to_gtk(self):
        page, service = self.page()
        page._refresh_network_status()
        initial = page.network_status_label.text
        callback = service.refresh_async.call_args.args[0]
        new = SimpleNamespace(internet=True, source_reachable=None, offline=False)
        worker = threading.Thread(target=callback, args=(new, None))
        worker.start()
        worker.join()
        self.assertEqual(page.network_status_label.text, initial)
        FakeGLib.flush()
        self.assertIn("互联网连接正常", page.network_status_label.text)

    def test_leaving_page_cancels_probe_and_discards_late_callback(self):
        page, service = self.page()
        root = Widget()
        with patch.object(base.BasePage, 'create', return_value=root):
            page.create()
        callback = service.refresh_async.call_args.args[0]
        initial = page.network_status_label.text
        handle = service.refresh_async.return_value
        root.handlers['unmap'](root)
        self.assertTrue(handle.is_set())
        callback(SimpleNamespace(internet=True, source_reachable=True, offline=False), None)
        FakeGLib.flush()
        self.assertEqual(page.network_status_label.text, initial)

    def test_stale_refresh_cannot_overwrite_latest_observation(self):
        page, service = self.page()
        page._refresh_network_status()
        old_callback = service.refresh_async.call_args.args[0]
        service.refresh_async.return_value = threading.Event()
        page._refresh_network_status()
        new_callback = service.refresh_async.call_args.args[0]
        new_callback(SimpleNamespace(internet=True, source_reachable=None, offline=False), None)
        old_callback(SimpleNamespace(internet=False, source_reachable=False, offline=False), None)
        FakeGLib.flush()
        self.assertIn("互联网连接正常", page.network_status_label.text)

    def test_probe_reachability_is_not_a_download_guarantee(self):
        page, service = self.page(source_reachable=True)
        page._render_network_status(service.snapshot)
        self.assertIn("探测地址可达", page.network_status_label.text)
        self.assertIn("确认实际下载源", page.network_status_label.text)

    def test_local_continue_does_not_clear_offline_intent(self):
        page, service = self.page(offline=True)
        self.app.version_selections['install_mode'] = 'local'
        self.app.version_selections['local_file'] = '/mock/image.tar.xz'
        page._on_continue()
        service.set_offline.assert_not_called()
        service.refresh_async.assert_not_called()
        self.app.show_page.assert_called_once_with('install')


if __name__ == '__main__': unittest.main(verbosity=2)


class CompleteUploadTests(unittest.TestCase):
    def setUp(self):
        FakeGLib.pending.clear()
        self.page = complete.CompletePage(SimpleNamespace(show_page=Mock()))
        self.page._upload_active = True
        self.page.upload_status_label = Widget()
        self.page.upload_result_label = Widget()
        self.page.upload_retry_button = Widget()

    def test_shared_uploader_retry_pending_and_success(self):
        logs = importlib.import_module('installer.backend.log_utils')
        gates = [threading.Event(), threading.Event()]
        calls = []
        def upload(path):
            index = len(calls)
            calls.append(path)
            assert gates[index].wait(3)
            return None if index == 0 else 'https://paste.centos.org/view/1234abcd'
        with patch.object(logs, 'upload_log_to_fpaste', side_effect=upload):
            try:
                self.page._start_log_upload()
                uploader = self.page.uploader
                self.page._start_log_upload()
                self.assertFalse(self.page.upload_retry_button.sensitive)
                gates[0].set()
                uploader.wait(3)
                FakeGLib.flush()
                self.assertTrue(self.page.upload_retry_button.visible)
                self.assertTrue(self.page.upload_retry_button.sensitive)
                self.page._start_log_upload()
                self.assertIs(self.page.uploader, uploader)
                self.page._start_log_upload()
                gates[1].set()
                uploader.wait(3)
                FakeGLib.flush()
                self.assertFalse(self.page.upload_retry_button.visible)
                self.assertIn('https://paste.centos.org/view/1234abcd', self.page.upload_result_label.text)
                self.page._start_log_upload()
                self.assertEqual(len(calls), 2)
            finally:
                for gate in gates: gate.set()

    def test_reinstall_ignores_queued_upload_callback(self):
        logs = importlib.import_module('installer.backend.log_utils')
        with patch.object(logs, 'upload_log_to_fpaste', return_value=None):
            self.page._start_log_upload()
            self.page.uploader.wait(3)
            self.page._on_reinstall(None)
            before = self.page.upload_status_label.text
            FakeGLib.flush()
            self.assertEqual(self.page.upload_status_label.text, before)
            self.page.app.show_page.assert_called_once_with(0, add_to_history=False)

    def test_new_completion_rejects_old_generation(self):
        generation = self.page._upload_generation
        self.page.set_status('success')
        self.page._upload_active = True
        self.page._update_upload_status(None, generation)
        self.assertEqual(self.page.upload_status_label.text, '')

    def test_thread_start_failure_is_nonfatal(self):
        logs = importlib.import_module('installer.backend.log_utils')
        with patch.object(logs.AsyncLogUploader, 'start', side_effect=RuntimeError('no thread')):
            self.page._start_log_upload()
        self.assertTrue(self.page.upload_retry_button.sensitive)
        self.assertIn('失败', self.page.upload_status_label.text)
