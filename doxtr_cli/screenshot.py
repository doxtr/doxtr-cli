"""Headless Chromium DevTools Protocol screenshot capture for HTML and EPUB builds."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

import requests

from .builders import WhichFn
from .errors import BuildError, MissingBinaryError
from .server import DoxtrPreviewServer

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_DEVTOOLS_WS_RE = re.compile(r"DevTools listening on (ws://\S+)")
_CHROMIUM_BIN_NAMES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
)
_CHROMIUM_ENV_VARS = ("DOXTR_CHROMIUM_BIN", "CHROME_PATH", "PUPPETEER_EXECUTABLE_PATH")
_DEFAULT_CHROMIUM_PATHS = (
    Path("/usr/bin/chromium"),
    Path("/usr/bin/chromium-browser"),
    Path("/usr/bin/google-chrome"),
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
)
_CACHE_BINARY_NAMES = {"chrome", "headless_shell", "chrome-headless-shell"}


def _default_cache_roots() -> list[Path]:
    roots = [
        Path.home() / ".cache" / "puppeteer" / "chrome",
        Path("/root/.cache/puppeteer/chrome"),
        Path.home() / ".cache" / "puppeteer" / "chrome-headless-shell",
        Path("/root/.cache/puppeteer/chrome-headless-shell"),
        Path.home() / ".cache" / "ms-playwright",
        Path("/root/.cache/ms-playwright"),
    ]
    unique: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        resolved = root.expanduser()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return unique


def discover_chromium(
    explicit: Path | str | None = None,
    *,
    which_fn: WhichFn = shutil.which,
    env: Mapping[str, str] | None = None,
    cache_roots: list[Path] | None = None,
) -> Path:
    """Locate an executable Chromium/Chrome binary or raise :class:`MissingBinaryError`."""
    if explicit is not None and str(explicit).strip():
        candidate = Path(explicit).expanduser()
        if candidate.is_file():
            return candidate.resolve()
        raise MissingBinaryError(f"Configured Chromium binary not found: {explicit}")

    lookup = env if env is not None else os.environ
    for var in _CHROMIUM_ENV_VARS:
        val = lookup.get(var, "").strip()
        if val:
            env_candidate = Path(val).expanduser()
            if env_candidate.is_file():
                return env_candidate.resolve()

    for name in _CHROMIUM_BIN_NAMES:
        found = which_fn(name)
        if found:
            return Path(found)

    for sys_path in _DEFAULT_CHROMIUM_PATHS:
        if sys_path.is_file():
            return sys_path

    roots = cache_roots if cache_roots is not None else _default_cache_roots()
    cached: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for current, _dirs, files in os.walk(root):
            for fname in files:
                if fname in _CACHE_BINARY_NAMES:
                    fpath = Path(current) / fname
                    if fpath.is_file() and (os.name == "nt" or os.access(fpath, os.X_OK)):
                        cached.append(fpath.resolve())

    if cached:
        cached.sort(
            key=lambda p: (
                1 if p.name == "chrome" else 0,
                str(p),
            ),
            reverse=True,
        )
        return cached[0]

    raise MissingBinaryError(
        "No Chromium/Chrome executable found. Install Chromium or set --chromium / DOXTR_CHROMIUM_BIN."
    )


class _CDPWebSocket:
    """Minimal stdlib RFC 6455 WebSocket client for localhost DevTools Protocol."""

    def __init__(self, ws_url: str, *, timeout: float = 30.0) -> None:
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws" or not parsed.hostname or parsed.port is None:
            raise BuildError(f"Unsupported CDP WebSocket URL: {ws_url}")
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        self._sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
        self._buf = bytearray()
        try:
            self._handshake(parsed.hostname, parsed.port, target, timeout=timeout)
        except Exception:
            self._sock.close()
            raise

    def _handshake(self, host: str, port: int, target: str, *, timeout: float) -> None:
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1(f"{key}{_WS_GUID}".encode("ascii")).digest()
        ).decode("ascii")
        req = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        raw = bytearray()
        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in raw:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BuildError("Timed out during CDP WebSocket handshake.")
            self._sock.settimeout(remaining)
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BuildError("CDP WebSocket closed before handshake completed.")
            raw.extend(chunk)

        sep = raw.index(b"\r\n\r\n")
        header_bytes = bytes(raw[:sep])
        leftover = raw[sep + 4 :]
        if leftover:
            self._buf.extend(leftover)

        header_lines = header_bytes.decode("latin1").split("\r\n")
        if not header_lines or "101" not in header_lines[0]:
            raise BuildError(f"Unexpected CDP WebSocket handshake status: {header_lines[0:1]}")
        headers = {}
        for line in header_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            raise BuildError("Invalid Sec-WebSocket-Accept returned by CDP endpoint.")

    def _recv_exact(self, n: int, *, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BuildError("Timed out reading CDP WebSocket frame.")
            self._sock.settimeout(remaining)
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise BuildError("CDP WebSocket connection closed unexpectedly.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length <= 125:
            header.append(0x80 | length)
        elif length <= 65535:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[idx % 4] for idx, byte in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        """Send a masked UTF-8 WebSocket text frame."""
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, *, timeout: float = 30.0) -> str:
        """Receive one complete text message, automatically handling ping/pong/fragmentation."""
        deadline = time.monotonic() + timeout
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2, timeout=max(0.05, deadline - time.monotonic()))
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(
                    "!H", self._recv_exact(2, timeout=max(0.05, deadline - time.monotonic()))
                )[0]
            elif length == 127:
                length = struct.unpack(
                    "!Q", self._recv_exact(8, timeout=max(0.05, deadline - time.monotonic()))
                )[0]
            mask = (
                self._recv_exact(4, timeout=max(0.05, deadline - time.monotonic()))
                if masked
                else b""
            )
            payload = self._recv_exact(length, timeout=max(0.05, deadline - time.monotonic()))
            if masked:
                payload = bytes(byte ^ mask[idx % 4] for idx, byte in enumerate(payload))

            if opcode == 0x8:
                raise BuildError("CDP WebSocket closed by target.")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in {0x0, 0x1, 0x2}:
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8")
                continue
            raise BuildError(f"Unsupported CDP WebSocket frame opcode: {opcode}")

    def close(self) -> None:
        """Close the WebSocket connection politely."""
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


class _CDPSession:
    """Synchronous JSON-RPC wrapper around a Chrome DevTools page WebSocket."""

    def __init__(self, ws_url: str, *, timeout: float = 30.0) -> None:
        self._ws = _CDPWebSocket(ws_url, timeout=timeout)
        self._next_id = 0
        self._events: deque[dict[str, Any]] = deque()

    def call(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 30.0
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        self._ws.send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}))

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BuildError(f"Timed out waiting for CDP response to {method}")
            msg = cast(dict[str, Any], json.loads(self._ws.recv_text(timeout=remaining)))
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise BuildError(f"CDP {method} error: {msg['error']}")
                return cast(dict[str, Any], msg.get("result", {}))
            if "method" in msg:
                self._events.append(msg)

    def wait_for_event(self, method: str, *, timeout: float = 30.0) -> dict[str, Any]:
        for idx, ev in enumerate(self._events):
            if ev.get("method") == method:
                del self._events[idx]
                return cast(dict[str, Any], ev.get("params", {}))

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BuildError(f"Timed out waiting for CDP event '{method}'")
            msg = cast(dict[str, Any], json.loads(self._ws.recv_text(timeout=remaining)))
            if msg.get("method") == method:
                return cast(dict[str, Any], msg.get("params", {}))
            if "method" in msg:
                self._events.append(msg)

    def close(self) -> None:
        self._ws.close()


_WAIT_READY_JS = """(async () => {
  if (document.fonts && document.fonts.ready) {
    await document.fonts.ready;
  }
  const waitImg = (img) =>
    img.complete
      ? Promise.resolve()
      : new Promise((resolve) => {
          img.addEventListener("load", resolve, { once: true });
          img.addEventListener("error", resolve, { once: true });
          setTimeout(resolve, 2500);
        });
  await Promise.all(Array.from(document.querySelectorAll("img")).map(waitImg));
  await new Promise((resolve) => setTimeout(resolve, 350));
  return true;
})()"""

_FORCE_HTML_SCHEME_JS_TMPL = """(() => {{
  const scheme = {scheme_json};
  document.documentElement.dataset.colorScheme = scheme;
  const meta = document.getElementById("doxtr-color-scheme-meta");
  if (meta) meta.setAttribute("content", scheme);
  const toggle = document.querySelector("[data-doxtr-theme-toggle]");
  if (toggle) {{
    const link = document.getElementById("pygments_dark_css");
    if (link) {{
      if (scheme === "dark") {{
        link.media = "all";
        link.disabled = false;
      }} else {{
        link.media = "not all";
        link.disabled = true;
      }}
    }}
  }}
  return true;
}})()"""


def _open_new_target(devtools_base: str) -> dict[str, Any]:
    url = f"{devtools_base}/json/new?about:blank"
    resp = requests.put(url, timeout=10)
    if resp.status_code == 405:
        resp = requests.get(url, timeout=10)
    resp.raise_for_status()
    return cast(dict[str, Any], resp.json())


def _capture_single_mode(
    devtools_base: str,
    *,
    page_url: str,
    kind: Literal["html", "epub"],
    mode: Literal["light", "dark"],
    out_file: Path,
    viewport: tuple[int, int],
    device_scale_factor: float,
    timeout: float,
) -> None:
    target = _open_new_target(devtools_base)
    target_id = str(target.get("id", ""))
    ws_url = str(target.get("webSocketDebuggerUrl", ""))
    if not ws_url:
        raise BuildError(f"Chromium target missing webSocketDebuggerUrl: {target}")

    session = _CDPSession(ws_url, timeout=timeout)
    try:
        session.call("Page.enable", timeout=timeout)
        session.call("Runtime.enable", timeout=timeout)
        session.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": viewport[0],
                "height": viewport[1],
                "deviceScaleFactor": device_scale_factor,
                "mobile": False,
            },
            timeout=timeout,
        )
        session.call(
            "Emulation.setEmulatedMedia",
            {
                "features": [
                    {"name": "prefers-color-scheme", "value": mode},
                    {"name": "prefers-reduced-motion", "value": "reduce"},
                ]
            },
            timeout=timeout,
        )
        if kind == "html":
            session.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": (
                        "try { window.localStorage.setItem('doxtr-color-scheme', "
                        f"{json.dumps(mode)}); }} catch (_) {{}}"
                    )
                },
                timeout=timeout,
            )

        session.call("Page.navigate", {"url": page_url}, timeout=timeout)
        session.wait_for_event("Page.loadEventFired", timeout=timeout)

        if kind == "html":
            session.call(
                "Runtime.evaluate",
                {
                    "expression": _FORCE_HTML_SCHEME_JS_TMPL.format(scheme_json=json.dumps(mode)),
                    "returnByValue": True,
                },
                timeout=timeout,
            )

        session.call(
            "Runtime.evaluate",
            {
                "expression": _WAIT_READY_JS,
                "awaitPromise": True,
                "returnByValue": True,
            },
            timeout=timeout,
        )

        shot = session.call(
            "Page.captureScreenshot",
            {"format": "png", "captureBeyondViewport": False},
            timeout=timeout,
        )
        raw_b64 = shot.get("data")
        if not isinstance(raw_b64, str) or not raw_b64:
            raise BuildError(f"Empty PNG data returned by Chromium for {page_url} ({mode})")
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(base64.b64decode(raw_b64))
    finally:
        session.close()
        if target_id:
            try:
                requests.get(f"{devtools_base}/json/close/{target_id}", timeout=5)
            except requests.RequestException:
                pass


def _close_pipe(pipe: Any) -> None:
    close_fn = getattr(pipe, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except OSError:
            pass


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a spawned Chromium process and any child processes cleanly."""
    try:
        _close_pipe(getattr(proc, "stdin", None))
        if proc.poll() is not None:
            return
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                proc.terminate()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    proc.kill()
            else:
                proc.kill()
            proc.wait(timeout=5)
    finally:
        for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            _close_pipe(pipe)


