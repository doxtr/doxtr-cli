"""Confluence Sphinx export command construction and REST attachment upload helpers."""

from __future__ import annotations

import mimetypes
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import requests

from .config import ConfluenceTargetConfig
from .errors import ConfigError, ConfluenceError


def resolve_confluence_token(target: ConfluenceTargetConfig) -> str:
    """Resolve bearer/personal access token from config or standard environment variables."""
    return (
        target.token
        or os.environ.get("DOXTR_CONFLUENCE_TOKEN", "")
        or os.environ.get("CONFLUENCE_PUBLISH_TOKEN", "")
    )


def build_confluence_sphinx_cmd(
    source_dir: Path,
    out_dir: Path,
    doctree_dir: Path,
    target: ConfluenceTargetConfig,
    *,
    extra_defines: Mapping[str, str] | None = None,
    sphinx_build: str = "sphinx-build",
) -> list[str]:
    """Construct the ``sphinx-build -b confluence`` command for *target*."""
    if not target.space_key:
        raise ConfigError("Confluence target is enabled but 'space_key' is empty.")
    if not target.server_url:
        raise ConfigError("Confluence target is enabled but 'server_url' is empty.")

    cmd = [
        sphinx_build,
        "-b",
        "confluence",
        "-d",
        str(doctree_dir),
        "-D",
        "confluence_publish=1",
        "-D",
        f"confluence_space_key={target.space_key}",
        "-D",
        f"confluence_server_url={target.server_url}",
    ]
    if target.parent_page:
        cmd.extend(["-D", f"confluence_parent_page={target.parent_page}"])
    if target.page_title_prefix:
        cmd.extend(["-D", f"confluence_publish_prefix={target.page_title_prefix}"])

    token = resolve_confluence_token(target)
    if token:
        cmd.extend(["-D", f"confluence_publish_token={token}"])
    elif target.username:
        cmd.extend(["-D", f"confluence_server_user={target.username}"])
        if target.password:
            cmd.extend(["-D", f"confluence_server_pass={target.password}"])

    if extra_defines:
        for key, value in sorted(extra_defines.items()):
            cmd.extend(["-D", f"{key}={value}"])

    cmd.extend([str(source_dir), str(out_dir)])
    return cmd


def _build_auth_headers_and_auth(
    target: ConfluenceTargetConfig,
) -> tuple[dict[str, str], tuple[str, str] | None]:
    headers = {"X-Atlassian-Token": "nocheck", "Accept": "application/json"}
    token = resolve_confluence_token(target)
    if token:
        headers["Authorization"] = f"Bearer {token}"
        return headers, None
    if target.username and target.password:
        return headers, (target.username, target.password)
    return headers, None


def upload_confluence_attachments(
    target: ConfluenceTargetConfig,
    files: Sequence[Path],
    *,
    session: Any | None = None,
    default_page_title: str = "",
    timeout: float = 30.0,
) -> list[dict[str, Any]]:
    """Attach PDF files to the target root documentation page via Confluence REST API."""
    if not files:
        return []
    if not target.server_url or not target.space_key:
        raise ConfigError("Confluence upload requires both 'server_url' and 'space_key'.")

    page_title = target.root_page_title or target.parent_page or default_page_title
    if (
        target.page_title_prefix
        and page_title
        and not page_title.startswith(target.page_title_prefix)
    ):
        page_title = f"{target.page_title_prefix}{page_title}"
    if not page_title:
        raise ConfigError("Confluence upload requires 'parent_page' or 'root_page_title'.")

    base_url = target.server_url.rstrip("/")
    api_base = base_url if base_url.endswith("/rest/api") else f"{base_url}/rest/api"
    headers, auth = _build_auth_headers_and_auth(target)
    client: Any = session if session is not None else requests.Session()

    try:
        lookup_resp = client.get(
            f"{api_base}/content",
            params={"spaceKey": target.space_key, "title": page_title},
            headers=headers,
            auth=auth,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise ConfluenceError(f"Failed querying Confluence page '{page_title}': {exc}") from exc

    if lookup_resp.status_code >= 400:
        raise ConfluenceError(
            f"Confluence page lookup returned HTTP {lookup_resp.status_code}: {lookup_resp.text}"
        )

    results = lookup_resp.json().get("results") or []
    if not results:
        raise ConfluenceError(
            f"Confluence page '{page_title}' not found in space '{target.space_key}'."
        )
    page_id = str(results[0]["id"])

    uploaded: list[dict[str, Any]] = []
    for file_path in files:
        if not file_path.is_file():
            raise ConfluenceError(f"Attachment file does not exist: {file_path}")
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/pdf"
        try:
            with file_path.open("rb") as fh:
                post_resp = client.post(
                    f"{api_base}/content/{page_id}/child/attachment",
                    files={"file": (file_path.name, fh, mime_type)},
                    headers=headers,
                    auth=auth,
                    timeout=timeout,
                )
        except requests.RequestException as exc:
            raise ConfluenceError(f"Failed uploading attachment '{file_path.name}': {exc}") from exc

        if post_resp.status_code >= 400:
            raise ConfluenceError(
                f"Confluence attachment upload failed ({post_resp.status_code}) for "
                f"'{file_path.name}': {post_resp.text}"
            )
        uploaded.append(
            {"file": file_path.name, "page_id": page_id, "status": post_resp.status_code}
        )

    return uploaded
