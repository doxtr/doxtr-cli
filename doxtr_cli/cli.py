"""Click CLI entry point for the ``doxtr`` documentation tool."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click

from . import __version__
from .builders import run_release, run_test
from .config import load_config
from .errors import EXIT_INTERRUPTED, DoxtrError
from .git_meta import collect_git_metadata, format_test_stamp, resolve_release_version
from .preview import run_preview
from .server import discover_versions, resolve_default_doc_root, serve_documentation


class DoxtrGroup(click.Group):
    """Click command group mapping :class:`DoxtrError` and ``Ctrl-C`` to standardized exit codes."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except DoxtrError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(exc.exit_code)
        except KeyboardInterrupt:
            click.echo("Interrupted.", err=True)
            sys.exit(EXIT_INTERRUPTED)


@click.group(cls=DoxtrGroup)
@click.version_option(version=__version__, prog_name="doxtr")
def cli() -> None:
    """Doxtr command-line tool for releasing, testing, and serving Sphinx documentation."""


@cli.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to doxtr.toml.",
)
@click.option(
    "--project-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Documentation project root.",
)
@click.option("--json", "as_json", is_flag=True, help="Output project metadata and config as JSON.")
def info(config_path: Path | None, project_dir: Path | None, as_json: bool) -> None:
    """Show resolved project configuration and Git metadata."""
    cfg = load_config(
        project_dir=project_dir, config_path=config_path, allow_missing=config_path is None
    )
    meta = collect_git_metadata(cfg.project_root)
    version = resolve_release_version(meta, fallback=cfg.project.version)
    stamp = format_test_stamp(meta, base_version=version)
    default_doc = resolve_default_doc_root(cfg)
    versions = discover_versions(cfg.versions_path)

    payload = {
        "project": {
            "name": cfg.project.name,
            "version": version,
            "test_stamp": stamp,
            "root": str(cfg.project_root),
            "config_path": str(cfg.config_path) if cfg.config_path else None,
            "source_dir": str(cfg.source_path),
            "build_dir": str(cfg.build_path),
            "html_theme": cfg.html.theme,
            "epub_enabled": cfg.epub.enabled,
            "epub_theme": cfg.epub.theme,
            "preview_page": cfg.preview.page,
            "default_doc_root": str(default_doc),
            "versions": versions,
        },
        "git": {
            "commit_sha": meta.commit_sha,
            "short_sha": meta.short_sha,
            "branch": meta.branch,
            "tag": meta.tag,
            "dirty": meta.dirty,
            "utc_timestamp": meta.utc_timestamp,
        },
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return

    click.echo(f"Project:       {cfg.project.name}")
    click.echo(f"Config:        {cfg.config_path or '(defaults)'}")
    click.echo(f"Version:       {version}")
    click.echo(f"Test Stamp:    {stamp}")
    click.echo(f"Git Commit:    {meta.short_sha} ({meta.branch}, dirty={meta.dirty})")
    click.echo(f"Source Dir:    {cfg.source_path}")
    click.echo(f"Build Dir:     {cfg.build_path}")
    click.echo(f"HTML Theme:    {cfg.html.theme}")
    if cfg.epub.enabled:
        click.echo(f"EPUB Theme:    {cfg.epub.theme or '(default)'}")


@cli.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to doxtr.toml.",
)
@click.option(
    "--project-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Documentation project root.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print planned build/publish steps without confirmation or execution.",
)
@click.option("--skip-pdf", is_flag=True, help="Skip building light/dark PDFs.")
@click.option("--skip-html", is_flag=True, help="Skip building HTML output.")
@click.option("--skip-epub", is_flag=True, help="Skip building EPUB output.")
@click.option(
    "--skip-confluence", is_flag=True, help="Skip Confluence export and attachment upload."
)
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override build output directory.",
)
def release(
    config_path: Path | None,
    project_dir: Path | None,
    dry_run: bool,
    skip_pdf: bool,
    skip_html: bool,
    skip_epub: bool,
    skip_confluence: bool,
    output_dir: Path | None,
) -> None:
    """Run production release build & publish (requires literal 'yes' + Enter)."""
    cfg = load_config(project_dir=project_dir, config_path=config_path)
    report = run_release(
        cfg,
        dry_run=dry_run,
        skip_pdf=skip_pdf,
        skip_html=skip_html,
        skip_epub=skip_epub,
        skip_confluence=skip_confluence,
        output_dir=output_dir,
        input_fn=input,
        output_fn=click.echo,
    )
    if not dry_run:
        click.echo(f"Release completed for {cfg.project.name} v{report.version}.")


