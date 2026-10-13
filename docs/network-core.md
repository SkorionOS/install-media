# Shared network service (candidate)

GTK `network/manager.py` and Textual `tui/wifi.py` adapt the same
`network/core.py` service. Neither adapter implements independent connection,
scan, parsing, cache, cancellation, or reachability policy. GTK only dispatches
callbacks through GLib; Textual does not import GI or require a GLib loop.

- `snapshot` is immutable and cached. UI getters do not run commands.
- `refresh_async(callback, force=False)` returns a cancellation Event.
  Core callbacks run on workers; the GTK adapter marshals them to GLib.
- `refresh(force=True, cancel=event)` is for workers, never UI handlers.
- `attached`, `internet`, `source_reachable`, and `offline` are separate.
  Internet is NetworkManager's connectivity observation, which may be unknown.
  An optional `INSTALLER_NETWORK_PROBE_URL` enables bounded HTTP HEAD probing;
  it does not prove the actual image can be downloaded. The actual downloader
  remains authoritative. `set_offline` updates intent without discarding facts.
- Reads coalesce, TTL cache expires after 10 seconds, mutations invalidate it,
  and generation checks prevent stale reads/results from winning races.
- Refresh and connect/disconnect commands have finite per-command deadlines.
  Cancel/timeout terminates our nmcli wait. NetworkManager may already have
  received activation: UI must refresh rather than claiming it was undone.
- nmcli's official `passwd-file` interface receives secrets over `/dev/stdin`;
  passwords never enter argv, temp files, surfaced errors or log messages.
  GTK and TUI use identical WPA-PSK/open behavior; WPA3-only APs use SAE.
  Enterprise/WEP requests are directed to system network configuration.
- An installer-owned stable UUID avoids duplicate profiles on retries.
  The profile is created without a secret and with autoconnect disabled.
  A failed/cancelled first activation leaves at most one installer profile;
  NetworkManager may have persisted a supplied secret during activation. It is not deleted while activation is uncertain.
  After successful activation, autoconnect is enabled. Profiles created by other
  programs are not modified by this connect flow.
- Disconnect resolves a fresh active UUID and checks SSID, then downs that UUID;
  it never disconnects an old cached device that might now host another SSID.
- Classic shell probes use HTTP status and a total curl deadline. Textual owns
  its network page without a preliminary shell connectivity loop. Classic
  fallback shares an exported one-time preflight marker and offline choice.
  Saved connection reload uses UUIDs and parent-shell returns, never a pipeline
  subshell or a display-name split.

## Verification and limits

`python3 -m unittest discover -s tests -p 'test_network*.py' -v`

30 tests exercise adapters, parser, failures, cancellation, stale callbacks,
cache/coalescing, secret redaction/transport, stale disconnect identity, shell
reload/preflight, and real curl against a localhost-only HTTP fixture (204,
503, and stalled headers). Shell syntax, Python compile, and diff whitespace
checks also pass. No real nmcli connection, scan, profile, service, mount,
installer, system setting, or remote network was changed by these tests.

GTK/Textual full display integration, real NetworkManager authentication,
secret persistence in the target NM version, physical WiFi, captive portals,
and an installed ISO remain unverified. In particular the passwd-file transport
is verified against command/pipe fixtures and the documented nmcli interface,
not a running NetworkManager daemon. This is a reviewable patch candidate,
not a claim of hardware acceptance or deployment.

Reference: https://networkmanager.pages.freedesktop.org/NetworkManager/NetworkManager/nmcli.html
