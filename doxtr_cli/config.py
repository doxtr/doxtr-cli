"""Configuration loading and validation for ``doxtr.toml`` and ``pyproject.toml``."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_VALID_BACKENDS = {"auto", "nginx", "python"}
_VALID_SCHEMES = {"light", "dark"}


@dataclass(frozen=True)
class ProjectConfig:
    """Project source/build layout settings."""

    name: str = "doxtr-docs"
    version: str = "0.1.0"
    source_dir: str = "source"
    build_dir: str = "build"
    latex_name: str = "doxtr"


@dataclass(frozen=True)
class HtmlConfig:
    """HTML build & download bundling settings."""

    theme: str = "doxtr_atlas"
    downloads_subdir: str = "_static/downloads"
    nojekyll: bool = True


@dataclass(frozen=True)
class PdfConfig:
    """Light/dark LaTeX PDF build settings."""

    light: bool = True
    dark: bool = True
    light_filename: str = "doxtr-light.pdf"
    dark_filename: str = "doxtr-dark.pdf"
    copy_to_html_downloads: bool = True


@dataclass(frozen=True)
class EpubConfig:
    """EPUB3 build & XML validation settings."""

    enabled: bool = False
    theme: str = ""
    filename: str = ""
    auto: bool = True
    light: bool = False
    dark: bool = False
    light_filename: str = ""
    dark_filename: str = ""
    copy_to_html_downloads: bool = True
    validate_xml: bool = True


@dataclass(frozen=True)
class VerifyConfig:
    """Post-build verification checks for HTML, PDF, EPUB3, fonts, and downloads."""

    required_html_pages: tuple[str, ...] = ("index.html",)
    check_html_fonts: bool = True
    check_epub_xml: bool = True
    check_epub_fonts: bool = True
    check_downloads: bool = True
    min_html_font_urls: int = 0
    required_fonts: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreviewConfig:
    """Settings for ``doxtr preview`` artifact & screenshot capture."""

    page: str = "index"
    pdf_markers: tuple[str, ...] = ()
    html_viewport_width: int = 1440
    html_viewport_height: int = 1800
    epub_viewport_width: int = 820
    epub_viewport_height: int = 1180
    device_scale_factor: float = 2.0


@dataclass(frozen=True)
class ConfluenceTargetConfig:
    """Confluence target settings for either ``release`` or ``test``."""

    enabled: bool = False
    space_key: str = ""
    parent_page: str = ""
    server_url: str = ""
    attach_pdfs: bool = True
    page_title_prefix: str = ""
    root_page_title: str = ""
    token: str = ""
    username: str = ""
    password: str = ""


@dataclass(frozen=True)
class ConfluenceConfig:
    """Separated release and test Confluence targets."""

    release: ConfluenceTargetConfig = field(default_factory=ConfluenceTargetConfig)
    test: ConfluenceTargetConfig = field(
        default_factory=lambda: ConfluenceTargetConfig(page_title_prefix="[TEST] ")
    )


@dataclass(frozen=True)
class ServeConfig:
    """Settings for ``doxtr serve``."""

    default_backend: str = "auto"
    port: int = 8008
    host: str = "0.0.0.0"
    versions_dir: str = "build/versions"
    nginx_template: str = "/workspaces/docs/reactor/default.template"


@dataclass(frozen=True)
class SlicesConfig:
    """Settings for ``doxtr-slice`` profile discovery and build isolation."""

    directory: str = "slices"
    build_subdir: str = "slices"


@dataclass(frozen=True)
class DoxtrConfig:
    """Complete resolved configuration for a Doxtr documentation project."""

    project_root: Path
    config_path: Path | None = None
    project: ProjectConfig = field(default_factory=ProjectConfig)
    html: HtmlConfig = field(default_factory=HtmlConfig)
    pdf: PdfConfig = field(default_factory=PdfConfig)
    epub: EpubConfig = field(default_factory=EpubConfig)
    preview: PreviewConfig = field(default_factory=PreviewConfig)
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    confluence: ConfluenceConfig = field(default_factory=ConfluenceConfig)
    serve: ServeConfig = field(default_factory=ServeConfig)
    slices: SlicesConfig = field(default_factory=SlicesConfig)

    @property
    def source_path(self) -> Path:
        return (self.project_root / self.project.source_dir).resolve()

    @property
    def build_path(self) -> Path:
        return (self.project_root / self.project.build_dir).resolve()

    @property
    def versions_path(self) -> Path:
        return (self.project_root / self.serve.versions_dir).resolve()

    def epub_variant_filename(self, variant: str) -> str:
        """Resolve the final ``.epub`` filename for an ``auto``, ``light``, or ``dark`` variant."""
        if variant not in {"auto", "light", "dark"}:
            raise ConfigError(
                f"Invalid EPUB variant '{variant}'. Expected 'auto', 'light', or 'dark'."
            )
        base = self.epub.filename or f"{self.project.latex_name}.epub"
        if not base.endswith(".epub"):
            base = f"{base}.epub"
        if variant == "auto":
            return base
        stem = Path(base).stem
        explicit = self.epub.light_filename if variant == "light" else self.epub.dark_filename
        resolved = explicit or f"{stem}-{variant}.epub"
        if not resolved.endswith(".epub"):
            resolved = f"{resolved}.epub"
        return resolved

    def enabled_epub_variants(self) -> tuple[str, ...]:
        """Return enabled EPUB variants in canonical build order."""
        if not self.epub.enabled:
            return ()
        variants: list[str] = []
        if self.epub.auto:
            variants.append("auto")
        if self.epub.light:
            variants.append("light")
        if self.epub.dark:
            variants.append("dark")
        return tuple(variants)


def expand_env_vars(value: str, env: Mapping[str, str] | None = None) -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}`` references using *env*."""
    lookup = env if env is not None else os.environ

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        default = match.group(2)
        if name in lookup and lookup[name] != "":
            return lookup[name]
        return default if default is not None else lookup.get(name, "")

    return _ENV_PATTERN.sub(_replace, value)


