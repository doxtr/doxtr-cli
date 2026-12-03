"""Tests for ``doxtr preview`` theme override, PDF verification, and CLI orchestration."""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import subprocess
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import doxtr_cli.preview as preview_mod
from doxtr_cli.builders import CommandResult
from doxtr_cli.cli import cli
from doxtr_cli.config import load_config
from doxtr_cli.errors import EXIT_FAILURE, BuildError
from doxtr_cli.preview import (
    find_pdf_preview_page,
    rasterize_pdf_page,
    resolve_theme_version,
    run_preview,
    verify_pdf_draft_margin,
)


def _create_preview_project(root: Path) -> Path:
    src = root / "source"
    src.mkdir(parents=True)
    (src / "conf.py").write_text("project = 'PreviewDemo'\n", encoding="utf-8")
    (src / "index.rst").write_text("Home\n====\n", encoding="utf-8")
    (src / "showcase.rst").write_text("Showcase\n========\n", encoding="utf-8")
    (root / "doxtr.toml").write_text(
        """
[project]
name = "PreviewDemo"
version = "1.2.0"
source_dir = "source"
build_dir = "_build"
latex_name = "demo"

[html]
theme = "doxtr_aubergine"

[pdf]
light = true
dark = true
light_filename = "demo-light.pdf"
dark_filename = "demo-dark.pdf"
copy_to_html_downloads = false

[epub]
enabled = true
filename = "demo.epub"
validate_xml = true

[preview]
page = "showcase"
pdf_markers = ["Dense Showcase Section"]
""",
        encoding="utf-8",
    )
    return root


def _fake_which(name: str) -> str | None:
    if name in {"sphinx-build", "make", "pdfinfo", "pdftotext", "pdftoppm"}:
        return f"/usr/bin/{name}"
    return None


def _recording_runner(recorded_envs: list[dict[str, str]]) -> Any:
    def _run(cmd: list[str], cwd: Path, *, env: Mapping[str, str] | None = None) -> CommandResult:
        recorded_envs.append(dict(env) if env else {})
        exe = Path(cmd[0]).name
        if exe == "sphinx-build":
            builder = cmd[cmd.index("-b") + 1]
            out_dir = Path(cmd[-1])
            out_dir.mkdir(parents=True, exist_ok=True)
            if builder == "latex":
                (out_dir / "demo.tex").write_text("% tex", encoding="utf-8")
            elif builder == "html":
                (out_dir / "showcase.html").write_text("<html></html>", encoding="utf-8")
            elif builder == "epub":
                with zipfile.ZipFile(out_dir / "demo.epub", "w") as zf:
                    zf.writestr("mimetype", "application/epub+zip")
                    zf.writestr("showcase.xhtml", "<html xmlns='http://www.w3.org/1999/xhtml'/>")
        elif exe == "make":
            build_dir = Path(cmd[cmd.index("-C") + 1])
            (build_dir / "demo.pdf").write_bytes(b"%PDF-1.4 demo")
        return CommandResult(cmd=cmd, returncode=0)

    return _run


def test_resolve_theme_version_metadata_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_version(name: str) -> str:
        if name == "doxtr-theme-aubergine":
            return "0.3.4"
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "version", _fake_version)
    assert resolve_theme_version("custom", "9.9.9", "1.0.0") == "9.9.9"
    assert resolve_theme_version("doxtr_theme_aubergine", None, "1.0.0") == "0.3.4"
    assert resolve_theme_version("unknown_theme", None, "1.0.0") == "1.0.0"


def test_preview_dry_run_and_theme_ext_override(tmp_path: Path) -> None:
    project = _create_preview_project(tmp_path)
    cfg = load_config(project_dir=project)
    lines: list[str] = []

    dry_report = run_preview(
        cfg,
        theme_ext="doxtr_theme_solarized",
        theme_name="doxtr-theme-solarized",
        theme_version="0.2.5",
        artifacts="all",
        out_dir=tmp_path / "out",
        prefix="demo-solarized",
        dry_run=True,
        output_fn=lines.append,
    )
    assert dry_report.dry_run is True
    assert len(dry_report.commands) == 6
    assert any("[dry-run]" in line for line in lines)
    html_cmd = next(c for c in dry_report.commands if "-b" in c and c[c.index("-b") + 1] == "html")
    assert not any(arg.startswith("html_theme=") for arg in html_cmd)


