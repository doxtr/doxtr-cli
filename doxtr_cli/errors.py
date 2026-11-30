"""Custom exceptions and standardized exit codes for doxtr-cli."""

from __future__ import annotations

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG_ERROR = 2
EXIT_INTERRUPTED = 130


class DoxtrError(Exception):
    """Base exception carrying a standardized CLI process exit code."""

    exit_code: int = EXIT_FAILURE

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code


class ConfigError(DoxtrError):
    """Raised when configuration cannot be located, parsed, or validated."""

    exit_code: int = EXIT_CONFIG_ERROR


class MissingBinaryError(DoxtrError):
    """Raised when a required external binary (e.g. sphinx-build, make, nginx) is missing."""

    exit_code: int = EXIT_CONFIG_ERROR


class BuildError(DoxtrError):
    """Raised when a Sphinx, LaTeX, or packaging build step fails."""

    exit_code: int = EXIT_FAILURE


class ConfluenceError(DoxtrError):
    """Raised when Confluence export or attachment upload fails."""

    exit_code: int = EXIT_FAILURE


class ConfirmationDeclinedError(DoxtrError):
    """Raised when the interactive release confirmation gate is declined."""

    exit_code: int = EXIT_FAILURE
