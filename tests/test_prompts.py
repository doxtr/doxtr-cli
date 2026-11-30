"""Tests for the strict production release confirmation gate."""

from __future__ import annotations

from pathlib import Path

import pytest

from doxtr_cli.errors import EXIT_FAILURE, ConfirmationDeclinedError
from doxtr_cli.prompts import (
    CANCELLED_MESSAGE,
    CONFIRMATION_PROMPT,
    ReleaseSummary,
    confirm_release,
    format_release_summary,
)


def _sample_summary(*, dirty: bool = False, confluence_enabled: bool = True) -> ReleaseSummary:
    return ReleaseSummary(
        project_name="doxtr-docs",
        version="1.2.0",
        commit_sha="4a91f2c9d8e7b6a5",
        branch="main",
        dirty=dirty,
        light_pdf=Path("/tmp/build/latex/doxtr-light.pdf"),
        dark_pdf=Path("/tmp/build/latex/doxtr-dark.pdf"),
        html_dir=Path("/tmp/build/html"),
        downloads_dir=Path("/tmp/build/html/_static/downloads"),
        confluence_enabled=confluence_enabled,
        confluence_server_url="https://confluence.example.org",
        confluence_space_key="DOCS",
        confluence_parent_page="Doxtr Documentation",
        confluence_attachments=["doxtr-light.pdf", "doxtr-dark.pdf"],
    )


@pytest.mark.parametrize(
    "reply",
    ["", "y", "Y", "YES", "Yes", "yEs", " yes", "yes ", "yes\n", "no", "true", "1", "ok"],
)
def test_non_literal_yes_aborts_release(reply: str) -> None:
    captured_out: list[str] = []
    prompts_seen: list[str] = []

    def _input(prompt: str) -> str:
        prompts_seen.append(prompt)
        return reply

    with pytest.raises(ConfirmationDeclinedError) as exc_info:
        confirm_release(_sample_summary(), input_fn=_input, output_fn=captured_out.append)

    assert exc_info.value.exit_code == EXIT_FAILURE
    assert prompts_seen == [CONFIRMATION_PROMPT]
    assert captured_out[-1] == CANCELLED_MESSAGE


def test_eof_aborts_release() -> None:
    captured_out: list[str] = []

    def _eof(_: str) -> str:
        raise EOFError

    with pytest.raises(ConfirmationDeclinedError) as exc_info:
        confirm_release(_sample_summary(), input_fn=_eof, output_fn=captured_out.append)

    assert exc_info.value.exit_code == EXIT_FAILURE
    assert captured_out[-1] == CANCELLED_MESSAGE


def test_ctrl_c_propagates() -> None:
    def _sigint(_: str) -> str:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        confirm_release(_sample_summary(), input_fn=_sigint, output_fn=lambda _: None)


def test_exact_lowercase_yes_confirms() -> None:
    captured_out: list[str] = []
    assert (
        confirm_release(_sample_summary(), input_fn=lambda _: "yes", output_fn=captured_out.append)
        is True
    )
    assert CANCELLED_MESSAGE not in captured_out


def test_summary_formatting_dirty_and_disabled_confluence() -> None:
    dirty_text = format_release_summary(_sample_summary(dirty=True, confluence_enabled=True))
    assert "WARNING:" in dirty_text
    assert "DOCS" in dirty_text
    assert "doxtr-light.pdf" in dirty_text

    clean_no_conf = format_release_summary(_sample_summary(dirty=False, confluence_enabled=False))
    assert "WARNING:" not in clean_no_conf
    assert "Confluence: (disabled)" in clean_no_conf