def test_preview_all_artifacts_single_modes_and_no_draft(tmp_path: Path) -> None:
    project = _create_preview_project(tmp_path)
    cfg = load_config(project_dir=project)
    envs: list[dict[str, str]] = []
    verified: list[tuple[Path, tuple[str, ...]]] = []

    def _fake_shot(**kwargs: Any) -> tuple[Path, Path]:
        light_out = Path(kwargs["light_out"])
        dark_out = Path(kwargs["dark_out"])
        light_out.write_bytes(b"\x89PNGlight")
        dark_out.write_bytes(b"\x89PNGdark")
        return light_out, dark_out

    def _fake_raster(pdf: Path, markers: Any, out_png: Path) -> Path:
        out_png.write_bytes(b"\x89PNGpdf")
        return out_png

    report = run_preview(
        cfg,
        theme_ext="doxtr_theme_solarized",
        theme_name="doxtr-theme-solarized",
        theme_version="0.4.0",
        artifacts="all",
        pdf_pngs=True,
        out_dir=tmp_path / "previews",
        prefix="doxamples-solarized",
        runner=_recording_runner(envs),
        which_fn=_fake_which,
        screenshot_fn=_fake_shot,
        verify_pdf_fn=lambda pdf, toks: verified.append((pdf, tuple(toks))),
        rasterize_pdf_fn=_fake_raster,
        output_fn=lambda _: None,
    )
    assert report.light_pdf and report.light_pdf.name == "doxamples-solarized-light.pdf"
    assert report.dark_pdf and report.dark_pdf.name == "doxamples-solarized-dark.pdf"
    assert report.light_pdf_png and report.light_pdf_png.name == "doxamples-solarized-light.png"
    assert report.dark_pdf_png and report.dark_pdf_png.name == "doxamples-solarized-dark.png"
    assert (
        report.html_light_png and report.html_light_png.name == "doxamples-solarized-html-light.png"
    )
    assert report.html_dark_png and report.html_dark_png.name == "doxamples-solarized-html-dark.png"
    assert report.epub_path and report.epub_path.name == "doxamples-solarized.epub"
    assert (
        report.epub_light_png and report.epub_light_png.name == "doxamples-solarized-epub-light.png"
    )
    assert report.epub_dark_png and report.epub_dark_png.name == "doxamples-solarized-epub-dark.png"
    assert len(verified) == 2
    assert verified[0][1] == ("PREVIEW", "doxtr-theme-solarized v0.4.0")
    assert all(e["DOXTR_THEME_EXT"] == "doxtr_theme_solarized" for e in envs)

    # Single artifact HTML omits '-html' infix and respects --no-draft on PDF runs
    html_only = run_preview(
        cfg,
        theme_version="0.4.0",
        artifacts="html",
        no_draft=True,
        out_dir=tmp_path / "html-only",
        prefix="only-html",
        runner=_recording_runner([]),
        which_fn=_fake_which,
        screenshot_fn=_fake_shot,
        output_fn=lambda _: None,
    )
    assert html_only.html_light_png and html_only.html_light_png.name == "only-html-light.png"
    assert html_only.light_pdf is None

    with pytest.raises(BuildError, match="Invalid --artifacts"):
        run_preview(cfg, artifacts="mobi", dry_run=True, output_fn=lambda _: None)


def test_pdf_helpers_and_cli_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"%PDF")

    def _fake_subproc(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        exe = Path(cmd[0]).name
        if exe == "pdfinfo":
            return subprocess.CompletedProcess(cmd, 0, stdout="Pages:          8\n", stderr="")
        if exe == "pdftotext":
            if "-f" in cmd and cmd[cmd.index("-f") + 1] == "1" and cmd[cmd.index("-l") + 1] == "3":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="PREVIEW — 2026-12-02 — my-theme v1.0.0", stderr=""
                )
            page = cmd[cmd.index("-f") + 1]
            text = (
                "Dense Showcase Section . . . . 5"
                if page == "2"
                else ("Dense Showcase Section body" if page == "5" else "Other")
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=text, stderr="")
        if exe == "pdftoppm":
            prefix = Path(cmd[-1])
            Path(f"{prefix}.png").write_bytes(b"\x89PNGpage5")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(preview_mod.subprocess, "run", _fake_subproc)
    verify_pdf_draft_margin(pdf_path, ("PREVIEW", "my-theme v1.0.0"), which_fn=_fake_which)
    with pytest.raises(BuildError, match="Expected draft margin token"):
        verify_pdf_draft_margin(pdf_path, ("MISSING-TOKEN",), which_fn=_fake_which)

    assert find_pdf_preview_page(pdf_path, ("Dense Showcase Section",), which_fn=_fake_which) == 5
    png = rasterize_pdf_page(pdf_path, 5, tmp_path / "page5.png", which_fn=_fake_which)
    assert png.read_bytes() == b"\x89PNGpage5"

    project = _create_preview_project(tmp_path / "proj")
    cli_runner = CliRunner()
    res = cli_runner.invoke(
        cli,
        ["preview", "--project-dir", str(project), "--dry-run", "--artifacts", "epub"],
    )
    assert res.exit_code == 0
    assert "[dry-run]" in res.output

    res_bad = cli_runner.invoke(
        cli,
        [
            "preview",
            "--project-dir",
            str(project),
            "--chromium",
            str(tmp_path / "nope"),
            "--artifacts",
            "html",
        ],
    )
    assert res_bad.exit_code != 0
    _ = EXIT_FAILURE