def _as_table(raw: Any, section: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"Configuration section [{section}] must be a TOML table.")
    return raw


def _as_str(
    table: Mapping[str, Any],
    key: str,
    default: str,
    section: str,
    *,
    expand: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    val = table.get(key, default)
    if not isinstance(val, str):
        raise ConfigError(f"Configuration key '{section}.{key}' must be a string.")
    return expand_env_vars(val, env=env) if expand else val


def _as_bool(table: Mapping[str, Any], key: str, default: bool, section: str) -> bool:
    val = table.get(key, default)
    if not isinstance(val, bool):
        raise ConfigError(f"Configuration key '{section}.{key}' must be a boolean.")
    return val


def _as_int(table: Mapping[str, Any], key: str, default: int, section: str) -> int:
    val = table.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"Configuration key '{section}.{key}' must be an integer.")
    return val


def _as_float(table: Mapping[str, Any], key: str, default: float, section: str) -> float:
    val = table.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"Configuration key '{section}.{key}' must be a number.")
    return float(val)


def _as_str_tuple(
    table: Mapping[str, Any], key: str, default: tuple[str, ...], section: str
) -> tuple[str, ...]:
    if key not in table:
        return default
    val = table[key]
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ConfigError(f"Configuration key '{section}.{key}' must be a list of strings.")
    return tuple(val)


def _parse_confluence_target(
    raw: Mapping[str, Any],
    section: str,
    *,
    default_prefix: str = "",
    env: Mapping[str, str] | None = None,
) -> ConfluenceTargetConfig:
    return ConfluenceTargetConfig(
        enabled=_as_bool(raw, "enabled", False, section),
        space_key=_as_str(raw, "space_key", "", section, expand=True, env=env),
        parent_page=_as_str(raw, "parent_page", "", section, expand=True, env=env),
        server_url=_as_str(raw, "server_url", "", section, expand=True, env=env),
        attach_pdfs=_as_bool(raw, "attach_pdfs", True, section),
        page_title_prefix=_as_str(
            raw, "page_title_prefix", default_prefix, section, expand=True, env=env
        ),
        root_page_title=_as_str(raw, "root_page_title", "", section, expand=True, env=env),
        token=_as_str(raw, "token", "", section, expand=True, env=env),
        username=_as_str(raw, "username", "", section, expand=True, env=env),
        password=_as_str(raw, "password", "", section, expand=True, env=env),
    )


def _discover_config_file(root: Path, explicit: Path | None) -> tuple[Path | None, dict[str, Any]]:
    if explicit is not None:
        resolved = explicit if explicit.is_absolute() else (root / explicit)
        if not resolved.is_file():
            raise ConfigError(f"Configuration file not found: {resolved}")
        data = _read_toml_file(resolved)
        if resolved.name == "pyproject.toml":
            tool_section = _as_table(data.get("tool"), "tool")
            doxtr_section = _as_table(tool_section.get("doxtr"), "tool.doxtr")
            return resolved, doxtr_section
        return resolved, data

    doxtr_toml = root / "doxtr.toml"
    if doxtr_toml.is_file():
        return doxtr_toml, _read_toml_file(doxtr_toml)

    pyproject_toml = root / "pyproject.toml"
    if pyproject_toml.is_file():
        data = _read_toml_file(pyproject_toml)
        tool_section = _as_table(data.get("tool"), "tool")
        if "doxtr" in tool_section:
            return pyproject_toml, _as_table(tool_section.get("doxtr"), "tool.doxtr")

    return None, {}


