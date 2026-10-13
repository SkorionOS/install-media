"""GTK adapter for the shared network core. GI is only a callback dispatcher.

No NM async callback can strand a Textual loop: Textual imports core directly.
Legacy page-facing names are preserved while all business operations are shared.
"""
from .core import get_network_service


def _gtk_dispatch(callback, *args):
    from gi.repository import GLib
    def deliver():
        callback(*args)
        return False
    GLib.idle_add(deliver)


class NetworkManager:
    def __init__(self, service=None, dispatch=None):
        self.core = service or get_network_service()
        self.dispatch = dispatch or _gtk_dispatch

    def is_available(self):
        return self.core.backend.available()

    def is_online(self):
        return self.core.snapshot.internet is True

    def get_connected_wifi_ssid(self):
        return self.core.snapshot.connected_ssid

    def is_wifi_connected(self, ssid):
        return self.get_connected_wifi_ssid() == ssid

    def get_wifi_device(self):
        return next((n.device or n for n in self.core.snapshot.networks), None)

    def scan_networks(self):
        return [(n, n.ssid) for n in self.core.snapshot.networks]

    def get_ethernet_devices(self):
        return self.core.snapshot.ethernet_devices

    def is_secured(self, ap):
        return ap.secured

    def get_signal_icon(self, strength):
        level = 'excellent' if strength > 75 else 'good' if strength > 50 else 'ok' if strength > 25 else 'weak'
        return f'network-wireless-signal-{level}-symbolic'

    def refresh_async(self, callback, force=False):
        return self.core.refresh_async(lambda s, e: self.dispatch(callback, s, e), force)

    def connect_to_wifi(self, ap, ssid, password, callback):
        return self.core.connect_async(ap, password, lambda *args: self.dispatch(callback, *args))

    def disconnect_wifi(self, ssid, callback):
        return self.core.disconnect_async(ssid, lambda *args: self.dispatch(callback, *args))
