"""Doxtr CLI package."""

from __future__ import annotations

from .builders import (
    BuildReport,
    build_draft_defines,
    bundle_downloads,
    clean_build_dir,
    resolve_slice_context,
    run_build,
    run_bundle,
    run_release,
    run_test,
)
from .config import DoxtrConfig, EpubConfig, PreviewConfig, SlicesConfig, VerifyConfig, load_config
from .errors import (
    EXIT_CONFIG_ERROR,
    EXIT_FAILURE,
    EXIT_INTERRUPTED,
    EXIT_OK,
    BuildError,
    ConfigError,
    ConfirmationDeclinedError,
    ConfluenceError,
    DoxtrError,
    MissingBinaryError,
)
from .git_meta import GitMetadata, collect_git_metadata, format_test_stamp
from .preview import PreviewReport, run_preview
from .prompts import ReleaseSummary, confirm_release
from .screenshot import capture_page_screenshots, discover_chromium
from .server import DoxtrPreviewServer
from .verify import VerifyReport, verify_build, verify_epub_archive

__version__ = "0.4.0"

__all__ = [
    "__version__",
    "BuildError",
    "BuildReport",
    "ConfigError",
    "ConfirmationDeclinedError",
    "ConfluenceError",
    "DoxtrConfig",
    "DoxtrError",
    "DoxtrPreviewServer",
    "EXIT_CONFIG_ERROR",
    "EXIT_FAILURE",
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EpubConfig",
    "GitMetadata",
    "MissingBinaryError",
    "PreviewConfig",
    "PreviewReport",
    "ReleaseSummary",
    "SlicesConfig",
    "VerifyConfig",
    "VerifyReport",
    "build_draft_defines",
    "bundle_downloads",
    "capture_page_screenshots",
    "clean_build_dir",
    "collect_git_metadata",
    "confirm_release",
    "discover_chromium",
    "format_test_stamp",
    "load_config",
    "resolve_slice_context",
    "run_build",
    "run_bundle",
    "run_preview",
    "run_release",
    "run_test",
    "verify_build",
    "verify_epub_archive",
]
