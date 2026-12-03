"""Tests for Chromium discovery, CDP WebSocket client, and HTML/EPUB screenshot capture."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import doxtr_cli.screenshot as screenshot_mod
from doxtr_cli.errors import EXIT_CONFIG_ERROR, BuildError, MissingBinaryError
from doxtr_cli.screenshot import (
    _CDPSession,
    capture_page_screenshots,
    discover_chromium,
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_SAMPLE_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nFAKEPNGDATA").decode("ascii")


def _ws_read_frame(conn: socket.socket) -> tuple[int, bytes]:
    hdr = conn.recv(2)
    while len(hdr) < 2:
        hdr += conn.recv(2 - len(hdr))
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", conn.recv(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", conn.recv(8))[0]
    mask = conn.recv(4) if masked else b""
    data = bytearray()
    while len(data) < length:
        chunk = conn.recv(length - len(data))
        if not chunk:
            break
        data.extend(chunk)
    payload = bytes(data)
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _ws_send_frame(conn: socket.socket, opcode: int, payload: bytes, *, fin: bool = True) -> None:
    hdr = bytearray([(0x80 if fin else 0x00) | (opcode & 0x0F)])
    n = len(payload)
    if n <= 125:
        hdr.append(n)
    elif n <= 65535:
        hdr.append(126)
        hdr.extend(struct.pack("!H", n))
    else:
        hdr.append(127)
        hdr.extend(struct.pack("!Q", n))
    conn.sendall(bytes(hdr) + payload)


class _FakeDevToolsServer:
    """In-process HTTP + WebSocket mock of Chromium DevTools Protocol."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.closed_targets: list[str] = []
        self._stop = threading.Event()

        self._ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._ws_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._ws_sock.bind(("127.0.0.1", 0))
        self._ws_sock.listen(8)
        self._ws_sock.settimeout(0.2)
        self.ws_port = int(self._ws_sock.getsockname()[1])

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_PUT(self) -> None:
                body = json.dumps(
                    {
                        "id": "target-1",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{parent.ws_port}/devtools/page/target-1",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path.startswith("/json/close/"):
                    parent.closed_targets.append(self.path.rsplit("/", 1)[-1])
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.http_port = int(self._httpd.server_address[1])
        self._http_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._ws_thread = threading.Thread(target=self._serve_ws, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.http_port}"

    def start(self) -> None:
        self._http_thread.start()
        self._ws_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._ws_sock.close()
        self._http_thread.join(timeout=2)
        self._ws_thread.join(timeout=2)

    def _serve_ws(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._ws_sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._handle_ws_conn, args=(conn,), daemon=True).start()

    def _handle_ws_conn(self, conn: socket.socket) -> None:
        try:
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw.extend(chunk)
            headers_text = bytes(raw[: raw.index(b"\r\n\r\n")]).decode("latin1")
            ws_key = ""
            for line in headers_text.split("\r\n")[1:]:
                if line.lower().startswith("sec-websocket-key:"):
                    ws_key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1(f"{ws_key}{_WS_GUID}".encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )

            while not self._stop.is_set():
                opcode, payload = _ws_read_frame(conn)
                if opcode == 0x8:
                    break
                if opcode != 0x1:
                    continue
                req = json.loads(payload.decode("utf-8"))
                self.calls.append(req)
                method = req.get("method")
                req_id = req["id"]

                if method == "Bad.method":
                    resp = json.dumps({"id": req_id, "error": {"message": "boom"}}).encode("utf-8")
                    _ws_send_frame(conn, 0x1, resp)
                elif method == "Page.navigate":
                    ev_other = json.dumps(
                        {"method": "Page.frameStartedLoading", "params": {}}
                    ).encode("utf-8")
                    _ws_send_frame(conn, 0x1, ev_other)
                    resp = json.dumps({"id": req_id, "result": {"frameId": "f1"}}).encode("utf-8")
                    _ws_send_frame(conn, 0x1, resp)
                    ev_load = json.dumps({"method": "Page.loadEventFired", "params": {}}).encode(
                        "utf-8"
                    )
                    _ws_send_frame(conn, 0x1, ev_load)
                elif method == "Page.captureScreenshot":
                    _ws_send_frame(conn, 0x9, b"ping")
                    p_op, _ = _ws_read_frame(conn)
                    assert p_op == 0xA
                    full = json.dumps({"id": req_id, "result": {"data": _SAMPLE_PNG}}).encode(
                        "utf-8"
                    )
                    mid = len(full) // 2
                    _ws_send_frame(conn, 0x1, full[:mid], fin=False)
                    _ws_send_frame(conn, 0x0, full[mid:], fin=True)
                else:
                    resp = json.dumps({"id": req_id, "result": {}}).encode("utf-8")
                    _ws_send_frame(conn, 0x1, resp)
        except OSError:
            pass
        finally:
            conn.close()


def test_discover_chromium_priority_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit_bin = tmp_path / "my-chrome"
    explicit_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    assert discover_chromium(explicit_bin) == explicit_bin.resolve()

    with pytest.raises(MissingBinaryError) as exc_explicit:
        discover_chromium(tmp_path / "does-not-exist")
    assert exc_explicit.value.exit_code == EXIT_CONFIG_ERROR

    env_bin = tmp_path / "env-chrome"
    env_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    assert (
        discover_chromium(
            env={"DOXTR_CHROMIUM_BIN": str(env_bin)},
            which_fn=lambda _: None,
            cache_roots=[],
        )
        == env_bin.resolve()
    )

    assert discover_chromium(
        env={},
        which_fn=lambda name: "/usr/bin/google-chrome" if name == "google-chrome" else None,
        cache_roots=[],
    ) == Path("/usr/bin/google-chrome")

    cache = tmp_path / "cache"
    older = cache / "chrome" / "linux-100" / "chrome"
    newer_chrome = cache / "chrome" / "linux-158" / "chrome"
    headless_shell = cache / "chrome-headless-shell" / "linux-155" / "chrome-headless-shell"
    for p in (older, newer_chrome, headless_shell):
        p.parent.mkdir(parents=True)
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(p, 0o755)
    monkeypatch.setattr(screenshot_mod, "_DEFAULT_CHROMIUM_PATHS", ())
    assert (
        discover_chromium(env={}, which_fn=lambda _: None, cache_roots=[cache])
        == newer_chrome.resolve()
    )

    headless_only_cache = cache / "chrome-headless-shell"
    assert (
        discover_chromium(env={}, which_fn=lambda _: None, cache_roots=[headless_only_cache])
        == headless_shell.resolve()
    )

    with pytest.raises(MissingBinaryError) as exc_none:
        discover_chromium(env={}, which_fn=lambda _: None, cache_roots=[])
    assert exc_none.value.exit_code == EXIT_CONFIG_ERROR


def test_launch_chromium_reads_devtools_active_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_data_dir = tmp_path / "profile"
    user_data_dir.mkdir()
    shell_bin = tmp_path / "chrome-headless-shell"
    shell_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            captured_cmds.append(cmd)
            captured_envs.append(dict(kwargs.get("env") or {}))
            self.stdin = None
            self.stdout = iter([])
            self.stderr = iter(["[ERROR:dbus] ignored log line\n"])
            (user_data_dir / "DevToolsActivePort").write_text(
                "45123\n/devtools/browser/fake-id\n", encoding="utf-8"
            )

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            return None

    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/tmp/fake-bus")
    monkeypatch.setattr(screenshot_mod.subprocess, "Popen", _FakePopen)
    proc, base_url, stderr_lines = screenshot_mod._launch_chromium_and_wait_devtools(
        shell_bin, user_data_dir, timeout=5.0
    )
    assert base_url == "http://127.0.0.1:45123"
    cmd = captured_cmds[0]
    assert any("--password-store=basic" in arg for arg in cmd)
    assert "--enable-automation" in cmd
    assert "--remote-debugging-port=0" in cmd
    assert "--single-process" not in cmd
    assert "--headless" in cmd
    assert "--headless=new" not in cmd
    assert cmd.index("about:blank") < cmd.index("--remote-debugging-port=0")
    assert captured_envs[0].get("DBUS_SESSION_BUS_ADDRESS") == "unix:path=/tmp/fake-bus"
    assert proc.poll() is None
    _ = stderr_lines


def test_launch_chromium_parses_devtools_ws_from_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_data_dir = tmp_path / "profile-ws"
    user_data_dir.mkdir()
    chrome_bin = tmp_path / "chrome"
    chrome_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    captured_cmds: list[list[str]] = []

    class _FakeWsPopen:
        pid = 99998

        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            captured_cmds.append(cmd)
            self.stdin = None
            self.stdout = iter([])
            self.stderr = iter(
                ["DevTools listening on ws://127.0.0.1:45969/devtools/browser/abc\n"]
            )

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            return None

    monkeypatch.setattr(screenshot_mod.subprocess, "Popen", _FakeWsPopen)
    _proc, base_url, _output = screenshot_mod._launch_chromium_and_wait_devtools(
        chrome_bin, user_data_dir, timeout=5.0
    )
    assert base_url == "http://127.0.0.1:45969"
    assert "--headless=new" in captured_cmds[0]
    assert "--single-process" not in captured_cmds[0]

    class _FakeExitedPopen:
        pid = 99997

        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.stdin = None
            self.stdout = iter([])
            self.stderr = iter(["fatal startup error\n"])

        def poll(self) -> int | None:
            return 1

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 1

        def kill(self) -> None:
            return None

    monkeypatch.setattr(screenshot_mod.subprocess, "Popen", _FakeExitedPopen)
    with pytest.raises(BuildError, match="exit_code=1.*fatal startup error"):
        screenshot_mod._launch_chromium_and_wait_devtools(chrome_bin, user_data_dir, timeout=5.0)


def test_cdp_session_events_fragmentation_and_errors() -> None:
    fake = _FakeDevToolsServer()
    fake.start()
    try:
        session = _CDPSession(f"ws://127.0.0.1:{fake.ws_port}/devtools/page/target-1")
        try:
            nav = session.call("Page.navigate", {"url": "http://127.0.0.1/index.html"})
            assert nav["frameId"] == "f1"
            session.wait_for_event("Page.loadEventFired", timeout=5.0)
            session.wait_for_event("Page.frameStartedLoading", timeout=5.0)

            shot = session.call("Page.captureScreenshot", {"format": "png"})
            assert shot["data"] == _SAMPLE_PNG

            with pytest.raises(BuildError, match="CDP Bad.method error"):
                session.call("Bad.method")
        finally:
            session.close()
    finally:
        fake.stop()


def test_capture_page_screenshots_html_and_epub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "chromium"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    fake_devtools = _FakeDevToolsServer()
    fake_devtools.start()

    class _DummyProc:
        def poll(self) -> int:
            return 0

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            return None

    observed_timeouts: list[float] = []

    def _fake_launch(
        chromium_bin: Path, user_data_dir: Path, *, timeout: float = 15.0
    ) -> tuple[Any, str, list[str]]:
        observed_timeouts.append(timeout)
        return _DummyProc(), fake_devtools.base_url, []

    monkeypatch.setattr(screenshot_mod, "_launch_chromium_and_wait_devtools", _fake_launch)

    html_dir = tmp_path / "html"
    html_dir.mkdir()
    (html_dir / "showcase.html").write_text("<html><body>Hi</body></html>", encoding="utf-8")

    epub_file = tmp_path / "book.epub"
    with zipfile.ZipFile(epub_file, "w") as zf:
        zf.writestr("showcase.xhtml", "<html xmlns='http://www.w3.org/1999/xhtml'/>")

    try:
        h_light = tmp_path / "out" / "html-light.png"
        h_dark = tmp_path / "out" / "html-dark.png"
        out_hl, out_hd = capture_page_screenshots(
            kind="html",
            input_path=html_dir,
            page="showcase.html",
            light_out=h_light,
            dark_out=h_dark,
            chromium_path=fake_bin,
        )
        assert out_hl.read_bytes().startswith(b"\x89PNG")
        assert out_hd.read_bytes().startswith(b"\x89PNG")

        e_light = tmp_path / "out" / "epub-light.png"
        e_dark = tmp_path / "out" / "epub-dark.png"
        out_el, out_ed = capture_page_screenshots(
            kind="epub",
            input_path=epub_file,
            page="showcase.xhtml",
            light_out=e_light,
            dark_out=e_dark,
            chromium_path=fake_bin,
        )
        assert out_el.read_bytes().startswith(b"\x89PNG")
        assert out_ed.read_bytes().startswith(b"\x89PNG")
        assert len(fake_devtools.closed_targets) == 4
        assert observed_timeouts == [120.0, 120.0]
        assert any(
            c.get("method") == "Page.addScriptToEvaluateOnNewDocument" for c in fake_devtools.calls
        )
    finally:
        fake_devtools.stop()
