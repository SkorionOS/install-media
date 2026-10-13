"""Purely synthetic logs and offline fpaste stubs; never send network traffic."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[2] / 'skorionos/airootfs/usr/local/lib'
sys.path.insert(0, str(LIB))
from installer.backend import log_utils as logs


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.log = self.root / 'input.log'
        self.log.write_text('ERROR: install failed /dev/sda serial=DEVICE\npassword=FAKE_PASSWORD\n')
        stub = self.root / 'fpaste'
        stub.write_text('''#!/usr/bin/env python3
import os, sys, time
open(os.environ['CAPTURE'], 'w').write(sys.stdin.read())
if os.environ.get('MODE') == 'timeout': time.sleep(20)
print(os.environ.get('RESPONSE', 'https://paste.centos.org/view/1234abcd'))
sys.exit(int(os.environ.get('STATUS', '0')))
''')
        stub.chmod(0o755)
        self.env = patch.dict(os.environ, PATH=str(self.root) + ':' + os.environ['PATH'],
                              CAPTURE=str(self.root / 'capture'), MODE='', STATUS='0')
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_redaction_preserves_errors_and_original(self):
        original = self.log.read_text()
        self.assertEqual(logs.upload_log_to_fpaste(str(self.log)), 'https://paste.centos.org/view/1234abcd')
        sent = (self.root / 'capture').read_text()
        self.assertNotIn('FAKE_PASSWORD', sent)
        self.assertIn('ERROR: install failed /dev/sda serial=DEVICE', sent)
        self.assertEqual(self.log.read_text(), original)

    def test_common_secrets(self):
        sample = '''password="FAKE multi word"
TOKEN='FAKE_TOKEN'
{"client_secret": "FAKE_JSON"}
Authorization: Bearer FAKE_AUTH
proxy-authorization: Basic FAKE_BASIC
Cookie: session=FAKE_COOKIE
Set-Cookie: sid=FAKE_SID
api_key=FAKE_KEY other=kept
https://user:FAKE_PASS@example.invalid/path?%74oken=FAKE_QUERY&mode=kept&code=FAKE_CODE&X-Amz-Signature=FAKE_SIGN
--password FAKE_CLI
'''
        cleaned = logs.sanitize_log(sample)
        for secret in ['FAKE multi word', 'FAKE_TOKEN', 'FAKE_JSON', 'FAKE_AUTH', 'FAKE_BASIC', 'FAKE_KEY', 'FAKE_PASS', 'FAKE_QUERY', 'FAKE_CLI', 'FAKE_COOKIE', 'FAKE_SID', 'FAKE_CODE', 'FAKE_SIGN']:
            self.assertNotIn(secret, cleaned)
        self.assertIn('other=kept', cleaned)
        self.assertIn('mode=kept', cleaned)

    def test_shell_trace_and_encoded_config(self):
        sample = ('+ CONFIG_HASH=FAKE_ENCODED\n++ echo FAKE_BARE_VALUE\n'
                  '+ echo FAKE_DECODED\nCONFIG_HASH=FAKE_ASSIGNMENT\n'
                  'hex_decoded=FAKE_HEX\nencodedlimitedtoken=FAKE_TOKEN\n'
                  'ERROR: install failed\nmount: /dev/sda: bad superblock')
        cleaned = logs.sanitize_log(sample)
        self.assertNotIn('FAKE_', cleaned)
        self.assertIn('ERROR: install failed', cleaned)
        self.assertIn('mount: /dev/sda: bad superblock', cleaned)

    def test_empty_secret_field_does_not_hide_next_error(self):
        self.assertIn('ERROR: failed', logs.sanitize_log('password=\nERROR: failed'))

    def test_rejects_non_success(self):
        for response in ['', 'HTTP ERROR: bad gateway', 'https://evil.invalid/Foo',
                         'http://paste.centos.org/view/1234abcd', 'https://paste.centos.org/view/1234abcd\nERROR',
                         'https://paste.centos.org/view/1234abcd?token=x', 'https://paste.centos.org/view/1234abcd\"',
                         'https://paste.centos.org.evil.invalid/view/1234abcd']:
            with self.subTest(response=response), patch.dict(os.environ, RESPONSE=response):
                self.assertIsNone(logs.upload_log_to_fpaste(str(self.log)))
        with patch.dict(os.environ, STATUS='7'):
            self.assertIsNone(logs.upload_log_to_fpaste(str(self.log)))

    def test_timeout(self):
        with patch.dict(os.environ, MODE='timeout'):
            self.assertIsNone(logs.upload_log_to_fpaste(str(self.log), timeout=.1))

    def test_missing_empty_oversized_do_not_spawn(self):
        with patch.object(logs.subprocess, 'Popen') as spawn:
            self.assertIsNone(logs.upload_log_to_fpaste(str(self.root / 'absent')))
            for text in ['', 'a' * (logs.MAX_LOG_BYTES + 1)]:
                self.log.write_text(text)
                self.assertIsNone(logs.upload_log_to_fpaste(str(self.log)))
            spawn.assert_not_called()

    def test_async_failure_callback(self):
        with patch.dict(os.environ, RESPONSE='HTTP ERROR'):
            called = []
            uploader = logs.AsyncLogUploader(str(self.log), called.append)
            uploader.start()
            uploader.wait(3)
            self.assertEqual(called, [None])
            self.assertFalse(uploader.is_uploading)

    def test_retry_single_flight_and_success_idempotence(self):
        import threading
        entered, release = threading.Event(), threading.Event()
        def first_attempt(_):
            entered.set()
            release.wait(2)
            return None
        results = []
        uploader = logs.AsyncLogUploader(str(self.log), results.append)
        with patch.object(logs, 'upload_log_to_fpaste', side_effect=first_attempt) as upload:
            self.assertTrue(uploader.start())
            self.assertTrue(entered.wait(2))
            self.assertFalse(uploader.start())
            self.assertEqual(upload.call_count, 1)
            release.set()
            uploader.wait(2)
        with patch.object(logs, 'upload_log_to_fpaste', return_value='https://paste.centos.org/view/1234abcd') as upload:
            self.assertTrue(uploader.start())
            uploader.wait(2)
            self.assertFalse(uploader.start())
            self.assertEqual(upload.call_count, 1)
        self.assertEqual(results, [None, 'https://paste.centos.org/view/1234abcd'])

    def test_legacy_shell_guards_preserve_helper_failure(self):
        import re
        shell = (LIB.parents[2] / 'root/installer-text.sh').read_text()
        guards = re.findall(r'^\s*if (.*python3 -m installer\.backend\.log_utils.*); then$', shell, re.M)
        self.assertEqual(len(guards), 2)
        stub = self.root / 'python3'
        stub.write_text('#!/bin/sh\nprintf "https://paste.centos.org/view/1234abcd\\n"\nexit 7\n')
        stub.chmod(0o755)
        for guard in guards:
            # Isolate only the actual production if-condition, never execute install code.
            guard = guard.replace('/tmp/upload_result', str(self.root / 'result'))
            with self.subTest(guard=guard):
                result = subprocess.run(['bash', '-c', 'if ' + guard + '; then exit 0; else exit 19; fi'],
                                        env=dict(os.environ, LOG_FILE=str(self.log)), capture_output=True)
                self.assertEqual(result.returncode, 19)

    def test_legacy_cli_exit_status_and_clean_stdout(self):
        for code, output in [('0', 'https://paste.centos.org/view/1234abcd'), ('7', '')]:
            with patch.dict(os.environ, STATUS=code, PYTHONPATH=str(LIB)):
                result = subprocess.run([sys.executable, '-m', 'installer.backend.log_utils', str(self.log)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0 if code == '0' else 1)
            self.assertEqual(result.stdout.strip(), output)


if __name__ == '__main__':
    unittest.main()
