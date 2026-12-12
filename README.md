# doxtr-cli

Unified command-line tool (`doxtr`) for building, cleaning, bundling, verifying, staging, releasing, previewing, and serving Sphinx documentation projects in the Doxtr ecosystem without requiring a custom `Makefile`.

## Commands

- `doxtr build [TARGETS...]`: Non-interactive site builder replacing Sphinx `Makefile` workflows. Supports full-site builds (`doxtr build`), single/multi targets (`html`, `pdf`, `pdf-light`, `pdf-dark`, `epub`, `epub-auto`, `epub-light`, `epub-dark`, `bundle`, `site`, `all`), arbitrary Sphinx builders (`--builder hugo --builder asciidoc`), `-D NAME=VALUE` overrides, `--slice <profile|path>` curated KB slice builds via `doxtr-slice`, `--clean`, and `--verify`.
- `doxtr clean`: Safely removes the resolved build directory (or only the isolated slice build directory with `--slice <profile|path>`; refuses to delete project root, ancestor directories, or source directory).
- `doxtr bundle`: Copies built PDFs and enabled EPUB3 variants into HTML downloads (`_static/downloads`), writes `.nojekyll`, and generates SHA-256 `artifacts.json`.
- `doxtr verify`: Verifies required HTML pages, `.nojekyll`, bundled `@font-face` fonts on disk and in CSS, PDF headers, EPUB3 XML & embedded fonts, and `artifacts.json` SHA-256 checksums.
- `doxtr release`: Production build (light PDF, dark PDF, enabled EPUB3 variants, HTML site, bundled download artifacts + SHA-256 `artifacts.json` manifest, and optional Confluence release publish + PDF attachments). Protected by an interactive confirmation gate requiring literal `yes` + Enter (or `--yes` for unattended CI, or `--dry-run`). Also supports `--clean`, `--verify`, and `-D`.
- `doxtr test`: Staging build with rich Git metadata stamping (`<ver>+g<sha>.<branch>[-dirty] (<utc>)`), scheme-aware `doxtr_draft` PDF watermark (`--watermark`), announcement-banner HTML output (`build/html-test`), enabled EPUB3 variants (`build/epub-test`), bundled download artifacts, and isolated `[confluence.test]` targeting. Also supports `--clean`, `--verify`, and `-D`.
- `doxtr preview`: Theme preview generator producing draft-stamped light/dark PDFs (with margin-stamp verification and optional busy-page PNG rasterization), XML-validated EPUB3, and light/dark HTML & EPUB viewport screenshots captured via `DoxtrPreviewServer` and headless Chromium CDP.
- `doxtr serve`: Serves built documentation (or a built slice's HTML output with `--slice <profile|path>`) or live theme previews via either Reactor's `nginx` (`default.template`) or a pure-Python multi-version `ThreadingHTTPServer` supporting `/versions.json`, `/?scheme=dark|light`, `--theme`, and `--watch` incremental rebuilds.
- `doxtr info`: Displays resolved `doxtr.toml` configuration and current Git metadata (supports `--json`, with container-safe `git -c safe.directory=*` and `GITHUB_SHA` CI fallback).

## Installation

```bash
pip install doxtr-cli
# With curated slicing support (doxtr build --slice):
pip install "doxtr-cli[slice]"
# With optional live watch, Sphinx & slicing dependencies:
pip install "doxtr-cli[all]"
```

## Configuration (`doxtr.toml`)

```toml
[project]
name = "doxtr-docs"
version = "0.3.0"
source_dir = "source"
build_dir = "build"
latex_name = "doxtr"

[html]
theme = "doxtr_atlas"
downloads_subdir = "_static/downloads"
nojekyll = true

[pdf]
light = true
dark = true
light_filename = "doxtr-light.pdf"
dark_filename = "doxtr-dark.pdf"
copy_to_html_downloads = true

[epub]
enabled = true
theme = "doxtr_epub_atlas"
filename = "doxtr.epub"
auto = true
light = true
dark = true
light_filename = "doxtr-light.epub"
dark_filename = "doxtr-dark.epub"
copy_to_html_downloads = true
validate_xml = true

[verify]
required_html_pages = ["index.html"]
check_html_fonts = true
check_epub_xml = true
check_epub_fonts = true
check_downloads = true
min_html_font_urls = 0
required_fonts = []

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

[slices]
directory = "slices"
build_subdir = "slices"
```

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Build/verification/export failure or interactive confirmation declined |
| `2` | Invalid configuration or missing required external binary |
| `130` | Interrupted by user (`Ctrl-C` / `SIGINT`) |
