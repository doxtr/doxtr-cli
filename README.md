# doxtr-cli

Command-line tool (`doxtr`) for building, staging, publishing, and previewing Sphinx documentation projects in the Doxtr ecosystem.

## Commands

- `doxtr release`: Production build (light PDF, dark PDF, optional EPUB3, HTML site, bundled PDF download artifacts + SHA-256 `artifacts.json` manifest, and Confluence release publish + PDF attachments). Protected by a strict interactive confirmation gate requiring literal `yes` + Enter (or `--dry-run`).
- `doxtr test`: Staging build with rich Git metadata stamping (`<ver>+g<sha>.<branch>[-dirty] (<utc>)`), scheme-aware `doxtr_draft` PDF watermark (`--watermark`), announcement-banner HTML output (`build/html-test`), optional validated EPUB3 (`build/epub-test`), bundled test PDF downloads, and isolated `[confluence.test]` targeting.
- `doxtr preview`: Theme preview generator producing draft-stamped light/dark PDFs (with margin-stamp verification and optional busy-page PNG rasterization), XML-validated EPUB3, and light/dark HTML & EPUB viewport screenshots captured via `DoxtrPreviewServer` and headless Chromium CDP.
- `doxtr serve`: Serves built documentation or live theme previews via either Reactor's `nginx` (`default.template`) or a pure-Python multi-version `ThreadingHTTPServer` supporting `/versions.json`, `/?scheme=dark|light`, `--theme`, and `--watch` incremental rebuilds.
- `doxtr info`: Displays resolved `doxtr.toml` configuration and current Git metadata (supports `--json`).

## Installation

```bash
pip install doxtr-cli
# With optional live watch & Sphinx dependencies:
pip install "doxtr-cli[all]"
```

## Configuration (`doxtr.toml`)

```toml
[project]
name = "doxtr-docs"
source_dir = "source"
build_dir = "build"
latex_name = "doxtr"

[html]
theme = "doxtr_aubergine"
downloads_subdir = "_static/downloads"

[pdf]
light = true
dark = true
light_filename = "doxtr-light.pdf"
dark_filename = "doxtr-dark.pdf"
copy_to_html_downloads = true

[epub]
enabled = false
theme = ""
filename = "doxtr.epub"
validate_xml = true

[preview]
page = "index"
pdf_markers = []
html_viewport_width = 1440
html_viewport_height = 1800
epub_viewport_width = 820
epub_viewport_height = 1180
device_scale_factor = 2.0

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
default_backend = "auto"
port = 8008
host = "0.0.0.0"
versions_dir = "build/versions"
nginx_template = "/workspaces/docs/reactor/default.template"
```

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Build/export failure or interactive confirmation declined |
| `2` | Invalid configuration or missing required external binary |
| `130` | Interrupted by user (`Ctrl-C` / `SIGINT`) |
