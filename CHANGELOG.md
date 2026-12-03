# Changelog

All notable changes to `doxtr-cli` are documented in this file.

## [0.2.0] - 2026-12-02

### Added
- **`doxtr preview` Subcommand & Theme Pluggability (`preview.py`)**: Orchestrates multi-format theme preview generation (`--artifacts all|pdf|html|epub`) with `--theme-ext`, `--html-theme`, `--epub-theme`, auto-resolved `--theme-version` from package metadata, draft margin stamp verification (`pdftotext`), and optional busy-page PDF rasterization (`--pdf-pngs` via `pdftoppm`).
- **Pure-Python Headless Chromium CDP Capture (`screenshot.py`)**: Added zero-Node screenshot capture reusing `DoxtrPreviewServer`, dynamic Chromium discovery (`DOXTR_CHROMIUM_BIN`, `PATH`, Puppeteer/Playwright caches), and stdlib RFC 6455 WebSocket DevTools Protocol control for light & dark HTML and EPUB3 screenshots.
- **EPUB3 Support (`config.py`, `builders.py`, `server.py`, `cli.py`)**: Added `[epub]` configuration (`enabled`, `theme`, `filename`, `validate_xml`), `--skip-epub` flags on `release`/`test`, EPUB ZIP + XML well-formedness validation (`verify_epub_archive`), and `.xhtml`/`.xml` MIME handling in `DoxtrPreviewServer`.
- **Subprocess Environment Pluggability**: Extended `default_runner` and `invoke_runner` to pass environment overrides cleanly without breaking two-argument custom test runners.

### Fixed
- **Dark-Mode PDF Draft Watermarks**: Replaced unused `doxtr_watermark` defines in `run_test()` with `build_draft_defines()`, passing complete `doxtr_draft.*` keys including scheme-aware colors (`#64748B` on light PDFs, `#94A3B8` on dark PDFs) so watermarks remain crisp in dark mode.

## [0.1.0] - 2026-11-30

### Added
- **Core CLI, Config & Safety Gate**: Implemented `doxtr` CLI entry point (`info`, `release`, `test`, `serve`), `doxtr.toml` / `[tool.doxtr]` loader with `${ENV_VAR}` expansion, Git metadata collector (`git_meta.py`), and strict literal `yes` + Enter confirmation gate (`prompts.py`).
- **Builders & Release/Test Pipelines**: Implemented dual light/dark LaTeX PDF compilation, HTML builds with test banner & PDF watermark stamping, PDF download bundling with SHA-256 `artifacts.json` manifest generation, and isolated Confluence release vs test space export and REST attachment uploads (`builders.py`, `confluence.py`).
- **Nginx & Python Preview Server**: Implemented Reactor-compatible Nginx config generator (`default.template` substitution, IPv4/IPv6 probing, versioned locations, PDF `Content-Disposition` headers) and pure-Python multi-version HTTP server with `/versions.json`, `/?scheme=light|dark`, `--theme`, and `--watch` incremental rebuild support (`server.py`).
- **Testing & CI**: Added unit/integration test suite, end-to-end Docker `doxtr/reactor:0.1.9` test harness, and GitHub Actions workflows (`test.yml`, `test-harness.yml`, `publish.yml`).
