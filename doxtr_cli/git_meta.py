"""Git metadata resolution and version stamp formatting for Doxtr builds."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class GitMetadata:
    """Resolved Git state for a documentation repository."""

    tag: str | None
    latest_tag: str | None
    commit_sha: str
    short_sha: str
    branch: str
    dirty: bool
    utc_timestamp: str


def _run_git(cwd: Path, args: list[str]) -> tuple[int, str]:
    git_bin = shutil.which("git")
    if not git_bin:
        return 127, ""
    try:
        proc = subprocess.run(
            [git_bin, "-c", "safe.directory=*", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return 1, ""
    return proc.returncode, proc.stdout.strip()


def _strip_v_prefix(tag: str) -> str:
    if len(tag) >= 2 and tag[0] in {"v", "V"} and tag[1].isdigit():
        return tag[1:]
    return tag


def collect_git_metadata(
    cwd: Path,
    *,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> GitMetadata:
    """Inspect *cwd* for current Git commit, tag, branch, dirty flag, and UTC timestamp."""
    current_time = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    utc_stamp = current_time.strftime("%Y-%m-%dT%H:%MZ")
    lookup = env if env is not None else os.environ
    env_sha = lookup.get("GITHUB_SHA", "").strip()
    env_branch = lookup.get("GITHUB_REF_NAME", "").strip()

    rc_top, _ = _run_git(cwd, ["rev-parse", "--is-inside-work-tree"])
    if rc_top != 0:
        return GitMetadata(
            tag=None,
            latest_tag=None,
            commit_sha=env_sha or "unknown",
            short_sha=env_sha[:7] if env_sha else "nogit",
            branch=env_branch or "unknown",
            dirty=False,
            utc_timestamp=utc_stamp,
        )

    rc_sha, commit_sha = _run_git(cwd, ["rev-parse", "HEAD"])
    if rc_sha != 0 or not commit_sha:
        commit_sha = env_sha or "unknown"

    rc_short, short_sha = _run_git(cwd, ["rev-parse", "--short=7", "HEAD"])
    if rc_short != 0 or not short_sha:
        short_sha = commit_sha[:7] if commit_sha != "unknown" else "unborn"

    rc_branch, branch = _run_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"])
    if rc_branch != 0 or not branch:
        branch = env_branch or "detached"

    rc_tag, exact_tag = _run_git(cwd, ["describe", "--tags", "--exact-match", "HEAD"])
    tag = exact_tag if rc_tag == 0 and exact_tag else None

    rc_latest, nearest_tag = _run_git(cwd, ["describe", "--tags", "--abbrev=0"])
    latest_tag = nearest_tag if rc_latest == 0 and nearest_tag else None

    rc_status, status_out = _run_git(cwd, ["status", "--porcelain"])
    dirty = bool(rc_status == 0 and status_out)

    return GitMetadata(
        tag=tag,
        latest_tag=latest_tag,
        commit_sha=commit_sha,
        short_sha=short_sha,
        branch=branch,
        dirty=dirty,
        utc_timestamp=utc_stamp,
    )


def resolve_release_version(meta: GitMetadata, fallback: str = "0.1.0") -> str:
    """Resolve the clean release version string from exact/nearest Git tag or fallback."""
    if meta.tag:
        return _strip_v_prefix(meta.tag)
    if meta.latest_tag:
        return _strip_v_prefix(meta.latest_tag)
    return fallback


def resolve_test_short_version(meta: GitMetadata) -> str:
    """Resolve short version identifier (tag if exact-matched, else short commit SHA)."""
    if meta.tag:
        return _strip_v_prefix(meta.tag)
    return meta.short_sha


def format_test_stamp(meta: GitMetadata, base_version: str | None = None) -> str:
    """Build a detailed staging stamp like ``0.1.0+g4a91f2c.main (2026-11-28T18:30Z)``."""
    base = base_version or resolve_release_version(meta)
    dirty_suffix = "-dirty" if meta.dirty else ""
    safe_branch = meta.branch.replace("/", "-")
    return f"{base}+g{meta.short_sha}.{safe_branch}{dirty_suffix} ({meta.utc_timestamp})"
