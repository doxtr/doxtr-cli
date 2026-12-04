"""Tests for ``doxtr build``, ``clean``, ``bundle``, ``verify``, and CI release options."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from doxtr_cli.builders import (
    CommandResult,
    clean_build_dir,
    run_build,
    run_bundle,
    run_release,
)
from doxtr_cli.cli import cli
from doxtr_cli.config import load_config
from doxtr_cli.errors import EXIT_CONFIG_ERROR, EXIT_FAILURE, BuildError, ConfigError
from doxtr_cli.verify import verify_build


def _create_multi_target_project(root: Path, *, with_verify: bool = True) -> Path:
    src = root / "source"
    src.mkdir(parents=True)
    (src / "conf.py").write_text(
        "\n".join(
            [
                "project = 'BuildFixture'",
                "html_theme = 'classic'",
                "latex_documents = [('index', 'doxtr.tex', 'BuildFixture', 'Doxtr', 'manual')]",
                "epub_basename = 'doxtr'",
            ]
        ),
        encoding="utf-8",
    )
    (src / "index.rst").write_text("BuildFixture\n============\n\nBody.\n", encoding="utf-8")

    verify_section = (
        """
[verify]
required_html_pages = ["index.html", "extra.html"]
check_html_fonts = true
check_epub_xml = true
check_epub_fonts = true
check_downloads = true
min_html_font_urls = 1
required_fonts = ["Ubuntu-Regular.ttf"]
"""
        if with_verify
        else ""
    )

    (root / "doxtr.toml").write_text(
        f"""
[project]
name = "BuildFixture"
version = "0.3.0"
source_dir = "source"
build_dir = "build"
latex_name = "doxtr"

[html]
theme = "doxtr_aubergine"
downloads_subdir = "_static/downloads"
nojekyll = true

[pdf]
light = true
dark = true
light_filename = "doxtr-light.pdf"
dark_filename = "doxtr-dark.pdf"
copy_to_html_downloads = true

