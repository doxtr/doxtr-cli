"""Preview & production documentation server supporting Nginx and pure Python backends."""

from __future__ import annotations

import html
import json
import mimetypes
import posixpath
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .builders import CommandRunner, default_runner, require_binary
from .config import DoxtrConfig, validate_scheme_name
from .errors import BuildError, MissingBinaryError

WATCH_EXTENSIONS = {".rst", ".md", ".d2", ".drawio", ".py", ".css", ".js", ".toml"}

_DEFAULT_SERVER_TEMPLATE = """server {
    listen ##SERVER_PORT##;
    listen [::]:##SERVER_PORT##;

    server_name localhost;

    disable_symlinks off;
    root ##SERVER_BUILD_DIR##;
    index index.html;

    location / {
        try_files $uri $uri/ =404;
    }
}
"""

_CLOSING_BRACE_RE = re.compile(r"\n\}\s*$")
_HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)
_BODY_CLOSE_RE = re.compile(r"(</body>)", re.IGNORECASE)


def _ipv6_available() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
        return True
    except OSError:
        return False


def resolve_nginx_template(configured: str | None) -> Path | None:
    """Find an existing Nginx server template path or fall back to ``None`` (built-in)."""
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured))
    candidates.extend(
        [
            Path("/workspaces/docs/reactor/default.template"),
            Path("/etc/nginx/templates/default.template"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def select_backend(
    requested: str,
    *,
    watch: bool = False,
    theme: str | None = None,
    scheme: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> str:
    """Choose ``'nginx'`` or ``'python'`` backend based on flags and installed binaries."""
    if requested == "nginx":
        require_binary("nginx", which_fn=which_fn)
        return "nginx"
    if requested == "python":
        return "python"
    if watch or theme or scheme:
        return "python"
    return "nginx" if which_fn("nginx") else "python"


def discover_versions(versions_dir: Path | None) -> list[dict[str, Any]]:
    """Return sorted version directory descriptors found under *versions_dir*."""
    if versions_dir is None or not versions_dir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(versions_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith("."):
            continue
        entries.append(
            {
                "name": child.name,
                "url": f"/{child.name}/",
                "path": str(child.resolve()),
                "has_index": (child / "index.html").is_file(),
                "is_test": child.name.startswith("test"),
            }
        )
    return entries


def resolve_default_doc_root(config: DoxtrConfig, explicit_dir: Path | None = None) -> Path:
    """Pick the most suitable built HTML directory to serve when ``--dir`` is omitted."""
    if explicit_dir is not None:
        return explicit_dir.resolve()
    candidates = [
        config.build_path / "html",
        config.build_path / "html-test",
        config.versions_path / "latest",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate.resolve()
    return (config.build_path / "html").resolve()


def _strip_ipv6_listen(block: str) -> str:
    kept = [line for line in block.splitlines() if "listen [::]:" not in line]
    return "\n".join(kept)


def render_nginx_config(
    *,
    doc_root: Path,
    port: int,
    host: str = "0.0.0.0",
    template_path: Path | None = None,
    versions_dir: Path | None = None,
    runtime_dir: Path | None = None,
    enable_ipv6: bool | None = None,
) -> str:
    """Render a self-contained Nginx configuration file matching Doxtr reactor templates."""
    ipv6_ok = _ipv6_available() if enable_ipv6 is None else enable_ipv6
    raw = (
        template_path.read_text(encoding="utf-8")
        if template_path is not None
        else _DEFAULT_SERVER_TEMPLATE
    )
    root_str = str(doc_root.resolve())
    listen_prefix = f"{host}:" if host and host not in {"0.0.0.0", "*"} else ""

    if not ipv6_ok or host not in {"0.0.0.0", "*", "::"}:
        raw = _strip_ipv6_listen(raw)
    else:
        raw = raw.replace("listen [::]:##SERVER_PORT##", f"listen [::]:{port}").replace(
            "listen [::]:${PORT}", f"listen [::]:{port}"
        )

    rendered = (
        raw.replace("##SERVER_PORT##", f"{listen_prefix}{port}")
        .replace("##SERVER_BUILD_DIR##", root_str)
        .replace("${PORT}", str(port))
        .replace("${HOST}", host)
        .replace("${DOC_ROOT}", root_str)
    )

    extra_blocks: list[str] = [
        "",
        "    location ~* \\.pdf$ {",
        '        add_header Content-Disposition "attachment";',
        "    }",
    ]
    for ver in discover_versions(versions_dir):
        v_name = ver["name"]
        v_path = ver["path"]
        extra_blocks.extend(
            [
                "",
                f"    location /{v_name}/ {{",
                f"        alias {v_path}/;",
                "        index index.html;",
                "        try_files $uri $uri/ =404;",
                "    }",
            ]
        )

    injection = "\n".join(extra_blocks) + "\n}\n"
    if _CLOSING_BRACE_RE.search(rendered):
        server_block = _CLOSING_BRACE_RE.sub(injection, rendered)
    else:
        server_block = rendered.rstrip() + "\n"

    if re.search(r"^\s*http\s*\{", server_block, flags=re.MULTILINE):
        return server_block

    rt = (runtime_dir or Path(tempfile.gettempdir()) / f"doxtr-nginx-{port}").resolve()
    rt.mkdir(parents=True, exist_ok=True)
    mime_line = (
        "    include /etc/nginx/mime.types;\n" if Path("/etc/nginx/mime.types").is_file() else ""
    )
    indented_server = "\n".join(f"    {line}" if line else "" for line in server_block.splitlines())

    return (
        f"pid {rt / 'nginx.pid'};\n"
        "error_log /dev/stderr warn;\n\n"
        "events {\n"
        "    worker_connections 1024;\n"
        "}\n\n"
        "http {\n"
        f"{mime_line}"
        "    default_type application/octet-stream;\n"
        "    sendfile on;\n"
        "    access_log /dev/stdout;\n"
        f"    client_body_temp_path {rt / 'client_body'};\n"
        f"    proxy_temp_path {rt / 'proxy'};\n"
        f"    fastcgi_temp_path {rt / 'fastcgi'};\n"
        f"    uwsgi_temp_path {rt / 'uwsgi'};\n"
        f"    scgi_temp_path {rt / 'scgi'};\n\n"
        f"{indented_server}\n"
        "}\n"
    )


def serve_nginx(
    *,
    doc_root: Path,
    port: int,
    host: str = "0.0.0.0",
    template_path: Path | None = None,
    versions_dir: Path | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> int:
    """Render an Nginx runtime config and run ``nginx -c ... -g 'daemon off;'``."""
    nginx_bin = require_binary("nginx", which_fn=which_fn)
    with tempfile.TemporaryDirectory(prefix="doxtr-nginx-") as tmp_dir:
        runtime_dir = Path(tmp_dir)
        conf_path = runtime_dir / "nginx.conf"
        conf_path.write_text(
            render_nginx_config(
                doc_root=doc_root,
                port=port,
                host=host,
                template_path=template_path,
                versions_dir=versions_dir,
                runtime_dir=runtime_dir,
            ),
            encoding="utf-8",
        )
        proc = subprocess.Popen([nginx_bin, "-c", str(conf_path), "-g", "daemon off;"])
        try:
            return proc.wait()
        except KeyboardInterrupt:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=5)
            raise


def build_theme_preview_cache(
    config: DoxtrConfig,
    theme: str,
    *,
    scheme: str | None = None,
    runner: CommandRunner = default_runner,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> Path:
    """Build HTML documentation for *theme* into an isolated preview cache directory."""
    sphinx_bin = require_binary("sphinx-build", which_fn=which_fn)
    safe_theme = re.sub(r"[^A-Za-z0-9_.-]+", "_", theme)
    preview_dir = config.build_path / f"preview-{safe_theme}"
    doctree_dir = config.build_path / f"doctrees-preview-{safe_theme}"
    preview_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sphinx_bin,
        "-b",
        "html",
        "-d",
        str(doctree_dir),
        "-D",
        f"html_theme={theme}",
    ]
    if scheme:
        cmd.extend(["-D", f"doxtr_color_scheme={scheme}"])
        cmd.extend(["-D", f"doxtr_dark_mode={1 if scheme == 'dark' else 0}"])
    cmd.extend([str(config.source_path), str(preview_dir)])
    runner(cmd, config.project_root)
    return preview_dir


def _snapshot_watched_files(watch_root: Path) -> dict[Path, int]:
    snapshot: dict[Path, int] = {}
    if not watch_root.exists():
        return snapshot
    for path in watch_root.rglob("*"):
        if path.is_file() and path.suffix.lower() in WATCH_EXTENSIONS:
            try:
                snapshot[path] = path.stat().st_mtime_ns
            except OSError:
                continue
    return snapshot


class SourceWatcher:
    """File watcher using ``watchfiles``, ``watchdog``, or stdlib mtime polling."""

    def __init__(
        self,
        watch_dir: Path,
        on_change: Callable[[list[Path]], None],
        *,
        poll_interval: float = 0.25,
        prefer_polling: bool = False,
    ) -> None:
        self.watch_dir = watch_dir.resolve()
        self.on_change = on_change
        self.poll_interval = poll_interval
        self.prefer_polling = prefer_polling
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._observer: Any | None = None
        self.backend = "poll"

    def start(self) -> None:
        """Start watching ``self.watch_dir`` on a background daemon thread."""
        if not self.prefer_polling:
            if self._try_start_watchfiles():
                return
            if self._try_start_watchdog():
                return
        self.backend = "poll"
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def _try_start_watchfiles(self) -> bool:
        try:
            from watchfiles import watch as wf_watch
        except ImportError:
            return False

        self.backend = "watchfiles"

        def _loop() -> None:
            for changes in wf_watch(str(self.watch_dir), stop_event=self._stop_event):
                changed = [
                    Path(p) for _, p in changes if Path(p).suffix.lower() in WATCH_EXTENSIONS
                ]
                if changed:
                    self.on_change(changed)

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()
        return True

    def _try_start_watchdog(self) -> bool:
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            return False

        self.backend = "watchdog"
        callback = self.on_change

        def _on_any_event(event: Any) -> None:
            if getattr(event, "is_directory", False):
                return
            src = getattr(event, "src_path", "")
            p = Path(src)
            if p.suffix.lower() in WATCH_EXTENSIONS:
                callback([p])

        handler: Any = FileSystemEventHandler()
        handler.on_any_event = _on_any_event
        observer = Observer()
        observer.schedule(handler, str(self.watch_dir), recursive=True)
        observer.start()
        self._observer = observer
        return True

    def _poll_loop(self) -> None:
        previous = _snapshot_watched_files(self.watch_dir)
        while not self._stop_event.wait(self.poll_interval):
            current = _snapshot_watched_files(self.watch_dir)
            changed = [p for p, mtime in current.items() if previous.get(p) != mtime] + [
                p for p in previous if p not in current
            ]
            if changed:
                previous = current
                self.on_change(changed)

    def stop(self) -> None:
        """Stop the background watcher cleanly."""
        self._stop_event.set()
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=2)
            self._observer = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
            self._thread = None


def _inject_scheme_script(html_text: str, scheme: str) -> str:
    snippet = (
        "\n<script>(function(){"
        f"var m={json.dumps(scheme)};"
        "var r=document.documentElement;"
        "r.dataset.colorScheme=m;"
        "var mt=document.getElementById('doxtr-color-scheme-meta');"
        "if(mt)mt.setAttribute('content',m);"
        "var pl=document.getElementById('pygments_dark_css');"
        "if(pl){if(m==='dark'){pl.media='all';pl.disabled=false;}"
        "else if(m==='light'){pl.media='not all';pl.disabled=true;}}"
        "})();</script>"
    )
    if _HEAD_OPEN_RE.search(html_text):
        return _HEAD_OPEN_RE.sub(lambda m: f"{m.group(1)}{snippet}", html_text, count=1)
    return snippet + html_text


def _inject_version_bar(html_text: str, versions: list[dict[str, Any]], active: str | None) -> str:
    links = " ".join(
        f'<a href="{html.escape(v["url"])}"'
        + (' aria-current="page"' if v["name"] == active else "")
        + f">{html.escape(v['name'])}</a>"
        for v in versions
    )
    bar = (
        '<div id="doxtr-version-bar" data-doxtr-versions '
        'style="position:fixed;bottom:12px;right:12px;z-index:9999;padding:6px 10px;'
        "border-radius:8px;background:rgba(17,19,24,0.88);color:#fff;font:12px/1.4 system-ui,sans-serif;"
        'display:flex;gap:8px;align-items:center">'
        f"<span>Versions:</span>{links}</div>"
    )
    if _BODY_CLOSE_RE.search(html_text):
        return _BODY_CLOSE_RE.sub(lambda m: f"{bar}\n{m.group(1)}", html_text, count=1)
    return html_text + bar


def _inject_reload_script(html_text: str, initial_build_id: int) -> str:
    script = (
        "\n<script>(function(){"
        f"var b={initial_build_id};"
        "setInterval(function(){fetch('/__doxtr_reload').then(function(r){return r.json();})"
        ".then(function(d){if(d&&d.build_id!==b){location.reload();}}).catch(function(){});},1000);"
        "})();</script>"
    )
    if _BODY_CLOSE_RE.search(html_text):
        return _BODY_CLOSE_RE.sub(lambda m: f"{script}\n{m.group(1)}", html_text, count=1)
    return html_text + script


class _PreviewHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        preview: DoxtrPreviewServer,
    ) -> None:
        self.preview = preview
        super().__init__(server_address, handler_cls)


class _PreviewRequestHandler(BaseHTTPRequestHandler):
    server: _PreviewHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self._serve(head_only=False)

    def do_HEAD(self) -> None:
        self._serve(head_only=True)

    def _send_bytes(
        self,
        status: HTTPStatus,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _serve(self, *, head_only: bool) -> None:
        preview = self.server.preview
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path or "/")

        if raw_path == "/versions.json":
            payload = json.dumps(
                {
                    "root": str(preview.doc_root),
                    "default_scheme": preview.default_scheme,
                    "versions": discover_versions(preview.versions_dir),
                },
                indent=2,
            ).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK, payload, "application/json; charset=utf-8", head_only=head_only
            )
            return

        if raw_path == "/__doxtr_reload":
            payload = json.dumps({"build_id": preview.build_id}).encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK, payload, "application/json; charset=utf-8", head_only=head_only
            )
            return

        resolved_file, active_version = preview.resolve_target(raw_path)
        if resolved_file is None:
            self._send_bytes(
                HTTPStatus.NOT_FOUND,
                b"Not Found",
                "text/plain; charset=utf-8",
                head_only=head_only,
            )
            return

        if resolved_file == Path("/__FORBIDDEN__"):
            self._send_bytes(
                HTTPStatus.FORBIDDEN,
                b"Forbidden",
                "text/plain; charset=utf-8",
                head_only=head_only,
            )
            return

        data = resolved_file.read_bytes()
        suffix = resolved_file.suffix.lower()
        mime_type, _ = mimetypes.guess_type(resolved_file.name)
        if suffix == ".svg":
            mime_type = "image/svg+xml"
        elif suffix == ".css":
            mime_type = "text/css; charset=utf-8"
        elif suffix == ".json":
            mime_type = "application/json; charset=utf-8"
        elif suffix == ".js":
            mime_type = "application/javascript; charset=utf-8"
        elif suffix in {".html", ".htm"}:
            mime_type = "text/html; charset=utf-8"
        elif suffix == ".xhtml":
            mime_type = "application/xhtml+xml; charset=utf-8"
        elif suffix == ".xml":
            mime_type = "application/xml; charset=utf-8"
        elif mime_type is None:
            mime_type = "application/octet-stream"

        extra_headers: dict[str, str] = {}
        if suffix == ".pdf":
            extra_headers["Content-Disposition"] = f'attachment; filename="{resolved_file.name}"'

        if suffix in {".html", ".htm"}:
            query = parse_qs(parsed.query)
            requested_scheme = query.get("scheme", [None])[0]
            scheme = (
                requested_scheme
                if requested_scheme in {"light", "dark"}
                else preview.default_scheme
            )
            html_text = data.decode("utf-8", errors="replace")
            if scheme:
                html_text = _inject_scheme_script(html_text, scheme)
            versions = discover_versions(preview.versions_dir)
            if versions:
                html_text = _inject_version_bar(html_text, versions, active_version)
            if preview.watch:
                html_text = _inject_reload_script(html_text, preview.build_id)
            data = html_text.encode("utf-8")

        self._send_bytes(
            HTTPStatus.OK,
            data,
            mime_type,
            extra_headers=extra_headers,
            head_only=head_only,
        )


class DoxtrPreviewServer:
    """Pure-Python multi-version HTTP server with theme scheme preview and watch reload."""

    def __init__(
        self,
        *,
        doc_root: Path,
        host: str = "127.0.0.1",
        port: int = 8008,
        versions_dir: Path | None = None,
        default_scheme: str | None = None,
        watch: bool = False,
    ) -> None:
        self.doc_root = doc_root.resolve()
        self.host = host
        self.port = port
        self.versions_dir = versions_dir.resolve() if versions_dir is not None else None
        self.default_scheme = validate_scheme_name(default_scheme)
        self.watch = watch
        self._lock = threading.Lock()
        self._build_id = 1
        self._httpd: _PreviewHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def build_id(self) -> int:
        with self._lock:
            return self._build_id

    def bump_build_id(self) -> int:
        with self._lock:
            self._build_id += 1
            return self._build_id

    @property
    def bound_port(self) -> int:
        if self._httpd is None:
            return self.port
        return int(self._httpd.server_address[1])

    def _safe_file_under(self, base_dir: Path, rel_parts: list[str]) -> Path | None:
        base_resolved = base_dir.resolve()
        normalized = posixpath.normpath("/" + "/".join(rel_parts)).lstrip("/")
        if ".." in rel_parts:
            return Path("/__FORBIDDEN__")
        candidate = (base_resolved / normalized).resolve()
        if not candidate.is_relative_to(base_resolved):
            return Path("/__FORBIDDEN__")
        if candidate.is_dir():
            index_file = candidate / "index.html"
            return index_file if index_file.is_file() else None
        if candidate.is_file():
            return candidate
        return None

    def resolve_target(self, url_path: str) -> tuple[Path | None, str | None]:
        raw_parts = [p for p in url_path.split("/") if p]
        if ".." in raw_parts:
            return Path("/__FORBIDDEN__"), None

        if self.versions_dir is not None and self.versions_dir.is_dir() and raw_parts:
            version_name = raw_parts[0]
            version_base = (self.versions_dir / version_name).resolve()
            if version_base.is_dir() and version_base.is_relative_to(self.versions_dir.resolve()):
                resolved = self._safe_file_under(version_base, raw_parts[1:])
                return resolved, version_name

        resolved_root = self._safe_file_under(self.doc_root, raw_parts)
        return resolved_root, None

    def start(self, *, background: bool = True) -> None:
        """Start the HTTP server (daemon thread when *background* is True)."""
        mimetypes.add_type("application/javascript", ".js")
        self._httpd = _PreviewHTTPServer((self.host, self.port), _PreviewRequestHandler, self)
        if background:
            self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
            self._thread.start()
        else:
            try:
                self._httpd.serve_forever()
            finally:
                self.stop()

    def stop(self) -> None:
        """Shutdown HTTP server and thread cleanly."""
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
            self._thread = None


def serve_documentation(
    config: DoxtrConfig,
    *,
    doc_dir: Path | None = None,
    backend: str | None = None,
    host: str | None = None,
    port: int | None = None,
    versions_dir: Path | None = None,
    nginx_template: Path | None = None,
    theme: str | None = None,
    scheme: str | None = None,
    watch: bool = False,
    which_fn: Callable[[str], str | None] = shutil.which,
    output_fn: Callable[[str], None] = print,
    runner: CommandRunner = default_runner,
) -> None:
    """Serve built documentation via Nginx or Python preview server."""
    validated_scheme = validate_scheme_name(scheme)
    req_backend = backend or config.serve.default_backend
    selected_backend = select_backend(
        req_backend,
        watch=watch,
        theme=theme,
        scheme=validated_scheme,
        which_fn=which_fn,
    )
    resolved_host = host or config.serve.host
    resolved_port = port if port is not None else config.serve.port
    resolved_versions = (
        versions_dir.resolve()
        if versions_dir is not None
        else (config.versions_path if config.versions_path.is_dir() else None)
    )
    doc_root = resolve_default_doc_root(config, explicit_dir=doc_dir)

    if theme and not doc_dir:
        doc_root = build_theme_preview_cache(
            config,
            theme,
            scheme=validated_scheme,
            runner=runner,
            which_fn=which_fn,
        )

    if selected_backend == "nginx":
        tpl = (
            nginx_template.resolve()
            if nginx_template is not None
            else resolve_nginx_template(config.serve.nginx_template)
        )
        output_fn(f"Serving {doc_root} with Nginx at http://{resolved_host}:{resolved_port}/")
        rc = serve_nginx(
            doc_root=doc_root,
            port=resolved_port,
            host=resolved_host,
            template_path=tpl,
            versions_dir=resolved_versions,
            which_fn=which_fn,
        )
        if rc != 0:
            raise BuildError(f"Nginx exited with non-zero status {rc}.")
        return

    server = DoxtrPreviewServer(
        doc_root=doc_root,
        host=resolved_host,
        port=resolved_port,
        versions_dir=resolved_versions,
        default_scheme=validated_scheme,
        watch=watch,
    )
    watcher: SourceWatcher | None = None
    if watch:
        active_theme = theme or config.html.theme

        def _rebuild(changed: list[Path]) -> None:
            try:
                sphinx_bin = require_binary("sphinx-build", which_fn=which_fn)
                doctrees = config.build_path / "doctrees-watch"
                cmd = [
                    sphinx_bin,
                    "-b",
                    "html",
                    "-d",
                    str(doctrees),
                    "-D",
                    f"html_theme={active_theme}",
                ]
                if validated_scheme:
                    cmd.extend(["-D", f"doxtr_color_scheme={validated_scheme}"])
                cmd.extend([str(config.source_path), str(doc_root)])
                runner(cmd, config.project_root)
                new_id = server.bump_build_id()
                output_fn(f"[watch] Rebuilt HTML after {changed[0].name} (build #{new_id})")
            except MissingBinaryError:
                raise
            except Exception as exc:
                output_fn(f"[watch] Rebuild error: {exc}")

        watcher = SourceWatcher(config.source_path, _rebuild)
        watcher.start()

    output_fn(
        f"Serving {doc_root} with Python preview server at http://{resolved_host}:{resolved_port}/"
    )
    server.start(background=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        raise
    finally:
        if watcher is not None:
            watcher.stop()
        server.stop()
