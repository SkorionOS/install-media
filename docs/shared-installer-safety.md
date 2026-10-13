# Shared installer candidate: safety and ownership

Baseline: install-media `a8a56c79f8f1510bd4f5a3b5aec4b88479fe422a`.
This is a local candidate, not an ISO/runtime acceptance result.

## Shared business coverage

| Area | Shared implementation | GTK / Textual responsibilities |
| --- | --- | --- |
| Network | `network/core.py`: cached attachment/connectivity/source observations, bounded nmcli, operation cancellation, offline intent | `network/manager.py` and `tui/wifi.py` are dispatch adapters; pages render state and collect credentials |
| Disk detection | `engine/detection.py`, `flow/disk.py` | Both disk pages route the same fail-closed states |
| Install intent | `engine/plan.py` plus bootstrap/deploy argv/environment builders | GTK translates legacy app attributes; Textual edits the same plan fields |
| Execution | `engine/session.py` plus `engine/bootstrap.py`, `engine/deploy.py` | Both execution pages own a session before launching their worker |
| Process ownership / cancellation | `engine/runner.py` | UI only requests cancellation; terminal state follows process-tree exit |
| Lifecycle | `flow/lifecycle.py`: timezone/NTP, local-image inventory, Steam bootstrap, advanced config, network/timezone copy, post-install and boot-file verification | Event rendering; no duplicated page-owned side effects |
| Results / progress | `engine/events.py` and session terminal event | Thread-to-UI dispatch and toolkit widgets remain separate |

Shared code has no GTK/Textual imports. The GTK adapter retains its existing pages and local/online installation choices. Intentional behavior tightening: partial/unknown/ambiguous installations now have a return-only diagnostic screen. The old apparent cleanup button and automatic destructive recovery are removed, not silently emulated. No new cleanup UI is enabled in this candidate.

## Backend compatibility and deployment order

The matching frzr candidate is based on honjow/frzr 3.5.3, commit `569307df84be8d0653430d4fa94f93b89d261ccd`.

1. Package the patched frzr backend with the exact header marker `# FRZR_INSTALLER_PROTOCOL=1` and its safe detection / explicit cleanup / cancellation protocol.
2. Package this frontend in the same disposable ISO or test image. Do not deploy the frontend against the legacy backend.
3. The frontend reads the resolved backend executable's header without executing it. A missing marker blocks real bootstrap. It never probes an unknown legacy backend with `--capabilities`, which the old script could interpret as installation arguments.
4. Explicit dry-run skips backend execution and lifecycle mutations. Fixture overrides require `INSTALLER_REQUIRE_STUB=1`; they are test infrastructure, not a production compatibility fallback.

No push, package publication, ISO deployment, disk formatting, mounting, or system network configuration was performed during candidate development.

## Safety contract

- Detection requires the selected disk, exact labels, expected filesystem types, unique paths and PARTUUIDs. Read errors/timeouts/malformed inventories become unknown. Other-disk or duplicate/frzr-like labels block installation. A complete classification means a structurally valid layout, not a boot-tested OS.
- Bootstrap rechecks inventory immediately before execution. The backend independently rechecks destructive operations, including exact selected-disk membership.
- Plan fields reserve explicit cleanup disk and `path|PARTUUID` targets, including a home-data acknowledgement. UI cleanup is disabled; incomplete layouts remain blocked. Existing environment variables cannot silently grant cleanup/shrink/delete authorization.
- Bootstrap and deploy are protected operations. Cancellation writes a mode-0600 request inside a unique private temporary directory. The matching shell checks this request at safe boundaries and exits 130. No TERM/KILL is sent during formatting/shrinking/deploying, regardless of log stage wording.
- Legacy deploy implementations without checkpoints finish their current command naturally; the session then stops subsequent work. The user sees pending until the actual group exits. Cancel never means rollback.
- Runner starts a process session, closes stdin, reads chunked output including non-newline prompts, and waits for all live process-group members. Generic read-only command cancellation targets the whole process group. A deliberately daemonized child escaping that session is outside the current ownership contract; frzr must keep its children foreground-owned.
- No cancellation path performs force/lazy unmount, deletion of deployments, or broad temporary-file cleanup. Retry is a separate user action and may require diagnosis of mounts/partial state.
- Unknown disk progress is busy/phase-based. Only measured subtask progress (such as Steam download) supplies a ratio; only terminal success marks the operation complete.
- Session/runner are one-shot; sessions serialize within a frontend process. Close, Escape, quit and cancel controls cannot declare completion while the owned operation runs.

