"""Safe core tests: synthetic inventories and harmless child processes only.

Run: python -m unittest discover -s tests/installer -p '*unittest.py' -v
These do not claim full Textual/GTK or real filesystem installation coverage.
"""
import json
import pty
import select
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'skorionos/airootfs/usr/local/lib'))
from installer.engine.detection import classify_inventory, detect_installation
from installer.engine.runner import CommandRunner, RunResult
from installer.engine.events import EventKind
from installer.engine.session import InstallerSession
from installer.engine.plan import InstallPlan


def inventory(labels):
    return {'blockdevices': [{'path': '/dev/sda', 'type': 'disk', 'children': [
        {'path': f'/dev/sda{i}', 'type': 'part', 'pkname': '/dev/sda', 'label': label,
         'partuuid': f'uuid-{i}', 'fstype': 'vfat' if label == 'frzr_efi' else 'btrfs'} for i, label in enumerate(labels, 1)]}]}


class DetectionTests(unittest.TestCase):
    def test_complete(self):
        self.assertEqual(classify_inventory('sda', inventory(['frzr_efi', 'frzr_root', 'frzr_home'])).status, 'complete')
    def test_none(self):
        self.assertEqual(classify_inventory('sda', inventory(['ordinary'])).status, 'none')
    def test_home_only_is_partial(self):
        self.assertEqual(classify_inventory('sda', inventory(['frzr_home'])).status, 'incomplete')
    def test_exact_labels_only(self):
        self.assertEqual(classify_inventory('sda', inventory(['not_frzr_efi', 'backup_frzr_root'])).status, 'ambiguous')
    def test_duplicates(self):
        self.assertEqual(classify_inventory('sda', inventory(['frzr_efi', 'frzr_root', 'frzr_root'])).status, 'ambiguous')
    def test_cross_disk(self):
        data = inventory(['frzr_efi', 'frzr_root'])
        data['blockdevices'].append({'path': '/dev/sdb', 'type': 'disk', 'children': [{'path': '/dev/sdb1', 'type': 'part', 'label': 'frzr_home', 'partuuid': 'x'}]})
        self.assertEqual(classify_inventory('sda', data).status, 'ambiguous')
    def test_missing_disk(self):
        self.assertEqual(classify_inventory('sdb', inventory([])).status, 'unknown')
    def test_missing_identity(self):
        data = inventory(['frzr_efi', 'frzr_root']); data['blockdevices'][0]['children'][0]['partuuid'] = None
        self.assertEqual(classify_inventory('sda', data).status, 'ambiguous')
    def test_read_failure(self):
        result = detect_installation('sda', run=lambda *a, **kw: SimpleNamespace(returncode=1))
        self.assertEqual(result.status, 'unknown')
    def test_timeout(self):
        def run(*a, **kw):
            self.assertEqual(kw['timeout'], 10)
            raise subprocess.TimeoutExpired('lsblk', 10)
        self.assertEqual(detect_installation('sda', run=run).status, 'unknown')

    def test_wrong_filesystem(self):
        data=inventory(['frzr_efi', 'frzr_root']); data['blockdevices'][0]['children'][1]['fstype']='ext4'
        self.assertEqual(classify_inventory('sda',data).status, 'ambiguous')
    def test_duplicate_uuid(self):
        data=inventory(['frzr_efi', 'frzr_root']); data['blockdevices'][0]['children'][1]['partuuid']='uuid-1'
        self.assertEqual(classify_inventory('sda',data).status, 'ambiguous')
    def test_malformed_inventory(self):
        for data in ([], {'blockdevices':[None]}, {'blockdevices':[{'path':'/dev/sda','children':1}]}):
            self.assertEqual(classify_inventory('sda',data).status, 'unknown')