def _launch_chromium_and_wait_devtools(
    chromium_bin: Path, user_data_dir: Path, *, timeout: float = 120.0
) -> tuple[subprocess.Popen[str], str, list[str]]:
    # Cold container startups with thousands of custom fonts need extra time while
    # Chrome builds its bundled fontconfig v12 cache (*-le64.cache-12) on first run.
    is_headless_shell = "headless" in chromium_bin.name.lower()
    env = os.environ.copy()

    cmd = [
        str(chromium_bin),
        "--allow-pre-commit-input",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-breakpad",
        "--disable-client-side-phishing-detection",
        "--disable-component-extensions-with-background-pages",
        "--disable-crash-reporter",
        "--disable-default-apps",
        "--disable-dev-shm-usage",
        "--disable-hang-monitor",
        "--disable-infobars",
        "--disable-ipc-flooding-protection",
        "--disable-popup-blocking",
        "--disable-prompt-on-repost",
        "--disable-renderer-backgrounding",
        "--disable-search-engine-choice-screen",
        "--disable-sync",
        "--enable-automation",
        "--export-tagged-pdf",
        "--force-color-profile=srgb",
        "--generate-pdf-document-outline",
        "--metrics-recording-only",
        "--no-first-run",
        "--password-store=basic",
        "--use-mock-keychain",
        "--disable-features=Translate,AcceptCHFrame,MediaRouter,OptimizationHints,WebUIReloadButton,WebUIOmniboxPopup,WebUIOmniboxAimPopup,ProcessPerSiteUpToMainFrameThreshold,IsolateSandboxedIframes",
        "--enable-features=PdfOopif",
        "--headless" if is_headless_shell else "--headless=new",
        "--hide-scrollbars",
        "--mute-audio",
        "--disable-extensions",
        "about:blank",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--remote-debugging-port=0",
        f"--user-data-dir={user_data_dir}",
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=(os.name != "nt"),
    )
    output_lines: list[str] = []
    ws_holder: list[str] = []
    output_lock = threading.Lock()
    stdout_done = threading.Event()
    stderr_done = threading.Event()

    def _drain_stream(stream: Any, done_event: threading.Event) -> None:
        if stream is None:
            done_event.set()
            return
        try:
            for line in stream:
                with output_lock:
                    output_lines.append(line)
                    if not ws_holder:
                        match = _DEVTOOLS_WS_RE.search(line)
                        if match:
                            ws_holder.append(match.group(1))
        except (OSError, ValueError):
            pass
        finally:
            done_event.set()

    threading.Thread(target=_drain_stream, args=(proc.stdout, stdout_done), daemon=True).start()
    threading.Thread(target=_drain_stream, args=(proc.stderr, stderr_done), daemon=True).start()

    active_port_file = user_data_dir / "DevToolsActivePort"
    devtools_base: str | None = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with output_lock:
            ws_endpoint = ws_holder[0] if ws_holder else None
        if ws_endpoint is not None:
            parsed = urlparse(ws_endpoint)
            if parsed.hostname and parsed.port is not None:
                devtools_base = f"http://{parsed.hostname}:{parsed.port}"
                break
        if active_port_file.is_file():
            try:
                lines = active_port_file.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            if lines and lines[0].strip().isdigit():
                port = int(lines[0].strip())
                if port > 0:
                    devtools_base = f"http://127.0.0.1:{port}"
                    break
        if proc.poll() is not None and stderr_done.is_set() and stdout_done.is_set():
            with output_lock:
                has_ws = bool(ws_holder)
            if not has_ws:
                break
        time.sleep(0.05)

    if devtools_base is None:
        _terminate_process_tree(proc)
        with output_lock:
            tail = "".join(output_lines[-20:]).strip()
        raise BuildError(
            f"Chromium failed to expose DevTools endpoint ({chromium_bin}, "
            f"exit_code={proc.poll()}, active_port_exists={active_port_file.is_file()}): {tail}"
        )

    with output_lock:
        captured_lines = list(output_lines)
    return proc, devtools_base, captured_lines


