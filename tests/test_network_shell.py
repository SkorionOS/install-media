"""Run only extracted shell functions, with inert nmcli and localhost HTTP."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'skorionos/airootfs/root/.install').read_text()


def function(name):
    start = SOURCE.index('function ' + name + '() {')
    end = SOURCE.index('\n}', start) + 2
    return SOURCE[start:end]


class ShellTests(unittest.TestCase):
    def test_reload_stops_after_first_success_and_uses_uuid(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'nmcli').write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in
  *--active*) exit 0 ;;
  *connection\\ show*) printf 'wifi-uuid:802-11-wireless\\nwired-uuid:802-3-ethernet\\n' ;;
esac
''')
            (path / 'nmcli').chmod(0o755)
            env = dict(os.environ, PATH=f'{temp}:' + os.environ['PATH'], CALLS=str(path / 'calls'))
            result = subprocess.run(['bash', '-c', function('reload_network_connections') + '\nreload_network_connections'], env=env, capture_output=True, text=True, timeout=3)
            self.assertEqual(result.returncode, 0, result.stderr)
            ups = [line for line in (path / 'calls').read_text().splitlines() if 'connection up' in line]
            self.assertEqual(ups, ['--wait 20 connection up uuid wifi-uuid'])

    def test_active_network_is_not_reactivated(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'nmcli').write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in *--active*) echo 'active-uuid:802-11-wireless' ;; esac
''')
            (path / 'nmcli').chmod(0o755)
            env = dict(os.environ, PATH=f'{temp}:' + os.environ['PATH'], CALLS=str(path / 'calls'))
            result = subprocess.run(['bash', '-c', function('reload_network_connections') + '\nreload_network_connections'], env=env, capture_output=True, text=True, timeout=3)
            self.assertEqual(result.returncode, 0)
            self.assertNotIn('connection up', (path / 'calls').read_text())

    def test_preflight_is_cached_and_offline_choice_preserved(self):
        script = function('check_internet_connection') + '''
probe_install_source() { echo called >> "$CALLS"; return 0; }
check_internet_connection
check_internet_connection
export OFFLINE_MODE=true
check_internet_connection
[ "$OFFLINE_MODE" = true ]
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'calls'
            env = dict(os.environ, CALLS=str(path), OFFLINE_MODE='false', INSTALLER_NETWORK_CHECKED='')
            r = subprocess.run(['bash', '-c', script], env=env, capture_output=True, timeout=3)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(path.read_text().splitlines(), ['called'])

    @unittest.skipUnless(shutil.which('curl'), 'curl required for localhost-only fixture')
    def test_http_status_not_html_and_total_timeout(self):
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                if self.path == '/stall':
                    time.sleep(10)
                self.send_response(503 if self.path == '/fail' else 204)
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for route, expected in [('/ok', 0), ('/fail', 22), ('/stall', 28)]:
                with self.subTest(route=route):
                    env = dict(os.environ, INSTALLER_NETWORK_PROBE_URL=f'http://127.0.0.1:{server.server_port}{route}')
                    start = time.monotonic()
                    r = subprocess.run(['bash', '-c', function('probe_install_source') + '\nprobe_install_source'], env=env, capture_output=True, timeout=10)
                    self.assertEqual(r.returncode, expected)
                    self.assertLess(time.monotonic() - start, 9)
        finally:
            server.shutdown()
            server.server_close()

    def test_tui_has_no_shell_preflight(self):
        source = (ROOT / 'skorionos/airootfs/root/install-init.sh').read_text()
        run = source[source.index('run_text_installer() {'):]
        self.assertLess(run.index('if /usr/local/bin/installer-tui; then'), run.index('check_internet_connection'))

if __name__ == '__main__':
    unittest.main()
