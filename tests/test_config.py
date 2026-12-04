"""Tests for ``doxtr.toml`` and ``pyproject.toml`` configuration loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from doxtr_cli.config import expand_env_vars, load_config, validate_scheme_name
from doxtr_cli.errors import EXIT_CONFIG_ERROR, ConfigError


def test_load_doxtr_toml_and_env_expansion(tmp_path: Path) -> None:
    (tmp_path / "doxtr.toml").write_text(
        """
[project]
name = "doxtr-docs"
source_dir = "source"
build_dir = "build"
latex_name = "doxtr"

[html]
theme = "doxtr_aubergine"
downloads_subdir = "_static/downloads"
nojekyll = false

[pdf]
light = true
dark = true
light_filename = "doxtr-light.pdf"
dark_filename = "doxtr-dark.pdf"
copy_to_html_downloads = true

[epub]
enabled = true
theme = "doxtr_epub_aubergine"
filename = "doxtr.epub"
auto = true
light = true
dark = true
light_filename = "doxtr-light.epub"
dark_filename = "doxtr-dark.epub"
copy_to_html_downloads = true
validate_xml = true

[preview]
page = "showcase"
pdf_markers = ["Meridian Architecture Highlights", "Release Freeze Window"]
html_viewport_width = 1280
html_viewport_height = 1600
epub_viewport_width = 800
epub_viewport_height = 1100
device_scale_factor = 1.5

[verify]
required_html_pages = ["index.html", "guide/guide.html"]
check_html_fonts = true
check_epub_xml = true
check_epub_fonts = true
check_downloads = true
min_html_font_urls = 12
required_fonts = ["Ubuntu-Regular.ttf", "UbuntuMono-Regular.ttf"]

[confluence.release]
enabled = true
space_key = "DOCS"
parent_page = "Doxtr Documentation"
server_url = "${DOXTR_CONFLUENCE_URL}"
attach_pdfs = true

[confluence.test]
enabled = true
space_key = "DOCSTEST"
parent_page = "Sandbox Previews"
server_url = "${DOXTR_CONFLUENCE_URL}"
attach_pdfs = true
page_title_prefix = "[TEST] "

[serve]
default_backend = "python"
port = 8010
host = "127.0.0.1"
versions_dir = "build/versions"
nginx_template = "/workspaces/docs/reactor/default.template"
""",
        encoding="utf-8",
    )

    cfg = load_config(
        project_dir=tmp_path,
        env={"DOXTR_CONFLUENCE_URL": "https://wiki.example.org"},
    )
    assert cfg.project.name == "doxtr-docs"
    assert cfg.source_path == (tmp_path / "source").resolve()
    assert cfg.build_path == (tmp_path / "build").resolve()
    assert cfg.html.theme == "doxtr_aubergine"
    assert cfg.html.nojekyll is False
    assert cfg.pdf.light_filename == "doxtr-light.pdf"
    assert cfg.epub.enabled is True
    assert cfg.epub.theme == "doxtr_epub_aubergine"
    assert cfg.epub.filename == "doxtr.epub"
    assert cfg.epub.auto is True
    assert cfg.epub.light is True
    assert cfg.epub.dark is True
    assert cfg.epub.copy_to_html_downloads is True
    assert cfg.enabled_epub_variants() == ("auto", "light", "dark")
    assert cfg.epub_variant_filename("auto") == "doxtr.epub"
    assert cfg.epub_variant_filename("light") == "doxtr-light.epub"
    assert cfg.epub_variant_filename("dark") == "doxtr-dark.epub"
    assert cfg.epub.validate_xml is True
    assert cfg.verify.required_html_pages == ("index.html", "guide/guide.html")
    assert cfg.verify.min_html_font_urls == 12
    assert cfg.verify.required_fonts == ("Ubuntu-Regular.ttf", "UbuntuMono-Regular.ttf")
    assert cfg.preview.page == "showcase"
    assert cfg.preview.pdf_markers == ("Meridian Architecture Highlights", "Release Freeze Window")
    assert cfg.preview.html_viewport_width == 1280
    assert cfg.preview.device_scale_factor == 1.5
    assert cfg.confluence.release.enabled is True
    assert cfg.confluence.release.space_key == "DOCS"
    assert cfg.confluence.release.server_url == "https://wiki.example.org"
    assert cfg.confluence.test.space_key == "DOCSTEST"
    assert cfg.confluence.test.page_title_prefix == "[TEST] "
    assert cfg.serve.default_backend == "python"
    assert cfg.serve.port == 8010


def test_load_from_pyproject_tool_doxtr(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "example"
version = "0.1.0"

[tool.doxtr.project]
name = "from-pyproject"
source_dir = "docs/src"

[tool.doxtr.serve]
port = 9001
""",
        encoding="utf-8",
    )

    cfg = load_config(project_dir=tmp_path)
    assert cfg.config_path == (tmp_path / "pyproject.toml").resolve()
    assert cfg.project.name == "from-pyproject"
    assert cfg.source_path == (tmp_path / "docs/src").resolve()
    assert cfg.serve.port == 9001


def test_allow_missing_returns_defaults(tmp_path: Path) -> None:
    cfg = load_config(project_dir=tmp_path, allow_missing=True)
    assert cfg.config_path is None
    assert cfg.serve.port == 8008
    assert cfg.serve.default_backend == "auto"


@pytest.mark.parametrize(
    ("toml_body", "expected_msg"),
    [
        ("not = [valid", "Invalid TOML syntax"),
        ("[serve]\ndefault_backend = 'caddy'\n", "Invalid serve.default_backend"),
        ("[serve]\nport = 70000\n", "Invalid serve.port"),
        ("[pdf]\nlight = 'yes'\n", "must be a boolean"),
        ("[epub]\nenabled = 'yes'\n", "must be a boolean"),
        ("[preview]\npdf_markers = 'single'\n", "must be a list of strings"),
        ("[preview]\nhtml_viewport_width = 0\n", "Invalid preview.html_viewport_width"),
        ("[preview]\ndevice_scale_factor = -1\n", "Invalid preview.device_scale_factor"),
        ("[verify]\nmin_html_font_urls = -1\n", "Invalid verify.min_html_font_urls"),
        ("[verify]\nrequired_fonts = 'Ubuntu.ttf'\n", "must be a list of strings"),
        ("project = 'bad'\n", "must be a TOML table"),
    ],
)
def test_invalid_configs_raise_exit_2(tmp_path: Path, toml_body: str, expected_msg: str) -> None:
    (tmp_path / "doxtr.toml").write_text(toml_body, encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(project_dir=tmp_path)
    assert exc_info.value.exit_code == EXIT_CONFIG_ERROR
    assert expected_msg in str(exc_info.value)


def test_missing_explicit_config_or_missing_project(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc_missing:
        load_config(project_dir=tmp_path, config_path=tmp_path / "nope.toml")
    assert exc_missing.value.exit_code == EXIT_CONFIG_ERROR

    with pytest.raises(ConfigError):
        load_config(project_dir=tmp_path / "missing-dir")

    assert (
        expand_env_vars("https://${HOST:-unset}/${MISSING}/${OK}", env={"OK": "1"})
        == "https://unset//1"
    )
    assert validate_scheme_name("dark") == "dark"
    with pytest.raises(ConfigError):
        validate_scheme_name("sepia")
