"""Tests for Nginx template rendering and the Python multi-version/watch preview server."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import requests

from doxtr_cli.builders import CommandResult
from doxtr_cli.config import load_config
from doxtr_cli.errors import EXIT_CONFIG_ERROR, MissingBinaryError
from doxtr_cli.server import (
    DoxtrPreviewServer,
    SourceWatcher,
    build_theme_preview_cache,
    discover_versions,
    render_nginx_config,
    select_backend,
)


def _create_html_fixture(root: Path) -> tuple[Path, Path]:
    doc_root = root / "html"
    (doc_root / "_static" / "downloads").mkdir(parents=True)
    (doc_root / "index.html").write_text(
        "<!doctype html><html><head><meta id='doxtr-color-scheme-meta' name='color-scheme' content='light dark'></head>"
        "<body><h1>Docs Home</h1></body></html>",
        encoding="utf-8",
    )
    (doc_root / "_static" / "doxtr-tokens.css").write_text(
        ":root{--dd-primary:#5B21B6;}", encoding="utf-8"
    )
    (doc_root / "_static" / "doxtr-search-index.json").write_text(
        '[{"title":"Home"}]', encoding="utf-8"
    )
    (doc_root / "_static" / "downloads" / "doxtr-light.pdf").write_bytes(b"%PDF-1.4 sample")
    (doc_root / "page.xhtml").write_text(
        "<?xml version='1.0'?><html xmlns='http://www.w3.org/1999/xhtml'><body><p>EPUB</p></body></html>",
        encoding="utf-8",
    )
    (doc_root / "sample.xml").write_text("<root><item>1</item></root>", encoding="utf-8")

    versions = root / "versions"
    for ver in ("v0.1", "v0.2", "test"):
        vdir = versions / ver
        vdir.mkdir(parents=True)
        (vdir / "index.html").write_text(
            f"<!doctype html><html><head></head><body><h1>Version {ver}</h1></body></html>",
            encoding="utf-8",
        )
    return doc_root, versions


def test_select_backend_rules() -> None:
    assert (
        select_backend("auto", which_fn=lambda n: "/usr/sbin/nginx" if n == "nginx" else None)
        == "nginx"
    )
    assert select_backend("auto", which_fn=lambda _: None) == "python"
    assert select_backend("auto", watch=True, which_fn=lambda _: "/usr/sbin/nginx") == "python"
    assert select_backend("auto", scheme="dark", which_fn=lambda _: "/usr/sbin/nginx") == "python"
    assert (
        select_backend("auto", theme="doxtr_core", which_fn=lambda _: "/usr/sbin/nginx") == "python"
    )
    with pytest.raises(MissingBinaryError) as exc_info:
        select_backend("nginx", which_fn=lambda _: None)
    assert exc_info.value.exit_code == EXIT_CONFIG_ERROR


def test_render_nginx_config_with_reactor_template_and_versions(tmp_path: Path) -> None:
    doc_root, versions = _create_html_fixture(tmp_path)
    tpl = tmp_path / "default.template"
    tpl.write_text(
        """server {
    listen ##SERVER_PORT##;
    listen [::]:##SERVER_PORT##;
    server_name localhost;
    root ##SERVER_BUILD_DIR##;
    index index.html;
    location / {
        try_files $uri $uri/ =404;
    }
}
""",
        encoding="utf-8",
    )

    runtime_dir = tmp_path / "nginx-rt"
    conf_text = render_nginx_config(
        doc_root=doc_root,
        port=8088,
        host="127.0.0.1",
        template_path=tpl,
        versions_dir=versions,
        runtime_dir=runtime_dir,
        enable_ipv6=True,
    )
    assert "listen 127.0.0.1:8088;" in conf_text
    assert "listen [::]:" not in conf_text

    conf_dual = render_nginx_config(
        doc_root=doc_root,
        port=8088,
        host="0.0.0.0",
        template_path=tpl,
        versions_dir=versions,
        runtime_dir=runtime_dir,
        enable_ipv6=True,
    )
    assert "listen 8088;" in conf_dual
    assert "listen [::]:8088;" in conf_dual
    assert f"root {doc_root.resolve()};" in conf_text
    assert "Content-Disposition" in conf_text
    assert "location /v0.1/" in conf_text
    assert "location /test/" in conf_text
    assert "events {" in conf_text

    nginx_bin = shutil.which("nginx")
    if nginx_bin:
        conf_file = runtime_dir / "nginx.conf"
        conf_file.write_text(conf_text, encoding="utf-8")
        proc = subprocess.run(
            [nginx_bin, "-t", "-c", str(conf_file)], capture_output=True, text=True
        )
        assert proc.returncode == 0, proc.stderr


def test_python_preview_server_http_endpoints(tmp_path: Path) -> None:
    doc_root, versions = _create_html_fixture(tmp_path)
    server = DoxtrPreviewServer(
        doc_root=doc_root,
        host="127.0.0.1",
        port=0,
        versions_dir=versions,
        watch=True,
    )
    server.start(background=True)
    try:
        base = f"http://127.0.0.1:{server.bound_port}"

        r_root = requests.get(f"{base}/", timeout=5)
        assert r_root.status_code == 200
        assert "Docs Home" in r_root.text
        assert 'id="doxtr-version-bar"' in r_root.text
        assert "/__doxtr_reload" in r_root.text

        r_scheme = requests.get(f"{base}/?scheme=dark", timeout=5)
        assert r_scheme.status_code == 200
        assert 'var m="dark"' in r_scheme.text

        r_css = requests.get(f"{base}/_static/doxtr-tokens.css", timeout=5)
        assert r_css.status_code == 200
        assert r_css.headers["Content-Type"].startswith("text/css")

        r_json = requests.get(f"{base}/_static/doxtr-search-index.json", timeout=5)
        assert r_json.status_code == 200
        assert r_json.headers["Content-Type"].startswith("application/json")

        r_pdf = requests.get(f"{base}/_static/downloads/doxtr-light.pdf", timeout=5)
        assert r_pdf.status_code == 200
        assert r_pdf.headers["Content-Type"] == "application/pdf"
        assert 'filename="doxtr-light.pdf"' in r_pdf.headers["Content-Disposition"]

        r_versions = requests.get(f"{base}/versions.json", timeout=5)
        assert r_versions.status_code == 200
        ver_names = [v["name"] for v in r_versions.json()["versions"]]
        assert ver_names == ["test", "v0.1", "v0.2"]

        r_v1 = requests.get(f"{base}/v0.1/", timeout=5)
        assert r_v1.status_code == 200
        assert "Version v0.1" in r_v1.text

        r_reload = requests.get(f"{base}/__doxtr_reload", timeout=5)
        assert r_reload.json() == {"build_id": 1}
        server.bump_build_id()
        assert requests.get(f"{base}/__doxtr_reload", timeout=5).json() == {"build_id": 2}

        r_traversal = requests.get(f"{base}/../secret", timeout=5)
        assert r_traversal.status_code in {403, 404}

        r_xhtml = requests.get(f"{base}/page.xhtml", timeout=5)
        assert r_xhtml.status_code == 200
        assert r_xhtml.headers["Content-Type"].startswith("application/xhtml+xml")
        assert "doxtr-version-bar" not in r_xhtml.text
        assert "__doxtr_reload" not in r_xhtml.text

        r_xml = requests.get(f"{base}/sample.xml", timeout=5)
        assert r_xml.status_code == 200
        assert r_xml.headers["Content-Type"].startswith("application/xml")
    finally:
        server.stop()


def test_source_watcher_and_theme_preview_cache(tmp_path: Path) -> None:
    src = tmp_path / "source"
    src.mkdir()
    doc_file = src / "index.rst"
    doc_file.write_text("V1\n==\n", encoding="utf-8")

    (tmp_path / "doxtr.toml").write_text(
        "[project]\nname='W'\nsource_dir='source'\nbuild_dir='_b'\n", encoding="utf-8"
    )
    cfg = load_config(project_dir=tmp_path)

    captured_cmds: list[list[str]] = []
    preview = build_theme_preview_cache(
        cfg,
        "doxtr_core",
        scheme="light",
        runner=lambda cmd, cwd: captured_cmds.append(cmd) or CommandResult(cmd=cmd, returncode=0),
        which_fn=lambda n: "/usr/bin/sphinx-build" if n == "sphinx-build" else None,
    )
    assert preview == (tmp_path / "_b" / "preview-doxtr_core").resolve()
    assert any("html_theme=doxtr_core" in arg for arg in captured_cmds[0])

    seen: list[list[Path]] = []
    watcher = SourceWatcher(src, seen.append, poll_interval=0.05, prefer_polling=True)
    watcher.start()
    try:
        time.sleep(0.1)
        doc_file.write_text("V2\n==\n\nEdited.\n", encoding="utf-8")
        deadline = time.monotonic() + 2.0
        while not seen and time.monotonic() < deadline:
            time.sleep(0.05)
        assert seen
    finally:
        watcher.stop()

    assert discover_versions(tmp_path / "nonexistent") == []
    assert isinstance(json.dumps(seen[0][0].name), str)
