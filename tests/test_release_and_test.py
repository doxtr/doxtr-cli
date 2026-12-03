"""Tests for ``doxtr release``, ``doxtr test``, artifact bundling, Confluence isolation, and CLI."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from click.testing import CliRunner

from doxtr_cli.builders import CommandResult, run_release, run_test, verify_epub_archive
from doxtr_cli.cli import cli
from doxtr_cli.config import load_config
from doxtr_cli.confluence import upload_confluence_attachments
from doxtr_cli.errors import (
    EXIT_CONFIG_ERROR,
    EXIT_FAILURE,
    BuildError,
    ConfirmationDeclinedError,
    ConfluenceError,
    MissingBinaryError,
)


def _create_sample_project(
    root: Path, *, with_release_conf: bool = True, with_epub: bool = False
) -> Path:
    src = root / "source"
    src.mkdir(parents=True)
    (src / "conf.py").write_text(
        "\n".join(
            [
                "project = 'CliFixture'",
                "html_theme = 'classic'",
                "latex_documents = [('index', 'doxtr.tex', 'CliFixture', 'Doxtr', 'manual')]",
                "epub_basename = 'doxtr'",
            ]
        ),
        encoding="utf-8",
    )
    (src / "index.rst").write_text(
        "CliFixture\n==========\n\nHello documentation.\n",
        encoding="utf-8",
    )
    (root / "doxtr.toml").write_text(
        f"""
[project]
name = "CliFixture"
version = "0.2.0"
source_dir = "source"
build_dir = "_build"
latex_name = "doxtr"

[html]
theme = "classic"
downloads_subdir = "_static/downloads"

[pdf]
light = true
dark = true
light_filename = "doxtr-light.pdf"
dark_filename = "doxtr-dark.pdf"
copy_to_html_downloads = true

[epub]
enabled = {"true" if with_epub else "false"}
theme = ""
filename = "doxtr.epub"
validate_xml = true

[confluence.release]
enabled = {"true" if with_release_conf else "false"}
space_key = "DOCS"
parent_page = "Production Docs"
server_url = "https://confluence.example.org"
token = "prod-token"
attach_pdfs = true

