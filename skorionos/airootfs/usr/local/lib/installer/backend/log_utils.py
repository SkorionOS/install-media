"""
Log utilities for the installer.
"""
import os
import re
import subprocess
import signal
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
import threading
from typing import Optional, Callable
from ..logger import get_logger

logger = get_logger('logutils')


# Refuse oversized logs rather than silently omitting the diagnostic failure.
MAX_LOG_BYTES = 1024 * 1024
MAX_UPLOAD_SECONDS = 10
_REDACTED = "[REDACTED]"
_SECRET_KEY = r"[\w.-]*(?:password|passwd|token|secret|api[_-]?key|access[_-]?key|private[_-]?key|credential)[\w.-]*|psk|config_hash|hex_decoded"
_SECRET_QUERY = re.compile(r"^(?:" + _SECRET_KEY + r"|auth|authorization|code|key|sig|signature|session|sessionid|jwt|x-amz-signature)$", re.I)
_ASSIGNMENT = re.compile(
    r"(?P<prefix>(?<![\w.-])(?:[\"']?(?:" + _SECRET_KEY +
    r")[\"']?)[ \t]*[:=][ \t]*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;&}]+)", re.I)


def sanitize_log(content: str) -> str:
    """Best-effort common-secret redaction, not a guarantee of anonymization."""
    content = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\([0-9AB]', '', content)
    content = re.sub(r'^Script started on.*\[COMMAND=.*$', '', content, flags=re.M)
    # Bash set -x can print unlabelled decoded credentials. Drop default-PS4
    # trace lines wholesale; retain ordinary command output and error lines.
    content = re.sub(r'^\++[ \t].*$', '', content, flags=re.M)
    # Headers can contain multiple words; redact through the end of the line.
    content = re.sub(r'(?im)((?:(?:proxy-)?authorization|(?:set-)?cookie)[ \t]*[:=][ \t]*).*',
                     lambda m: m[1] + _REDACTED, content)

    def redact_url(match):
        raw = match[0]
        try:
            url = urlsplit(raw)
            netloc = url.netloc.rsplit('@', 1)[-1]
            if '@' in url.netloc:
                netloc = _REDACTED + '@' + netloc
            query = urlencode([(key, _REDACTED if _SECRET_QUERY.fullmatch(key) else value)
                               for key, value in parse_qsl(url.query, keep_blank_values=True)])
            return urlunsplit((url.scheme, netloc, url.path, query, url.fragment))
        except ValueError:
            return _REDACTED

    content = re.sub(r'https?://[^\s\"<>]+', redact_url, content)
    content = _ASSIGNMENT.sub(lambda m: m['prefix'] + _REDACTED, content)
    content = re.sub(
        r"(?i)(--(?:" + _SECRET_KEY + r")\s+)(?:\"[^\"]*\"|'[^']*'|[^\s]+)",
        lambda m: m[1] + _REDACTED, content)
    content = re.sub(r' {21,}', ' ' * 20, content)
    return '\n'.join(line for line in content.splitlines() if line.strip())


def _read_log(log_file: str) -> str:
    with open(log_file, 'rb') as source:
        data = source.read(MAX_LOG_BYTES + 1)
    if len(data) > MAX_LOG_BYTES:
        raise ValueError("Log exceeds upload size limit")
    return data.decode('utf-8', errors='replace')


def cleanup_log(log_file: str) -> bool:
    """Clean and redact a bounded log in place (explicit compatibility helper)."""
    try:
        content = sanitize_log(_read_log(log_file))
        with open(log_file, 'w', encoding='utf-8') as target:
            target.write(content)
        return True
    except (OSError, ValueError):
        logger.warning("[LOG] Could not clean log")
        return False


def _paste_url(stdout: str) -> Optional[str]:
    """Accept only the actual paste service's single, HTTPS result URL."""
    value = stdout.strip()
    # ISO fpaste 0.4.4.0-1: https://paste.centos.org/api and official examples.
    # No userinfo, query/fragment, alternate host, markup or extra output.
    if re.fullmatch(r'https://paste\.centos\.org/view/[0-9a-fA-F]{8}', value):
        return value
    return None


def upload_log_to_fpaste(log_file: str, timeout: int = MAX_UPLOAD_SECONDS) -> Optional[str]:
    """Upload only a bounded, sanitized snapshot; retain the original locally."""
    try:
        content = sanitize_log(_read_log(log_file))
        if not content or len(content.encode('utf-8')) > MAX_LOG_BYTES:
            logger.warning("[LOG] Empty or oversized log; upload skipped")
            return None
        process = subprocess.Popen(
            ['fpaste'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            stdout, _stderr = process.communicate(
                input=content, timeout=max(0.01, min(timeout, MAX_UPLOAD_SECONDS)))
        except subprocess.TimeoutExpired:
            # Also stop any children if a future packaged fpaste uses a wrapper.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            logger.warning("[LOG] Fpaste upload timed out")
            return None
        url = _paste_url(stdout) if process.returncode == 0 else None
        if url:
            print("[LOG] Log upload succeeded", flush=True)
        else:
            # Never echo server output; it can include submitted secrets or markup.
            logger.warning("[LOG] Fpaste failed or returned an invalid URL")
        return url
    except (OSError, ValueError):
        logger.warning("[LOG] Log upload unavailable")
        return None


class AsyncLogUploader:
    """
    Asynchronous log uploader with callback support.
    """
    
    def __init__(self, log_file: str, callback: Optional[Callable[[Optional[str]], None]] = None):
        """
        Initialize uploader.
        
        Args:
            log_file: Path to log file
            callback: Callback function(url: Optional[str]) called when upload completes
        """
        self.log_file = log_file
        self.callback = callback
        self.thread = None
        self.url = None
        self.is_uploading = False
        self._lock = threading.Lock()
    
    def start(self):
        """Start/retry once; return False while active or after success."""
        with self._lock:
            if self.is_uploading or self.url:
                return False
            self.is_uploading = True
            self.thread = threading.Thread(target=self._upload_thread, daemon=True)
            try:
                self.thread.start()
            except RuntimeError:
                self.is_uploading = False
                raise
        return True

    def _upload_thread(self):
        """A failed attempt can be retried; successful uploads are not repeated."""
        try:
            url = upload_log_to_fpaste(self.log_file)
        except Exception:
            logger.warning("[LOG] Unexpected upload failure")
            url = None
        with self._lock:
            self.url = url
            self.is_uploading = False
        if self.callback:
            self.callback(url)

    def wait(self, timeout: Optional[float] = None) -> Optional[str]:
        """
        Wait for upload to complete.
        
        Args:
            timeout: Wait timeout in seconds
        
        Returns:
            Optional[str]: Fpaste URL if successful
        """
        if self.thread:
            self.thread.join(timeout=timeout)
        return self.url


def main() -> int:
    """Legacy shell adapter: stdout is a validated URL only, failure is nonzero."""
    import contextlib
    import sys
    if len(sys.argv) != 2:
        return 2
    with contextlib.redirect_stdout(sys.stderr):
        url = upload_log_to_fpaste(sys.argv[1])
    if not url:
        return 1
    print(url)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
