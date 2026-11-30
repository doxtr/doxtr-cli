"""Doxtr CLI package."""

from __future__ import annotations

from .builders import BuildReport, run_release, run_test
from .config import DoxtrConfig, load_config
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
from .prompts import ReleaseSummary, confirm_release
from .server import DoxtrPreviewServer

__version__ = "0.1.0"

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
    "GitMetadata",
    "MissingBinaryError",
    "ReleaseSummary",
    "collect_git_metadata",
    "confirm_release",
    "format_test_stamp",
    "load_config",
    "run_release",
    "run_test",
]