## Remaining deliberate boundaries

- Native GTK and Textual widget trees, focus/navigation, translations of GUI legacy attributes, and visual layout remain toolkit-specific.
- Python preflight and shell destructive validation intentionally overlap: the shell is the last safety boundary and cannot trust a UI snapshot.
- Source reachability is separate from NetworkManager internet status. Optional configured source probing is not equivalent to validating all release assets. Unknown internet state does not permanently disable an online attempt.
- GTK local-file choice and Textual radio-list presentation remain separate adapters; no new shared UI framework is introduced.
- Backend filesystem/mount logic and recovery require disposable-VM acceptance. Tests with stubs/fakes do not prove real formatting, firmware boot, NetworkManager activation, or GUI rendering.

## Reproducible safe checks

```
python -m unittest discover -s tests/installer -p '*unittest.py' -v
python -m unittest discover -s tests -p 'test_network*.py' -v
python -m compileall -q skorionos/airootfs/usr/local/lib/installer
git diff --check
```

Core tests use synthetic lsblk inventories and harmless Python subprocesses. GTK adapter tests execute repository methods against isolated fake widgets; they are not native GTK or a full live installer. The existing Textual Pilot suite and four added cancellation/late-callback regressions were run with the repository-declared pytest/textual/pillow dependencies in an isolated cloud venv. They exercise actual Textual, with fixture installers and simulated networking. A real PTY regression additionally verifies that runner stdin remains closed and non-newline prompts are visible even under a terminal. None of these tests performs an actual install or proves a native GTK render.

## Diagnostic log upload

GTK and Textual completion use `backend/log_utils.py`; the legacy shell now uses
its CLI adapter as well. It uploads an in-memory snapshot, not a rewritten local
log. Logs over 1 MiB (before or after sanitization), empty/unreadable logs, upload
timeouts (10 seconds), failed commands, and malformed responses produce upload
failure, never installation success. Upload status does not change install status.
A timed-out fpaste process group is killed and reaped.

Common password/passwd, token, secret, API/access/private key, credential and PSK
assignments, known CONFIG_HASH/hex_decoded fields, sensitive command arguments,
Authorization/Cookie/Set-Cookie headers, URL userinfo and
sensitive query parameters are redacted. Default Bash xtrace lines (one or more
leading `+` followed by whitespace) are omitted because they can expose unlabelled
decoded values; normal command output/errors are preserved. Custom PS4 prefixes
are outside this best-effort filter. This is best-effort, not anonymization:
encoded/opaque blobs, unusual field names, free-form text and secrets printed
without a recognizable label may remain. Local logs remain unchanged and can
contain secrets; inspect before manually sharing. The fallback message no longer
recommends piping the raw local log directly to fpaste.

The diagnostic snapshot can still include installation errors/tracebacks, command
names, filesystem paths, disk device names/models/serials, partition labels and
UUIDs, hostname, network interface names, IP addresses and SSIDs when those were
written by the installer/backend. No extra device inventory is collected for
upload. These fields are intentionally retained for diagnosis, not claimed private.

Offline upload tests use synthetic fixtures and an executable fpaste stub only.
They do not establish availability of the external paste service. The legacy shell
adapter is regression-tested, not represented as a live-VM installation result.

The ISO ships fpaste 0.4.4.0-1 targeting `https://paste.centos.org`. Accepted
responses are a single HTTPS `/view/` URL with an eight-hex-digit paste ID, as
documented by the service API and Fedora fpaste examples:
https://paste.centos.org/api and
https://fedoramagazine.org/fedora-pastebin-and-fpaste-updates/.
The packaged client defaults to a private paste and a 1440-minute expiry;
private means unlisted, not authenticated confidential storage. No system-info
flags are passed. A later service/client contract change requires revalidation.

The shared uploader permits one active attempt per instance. Failure can be retried;
a successful instance will not post the same log again. Upload failures remain
non-fatal and do not rewrite the installation result.

Both completion interfaces expose “重试上传日志” after failure. The retry uses the
same uploader, is disabled during an attempt and hidden after success. Completion
page lifecycle guards ignore stale callbacks after navigation; returning to an
existing TUI completion view restores the current result without creating another
post. GUI adapter tests are headless contracts, while Textual retry/navigation
checks use real Pilot widgets; neither replaces the separate real-VM upload check.
