"""UI-independent networking. No GI, Textual, shell evaluation, or secret logging.

Attachment and reachability are separate observations. A successful connect does
not imply internet access. Call refresh from a worker, or refresh_async; getters
only return the last snapshot. Cancelling nmcli stops our wait, not necessarily
NetworkManager's already submitted activation request: always refresh afterwards.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Optional


def simulation():
    return any(os.environ.get(k, '').lower() in ('1', 'true', 'yes')
               for k in ('INSTALLER_SIMULATION', 'INSTALLER_SIM_WIFI'))


def split_escaped(line):
    """Parse nmcli --terse --escape yes, including literal backslash and colon."""
    fields, field, escaped = [], [], False
    for ch in line:
        if escaped:
            field.append(ch)
            escaped = False
        elif ch == '\\':
            escaped = True
        elif ch == ':':
            fields.append(''.join(field))
            field = []
        else:
            field.append(ch)
    if escaped:
        field.append('\\')
    fields.append(''.join(field))
    return fields


@dataclass(frozen=True)
class WifiNetwork:
    ssid: str
    strength: int
    secured: bool
    connected: bool
    band: str = '?'
    device: str = ''
    security: str = ''

    # Compatibility for GTK presentation only; not a GI access point.
    def get_strength(self):
        return self.strength

    def get_frequency(self):
        return 5500 if self.band == '5G' else 2412


@dataclass(frozen=True)
class NetworkSnapshot:
    networks: tuple = ()
    connected_ssid: Optional[str] = None
    ethernet_devices: tuple = ()
    internet: Optional[bool] = None
    source_reachable: Optional[bool] = None
    observed_at: float = 0
    error: Optional[str] = None
    offline: bool = False
    wifi_devices: tuple = ()

    @property
    def attached(self):
        return bool(self.connected_ssid or self.ethernet_devices or self.wifi_devices)


class NetworkError(Exception):
    pass


class Cancelled(NetworkError):
    pass


class CommandRunner:
    """Finite subprocess lifetime, pollable cancellation, captured output only."""
    def __call__(self, argv, *, timeout, cancel=None, input_text=None):
        if cancel is not None and cancel.is_set():
            raise Cancelled('操作已取消')
        env = dict(os.environ, LC_ALL='C')
        try:
            process = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, env=env, start_new_session=True)
        except OSError:
            raise NetworkError('网络工具不可用') from None
        deadline = time.monotonic() + timeout
        first = True
        finished = False
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled('操作已取消')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise NetworkError('网络操作超时')
                try:
                    out, err = process.communicate(input_text if first else None,
                                                   timeout=min(.1, remaining))
                    finished = True
                    return subprocess.CompletedProcess(argv, process.returncode, out, err)
                except subprocess.TimeoutExpired:
                    first = False
        finally:
            if not finished:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()


class NmcliBackend:
    def __init__(self, runner=None):
        self.run = runner or CommandRunner()

    def available(self):
        return simulation() or shutil.which('nmcli') is not None

    def _read_command(self, argv, *, timeout, cancel=None):
        try:
            return self.run(argv, timeout=timeout, cancel=cancel)
        except Cancelled:
            raise
        except NetworkError:
            return subprocess.CompletedProcess(argv, 1, '', '')

    def read(self, cancel=None):
        r = self._read_command(['nmcli', '--wait', '10', '-t', '--escape', 'yes', '-f',
                      'ACTIVE,SSID,SIGNAL,SECURITY,FREQ,DEVICE', 'device', 'wifi',
                      'list', '--rescan', 'auto'], timeout=12, cancel=cancel)
        warnings = ['无法扫描 WiFi，请检查 NetworkManager'] if r.returncode else []
        networks = {}
        for line in (r.stdout.splitlines() if r.returncode == 0 else []):
            parts = split_escaped(line)
            if len(parts) != 6:
                continue
            active, ssid, signal, security, freq, device = parts
            if not ssid:
                continue
            try:
                strength = int(signal)
                fnum = int(freq.split()[0])
            except ValueError:
                continue
            net = WifiNetwork(ssid, strength, security not in ('', '--'),
                              active == 'yes', '5G' if fnum >= 5000 else '2.4G',
                              device, security)
            old = networks.get(ssid)
            if old is None or (net.connected, net.strength) > (old.connected, old.strength):
                networks[ssid] = net
        r = self._read_command(['nmcli', '--wait', '3', '-t', '--escape', 'yes', '-f',
                      'DEVICE,TYPE,STATE', 'device', 'status'], timeout=5, cancel=cancel)
        ethernet, wifi_devices = [], []
        if r.returncode:
            warnings.append('无法读取活动网络设备，连接状态未知')
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                fields = split_escaped(line)
                if len(fields) == 3 and fields[1:] == ['ethernet', 'connected']:
                    ethernet.append(fields[0])
                if len(fields) == 3 and fields[1:] == ['wifi', 'connected']:
                    wifi_devices.append(fields[0])
        r = self._read_command(['nmcli', '--wait', '5', '-t', '-f', 'CONNECTIVITY',
                      'general'], timeout=7, cancel=cancel)
        if r.returncode:
            warnings.append('无法读取互联网状态')
        connectivity = r.stdout.strip()
        internet = (connectivity == 'full') if r.returncode == 0 and connectivity in ('full', 'limited', 'portal', 'none') else None
        return tuple(sorted(networks.values(), key=lambda n: n.strength, reverse=True)), tuple(ethernet), internet, tuple(wifi_devices), "; ".join(warnings) or None

    def probe(self, url, cancel=None):
        # HTTP success proves this URL reachable, not image availability/auth.
        r = self.run(['curl', '--silent', '--show-error', '--fail', '--head',
                      '--location', '--connect-timeout', '3', '--max-time', '8',
                      '--output', os.devnull, '--', url], timeout=9, cancel=cancel)
        return r.returncode == 0

    def connect(self, net, password, cancel=None):
        if net.band == 'ETH':
            raise NetworkError('有线网络无需手动连接')
        if '\n' in password or '\r' in password:
            raise NetworkError('密码不能包含换行符')
        if net.secured and any(token in net.security.upper() for token in ('802.1X', 'EAP', 'WEP')):
            raise NetworkError('此认证方式请使用系统网络设置配置')
        # Stable installer-owned profile identity: retrying never creates duplicate
        # profiles and never edits/deletes an unrelated user's saved connection.
        profile = str(uuid.uuid5(uuid.NAMESPACE_URL, 'skorion-installer:wifi:' + net.device + ':' + net.ssid))
        r = self.run(['nmcli', '--wait', '5', '-t', '-f', 'connection.uuid',
                      'connection', 'show', 'uuid', profile], timeout=7, cancel=cancel)
        if r.returncode == 0:
            existing = self.run(['nmcli', '--wait', '5', '--escape', 'no', '-g',
                                 '802-11-wireless.ssid', 'connection', 'show', 'uuid', profile],
                                timeout=7, cancel=cancel)
            if existing.returncode or existing.stdout.rstrip('\n') != net.ssid:
                raise NetworkError('保存的网络配置身份不匹配，请使用系统网络设置')
        if r.returncode:
            argv = ['nmcli', '--wait', '5', 'connection', 'add', 'type', 'wifi',
                    'ifname', net.device or '*', 'con-name', 'Installer ' + net.ssid,
                    'connection.uuid', profile, 'connection.autoconnect', 'no', 'ssid', net.ssid]
            if net.secured:
                key_mgmt = 'sae' if 'WPA3' in net.security.upper() and 'WPA2' not in net.security.upper() else 'wpa-psk'
                argv.extend(['wifi-sec.key-mgmt', key_mgmt])
            r = self.run(argv, timeout=7, cancel=cancel)
            if r.returncode:
                raise NetworkError('无法创建网络配置')
        # Official non-interactive passwd-file format. /dev/stdin is an ephemeral
        # pipe, not a disk secret. No password in argv, logs, or surfaced output.
        argv = ['nmcli', '--wait', '40', 'connection', 'up', 'uuid', profile]
        if net.device:
            argv.extend(['ifname', net.device])
        secret = ''
        if net.secured:
            argv.extend(['passwd-file', '/dev/stdin'])
            secret = '802-11-wireless-security.psk:' + password + '\n'
        r = self.run(argv, timeout=45, cancel=cancel, input_text=secret)
        if r.returncode:
            raise NetworkError('连接失败，请检查密码、信号和网络认证方式')
        # A failed/cancelled attempt retains at most one installer-owned profile,
        # with autoconnect disabled. Do not delete during uncertain activation.
        try:
            saved = self.run(['nmcli', '--wait', '5', 'connection', 'modify', 'uuid', profile,
                             'connection.autoconnect', 'yes'], timeout=7, cancel=cancel)
        except Cancelled:
            raise
        except NetworkError:
            raise NetworkError('WiFi 已激活，但自动重连设置未确认；请刷新查看状态') from None
        if saved.returncode:
            raise NetworkError('WiFi 已激活，但自动重连设置未保存；请刷新查看状态')

    def disconnect(self, ssid, snapshot, cancel=None):
        # Resolve a fresh active UUID and verify its SSID. Never disconnect a
        # cached device: another profile may have activated since the scan.
        devices = {n.device for n in snapshot.networks if n.ssid == ssid and n.connected and n.device}
        if not devices:
            raise NetworkError('未找到该 WiFi 的活动设备，请刷新')
        active = self.run(['nmcli', '--wait', '5', '-t', '--escape', 'yes', '-f',
                           'UUID,TYPE,DEVICE', 'connection', 'show', '--active'], timeout=7, cancel=cancel)
        targets = []
        if active.returncode == 0:
            for line in active.stdout.splitlines():
                fields = split_escaped(line)
                if len(fields) != 3 or fields[1] not in ('wifi', '802-11-wireless') or fields[2] not in devices:
                    continue
                profile = fields[0]
                current = self.run(['nmcli', '--wait', '5', '--escape', 'no', '-g',
                                    '802-11-wireless.ssid', 'connection', 'show', 'uuid', profile],
                                   timeout=7, cancel=cancel)
                if current.returncode == 0 and current.stdout.rstrip('\n') == ssid:
                    targets.append(profile)
        if not targets:
            raise NetworkError('活动连接已变化，请刷新后重试')
        for profile in targets:
            r = self.run(['nmcli', '--wait', '10', 'connection', 'down', 'uuid', profile], timeout=12, cancel=cancel)
            if r.returncode:
                raise NetworkError('断开连接失败')


class NetworkService:
    def __init__(self, backend=None, ttl=10, source_url=None):
        self.backend = backend or NmcliBackend()
        self.ttl = ttl
        self.source_url = source_url or os.environ.get('INSTALLER_NETWORK_PROBE_URL')
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._generation = 0
        self._operation_generation = 0
        self._operation_cancel = None
        self._operation_lock = threading.Lock()
        self._snapshot = NetworkSnapshot(offline=os.environ.get('OFFLINE_MODE') == 'true')

    @property
    def snapshot(self):
        with self._lock:
            return self._snapshot

    def invalidate(self):
        with self._lock:
            self._generation += 1
            s = self._snapshot
            self._snapshot = NetworkSnapshot(s.networks, s.connected_ssid, s.ethernet_devices,
                                             None, None, 0, None, s.offline, s.wifi_devices)

    def set_offline(self, value):
        os.environ['OFFLINE_MODE'] = 'true' if value else 'false'
        with self._lock:
            self._generation += 1
            self._snapshot = replace(self._snapshot, offline=bool(value))

    def refresh(self, force=False, cancel=None):
        # Coalesce overlapping refreshes without blocking the UI. The lock is
        # only held in workers. A waiter can still cancel promptly.
        requested = time.monotonic()
        while not self._refresh_lock.acquire(timeout=.05):
            if cancel is not None and cancel.is_set():
                raise Cancelled('操作已取消')
        try:
            old = self.snapshot
            if old.observed_at and (old.observed_at >= requested or
                    (not force and time.monotonic() - old.observed_at < self.ttl)):
                return old
            generation = self._generation
            if cancel is not None and cancel.is_set():
                raise Cancelled('操作已取消')
            if simulation():
                cur = os.environ.get('INSTALLER_SIM_WIFI_SSID') or None
                nets = tuple(WifiNetwork(s, n, secured, cur == s, b) for s, n, secured, b in (
                    ('Skorion-Guest', 88, False, '2.4G'), ('Skorion-Lab', 72, True, '5G'), ('Office-WiFi', 55, True, '5G')))
                internet = os.environ.get('INSTALLER_SIM_ONLINE', '1') in ('1', 'true', 'yes')
                new = NetworkSnapshot(nets, cur, (), internet, None, time.monotonic(), None, old.offline)
            else:
                try:
                    nets, eth, internet, wifi_devices, read_error = self.backend.read(cancel)
                    source = None
                    if self.source_url:
                        try:
                            source = self.backend.probe(self.source_url, cancel)
                        except Cancelled:
                            raise
                        except NetworkError:
                            source = False
                    new = NetworkSnapshot(nets, next((n.ssid for n in nets if n.connected), None),
                                          eth, internet, source, time.monotonic(), read_error, old.offline, wifi_devices)
                except Cancelled:
                    raise
                except NetworkError as exc:
                    new = NetworkSnapshot(error=str(exc), observed_at=time.monotonic(), offline=old.offline)
            with self._lock:
                if generation == self._generation:
                    self._snapshot = new
                return self._snapshot
        finally:
            self._refresh_lock.release()

    @staticmethod
    def _start(work, callback):
        cancel = threading.Event()
        def run():
            try:
                result, error = work(cancel), None
            except NetworkError as exc:
                result, error = None, str(exc)
            except Exception:
                result, error = None, '网络操作失败'
            callback(result, error)
        threading.Thread(target=run, daemon=True).start()
        return cancel

    def refresh_async(self, callback, force=False):
        return self._start(lambda cancel: self.refresh(force, cancel), callback)

    def _start_operation(self, work, callback):
        cancel = threading.Event()
        with self._lock:
            if self._operation_cancel is not None:
                self._operation_cancel.set()
            self._operation_cancel = cancel
            self._operation_generation += 1
            generation = self._operation_generation
        def run():
            result, error = None, None
            try:
                while not self._operation_lock.acquire(timeout=.05):
                    if cancel.is_set():
                        raise Cancelled('操作已取消')
                try:
                    if cancel.is_set():
                        raise Cancelled('操作已取消')
                    result = work(cancel)
                finally:
                    self._operation_lock.release()
            except NetworkError as exc:
                error = str(exc)
            except Exception:
                error = '网络操作失败'
            with self._lock:
                stale = generation != self._operation_generation
            if stale or cancel.is_set():
                result, error = None, '操作已取消；请刷新确认实际连接状态'
            callback(result, error)
        threading.Thread(target=run, daemon=True).start()
        return cancel

    def connect_async(self, net, password, callback):
        def work(cancel):
            self.invalidate()
            try:
                if simulation():
                    if cancel.wait(.15):
                        raise Cancelled('操作已取消')
                    if net.secured and password == 'bad':
                        raise NetworkError('密码错误')
                    os.environ['INSTALLER_SIM_WIFI_SSID'] = net.ssid
                    # Attachment intentionally does not change simulated internet.
                else:
                    self.backend.connect(net, password, cancel)
                return True
            finally:
                self.invalidate()
        return self._start_operation(work, lambda result, error: callback(bool(result), error, net.ssid))

    def disconnect_async(self, ssid, callback):
        snapshot = self.snapshot
        def work(cancel):
            try:
                if simulation():
                    os.environ.pop('INSTALLER_SIM_WIFI_SSID', None)
                else:
                    self.backend.disconnect(ssid, snapshot, cancel)
                return True
            finally:
                self.invalidate()
        return self._start_operation(work, lambda result, error: callback(bool(result), ssid))


_default_service = None
_default_lock = threading.Lock()


def get_network_service():
    global _default_service
    with _default_lock:
        if _default_service is None:
            _default_service = NetworkService()
        return _default_service