@cli.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to doxtr.toml.",
)
@click.option(
    "--project-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Documentation project root.",
)
@click.option("--dry-run", is_flag=True, help="Print planned test build steps without executing.")
@click.option("--skip-pdf", is_flag=True, help="Skip building light/dark test PDFs.")
@click.option("--skip-html", is_flag=True, help="Skip building HTML test site.")
@click.option("--skip-epub", is_flag=True, help="Skip building EPUB test archive.")
@click.option("--skip-confluence", is_flag=True, help="Skip Confluence test export.")
@click.option("--confluence", is_flag=True, help="Force enabling [confluence.test] export.")
@click.option("--watermark", is_flag=True, help="Apply default 'TEST' PDF watermark.")
@click.option("--watermark-text", default=None, help="Custom PDF watermark text.")
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override build output directory.",
)
def test(
    config_path: Path | None,
    project_dir: Path | None,
    dry_run: bool,
    skip_pdf: bool,
    skip_html: bool,
    skip_epub: bool,
    skip_confluence: bool,
    confluence: bool,
    watermark: bool,
    watermark_text: str | None,
    output_dir: Path | None,
) -> None:
    """Build stamped staging HTML/PDFs and optional [confluence.test] preview."""
    cfg = load_config(project_dir=project_dir, config_path=config_path)
    wm = watermark_text if watermark_text is not None else ("TEST" if watermark else None)
    report = run_test(
        cfg,
        dry_run=dry_run,
        skip_pdf=skip_pdf,
        skip_html=skip_html,
        skip_epub=skip_epub,
        skip_confluence=skip_confluence,
        enable_confluence=confluence,
        watermark=wm,
        output_dir=output_dir,
        output_fn=click.echo,
    )
    if not dry_run:
        click.echo(f"Test build completed: {report.stamp}")


@cli.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to doxtr.toml.",
)
@click.option(
    "--project-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Documentation project root.",
)
@click.option(
    "--dir",
    "doc_dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Built HTML directory to serve.",
)
@click.option(
    "--backend",
    type=click.Choice(["auto", "nginx", "python"]),
    default=None,
    help="Server backend.",
)
@click.option("--host", default=None, help="Bind host address.")
@click.option("--port", type=int, default=None, help="Listen port.")
@click.option(
    "--versions-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Directory holding multi-version HTML builds.",
)
@click.option(
    "--nginx-template",
    type=click.Path(path_type=Path),
    default=None,
    help="Nginx server config template.",
)
@click.option("--theme", default=None, help="Rebuild HTML preview into isolated cache using theme.")
@click.option(
    "--scheme",
    type=click.Choice(["light", "dark"]),
    default=None,
    help="Preview color scheme override.",
)
@click.option(
    "--watch",
    is_flag=True,
    help="Watch documentation sources and rebuild on edit (forces Python backend).",
)
def serve(
    config_path: Path | None,
    project_dir: Path | None,
    doc_dir: Path | None,
    backend: str | None,
    host: str | None,
    port: int | None,
    versions_dir: Path | None,
    nginx_template: Path | None,
    theme: str | None,
    scheme: str | None,
    watch: bool,
) -> None:
    """Serve built documentation using Nginx or multi-version Python preview server."""
    cfg = load_config(
        project_dir=project_dir, config_path=config_path, allow_missing=config_path is None
    )
    serve_documentation(
        cfg,
        doc_dir=doc_dir,
        backend=backend,
        host=host,
        port=port,
        versions_dir=versions_dir,
        nginx_template=nginx_template,
        theme=theme,
        scheme=scheme,
        watch=watch,
        output_fn=click.echo,
    )