def _read_toml_file(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            parsed = tomllib.load(fh)
    except OSError as exc:
        raise ConfigError(f"Unable to read configuration file {path}: {exc}") from exc
    except Exception as exc:
        raise ConfigError(f"Invalid TOML syntax in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"Configuration root in {path} must be a TOML table.")
    return parsed


def load_config(
    project_dir: Path | None = None,
    config_path: Path | None = None,
    *,
    allow_missing: bool = False,
    env: Mapping[str, str] | None = None,
) -> DoxtrConfig:
    """Load and validate configuration from ``doxtr.toml`` or ``[tool.doxtr]``."""
    base_dir = (project_dir or Path.cwd()).resolve()
    if not base_dir.exists() or not base_dir.is_dir():
        raise ConfigError(f"Project directory does not exist: {base_dir}")

    resolved_path, raw = _discover_config_file(base_dir, config_path)
    if resolved_path is None and not allow_missing:
        raise ConfigError(
            f"No doxtr.toml or [tool.doxtr] configuration found in {base_dir}. "
            "Pass --config to specify one explicitly."
        )

    project_root = (
        resolved_path.parent.resolve()
        if resolved_path is not None and project_dir is None
        else base_dir
    )

    project_tbl = _as_table(raw.get("project"), "project")
    html_tbl = _as_table(raw.get("html"), "html")
    pdf_tbl = _as_table(raw.get("pdf"), "pdf")
    epub_tbl = _as_table(raw.get("epub"), "epub")
    preview_tbl = _as_table(raw.get("preview"), "preview")
    verify_tbl = _as_table(raw.get("verify"), "verify")
    conf_tbl = _as_table(raw.get("confluence"), "confluence")
    conf_release_tbl = _as_table(conf_tbl.get("release"), "confluence.release")
    conf_test_tbl = _as_table(conf_tbl.get("test"), "confluence.test")
    serve_tbl = _as_table(raw.get("serve"), "serve")
    slices_tbl = _as_table(raw.get("slices"), "slices")

    project = ProjectConfig(
        name=_as_str(project_tbl, "name", base_dir.name or "doxtr-docs", "project"),
        version=_as_str(project_tbl, "version", "0.1.0", "project"),
        source_dir=_as_str(project_tbl, "source_dir", "source", "project"),
        build_dir=_as_str(project_tbl, "build_dir", "build", "project"),
        latex_name=_as_str(project_tbl, "latex_name", "doxtr", "project"),
    )

    html = HtmlConfig(
        theme=_as_str(html_tbl, "theme", "doxtr_atlas", "html"),
        downloads_subdir=_as_str(html_tbl, "downloads_subdir", "_static/downloads", "html").strip(
            "/"
        ),
        nojekyll=_as_bool(html_tbl, "nojekyll", True, "html"),
    )

    pdf = PdfConfig(
        light=_as_bool(pdf_tbl, "light", True, "pdf"),
        dark=_as_bool(pdf_tbl, "dark", True, "pdf"),
        light_filename=_as_str(pdf_tbl, "light_filename", "doxtr-light.pdf", "pdf"),
        dark_filename=_as_str(pdf_tbl, "dark_filename", "doxtr-dark.pdf", "pdf"),
        copy_to_html_downloads=_as_bool(pdf_tbl, "copy_to_html_downloads", True, "pdf"),
    )

    epub = EpubConfig(
        enabled=_as_bool(epub_tbl, "enabled", False, "epub"),
        theme=_as_str(epub_tbl, "theme", "", "epub"),
        filename=_as_str(epub_tbl, "filename", "", "epub"),
        auto=_as_bool(epub_tbl, "auto", True, "epub"),
        light=_as_bool(epub_tbl, "light", False, "epub"),
        dark=_as_bool(epub_tbl, "dark", False, "epub"),
        light_filename=_as_str(epub_tbl, "light_filename", "", "epub"),
        dark_filename=_as_str(epub_tbl, "dark_filename", "", "epub"),
        copy_to_html_downloads=_as_bool(epub_tbl, "copy_to_html_downloads", True, "epub"),
        validate_xml=_as_bool(epub_tbl, "validate_xml", True, "epub"),
    )

    html_vw = _as_int(preview_tbl, "html_viewport_width", 1440, "preview")
    html_vh = _as_int(preview_tbl, "html_viewport_height", 1800, "preview")
    epub_vw = _as_int(preview_tbl, "epub_viewport_width", 820, "preview")
    epub_vh = _as_int(preview_tbl, "epub_viewport_height", 1180, "preview")
    for dim_key, dim_val in (
        ("html_viewport_width", html_vw),
        ("html_viewport_height", html_vh),
        ("epub_viewport_width", epub_vw),
        ("epub_viewport_height", epub_vh),
    ):
        if dim_val <= 0:
            raise ConfigError(f"Invalid preview.{dim_key} {dim_val}. Expected a positive integer.")

    dpr = _as_float(preview_tbl, "device_scale_factor", 2.0, "preview")
    if dpr <= 0:
        raise ConfigError(f"Invalid preview.device_scale_factor {dpr}. Expected a positive number.")

    preview = PreviewConfig(
        page=_as_str(preview_tbl, "page", "index", "preview"),
        pdf_markers=_as_str_tuple(preview_tbl, "pdf_markers", (), "preview"),
        html_viewport_width=html_vw,
        html_viewport_height=html_vh,
        epub_viewport_width=epub_vw,
        epub_viewport_height=epub_vh,
        device_scale_factor=dpr,
    )

    min_html_font_urls = _as_int(verify_tbl, "min_html_font_urls", 0, "verify")
    if min_html_font_urls < 0:
        raise ConfigError(
            f"Invalid verify.min_html_font_urls {min_html_font_urls}. Expected a non-negative integer."
        )

    verify = VerifyConfig(
        required_html_pages=_as_str_tuple(
            verify_tbl, "required_html_pages", ("index.html",), "verify"
        ),
        check_html_fonts=_as_bool(verify_tbl, "check_html_fonts", True, "verify"),
        check_epub_xml=_as_bool(verify_tbl, "check_epub_xml", True, "verify"),
        check_epub_fonts=_as_bool(verify_tbl, "check_epub_fonts", True, "verify"),
        check_downloads=_as_bool(verify_tbl, "check_downloads", True, "verify"),
        min_html_font_urls=min_html_font_urls,
        required_fonts=_as_str_tuple(verify_tbl, "required_fonts", (), "verify"),
    )

    confluence = ConfluenceConfig(
        release=_parse_confluence_target(conf_release_tbl, "confluence.release", env=env),
        test=_parse_confluence_target(
            conf_test_tbl, "confluence.test", default_prefix="[TEST] ", env=env
        ),
    )

    backend = _as_str(serve_tbl, "default_backend", "auto", "serve")
    if backend not in _VALID_BACKENDS:
        raise ConfigError(
            f"Invalid serve.default_backend '{backend}'. Expected one of: {', '.join(sorted(_VALID_BACKENDS))}."
        )

    port = _as_int(serve_tbl, "port", 8008, "serve")
    if port < 1 or port > 65535:
        raise ConfigError(f"Invalid serve.port {port}. Expected 1..65535.")

    serve = ServeConfig(
        default_backend=backend,
        port=port,
        host=_as_str(serve_tbl, "host", "0.0.0.0", "serve"),
        versions_dir=_as_str(serve_tbl, "versions_dir", "build/versions", "serve"),
        nginx_template=_as_str(
            serve_tbl, "nginx_template", "/workspaces/docs/reactor/default.template", "serve"
        ),
    )

    slices = SlicesConfig(
        directory=_as_str(slices_tbl, "directory", "slices", "slices").strip("/") or "slices",
        build_subdir=_as_str(slices_tbl, "build_subdir", "slices", "slices").strip("/") or "slices",
    )

    return DoxtrConfig(
        project_root=project_root,
        config_path=resolved_path,
        project=project,
        html=html,
        pdf=pdf,
        epub=epub,
        preview=preview,
        verify=verify,
        confluence=confluence,
        serve=serve,
        slices=slices,
    )


def validate_scheme_name(scheme: str | None) -> str | None:
    """Validate optional color scheme override (``light`` or ``dark``)."""
    if scheme is None:
        return None
    if scheme not in _VALID_SCHEMES:
        raise ConfigError(f"Invalid color scheme '{scheme}'. Expected 'light' or 'dark'.")
    return scheme
