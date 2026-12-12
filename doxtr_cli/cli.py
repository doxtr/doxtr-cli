"""Click CLI entry point for the ``doxtr`` documentation tool."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click

from . import __version__
from .builders import (
    clean_build_dir,
    resolve_slice_context,
    run_build,
    run_bundle,
    run_release,
    run_test,
)
from .config import load_config
from .errors import EXIT_INTERRUPTED, ConfigError, DoxtrError
from .git_meta import collect_git_metadata, format_test_stamp, resolve_release_version
from .preview import run_preview
from .server import discover_versions, resolve_default_doc_root, serve_documentation
from .verify import verify_build


def _parse_defines(defines: tuple[str, ...]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in defines:
        if "=" not in item:
            raise ConfigError(f"Invalid -D/--define value '{item}': expected NAME=VALUE.")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ConfigError(f"Invalid -D/--define value '{item}': empty setting name.")
        parsed[key] = value
    return parsed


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
    """Doxtr command-line tool for building, releasing, testing, verifying, and serving Sphinx docs."""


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
    epub_variants = list(cfg.enabled_epub_variants())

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
            "html_nojekyll": cfg.html.nojekyll,
            "epub_enabled": cfg.epub.enabled,
            "epub_theme": cfg.epub.theme,
            "epub_variants": epub_variants,
            "epub_copy_to_html_downloads": cfg.epub.copy_to_html_downloads,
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
    click.echo(f"HTML Theme:    {cfg.html.theme} (nojekyll={cfg.html.nojekyll})")
    if cfg.epub.enabled:
        variants_label = ", ".join(epub_variants) if epub_variants else "none"
        click.echo(f"EPUB Theme:    {cfg.epub.theme or '(default)'} (variants: {variants_label})")


@cli.command()
@click.argument("targets", nargs=-1)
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
    "--builder",
    "builders",
    multiple=True,
    help="Additional Sphinx builder(s) to run (e.g. hugo, asciidoc, linkcheck).",
)
@click.option(
    "-D",
    "--define",
    "defines",
    multiple=True,
    help="Override Sphinx configuration value (NAME=VALUE).",
)
@click.option("--clean", is_flag=True, help="Remove the build directory before building.")
@click.option(
    "--verify",
    is_flag=True,
    help="Verify built HTML, bundled fonts, PDFs, EPUB XML, and downloads manifest.",
)
@click.option("--skip-html", is_flag=True, help="Skip building HTML output.")
@click.option("--skip-pdf", is_flag=True, help="Skip building light/dark PDFs.")
@click.option("--skip-epub", is_flag=True, help="Skip building EPUB3 outputs.")
@click.option("--skip-bundle", is_flag=True, help="Skip copying PDFs/EPUBs into HTML downloads.")
@click.option(
    "--nojekyll/--no-nojekyll",
    default=None,
    help="Override html.nojekyll marker file creation.",
)
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override build output directory.",
)
@click.option(
    "--slice",
    "slice_ref",
    default=None,
    help="Build a curated doxtr-slice profile (name under slices/ or path to .toml).",
)
@click.option("--dry-run", is_flag=True, help="Print planned build steps without executing.")
def build(
    targets: tuple[str, ...],
    config_path: Path | None,
    project_dir: Path | None,
    builders: tuple[str, ...],
    defines: tuple[str, ...],
    clean: bool,
    verify: bool,
    skip_html: bool,
    skip_pdf: bool,
    skip_epub: bool,
    skip_bundle: bool,
    nojekyll: bool | None,
    output_dir: Path | None,
    slice_ref: str | None,
    dry_run: bool,
) -> None:
    """Build site targets (default: all configured HTML, PDFs, EPUBs, and downloads bundle)."""
    cfg = load_config(
        project_dir=project_dir, config_path=config_path, allow_missing=config_path is None
    )
    parsed_defines = _parse_defines(defines)
    report = run_build(
        cfg,
        targets=targets,
        builders=builders,
        defines=parsed_defines,
        clean=clean,
        dry_run=dry_run,
        skip_pdf=skip_pdf,
        skip_html=skip_html,
        skip_epub=skip_epub,
        skip_bundle=skip_bundle,
        verify=verify,
        write_nojekyll=nojekyll,
        output_dir=output_dir,
        slice_ref=slice_ref,
        output_fn=click.echo,
    )
    if not dry_run:
        click.echo(
            f"Build completed for {cfg.project.name} "
            f"(html={'yes' if report.html_dir else 'no'}, "
            f"epubs={len(report.epub_paths)}, "
            f"bundled={len(report.bundled_artifacts)}, "
            f"verified={'yes' if report.verified else 'no'})."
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
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override build directory to remove.",
)
@click.option(
    "--slice",
    "slice_ref",
    default=None,
    help="Clean only the build directory for the named doxtr-slice profile.",
)
@click.option("--dry-run", is_flag=True, help="Print build directory without deleting it.")
def clean(
    config_path: Path | None,
    project_dir: Path | None,
    output_dir: Path | None,
    slice_ref: str | None,
    dry_run: bool,
) -> None:
    """Safely remove the resolved Sphinx build directory."""
    cfg = load_config(
        project_dir=project_dir, config_path=config_path, allow_missing=config_path is None
    )
    resolved_out = output_dir
    if slice_ref is not None and slice_ref.strip() and resolved_out is None:
        _, resolved_out, _, _ = resolve_slice_context(cfg, slice_ref)
    clean_build_dir(cfg, output_dir=resolved_out, dry_run=dry_run, output_fn=click.echo)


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
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override build output directory.",
)
@click.option(
    "--html-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override destination HTML directory.",
)
@click.option(
    "--mode",
    type=click.Choice(["build", "release", "test"]),
    default="build",
    show_default=True,
    help="Artifact source layout mode.",
)
@click.option(
    "--allow-missing",
    is_flag=True,
    help="Skip missing PDF/EPUB files instead of failing.",
)
@click.option(
    "--nojekyll/--no-nojekyll",
    default=None,
    help="Write or skip .nojekyll in the HTML directory.",
)
@click.option("--dry-run", is_flag=True, help="Print planned download bundle without copying.")
def bundle(
    config_path: Path | None,
    project_dir: Path | None,
    output_dir: Path | None,
    html_dir: Path | None,
    mode: str,
    allow_missing: bool,
    nojekyll: bool | None,
    dry_run: bool,
) -> None:
    """Bundle built PDF and EPUB3 artifacts into HTML downloads and generate ``artifacts.json``."""
    cfg = load_config(
        project_dir=project_dir, config_path=config_path, allow_missing=config_path is None
    )
    run_bundle(
        cfg,
        output_dir=output_dir,
        html_dir=html_dir,
        mode=mode,
        strict=not allow_missing,
        write_nojekyll=nojekyll,
        dry_run=dry_run,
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
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override build directory to verify.",
)
@click.option(
    "--html-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Override HTML directory to verify.",
)
@click.option(
    "--mode",
    type=click.Choice(["build", "release", "test"]),
    default="build",
    show_default=True,
    help="Build output layout mode.",
)
@click.option("--skip-html", is_flag=True, help="Skip HTML, .nojekyll, and web-font checks.")
@click.option("--skip-pdf", is_flag=True, help="Skip PDF verification checks.")
@click.option("--skip-epub", is_flag=True, help="Skip EPUB XML and font verification checks.")
@click.option(
    "--skip-downloads", is_flag=True, help="Skip artifacts.json and SHA-256 verification."
)
def verify(
    config_path: Path | None,
    project_dir: Path | None,
    output_dir: Path | None,
    html_dir: Path | None,
    mode: str,
    skip_html: bool,
    skip_pdf: bool,
    skip_epub: bool,
    skip_downloads: bool,
) -> None:
    """Verify built HTML, bundled fonts, PDFs, EPUB3 XML, and downloads manifest."""
    cfg = load_config(
        project_dir=project_dir, config_path=config_path, allow_missing=config_path is None
    )
    verify_build(
        cfg,
        build_root=output_dir,
        html_dir=html_dir,
        mode=mode,
        check_html=not skip_html,
        check_pdf=not skip_pdf,
        check_epub=not skip_epub,
        check_downloads=False if skip_downloads else None,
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
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print planned build/publish steps without confirmation or execution.",
)
@click.option(
    "--yes",
    is_flag=True,
    help="Skip interactive confirmation gate (for unattended CI pipelines).",
)
@click.option("--clean", is_flag=True, help="Remove the build directory before building.")
@click.option(
    "--verify",
    is_flag=True,
    help="Verify built outputs, bundled fonts, EPUB XML, and downloads manifest.",
)
@click.option(
    "-D",
    "--define",
    "defines",
    multiple=True,
    help="Override Sphinx configuration value (NAME=VALUE).",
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
    yes: bool,
    clean: bool,
    verify: bool,
    defines: tuple[str, ...],
    skip_pdf: bool,
    skip_html: bool,
    skip_epub: bool,
    skip_confluence: bool,
    output_dir: Path | None,
) -> None:
    """Run production release build & publish (requires literal 'yes' + Enter unless --yes)."""
    cfg = load_config(project_dir=project_dir, config_path=config_path)
    parsed_defines = _parse_defines(defines)
    report = run_release(
        cfg,
        dry_run=dry_run,
        yes=yes,
        clean=clean,
        verify=verify,
        defines=parsed_defines,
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
@click.option("--clean", is_flag=True, help="Remove the build directory before building.")
@click.option(
    "--verify",
    is_flag=True,
    help="Verify built staging outputs, bundled fonts, EPUB XML, and downloads manifest.",
)
@click.option(
    "-D",
    "--define",
    "defines",
    multiple=True,
    help="Override Sphinx configuration value (NAME=VALUE).",
)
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
    clean: bool,
    verify: bool,
    defines: tuple[str, ...],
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
    parsed_defines = _parse_defines(defines)
    wm = watermark_text if watermark_text is not None else ("TEST" if watermark else None)
    report = run_test(
        cfg,
        dry_run=dry_run,
        clean=clean,
        verify=verify,
        defines=parsed_defines,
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
    "--slice",
    "slice_ref",
    default=None,
    help="Serve the built HTML output of a doxtr-slice profile.",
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
    slice_ref: str | None,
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
    resolved_doc_dir = doc_dir
    if slice_ref is not None and slice_ref.strip() and resolved_doc_dir is None:
        _, slice_root, _, _ = resolve_slice_context(cfg, slice_ref)
        resolved_doc_dir = slice_root / "html"
    serve_documentation(
        cfg,
        doc_dir=resolved_doc_dir,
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
