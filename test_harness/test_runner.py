"""End-to-end verification runner for doxtr-cli inside doxtr/reactor."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

from doxtr_cli.config import load_config
from doxtr_cli.server import DoxtrPreviewServer, render_nginx_config, resolve_nginx_template


def main() -> int:
    harness_dir = Path(__file__).resolve().parent
    build_dir = harness_dir / "_build"
    if build_dir.exists():
        shutil.rmtree(build_dir)

    doxtr_bin = shutil.which("doxtr") or sys.executable
    cmd_prefix = (
        [doxtr_bin] if Path(doxtr_bin).name == "doxtr" else [sys.executable, "-m", "doxtr_cli"]
    )

    print("=== 1. doxtr info --json ===")
    info_proc = subprocess.run(
        [*cmd_prefix, "info", "--project-dir", str(harness_dir), "--json"],
        check=True,
        capture_output=True,
        text=True,
    )
    info_data = json.loads(info_proc.stdout)
    assert info_data["project"]["name"] == "doxtr-cli-harness"

    print("=== 2. doxtr release --dry-run ===")
    subprocess.run(
        [*cmd_prefix, "release", "--project-dir", str(harness_dir), "--dry-run"],
        check=True,
    )

    print("=== 2b. doxtr build --clean --verify & doxtr verify ===")
    subprocess.run(
        [
            *cmd_prefix,
            "build",
            "--project-dir",
            str(harness_dir),
            "--clean",
            "--verify",
        ],
        check=True,
    )
    subprocess.run(
        [*cmd_prefix, "verify", "--project-dir", str(harness_dir)],
        check=True,
    )
    build_manifest = build_dir / "html" / "_static" / "downloads" / "artifacts.json"
    assert build_manifest.is_file()
    assert json.loads(build_manifest.read_text(encoding="utf-8"))["mode"] == "build"
    assert (build_dir / "html" / ".nojekyll").exists()

    print("=== 3. doxtr test (light PDF + dark PDF + EPUB + HTML + bundle) ===")
    subprocess.run(
        [
            *cmd_prefix,
            "test",
            "--project-dir",
            str(harness_dir),
            "--skip-confluence",
            "--watermark",
        ],
        check=True,
    )

    light_pdf = build_dir / "latex" / "doxtr-light.pdf"
    dark_pdf = build_dir / "latex" / "doxtr-dark.pdf"
    epub_test = build_dir / "epub-test" / "doxtr.epub"
    assert light_pdf.is_file() and light_pdf.stat().st_size > 1000, f"Missing/empty {light_pdf}"
    assert dark_pdf.is_file() and dark_pdf.stat().st_size > 1000, f"Missing/empty {dark_pdf}"
    assert epub_test.is_file() and epub_test.stat().st_size > 1000, f"Missing/empty {epub_test}"

    if shutil.which("pdftotext"):
        for pdf_file in (light_pdf, dark_pdf):
            txt = subprocess.run(
                ["pdftotext", "-f", "1", "-l", "1", str(pdf_file), "-"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            assert "TEST" in txt, f"Missing TEST draft stamp in {pdf_file}"

    html_test = build_dir / "html-test"
    index_html = (html_test / "index.html").read_text(encoding="utf-8")
    assert "TEST VERSION (" in index_html, "Missing TEST VERSION announcement banner"
    assert (html_test / "_static" / "doxtr-tokens.css").is_file()
    assert (html_test / "_static" / "doxtr-search-index.json").is_file()

    downloads_dir = html_test / "_static" / "downloads"
    manifest_file = downloads_dir / "artifacts.json"
    assert manifest_file.is_file()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert len(manifest["files"]) == 3
    for entry in manifest["files"]:
        artifact_path = html_test / entry["path"]
        assert artifact_path.is_file()
        assert entry["sha256"] == hashlib.sha256(artifact_path.read_bytes()).hexdigest()

    versions_dir = build_dir / "versions"
    (versions_dir / "test").mkdir(parents=True, exist_ok=True)
    shutil.copytree(html_test, versions_dir / "v0.3.0", dirs_exist_ok=True)
    shutil.copytree(html_test, versions_dir / "test", dirs_exist_ok=True)

    print("=== 4. nginx -t config validation ===")
    cfg = load_config(project_dir=harness_dir)
    tpl = resolve_nginx_template(cfg.serve.nginx_template)
    with tempfile.TemporaryDirectory(prefix="doxtr-harness-nginx-") as tmp_dir:
        rt = Path(tmp_dir)
        conf_path = rt / "nginx.conf"
        conf_path.write_text(
            render_nginx_config(
                doc_root=html_test,
                port=8089,
                host="127.0.0.1",
                template_path=tpl,
                versions_dir=versions_dir,
                runtime_dir=rt,
            ),
            encoding="utf-8",
        )
        nginx_bin = shutil.which("nginx")
        assert nginx_bin, "nginx binary expected in reactor environment"
        subprocess.run([nginx_bin, "-t", "-c", str(conf_path)], check=True)

    print("=== 5. Python DoxtrPreviewServer live HTTP check ===")
    server = DoxtrPreviewServer(
        doc_root=html_test,
        host="127.0.0.1",
        port=0,
        versions_dir=versions_dir,
    )
    server.start(background=True)
    try:
        base = f"http://127.0.0.1:{server.bound_port}"
        assert requests.get(f"{base}/", timeout=5).status_code == 200
        assert "doxtr-version-bar" in requests.get(f"{base}/?scheme=dark", timeout=5).text
        assert requests.get(f"{base}/_static/doxtr-tokens.css", timeout=5).status_code == 200
        assert requests.get(f"{base}/_static/doxtr-search-index.json", timeout=5).status_code == 200
        assert (
            requests.get(f"{base}/_static/downloads/doxtr-light.pdf", timeout=5).status_code == 200
        )
        assert (
            requests.get(f"{base}/_static/downloads/doxtr-dark.pdf", timeout=5).status_code == 200
        )
        assert requests.get(f"{base}/_static/downloads/doxtr.epub", timeout=5).status_code == 200
        assert (
            requests.get(f"{base}/versions.json", timeout=5).json()["versions"][0]["name"] == "test"
        )
    finally:
        server.stop()

    print("=== 6. doxtr preview (light/dark PDF + PNGs + EPUB + HTML/EPUB screenshots) ===")
    previews_dir = build_dir / "previews"
    subprocess.run(
        [
            *cmd_prefix,
            "preview",
            "--project-dir",
            str(harness_dir),
            "--theme-name",
            "doxtr-theme-aubergine",
            "--artifacts",
            "all",
            "--pdf-pngs",
            "--out-dir",
            str(previews_dir),
            "--prefix",
            "harness-preview",
        ],
        check=True,
    )
    expected_preview_files = [
        previews_dir / "harness-preview-light.pdf",
        previews_dir / "harness-preview-dark.pdf",
        previews_dir / "harness-preview-light.png",
        previews_dir / "harness-preview-dark.png",
        previews_dir / "harness-preview-html-light.png",
        previews_dir / "harness-preview-html-dark.png",
        previews_dir / "harness-preview.epub",
        previews_dir / "harness-preview-epub-light.png",
        previews_dir / "harness-preview-epub-dark.png",
    ]
    for artifact in expected_preview_files:
        assert artifact.is_file() and artifact.stat().st_size > 500, (
            f"Missing preview artifact: {artifact}"
        )

    print("=== ALL HARNESS CHECKS PASSED ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
