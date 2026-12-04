"""Tests for Git metadata inspection and version stamp formatting."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

from doxtr_cli.git_meta import (
    GitMetadata,
    collect_git_metadata,
    format_test_stamp,
    resolve_release_version,
    resolve_test_short_version,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_collect_git_metadata_tagged_clean_and_dirty(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.org")
    (repo / "README.rst").write_text("Docs\n====\n", encoding="utf-8")
    _git(repo, "add", "README.rst")
    _git(repo, "commit", "-m", "Initial")
    _git(repo, "tag", "v0.4.2")

    fixed_now = datetime(2026, 11, 28, 18, 30, tzinfo=timezone.utc)
    meta_clean = collect_git_metadata(repo, now=fixed_now)
    assert meta_clean.tag == "v0.4.2"
    assert meta_clean.branch == "main"
    assert meta_clean.dirty is False
    assert len(meta_clean.short_sha) == 7
    assert meta_clean.utc_timestamp == "2026-11-28T18:30Z"
    assert resolve_release_version(meta_clean) == "0.4.2"
    assert resolve_test_short_version(meta_clean) == "0.4.2"

    stamp_clean = format_test_stamp(meta_clean)
    assert stamp_clean == f"0.4.2+g{meta_clean.short_sha}.main (2026-11-28T18:30Z)"

    # Add an untagged commit and an uncommitted change -> dirty suffix
    (repo / "README.rst").write_text("Docs\n====\n\nNext commit\n", encoding="utf-8")
    _git(repo, "add", "README.rst")
    _git(repo, "commit", "-m", "Second")
    (repo / "untracked.txt").write_text("wip\n", encoding="utf-8")

    meta_dirty = collect_git_metadata(repo, now=fixed_now)
    assert meta_dirty.tag is None
    assert meta_dirty.latest_tag == "v0.4.2"
    assert meta_dirty.dirty is True
    assert resolve_test_short_version(meta_dirty) == meta_dirty.short_sha
    assert "-dirty (" in format_test_stamp(meta_dirty)


def test_collect_git_metadata_non_git_fallback(tmp_path: Path) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    meta = collect_git_metadata(
        non_git, now=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc), env={}
    )
    assert isinstance(meta, GitMetadata)
    assert meta.commit_sha == "unknown"
    assert meta.short_sha == "nogit"
    assert meta.dirty is False
    assert resolve_release_version(meta, fallback="0.9.0") == "0.9.0"

    ci_meta = collect_git_metadata(
        non_git,
        now=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
        env={"GITHUB_SHA": "abcdef1234567890abcdef", "GITHUB_REF_NAME": "main"},
    )
    assert ci_meta.commit_sha == "abcdef1234567890abcdef"
    assert ci_meta.short_sha == "abcdef1"
    assert ci_meta.branch == "main"
