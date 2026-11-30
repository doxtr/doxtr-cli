# Changelog

All notable changes to `doxtr-cli` are documented in this file.

## [0.1.0] - 2026-11-30

### Added
- **Core CLI, Config & Safety Gate**: Implemented `doxtr` CLI entry point (`info`, `release`, `test`, `serve`), `doxtr.toml` / `[tool.doxtr]` loader with `${ENV_VAR}` expansion, Git metadata collector (`git_meta.py`), and strict literal `yes` + Enter confirmation gate (`prompts.py`).
- **Builders & Release/Test Pipelines**: Implemented dual light/dark LaTeX PDF compilation, HTML builds with test banner & PDF watermark stamping, PDF download bundling with SHA-256 `artifacts.json` manifest generation, and isolated Confluence release vs test space export and REST attachment uploads (`builders.py`, `confluence.py`).
- **Nginx & Python Preview Server**: Implemented Reactor-compatible Nginx config generator (`default.template` substitution, IPv4/IPv6 probing, versioned locations, PDF `Content-Disposition` headers) and pure-Python multi-version HTTP server with `/versions.json`, `/?scheme=light|dark`, `--theme`, and `--watch` incremental rebuild support (`server.py`).
- **Testing & CI**: Added unit/integration test suite, end-to-end Docker `doxtr/reactor:0.1.9` test harness, and GitHub Actions workflows (`test.yml`, `test-harness.yml`, `publish.yml`).
