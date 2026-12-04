"""Strict interactive confirmation gate for production releases."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfirmationDeclinedError

CONFIRMATION_PROMPT = "Type 'yes' and press Enter to start publishing this release: "
CANCELLED_MESSAGE = "Cancelled; nothing published."


@dataclass(frozen=True)
class ReleaseSummary:
    """Human-readable summary printed before prompting for production release confirmation."""

    project_name: str
    version: str
    commit_sha: str
    branch: str
    dirty: bool
    light_pdf: Path | None = None
    dark_pdf: Path | None = None
    html_dir: Path | None = None
    epub_path: Path | None = None
    epub_paths: tuple[Path, ...] = ()
    downloads_dir: Path | None = None
    confluence_enabled: bool = False
    confluence_server_url: str = ""
    confluence_space_key: str = ""
    confluence_parent_page: str = ""
    confluence_attachments: list[str] = field(default_factory=list)


def format_release_summary(summary: ReleaseSummary) -> str:
    """Format a multi-line production release summary including dirty-tree warnings."""
    lines = [
        "=== Doxtr Production Release Summary ===",
        f"Project:    {summary.project_name}",
        f"Version:    {summary.version}",
        f"Git Commit: {summary.commit_sha} (branch: {summary.branch})",
    ]
    if summary.dirty:
        lines.append("WARNING:    Workspace has uncommitted local changes (dirty tree)!")

    lines.append(f"Light PDF:  {summary.light_pdf if summary.light_pdf else '(skipped)'}")
    lines.append(f"Dark PDF:   {summary.dark_pdf if summary.dark_pdf else '(skipped)'}")
    lines.append(f"HTML Root:  {summary.html_dir if summary.html_dir else '(skipped)'}")
    if summary.epub_paths:
        for epub in summary.epub_paths:
            lines.append(f"EPUB:       {epub}")
    elif summary.epub_path is not None:
        lines.append(f"EPUB:       {summary.epub_path}")
    lines.append(f"Downloads:  {summary.downloads_dir if summary.downloads_dir else '(disabled)'}")

    if summary.confluence_enabled:
        attachments = ", ".join(summary.confluence_attachments) or "(none)"
        lines.extend(
            [
                f"Confluence: {summary.confluence_server_url or '(unset URL)'}",
                f"Space Key:  {summary.confluence_space_key or '(unset space)'}",
                f"Parent:     {summary.confluence_parent_page or '(root)'}",
                f"Attach PDF: {attachments}",
            ]
        )
    else:
        lines.append("Confluence: (disabled)")
    lines.append("========================================")
    return "\n".join(lines)


def confirm_release(
    summary: ReleaseSummary,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> bool:
    """Print *summary* and require exact literal ``'yes'`` + Enter to continue.

    Rejects empty input, ``'y'``, ``'Y'``, ``'YES'``, whitespace, ``'true'``,
    ``'no'``, and EOF with :class:`ConfirmationDeclinedError` (exit code 1).
    ``KeyboardInterrupt`` propagates directly (exit code 130).
    """
    output_fn(format_release_summary(summary))
    try:
        response = input_fn(CONFIRMATION_PROMPT)
    except EOFError as exc:
        output_fn(CANCELLED_MESSAGE)
        raise ConfirmationDeclinedError(CANCELLED_MESSAGE) from exc

    if response != "yes":
        output_fn(CANCELLED_MESSAGE)
        raise ConfirmationDeclinedError(CANCELLED_MESSAGE)
    return True
