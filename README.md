# doxtr-cli

Command-line tool (`doxtr`) for building, staging, publishing, and previewing Sphinx documentation projects in the Doxtr ecosystem.

## Commands

- `doxtr release`: Production build (light PDF, dark PDF, HTML site, bundled PDF download artifacts + SHA-256 `artifacts.json` manifest, and Confluence release publish + PDF attachments). Protected by a strict interactive confirmation gate requiring literal `yes` + Enter (or `--dry-run`).
- `doxtr test`: Staging build with rich Git metadata stamping (`<ver>+g<sha>.<branch>[-dirty] (<utc>)`), optional PDF watermark (`--watermark`), announcement-banner HTML output (`build/html-test`), bundled test PDF downloads, and isolated `[confluence.test]` targeting.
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