@cli.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to doxtr.toml.",
)
@click.option(
    "--project-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Documentation project root.",
)
@click.option("--theme-ext", default=None, help="Comma-separated theme extension module(s).")
@click.option("--html-theme", default=None, help="Explicit Sphinx html_theme override.")
@click.option("--epub-theme", default=None, help="Explicit Sphinx epub_theme override.")
@click.option("--theme-name", default=None, help="Theme label for margin stamp & version lookup.")
@click.option("--theme-version", default=None, help="Theme version override for draft stamp.")
@click.option(
    "--artifacts",
    type=click.Choice(["all", "pdf", "html", "epub"]),
    default="all",
    show_default=True,
    help="Artifact set to generate.",
)
@click.option(
    "--out-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Output directory for preview artifacts (default: <build_dir>/previews).",
)
@click.option("--prefix", default=None, help="Output filename prefix.")
@click.option("--page", default=None, help="Page stem/path for HTML and EPUB screenshots.")
@click.option("--draft-text", default=None, help="Custom draft margin stamp template.")
@click.option("--no-draft", is_flag=True, help="Disable draft margin stamps on preview PDFs.")
@click.option("--pdf-pngs", is_flag=True, help="Rasterize dense preview PDF pages to PNG.")
@click.option(
    "--skip-screenshots",
    is_flag=True,
    help="Build HTML/EPUB outputs without capturing headless Chromium screenshots.",
)
@click.option(
    "--chromium",
    type=click.Path(path_type=Path),
    default=None,
    help="Explicit path to Chromium/Chrome executable.",
)
@click.option("--dry-run", is_flag=True, help="Print planned preview commands without executing.")
def preview(
    config_path: Path | None,
    project_dir: Path | None,
    theme_ext: str | None,
    html_theme: str | None,
    epub_theme: str | None,
    theme_name: str | None,
    theme_version: str | None,
    artifacts: str,
    out_dir: Path | None,
    prefix: str | None,
    page: str | None,
    draft_text: str | None,
    no_draft: bool,
    pdf_pngs: bool,
    skip_screenshots: bool,
    chromium: Path | str | None,
    dry_run: bool,
) -> None:
    """Generate theme preview PDFs, EPUBs, and light/dark screenshots."""
    cfg = load_config(
        project_dir=project_dir, config_path=config_path, allow_missing=config_path is None
    )
    report = run_preview(
        cfg,
        theme_ext=theme_ext,
        html_theme=html_theme,
        epub_theme=epub_theme,
        theme_name=theme_name,
        theme_version=theme_version,
        artifacts=artifacts,
        out_dir=out_dir,
        prefix=prefix,
        page=page,
        draft_text=draft_text,
        no_draft=no_draft,
        pdf_pngs=pdf_pngs,
        skip_screenshots=skip_screenshots,
        chromium=chromium,
        dry_run=dry_run,
        output_fn=click.echo,
    )
    if not dry_run:
        generated = [
            p
            for p in (
                report.light_pdf,
                report.dark_pdf,
                report.light_pdf_png,
                report.dark_pdf_png,
                report.html_light_png,
                report.html_dark_png,
                report.epub_path,
                report.epub_light_png,
                report.epub_dark_png,
            )
            if p is not None
        ]
        click.echo(
            f"Generated {len(generated)} preview artifact(s) for "
            f"{report.theme_name} v{report.theme_version} in {report.out_dir}:"
        )
        for item in generated:
            click.echo(f"  - {item.name}")


def main() -> None:
    """Console script entry point."""
    cli(prog_name="doxtr")