def capture_page_screenshots(
    *,
    kind: Literal["html", "epub"],
    input_path: Path,
    page: str,
    light_out: Path,
    dark_out: Path,
    viewport: tuple[int, int] | None = None,
    device_scale_factor: float = 2.0,
    chromium_path: Path | str | None = None,
    which_fn: WhichFn = shutil.which,
    timeout: float = 30.0,
    startup_timeout: float = 120.0,
) -> tuple[Path, Path]:
    """Capture light and dark PNG screenshots of a built HTML or EPUB page via Chromium CDP."""
    chromium_bin = discover_chromium(chromium_path, which_fn=which_fn)
    resolved_viewport = viewport or ((820, 1180) if kind == "epub" else (1440, 1800))

    with (
        tempfile.TemporaryDirectory(prefix="doxtr-shot-", ignore_cleanup_errors=True) as tmp_str,
        tempfile.TemporaryDirectory(
            prefix="doxtr-chrome-profile-", ignore_cleanup_errors=True
        ) as profile_str,
    ):
        tmp = Path(tmp_str)
        user_data_dir = Path(profile_str)
        if kind == "epub":
            if not input_path.is_file():
                raise BuildError(f"EPUB input not found for screenshots: {input_path}")
            serve_dir = tmp / "epub-unpacked"
            serve_dir.mkdir(parents=True, exist_ok=True)
            try:
                with zipfile.ZipFile(input_path) as zf:
                    zf.extractall(serve_dir)
            except (OSError, zipfile.BadZipFile) as exc:
                raise BuildError(f"Unable to extract EPUB {input_path}: {exc}") from exc
        else:
            if not input_path.is_dir():
                raise BuildError(f"HTML directory not found for screenshots: {input_path}")
            serve_dir = input_path

        server = DoxtrPreviewServer(doc_root=serve_dir, host="127.0.0.1", port=0)
        server.start(background=True)
        proc: subprocess.Popen[str] | None = None
        try:
            proc, devtools_base, _ = _launch_chromium_and_wait_devtools(
                chromium_bin, user_data_dir, timeout=startup_timeout
            )
            base_url = f"http://127.0.0.1:{server.bound_port}"
            page_url = f"{base_url}/{page.lstrip('/')}"

            _capture_single_mode(
                devtools_base,
                page_url=page_url,
                kind=kind,
                mode="light",
                out_file=light_out,
                viewport=resolved_viewport,
                device_scale_factor=device_scale_factor,
                timeout=timeout,
            )
            _capture_single_mode(
                devtools_base,
                page_url=page_url,
                kind=kind,
                mode="dark",
                out_file=dark_out,
                viewport=resolved_viewport,
                device_scale_factor=device_scale_factor,
                timeout=timeout,
            )
        finally:
            if proc is not None:
                _terminate_process_tree(proc)
            server.stop()

    return light_out.resolve(), dark_out.resolve()
