"""Tests for ``doxtr-cli`` integration with ``doxtr-slice`` (``--slice`` and ``[slices]``)."""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from doxtr_cli.builders import CommandResult, resolve_slice_context, run_build
from doxtr_cli.cli import cli
from doxtr_cli.config import load_config
from doxtr_cli.errors import ConfigError


def _fake_which(name: str) -> str | None:
    return f"/usr/bin/{name}" if name in {"sphinx-build", "make", "git"} else None


def _make_slice_project(root: Path, *, with_doxtr_slice_ext: bool = False) -> Path:
    src = root / "source"
    src.mkdir(parents=True)
    exts = '["doxtr_slice"]' if with_doxtr_slice_ext else "[]"
    (src / "conf.py").write_text(
        f"project = 'FullKB'\nextensions = {exts}\nhtml_theme = 'classic'\n",
        encoding="utf-8",
    )
    (src / "index.rst").write_text("FullKB\n======\n\n.. toctree::\n\n   topic\n", encoding="utf-8")
    (src / "topic.rst").write_text("Topic\n=====\n\nBody.\n", encoding="utf-8")

    (root / "slices").mkdir()
    (root / "slices" / "primer.toml").write_text(
        """
schema_version = 1

[slice]
name = "primer"
title = "Primer Edition"
structure = "custom"

[[include]]
target = "topic"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    (root / "doxtr.toml").write_text(
        """
[project]
name = "full-kb"
version = "1.0.0"
source_dir = "source"
build_dir = "build"
latex_name = "fullkb"

[pdf]
light = true
dark = false
light_filename = "fullkb-light.pdf"

[epub]
enabled = true
auto = true
filename = "fullkb.epub"

[verify]
required_html_pages = ["index.html", "excluded_page.html"]

[slices]
directory = "slices"
build_subdir = "slices"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return root


def test_slices_config_table_and_resolve_context(tmp_path: Path) -> None:
    proj = _make_slice_project(tmp_path, with_doxtr_slice_ext=False)
    cfg = load_config(project_dir=proj)
    assert cfg.slices.directory == "slices"
    assert cfg.slices.build_subdir == "slices"

    adapted, build_root, conf_dir, defines = resolve_slice_context(cfg, "primer")
    assert build_root == (proj / "build" / "slices" / "primer").resolve()
    assert adapted.project.name == "primer"
    assert adapted.project.latex_name == "primer"
    assert adapted.pdf.light_filename == "primer-light.pdf"
    assert adapted.epub.filename == "primer.epub"
    assert adapted.verify.required_html_pages == ("index.html",)
    assert conf_dir == (build_root / ".slice-conf").resolve()
    assert defines["slice_config"] == str((proj / "slices" / "primer.toml").resolve())

    # When source/conf.py already loads doxtr_slice, no confdir shim is needed.
    proj2 = _make_slice_project(tmp_path / "with_ext", with_doxtr_slice_ext=True)
    cfg2 = load_config(project_dir=proj2)
    _, _, conf_dir2, _ = resolve_slice_context(cfg2, "primer")
    assert conf_dir2 is None


def test_run_build_slice_with_clean_creates_shim_and_isolates_outputs(tmp_path: Path) -> None:
    proj = _make_slice_project(tmp_path)
    cfg = load_config(project_dir=proj)

    # Pre-populate both main build and stale slice build to test isolation + --clean.
    (proj / "build" / "html").mkdir(parents=True)
    (proj / "build" / "html" / "main.html").write_text("main", encoding="utf-8")
    stale_slice = proj / "build" / "slices" / "primer" / "stale.txt"
    stale_slice.parent.mkdir(parents=True)
    stale_slice.write_text("stale", encoding="utf-8")

    seen_cmds: list[list[str]] = []
    shim_existed_at_sphinx_call = False

    def fake_runner(cmd: list[str], cwd: Path) -> CommandResult:
        nonlocal shim_existed_at_sphinx_call
        seen_cmds.append(cmd)
        if cmd[0].endswith("sphinx-build"):
            builder = cmd[cmd.index("-b") + 1]
            out_dir = Path(cmd[-1])
            out_dir.mkdir(parents=True, exist_ok=True)
            if "-c" in cmd:
                c_dir = Path(cmd[cmd.index("-c") + 1])
                shim_existed_at_sphinx_call = (c_dir / "conf.py").is_file()
            if builder == "html":
                (out_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            elif builder == "latex":
                (out_dir / "primer.pdf").write_bytes(b"%PDF-1.7\n")
        return CommandResult(cmd=cmd, returncode=0)

    report = run_build(
        cfg,
        targets=("html", "pdf"),
        clean=True,
        slice_ref="primer",
        runner=fake_runner,
        which_fn=_fake_which,
    )

    assert shim_existed_at_sphinx_call is True
    assert not stale_slice.exists()
    assert (proj / "build" / "html" / "main.html").is_file()
    assert report.html_dir == (proj / "build" / "slices" / "primer" / "html").resolve()
    assert (
        report.light_pdf
        == (proj / "build" / "slices" / "primer" / "latex" / "primer-light.pdf").resolve()
    )
    assert any("-c" in cmd and "-D" in cmd for cmd in seen_cmds)


def test_cli_build_dry_run_and_clean_slice(tmp_path: Path) -> None:
    proj = _make_slice_project(tmp_path)
    (proj / "build" / "html").mkdir(parents=True)
    (proj / "build" / "html" / "keep.html").write_text("keep", encoding="utf-8")
    slice_build = proj / "build" / "slices" / "primer"
    slice_build.mkdir(parents=True)
    (slice_build / "index.html").write_text("slice", encoding="utf-8")

    runner = CliRunner()
    dry = runner.invoke(
        cli,
        ["build", "--project-dir", str(proj), "--slice", "primer", "--dry-run"],
    )
    assert dry.exit_code == 0, dry.output
    assert "slice_config=" in dry.output
    assert ".slice-conf" in dry.output

    cleaned = runner.invoke(
        cli,
        ["clean", "--project-dir", str(proj), "--slice", "primer"],
    )
    assert cleaned.exit_code == 0, cleaned.output
    assert not slice_build.exists()
    assert (proj / "build" / "html" / "keep.html").is_file()


def test_resolve_slice_missing_dependency_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = _make_slice_project(tmp_path)
    cfg = load_config(project_dir=proj)

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("doxtr_slice"):
            raise ImportError("No module named 'doxtr_slice'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    for mod in [k for k in sys.modules if k.startswith("doxtr_slice")]:
        monkeypatch.delitem(sys.modules, mod, raising=False)

    with pytest.raises(ConfigError, match="doxtr-slice is required"):
        resolve_slice_context(cfg, "primer")