[confluence.test]
enabled = true
space_key = "DOCSTEST"
parent_page = "Sandbox Previews"
server_url = "https://confluence-test.example.org"
token = "test-token"
attach_pdfs = true
page_title_prefix = "[TEST] "
""",
        encoding="utf-8",
    )
    return root


def _fake_which(name: str) -> str | None:
    return f"/usr/bin/{name}" if name in {"sphinx-build", "make", "git"} else None


def _fake_runner_factory() -> Any:
    def _run(cmd: list[str], cwd: Path) -> CommandResult:
        exe = Path(cmd[0]).name
        if exe == "sphinx-build":
            builder = cmd[cmd.index("-b") + 1]
            out_dir = Path(cmd[-1])
            out_dir.mkdir(parents=True, exist_ok=True)
            if builder == "html":
                static_dir = out_dir / "_static"
                static_dir.mkdir(parents=True, exist_ok=True)
                (static_dir / "doxtr-tokens.css").write_text(":root{}", encoding="utf-8")
                (static_dir / "doxtr-search-index.json").write_text("[]", encoding="utf-8")
                (out_dir / "index.html").write_text(
                    "<html><body>OK</body></html>", encoding="utf-8"
                )
            elif builder == "latex":
                (out_dir / "doxtr.tex").write_text("% tex", encoding="utf-8")
            elif builder == "epub":
                epub_file = out_dir / "doxtr.epub"
                with zipfile.ZipFile(epub_file, "w") as zf:
                    zf.writestr("mimetype", "application/epub+zip")
                    zf.writestr("index.xhtml", "<html xmlns='http://www.w3.org/1999/xhtml'/>")
                    zf.writestr("content.opf", "<package/>")
            elif builder == "confluence":
                (out_dir / "index.conf").write_text("<p>confluence</p>", encoding="utf-8")
        elif exe == "make":
            build_dir = Path(cmd[cmd.index("-C") + 1])
            scheme = "dark" if "dark" in build_dir.name else "light"
            (build_dir / "doxtr.pdf").write_bytes(f"%PDF-1.4 fake {scheme} pdf".encode())
        return CommandResult(cmd=cmd, returncode=0)

    return _run


def _mock_http_session() -> MagicMock:
    session = MagicMock()
    get_resp = MagicMock()
    get_resp.status_code = 200
    get_resp.json.return_value = {"results": [{"id": "4242"}]}
    post_resp = MagicMock()
    post_resp.status_code = 200
    post_resp.text = "ok"
    session.get.return_value = get_resp
    session.post.return_value = post_resp
    return session


def test_real_sphinx_html_test_build(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path, with_release_conf=False)
    cfg = load_config(project_dir=project)
    report = run_test(
        cfg,
        skip_pdf=True,
        skip_confluence=True,
        output_fn=lambda _: None,
    )
    assert report.html_dir == (project / "_build" / "html-test").resolve()
    assert (report.html_dir / "index.html").is_file()
    assert any(
        "html_theme_options.announcement_banner=TEST VERSION" in arg for arg in report.commands[0]
    )


def test_release_declined_runs_nothing(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path)
    cfg = load_config(project_dir=project)
    executed: list[list[str]] = []

    def _rec(cmd: list[str], cwd: Path) -> CommandResult:
        executed.append(cmd)
        return CommandResult(cmd=cmd, returncode=0)

    with pytest.raises(ConfirmationDeclinedError) as exc_info:
        run_release(
            cfg,
            runner=_rec,
            input_fn=lambda _: "y",
            output_fn=lambda _: None,
            which_fn=_fake_which,
        )
    assert exc_info.value.exit_code == EXIT_FAILURE
    assert executed == []


def test_release_confirmed_builds_bundles_and_uploads_to_release_space(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path)
    cfg = load_config(project_dir=project)
    session = _mock_http_session()

    report = run_release(
        cfg,
        runner=_fake_runner_factory(),
        input_fn=lambda _: "yes",
        output_fn=lambda _: None,
        which_fn=_fake_which,
        http_session=session,
    )

    assert report.mode == "release"
    assert report.light_pdf is not None and report.light_pdf.is_file()
    assert report.dark_pdf is not None and report.dark_pdf.is_file()
    assert report.manifest_path is not None and report.manifest_path.is_file()
    assert sorted(report.uploaded_attachments) == ["doxtr-dark.pdf", "doxtr-light.pdf"]

    manifest = json.loads(report.manifest_path.read_text(encoding="utf-8"))
    assert manifest["mode"] == "release"
    assert len(manifest["files"]) == 2
    for entry in manifest["files"]:
        bundled = report.html_dir / entry["path"]
        assert bundled.is_file()
        assert entry["sha256"] == hashlib.sha256(bundled.read_bytes()).hexdigest()

    # Verify Confluence target is strictly release (DOCS), never test (DOCSTEST)
    conf_cmds = [
        cmd for cmd in report.commands if "-b" in cmd and cmd[cmd.index("-b") + 1] == "confluence"
    ]
    assert len(conf_cmds) == 1
    assert any("confluence_space_key=DOCS" in arg for arg in conf_cmds[0])
    assert not any("DOCSTEST" in arg for arg in conf_cmds[0])

    # Verify attachment GET targeted release space URL
    _, kwargs = session.get.call_args
    assert kwargs["params"]["spaceKey"] == "DOCS"
    assert session.post.call_count == 2


def test_release_dry_run_prompts_nothing_and_skips_execution(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path)
    cfg = load_config(project_dir=project)
    lines: list[str] = []

    def _boom(_: str) -> str:
        raise AssertionError("input_fn must not be called in dry-run")

    report = run_release(
        cfg,
        dry_run=True,
        input_fn=_boom,
        output_fn=lines.append,
    )
    assert report.dry_run is True
    assert len(report.commands) == 6
    assert any("[dry-run]" in line for line in lines)


def test_test_mode_isolation_stamp_and_watermark(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path)
    cfg = load_config(project_dir=project)
    session = _mock_http_session()

    report = run_test(
        cfg,
        watermark="TEST-STAMP",
        runner=_fake_runner_factory(),
        output_fn=lambda _: None,
        which_fn=_fake_which,
        http_session=session,
    )

    assert report.mode == "test"
    assert report.html_dir == (project / "_build" / "html-test").resolve()
    latex_cmds = [c for c in report.commands if "-b" in c and c[c.index("-b") + 1] == "latex"]
    assert len(latex_cmds) == 2
    for cmd in latex_cmds:
        assert not any("doxtr_watermark" in arg for arg in cmd)
        assert any("doxtr_draft.text=TEST-STAMP" in arg for arg in cmd)
        if "doxtr_color_scheme=dark" in cmd:
            assert any("doxtr_draft.color=#94A3B8" in arg for arg in cmd)
        else:
            assert any("doxtr_draft.color=#64748B" in arg for arg in cmd)

    conf_cmds = [c for c in report.commands if "-b" in c and c[c.index("-b") + 1] == "confluence"]
    assert len(conf_cmds) == 1
    assert "confluence_space_key=DOCSTEST" in conf_cmds[0]
    assert "confluence_publish_prefix=[TEST] " in conf_cmds[0]
    assert "confluence_space_key=DOCS" not in conf_cmds[0]

    _, kwargs = session.get.call_args
    assert kwargs["params"]["spaceKey"] == "DOCSTEST"
    assert kwargs["params"]["title"] == "[TEST] Sandbox Previews"


def test_missing_binary_raises_exit_code_2(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path)
    cfg = load_config(project_dir=project)
    with pytest.raises(MissingBinaryError) as exc_info:
        run_test(cfg, which_fn=lambda _: None, output_fn=lambda _: None)
    assert exc_info.value.exit_code == EXIT_CONFIG_ERROR


def test_confluence_upload_errors(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path)
    cfg = load_config(project_dir=project)
    pdf = tmp_path / "dummy.pdf"
    pdf.write_bytes(b"%PDF")

    session_empty = MagicMock()
    resp_empty = MagicMock(status_code=200)
    resp_empty.json.return_value = {"results": []}
    session_empty.get.return_value = resp_empty
    with pytest.raises(ConfluenceError):
        upload_confluence_attachments(cfg.confluence.test, [pdf], session=session_empty)

    session_net = MagicMock()
    session_net.get.side_effect = requests.ConnectionError("offline")
    with pytest.raises(ConfluenceError):
        upload_confluence_attachments(cfg.confluence.test, [pdf], session=session_net)


def test_cli_exit_codes_info_dry_run_and_declined(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path)
    runner = CliRunner()

    res_info = runner.invoke(cli, ["info", "--project-dir", str(project), "--json"])
    assert res_info.exit_code == 0
    payload = json.loads(res_info.output)
    assert payload["project"]["name"] == "CliFixture"

    res_declined = runner.invoke(cli, ["release", "--project-dir", str(project)], input="y\n")
    assert res_declined.exit_code == EXIT_FAILURE

    res_dry = runner.invoke(cli, ["release", "--project-dir", str(project), "--dry-run"])
    assert res_dry.exit_code == 0

    res_test = runner.invoke(
        cli, ["test", "--project-dir", str(project), "--dry-run", "--watermark"]
    )
    assert res_test.exit_code == 0
    assert "[dry-run]" in res_test.output

    res_bad_cfg = runner.invoke(cli, ["test", "--config", str(tmp_path / "missing.toml")])
    assert res_bad_cfg.exit_code == EXIT_CONFIG_ERROR


def test_epub_release_test_skip_and_xml_validation(tmp_path: Path) -> None:
    project = _create_sample_project(tmp_path, with_release_conf=False, with_epub=True)
    cfg = load_config(project_dir=project)

    test_report = run_test(
        cfg,
        skip_pdf=True,
        skip_html=True,
        skip_confluence=True,
        runner=_fake_runner_factory(),
        output_fn=lambda _: None,
        which_fn=_fake_which,
    )
    assert test_report.epub_path is not None and test_report.epub_path.is_file()

    skipped_report = run_release(
        cfg,
        skip_pdf=True,
        skip_html=True,
        skip_epub=True,
        skip_confluence=True,
        runner=_fake_runner_factory(),
        input_fn=lambda _: "yes",
        output_fn=lambda _: None,
        which_fn=_fake_which,
    )
    assert skipped_report.epub_path is None

    bad_epub = tmp_path / "broken.epub"
    with zipfile.ZipFile(bad_epub, "w") as zf:
        zf.writestr("index.xhtml", "<html><body><broken></body></html>")
    with pytest.raises(BuildError, match="Malformed XML"):
        verify_epub_archive(bad_epub)

    with pytest.raises(BuildError, match="Expected entry 'missing.xhtml'"):
        verify_epub_archive(test_report.epub_path, required_entries=("missing.xhtml",))
