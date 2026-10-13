"""Command runner with dry-run / stub / cancel support."""

from __future__ import annotations

import os
import subprocess
import threading
import signal
import selectors
import tempfile
import time
import codecs
from pathlib import Path
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .events import ProgressEvent, EventKind

LogCallback = Callable[[ProgressEvent], None]


@dataclass
class RunResult:
    returncode: int
    argv: List[str]
    env_overlay: Dict[str, str] = field(default_factory=dict)
    dry_run: bool = False
    output: str = ""
    cancelled: bool = False
    terminal_confirmed: bool = True


class CommandRunner:
    """Run external commands; respects INSTALLER_DRY_RUN and tool overrides."""

    def __init__(self, on_event: Optional[LogCallback] = None):
        self.on_event = on_event or (lambda _e: None)
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.RLock()
        self._cancel_requested = False
        self._cancel_file = None
        self._protected = False
        self.state = "idle"

    @property
    def process(self) -> Optional[subprocess.Popen]:
        return self._proc

    @staticmethod
    def dry_run_enabled() -> bool:
        return os.environ.get("INSTALLER_DRY_RUN", "") in ("1", "true", "yes")

    @staticmethod
    def real_frzr_allowed() -> bool:
        return os.environ.get("INSTALLER_ALLOW_REAL_FRZR", "") in ("1", "true", "yes")

    @staticmethod
    def resolve_tool(default: str, env_key: str) -> str:
        return os.environ.get(env_key, default)

    def emit(self, event: ProgressEvent) -> None:
        try:
            self.on_event(event)
        except Exception:
            pass

    def run(
        self,
        argv: List[str],
        *,
        env: Optional[Dict[str, str]] = None,
        log_file: Optional[str] = None,
        stage: str = "command",
    ) -> RunResult:
        with self._lock:
            if self.state != "idle":
                raise RuntimeError("CommandRunner is one-shot and cannot run concurrently")
            if self._cancel_requested:
                self.state = "cancelled"
                self.emit(ProgressEvent.finished(False, "Cancelled before execution", cancelled=True))
                return RunResult(130, argv, env or {}, cancelled=True)
            self.state = "starting"
        env_full = os.environ.copy()
        overlay = env or {}
        for key in ("FRZR_CLEANUP_DISK", "FRZR_CLEANUP_PARTITIONS", "FRZR_CANCEL_FILE", "FRZR_SHRINK_PARTITION", "FRZR_SHRINK_SIZE", "FRZR_DELETE_PARTITION"):
            env_full.pop(key, None)
        env_full.update(overlay)

        self.emit(ProgressEvent.stage(stage, f"Executing: {' '.join(argv)}"))
        self.emit(ProgressEvent.log(f"=== Executing: {' '.join(argv)} ===\n"))

        if self.dry_run_enabled():
            if not self.real_frzr_allowed() and self._looks_like_frzr(argv):
                # Prefer stub path via env override; if still default binary, synthesize
                pass
            lines = [
                "[DRY-RUN] command not executed\n",
                f"[DRY-RUN] argv: {argv!r}\n",
            ]
            for key in sorted(k for k in overlay if k.startswith("FRZR_") or k == "FRZR_NONINTERACTIVE"):
                lines.append(f"[DRY-RUN] env {key}={overlay[key]}\n")
            text = "".join(lines)
            for line in lines:
                self.emit(ProgressEvent.log(line))
            if log_file:
                os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
                with open(log_file, "a", encoding="utf-8") as fh:
                    fh.write(text)
            self.state = "succeeded"
            self.emit(ProgressEvent.finished(True))
            return RunResult(returncode=0, argv=argv, env_overlay=overlay, dry_run=True, output=text)

        # frzr operations are protected by default. A cancellation request is
        # cooperative: the backend observes this file only at safe boundaries.
        # Never infer kill-safety from untrusted command output or a stage name.
        protected = stage in ("bootstrap", "deploy") or self._looks_like_frzr(argv)
        output_chunks = []
        log_fh = None
        with tempfile.TemporaryDirectory(prefix="installer-cancel-") as cancel_dir:
            with self._lock:
                self._protected = protected
                self._cancel_file = str(Path(cancel_dir) / "request")
                env_full["FRZR_CANCEL_FILE"] = self._cancel_file
                if self._cancel_requested:
                    self.state = "cancelled"
                    self.emit(ProgressEvent.finished(False, "Cancelled before execution", cancelled=True))
                    return RunResult(130, argv, overlay, cancelled=True)
                # Allocate fallible monitoring resources before spawning. A
                # descriptor exhaustion error must never orphan a backend.
                selector = selectors.DefaultSelector()
                try:
                    if log_file:
                        os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
                        log_fh = open(log_file, "a", encoding="utf-8")
                    self._proc = subprocess.Popen(
                        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, bufsize=0, env=env_full,
                        start_new_session=True,
                    )
                except Exception:
                    selector.close()
                    if log_fh:
                        log_fh.close()
                    self.state = "failed"
                    raise
                proc = self._proc
                self.state = "running"
            self.emit(ProgressEvent.log(f"[process] pid={proc.pid} stage={stage}; progress unknown\n"))
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            pending = ""
            try:
                selector.register(proc.stdout, selectors.EVENT_READ)
                # Read bytes, not readline(): a prompt without a newline must
                # remain visible. stdin is closed to prevent hidden prompts.
                while selector.get_map() or proc.poll() is None or self._group_alive(proc.pid):
                    for key, _ in selector.select(0.1):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        text = decoder.decode(chunk)
                        output_chunks.append(text)
                        if log_fh:
                            try:
                                log_fh.write(text)
                                log_fh.flush()
                            except OSError as exc:
                                self.emit(ProgressEvent.log(f"Log write failed: {exc}\n"))
                                try:
                                    log_fh.close()
                                except OSError:
                                    pass
                                log_fh = None
                        self.emit(ProgressEvent.log(text))
                        pending += text
                        while "\n" in pending:
                            line, pending = pending.split("\n", 1)
                            if line.startswith("@@FRZR_STAGE "):
                                fields = line.split()
                                if len(fields) >= 2:
                                    self.emit(ProgressEvent.stage(fields[1], " ".join(fields[1:])))
                    proc.poll()
                tail = decoder.decode(b"", final=True)
                if tail:
                    output_chunks.append(tail)
                    self.emit(ProgressEvent.log(tail))
                proc.wait()
            finally:
                # Even an I/O exception must not release ownership while disk
                # operations or their descendants are still alive.
                os.set_blocking(proc.stdout.fileno(), False)
                while proc.poll() is None or self._group_alive(proc.pid):
                    # Drain even on log/selector failure so a full pipe cannot
                    # strand a protected filesystem operation forever.
                    try:
                        remainder = os.read(proc.stdout.fileno(), 65536)
                        if remainder:
                            text = remainder.decode("utf-8", "replace")
                            output_chunks.append(text)
                            self.emit(ProgressEvent.log(text))
                    except (BlockingIOError, OSError):
                        pass
                    time.sleep(0.1)
                selector.close()
                proc.stdout.close()
                if log_fh:
                    try:
                        log_fh.close()
                    except OSError:
                        pass
                with self._lock:
                    self._proc = None
                    self._cancel_file = None
            cancelled = self._cancel_requested and (proc.returncode == 130 or not protected)
            # A legacy protected backend may finish naturally after a request.
            # Report its actual outcome, never pretend that a request stopped it.
            self.state = "cancelled" if cancelled else ("succeeded" if proc.returncode == 0 else "failed")
            error = "Cancelled at a safe boundary" if cancelled else (
                None if proc.returncode == 0 else f"command failed (exit {proc.returncode}): {' '.join(argv)}")
            self.emit(ProgressEvent.finished(proc.returncode == 0 and not cancelled, error, cancelled=cancelled))
            return RunResult(proc.returncode, argv, overlay, output="".join(output_chunks), cancelled=cancelled)

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        """Linux installer: ignore zombies but wait for all live group members.

        A child intentionally escaping the session is outside this ownership
        contract. frzr and its normal foreground subprocesses must not daemonize.
        """
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                if int(fields[2]) == pgid and fields[0] != "Z":
                    return True
            except (OSError, ValueError, IndexError):
                continue
        return False

    def cancel(self, timeout: float = 5.0) -> str:
        """Request cancellation; completion is emitted by run(), not this call."""
        with self._lock:
            self._cancel_requested = True
            proc = self._proc
            if not proc:
                return "requested" if self.state == "idle" else self.state
            self.state = "cancel_pending"
            if self._cancel_file:
                try:
                    fd = os.open(self._cancel_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    os.close(fd)
                except FileExistsError:
                    pass
            self.emit(ProgressEvent(kind=EventKind.STATE, stage="cancel_pending",
                message="Cancellation requested; waiting for a safe boundary and process-tree exit"))
            if self._protected:
                return "deferred"
            # Generic read-only commands may be interrupted as a whole tree.
            # Do not block the UI caller waiting on the process.
            def stop_group():
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    deadline = time.monotonic() + timeout
                    while self._group_alive(proc.pid) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    if self._group_alive(proc.pid):
                        os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            threading.Thread(target=stop_group, daemon=True).start()
            return "requested"

    @staticmethod
    def _looks_like_frzr(argv: List[str]) -> bool:
        if not argv:
            return False
        base = os.path.basename(argv[0])
        return base.startswith("frzr-")