class CapabilityTests(unittest.TestCase):
    def test_old_backend_is_read_not_executed(self):
        from installer.engine.bootstrap import require_safe_backend
        with tempfile.TemporaryDirectory() as d:
            script=Path(d)/'frzr-bootstrap'; sentinel=Path(d)/'must-not-exist'
            script.write_text('#!/bin/sh\ntouch '+str(sentinel)+'\n'); script.chmod(0o700)
            with self.assertRaises(RuntimeError): require_safe_backend(str(script))
            self.assertFalse(sentinel.exists())
            script.write_text('#!/bin/sh\n# FRZR_INSTALLER_PROTOCOL=1\ntouch '+str(sentinel)+'\n')
            require_safe_backend(str(script)); self.assertFalse(sentinel.exists())


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'INSTALLER_DRY_RUN': '0'}, clear=False); self.env.start()
    def tearDown(self):
        self.env.stop()
    def threaded(self, code, stage='command', callback=None):
        events = []
        runner = CommandRunner(callback or events.append)
        results = []
        thread = threading.Thread(target=lambda: results.append(runner.run([sys.executable, '-u', '-c', code], stage=stage)))
        thread.start()
        return runner, thread, results, events
    def wait_until(self, predicate):
        end = time.monotonic() + 5
        while not predicate() and time.monotonic() < end:
            time.sleep(.01)
        self.assertTrue(predicate())
    def test_non_newline_output_and_closed_stdin(self):
        r, t, results, events = self.threaded("import sys,time; print('PROMPT',end='',flush=True); print(repr(sys.stdin.read())); time.sleep(.2)")
        self.wait_until(lambda: any('PROMPT' in e.message for e in events))
        t.join(3); self.assertFalse(t.is_alive()); self.assertIn("''", results[0].output)
    def test_runner_under_real_pty_does_not_inherit_hidden_input(self):
        master, slave = pty.openpty()
        lib = str(Path(__file__).resolve().parents[2] / 'skorionos/airootfs/usr/local/lib')
        child = "import sys; print('PROMPT',end='',flush=True); print('INPUT='+repr(sys.stdin.readline()))"
        wrapper = f"import sys; sys.path.insert(0,{lib!r}); from installer.engine.runner import CommandRunner; print('OUTER_TTY='+str(sys.stdin.isatty()),flush=True); result=CommandRunner().run([sys.executable,'-u','-c',{child!r}]); print(result.output,flush=True)"
        proc=subprocess.Popen([sys.executable,'-u','-c',wrapper],stdin=slave,stdout=slave,stderr=slave)
        os.close(slave); output=b''; end=time.monotonic()+5
        try:
            while time.monotonic()<end:
                if select.select([master],[],[],.1)[0]:
                    try: chunk=os.read(master,65536)
                    except OSError: break
                    if not chunk: break
                    output+=chunk
                if proc.poll() is not None:
                    break
            proc.wait(timeout=1)
            self.assertIn(b'OUTER_TTY=True',output)
            self.assertIn(b"PROMPTINPUT=''",output)
            self.assertEqual(proc.returncode,0)
        finally:
            if proc.poll() is None: proc.kill(); proc.wait()
            os.close(master)

    def test_process_group_cancel(self):
        code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); print('READY',flush=True); time.sleep(20)"
        r, t, results, events = self.threaded(code)
        self.wait_until(lambda: any(e.message == 'READY\n' for e in events)); pid = r.process.pid
        r.cancel(.1); t.join(4)
        self.assertFalse(t.is_alive()); self.assertTrue(results[0].cancelled); self.assertFalse(r._group_alive(pid))
    def test_protected_cancel_waits_for_boundary(self):
        code = "import os,time; from pathlib import Path; print('PROTECTED',flush=True); time.sleep(.3); print('WRITE_FINISHED',flush=True); raise SystemExit(130 if Path(os.environ['FRZR_CANCEL_FILE']).exists() else 0)"
        r, t, results, events = self.threaded(code, 'bootstrap')
        self.wait_until(lambda: any(e.message == 'PROTECTED\n' for e in events))
        self.assertEqual(r.cancel(.01), 'deferred'); self.assertIsNone(r.process.poll())
        t.join(3); self.assertTrue(results[0].cancelled); self.assertIn('WRITE_FINISHED', results[0].output)
    def test_legacy_backend_reports_natural_success(self):
        r, t, results, events = self.threaded("import time; print('READY'); time.sleep(.2)", 'bootstrap')
        self.wait_until(lambda: r.process is not None); r.cancel(); t.join(3)
        self.assertFalse(results[0].cancelled); self.assertEqual(r.state, 'succeeded')
    def test_wait_for_descendant_after_parent_exit(self):
        code = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(.25)'], stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)"
        start = time.monotonic(); result = CommandRunner().run([sys.executable, '-c', code], stage='bootstrap')
        self.assertGreater(time.monotonic() - start, .2); self.assertEqual(result.returncode, 0)
    def test_pre_spawn_cancel(self):
        r = CommandRunner(); r.cancel(); result = r.run(['MUST_NOT_EXECUTE'])
        self.assertTrue(result.cancelled); self.assertIsNone(r.process)
    def test_one_shot(self):
        r = CommandRunner(); r.run([sys.executable, '-c', 'pass'])
        with self.assertRaises(RuntimeError): r.run([sys.executable, '-c', 'pass'])
    def test_callback_errors_do_not_detach(self):
        def callback(e): raise RuntimeError('UI gone')
        result = CommandRunner(callback).run([sys.executable, '-c', 'print(123)'])
        self.assertEqual(result.returncode, 0)
    def test_selector_allocation_failure_cannot_spawn(self):
        with patch('installer.engine.runner.selectors.DefaultSelector',side_effect=OSError('EMFILE')), patch('installer.engine.runner.subprocess.Popen') as spawn:
            with self.assertRaises(OSError): CommandRunner().run(['must-not-execute'])
            spawn.assert_not_called()

    def test_inherited_authorization_scrubbed(self):
        with patch.dict(os.environ, {'FRZR_CLEANUP_DISK': '/dev/evil', 'FRZR_DELETE_PARTITION':'/dev/evil1'}):
            result = CommandRunner().run([sys.executable, '-c', "import os; print(os.getenv('FRZR_CLEANUP_DISK')); print(os.getenv('FRZR_DELETE_PARTITION'))"])
            self.assertEqual(result.output, 'None\nNone\n')