[epub]
enabled = true
theme = "doxtr_epub_aubergine"
filename = "doxtr.epub"
auto = true
light = true
dark = true
light_filename = "doxtr-light.epub"
dark_filename = "doxtr-dark.epub"
copy_to_html_downloads = true
validate_xml = true
{verify_section}
""",
        encoding="utf-8",
    )
    return root


def _fake_which(name: str) -> str | None:
    return f"/usr/bin/{name}" if name in {"sphinx-build", "make", "git"} else None


def _rich_fake_runner() -> Any:
    def _run(cmd: list[str], cwd: Path) -> CommandResult:
        exe = Path(cmd[0]).name
        if exe == "sphinx-build":
            builder = cmd[cmd.index("-b") + 1]
            out_dir = Path(cmd[-1])
            out_dir.mkdir(parents=True, exist_ok=True)
            if builder == "html":
                static_dir = out_dir / "_static"
                fonts_dir = static_dir / "fonts"
                fonts_dir.mkdir(parents=True, exist_ok=True)
                (fonts_dir / "Ubuntu-Regular.ttf").write_bytes(b"TTFDATA")
                (static_dir / "doxtr-tokens.css").write_text(
                    "@font-face { font-family: 'Ubuntu'; src: url('fonts/Ubuntu-Regular.ttf'); }\n",
                    encoding="utf-8",
                )
                (out_dir / "index.html").write_text(
                    "<html><body>Home</body></html>", encoding="utf-8"
                )
                (out_dir / "extra.html").write_text(
                    "<html><body>Extra</body></html>", encoding="utf-8"
                )
            elif builder == "latex":
                (out_dir / "doxtr.tex").write_text("% tex", encoding="utf-8")
            elif builder == "epub":
                basename = "doxtr"
                for arg in cmd:
                    if arg.startswith("epub_basename="):
                        basename = arg.split("=", 1)[1]
                with zipfile.ZipFile(out_dir / f"{basename}.epub", "w") as zf:
                    zf.writestr("mimetype", "application/epub+zip")
                    zf.writestr("index.xhtml", "<html xmlns='http://www.w3.org/1999/xhtml'/>")
                    zf.writestr("content.opf", "<package/>")
                    zf.writestr(
                        "_static/doxtr-epub-tokens.css",
                        "@font-face { font-family: 'Ubuntu'; src: url('fonts/Ubuntu-Regular.ttf'); }\n",
                    )
                    zf.writestr("_static/fonts/Ubuntu-Regular.ttf", b"TTFDATA")
            elif builder == "hugo":
                (out_dir / "content.md").write_text("# Hugo output\n", encoding="utf-8")
        elif exe == "make":
            build_dir = Path(cmd[cmd.index("-C") + 1])
            scheme = "dark" if "dark" in build_dir.name else "light"
            (build_dir / "doxtr.pdf").write_bytes(f"%PDF-1.5 {scheme}".encode())
        return CommandResult(cmd=cmd, returncode=0)

    return _run


def test_full_build_clean_bundle_and_verify(tmp_path: Path) -> None:
    project = _create_multi_target_project(tmp_path)
    cfg = load_config(project_dir=project)

    stale = cfg.build_path / "stale.txt"
    cfg.build_path.mkdir(parents=True, exist_ok=True)
    stale.write_text("old", encoding="utf-8")

    report = run_build(
        cfg,
        clean=True,
        verify=True,
        runner=_rich_fake_runner(),
        output_fn=lambda _: None,
        which_fn=_fake_which,
    )

    assert not stale.exists()
    assert report.mode == "build"
    assert report.verified is True
    assert report.html_dir == (project / "build" / "html").resolve()
    assert (report.html_dir / ".nojekyll").is_file()
    assert report.light_pdf is not None and report.light_pdf.name == "doxtr-light.pdf"
    assert report.dark_pdf is not None and report.dark_pdf.name == "doxtr-dark.pdf"
    assert sorted(report.epub_paths.keys()) == ["auto", "dark", "light"]
    assert report.epub_paths["auto"].name == "doxtr.epub"
    assert report.epub_paths["light"].name == "doxtr-light.epub"
    assert report.epub_paths["dark"].name == "doxtr-dark.epub"
    assert report.manifest_path is not None and report.manifest_path.is_file()

    manifest = json.loads(report.manifest_path.read_text(encoding="utf-8"))
    variants = [entry["variant"] for entry in manifest["files"]]
    assert variants == ["pdf-light", "pdf-dark", "epub-auto", "epub-light", "epub-dark"]
    for entry in manifest["files"]:
        item = report.html_dir / entry["path"]
        assert item.is_file()
        assert entry["sha256"] == hashlib.sha256(item.read_bytes()).hexdigest()

    vreport = verify_build(cfg, output_fn=lambda _: None)
    assert vreport.html_font_urls == 1
    assert len(vreport.pdfs_verified) == 2
    assert len(vreport.epubs_verified) == 3


def test_granular_build_targets_extra_builder_and_defines(tmp_path: Path) -> None:
    project = _create_multi_target_project(tmp_path)
    cfg = load_config(project_dir=project)

    report = run_build(
        cfg,
        targets=("pdf-dark", "epub-light", "html"),
        builders=("hugo",),
        defines={"author": "Test Bot"},
        verify=True,
        runner=_rich_fake_runner(),
        output_fn=lambda _: None,
        which_fn=_fake_which,
    )
    assert report.light_pdf is None
    assert report.dark_pdf is not None and report.dark_pdf.is_file()
    assert list(report.epub_paths.keys()) == ["light"]
    assert "hugo" in report.extra_builder_dirs
    assert (report.extra_builder_dirs["hugo"] / "content.md").is_file()
    assert all(
        any("author=Test Bot" in arg for arg in cmd)
        for cmd in report.commands
        if Path(cmd[0]).name == "sphinx-build"
    )

    dry = run_build(cfg, targets=("all",), dry_run=True, output_fn=lambda _: None)
    assert dry.dry_run is True
    assert len(dry.commands) == 8

    with pytest.raises(ConfigError, match="Unknown build target"):
        run_build(cfg, targets=("bogus",), output_fn=lambda _: None)


def test_bundle_standalone_strict_and_allow_missing(tmp_path: Path) -> None:
    project = _create_multi_target_project(tmp_path, with_verify=False)
    cfg = load_config(project_dir=project)

    run_build(
        cfg,
        targets=("html", "pdf-light"),
        skip_bundle=True,
        runner=_rich_fake_runner(),
        output_fn=lambda _: None,
        which_fn=_fake_which,
    )

    with pytest.raises(BuildError, match="Expected built artifact"):
        run_bundle(cfg, strict=True, output_fn=lambda _: None)

    bundled, manifest = run_bundle(cfg, strict=False, output_fn=lambda _: None)
    assert len(bundled) == 1
    assert bundled[0].name == "doxtr-light.pdf"
    assert manifest is not None and manifest.is_file()


def test_clean_guard_refuses_project_root_and_source(tmp_path: Path) -> None:
    project = _create_multi_target_project(tmp_path)
    cfg = load_config(project_dir=project)

    with pytest.raises(ConfigError, match="unsafe build directory"):
        clean_build_dir(cfg, output_dir=project, output_fn=lambda _: None)

    with pytest.raises(ConfigError, match="unsafe build directory"):
        clean_build_dir(cfg, output_dir=cfg.source_path, output_fn=lambda _: None)

    cfg.build_path.mkdir(parents=True, exist_ok=True)
    dry_target = clean_build_dir(cfg, dry_run=True, output_fn=lambda _: None)
    assert dry_target.exists()
    clean_build_dir(cfg, dry_run=False, output_fn=lambda _: None)
    assert not cfg.build_path.exists()


def test_verify_detects_missing_fonts_bad_pdf_leaked_js_and_checksum(tmp_path: Path) -> None:
    project = _create_multi_target_project(tmp_path)
    cfg = load_config(project_dir=project)
    run_build(
        cfg,
        verify=True,
        runner=_rich_fake_runner(),
        output_fn=lambda _: None,
        which_fn=_fake_which,
    )

    # 1. Corrupt PDF header & remove .nojekyll & corrupt checksum
    (cfg.build_path / "html" / ".nojekyll").unlink()
    (cfg.build_path / "latex" / "doxtr-light.pdf").write_bytes(b"NOTPDF")
    (cfg.build_path / "html" / "_static" / "fonts" / "Ubuntu-Regular.ttf").unlink()
    (cfg.build_path / "html" / "_static" / "downloads" / "doxtr-dark.pdf").write_bytes(b"tampered")

    # 2. Inject disallowed doxtr-core.js into EPUB
    auto_epub = cfg.build_path / "epub" / "doxtr.epub"
    with zipfile.ZipFile(auto_epub, "a") as zf:
        zf.writestr("_static/doxtr-core.js", "console.log('bad');")

    with pytest.raises(BuildError) as exc_info:
        verify_build(cfg, output_fn=lambda _: None)
    msg = str(exc_info.value)
    assert "Missing GitHub Pages marker file" in msg
    assert "Missing or empty HTML bundled font" in msg
    assert "Invalid PDF header" in msg
    assert "Disallowed JS asset '_static/doxtr-core.js'" in msg
    assert "Manifest sha256 mismatch" in msg


def test_release_yes_flag_and_cli_commands(tmp_path: Path) -> None:
    project = _create_multi_target_project(tmp_path, with_verify=False)
    cfg = load_config(project_dir=project)
    seen: list[str] = []

    report = run_release(
        cfg,
        yes=True,
        skip_confluence=True,
        runner=_rich_fake_runner(),
        input_fn=lambda _: (_ for _ in ()).throw(AssertionError("should not prompt")),
        output_fn=seen.append,
        which_fn=_fake_which,
    )
    assert any("=== Doxtr Production Release Summary ===" in line for line in seen)
    assert len(report.epub_paths) == 3

    runner = CliRunner()
    assert runner.invoke(cli, ["build", "--project-dir", str(project), "--dry-run"]).exit_code == 0
    assert (
        runner.invoke(
            cli, ["build", "bundle", "--project-dir", str(project), "--dry-run"]
        ).exit_code
        == 0
    )
    assert runner.invoke(cli, ["clean", "--project-dir", str(project), "--dry-run"]).exit_code == 0
    assert runner.invoke(cli, ["bundle", "--project-dir", str(project), "--dry-run"]).exit_code == 0

    bad_def = runner.invoke(
        cli, ["build", "--project-dir", str(project), "--dry-run", "-D", "NO_EQUALS"]
    )
    assert bad_def.exit_code == EXIT_CONFIG_ERROR

    good_verify = runner.invoke(cli, ["verify", "--project-dir", str(project)])
    assert good_verify.exit_code == 0

    (cfg.build_path / "html" / "index.html").unlink()
    bad_verify = runner.invoke(cli, ["verify", "--project-dir", str(project)])
    assert bad_verify.exit_code == EXIT_FAILURE
