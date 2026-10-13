"""Textual adapter: shared network service with no GI/GLib dependency.

Callbacks run on a worker; the screen must marshal through call_from_thread.
Read methods are cached and never spawn a process on the event loop.
"""
from installer.network.core import WifiNetwork, get_network_service


class WifiService:
    def __init__(self, service=None):
        self.core = service or get_network_service()

    @property
    def snapshot(self):
        return self.core.snapshot

    def is_online(self):
        return self.snapshot.internet is True

    def connected_ssid(self):
        return self.snapshot.connected_ssid

    def scan(self):
        return list(self.snapshot.networks)

    def refresh_async(self, callback, force=False):
        return self.core.refresh_async(callback, force)

    def connect(self, net, password, callback):
        return self.core.connect_async(net, password, callback)

    def disconnect(self, ssid, callback):
        return self.core.disconnect_async(ssid, callback)