class SessionTests(unittest.TestCase):
    def test_cancel_before_start_skips_all_lifecycle(self):
        events = []; session = InstallerSession(events.append); session.cancel()
        with patch('installer.flow.lifecycle.prepare_live_timezone') as prep:
            result = session.run_bootstrap(InstallPlan(disk='sda'), holder=SimpleNamespace())
            prep.assert_not_called()
        self.assertTrue(result.cancelled); self.assertEqual(session.state, 'cancelled')
        self.assertEqual(len([e for e in events if e.kind == EventKind.FINISHED]), 1)
    def test_cancel_during_network_preflight(self):
        from installer.network.core import Cancelled
        session=InstallerSession(); entered=threading.Event(); results=[]
        def refresh(*,force,cancel):
            entered.set(); cancel.wait(2); raise Cancelled('cancelled')
        network=SimpleNamespace(set_offline=lambda value: None, refresh=refresh)
        with patch.dict(os.environ, {'INSTALLER_DRY_RUN':'0','INSTALLER_SIMULATION':'1'}), patch('installer.network.core.get_network_service',return_value=network), patch('installer.engine.deploy.DeployService.run') as run:
            worker=threading.Thread(target=lambda:results.append(session.run_deploy(InstallPlan())))
            worker.start(); self.assertTrue(entered.wait(2)); session.cancel(); worker.join(3)
            self.assertFalse(worker.is_alive()); run.assert_not_called()
        self.assertTrue(results[0].cancelled); self.assertEqual(session.state,'cancelled')

    def test_fresh_source_evidence_matrix(self):
        for source, internet, expected_run in ((False, True, False), (True, False, True), (None, None, True)):
            with self.subTest(source=source,internet=internet):
                network=SimpleNamespace(set_offline=lambda value: None, refresh=lambda **kw: SimpleNamespace(source_reachable=source,internet=internet,attached=False))
                with patch.dict(os.environ, {'INSTALLER_DRY_RUN':'0','INSTALLER_SIMULATION':'1'}), patch('installer.network.core.get_network_service',return_value=network), patch('installer.engine.deploy.DeployService.run',return_value=RunResult(0,[])) as run:
                    result=InstallerSession().run_deploy(InstallPlan())
                self.assertEqual(run.called,expected_run)
                self.assertEqual(result.returncode==0,expected_run)

    def test_local_deploy_never_probes_network(self):
        with tempfile.TemporaryDirectory() as directory:
            local=Path(directory)/'image.tar'; local.write_bytes(b'fixture')
            with patch.dict(os.environ, {'INSTALLER_DRY_RUN':'0','INSTALLER_SIMULATION':'1'}), patch('installer.network.core.get_network_service') as network, patch('installer.engine.deploy.DeployService.run',return_value=RunResult(0,[])) as run:
                result=InstallerSession().run_deploy(InstallPlan(source='local',local_file=local))
                network.assert_not_called(); run.assert_called_once()
                self.assertEqual(result.returncode,0)

    def test_terminal_after_post_and_one_shot(self):
        events = []; session = InstallerSession(events.append)
        with patch.dict(os.environ, {'INSTALLER_DRY_RUN':'1', 'INSTALLER_SIMULATION':'1'}):
            result = session.run_deploy(InstallPlan())
        self.assertEqual(result.returncode, 0); self.assertEqual(session.state, 'succeeded')
        self.assertEqual(len([e for e in events if e.kind == EventKind.FINISHED]), 1)
        self.assertEqual(session.cancel(), 'succeeded')
        with self.assertRaises(RuntimeError): session.run_deploy(InstallPlan())

if __name__ == '__main__': unittest.main()
