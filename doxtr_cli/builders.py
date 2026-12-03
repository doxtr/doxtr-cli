"""Build pipeline orchestration for ``doxtr release``, ``doxtr test``, and shared builders."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from .config import ConfluenceTargetConfig, DoxtrConfig
from .confluence import build_confluence_sphinx_cmd, upload_confluence_attachments
from .errors import BuildError, MissingBinaryError
from .git_meta import (
    GitMetadata,
    collect_git_metadata,
    format_test_stamp,
    resolve_release_version,
    resolve_test_short_version,
)
from .prompts import ReleaseSummary, confirm_release


@dataclass(frozen=True)
class CommandResult:
    """Captured result from executing a build subprocess."""

    cmd: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""


CommandRunner = Callable[[list[str], Path], CommandResult]
WhichFn = Callable[[str], str | None]


@dataclass
class BuildReport:
    """Structured outcome returned by ``run_release`` and ``run_test``."""

    mode: str
    version: str
    stamp: str
    light_pdf: Path | None = None
    dark_pdf: Path | None = None
    html_dir: Path | None = None
    epub_path: Path | None = None
    manifest_path: Path | None = None
    bundled_pdfs: list[Path] = field(default_factory=list)
    confluence_dir: Path | None = None
    uploaded_attachments: list[str] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)
    dry_run: bool = False


_EPUB_XML_EXTENSIONS = (".xhtml", ".svg", ".opf", ".xml", ".ncx")


def default_runner(
    cmd: list[str], cwd: Path, *, env: Mapping[str, str] | None = None
) -> CommandResult:
    """Execute *cmd* in *cwd* and raise :class:`BuildError` on failure."""
    merged_env = None
    if env:
        merged_env = os.environ.copy()
        merged_env.update(env)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=merged_env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise BuildError(f"Failed executing command {' '.join(cmd)}: {exc}") from exc

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise BuildError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{detail}")
    return CommandResult(
        cmd=cmd, returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr
    )


def invoke_runner(
    runner: CommandRunner,
    cmd: list[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    """Call *runner* while passing *env* only if *runner* accepts an ``env`` keyword arg."""
    accepts_env = False
    if env:
        try:
            params = inspect.signature(runner).parameters
            accepts_env = "env" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (ValueError, TypeError):
            accepts_env = False
    if accepts_env:
        return cast(CommandResult, cast(Any, runner)(cmd, cwd, env=env))
    return runner(cmd, cwd)


def build_draft_defines(
    text: str,
    *,
    scheme: str,
    date_format: str = "%Y-%m-%d",
    timezone_name: str = "UTC",
    font_size: str = r"\large\bfseries\sffamily",
    color: str | None = None,
) -> dict[str, str]:
    """Build scheme-aware ``-D doxtr_draft.*`` overrides for ``doxtr-pdf-theme-core``."""
    resolved_color = color or ("#94A3B8" if scheme == "dark" else "#64748B")
    return {
        "doxtr_draft.text": text,
        "doxtr_draft.date_format": date_format,
        "doxtr_draft.timezone": timezone_name,
        "doxtr_draft.font_size": font_size,
        "doxtr_draft.color": resolved_color,
    }


def require_binary(name: str, *, which_fn: WhichFn = shutil.which) -> str:
    """Ensure external executable *name* exists on ``PATH`` or raise exit code 2."""
    found = which_fn(name)
    if not found:
        raise MissingBinaryError(f"Required executable '{name}' not found on PATH.")
    return found


def sha256_file(path: Path) -> str:
    """Return lowercase hexadecimal SHA-256 digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bundle_pdf_downloads(
    html_dir: Path,
    downloads_subdir: str,
    pdfs: list[tuple[str, Path]],
    *,
    project_name: str,
    mode: str,
    version: str,
    commit_sha: str,
    built_at: str,
) -> tuple[list[Path], Path]:
    """Copy PDF artifacts into *html_dir*/*downloads_subdir* and write ``artifacts.json``."""
    target_dir = html_dir / downloads_subdir if downloads_subdir else html_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    bundled: list[Path] = []
    manifest_files: list[dict[str, Any]] = []
    for variant, src_pdf in pdfs:
        if not src_pdf.is_file():
            raise BuildError(f"Expected built PDF for '{variant}' not found: {src_pdf}")
        dest_pdf = target_dir / src_pdf.name
        if src_pdf.resolve() != dest_pdf.resolve():
            shutil.copy2(src_pdf, dest_pdf)
        bundled.append(dest_pdf)
        rel_path = dest_pdf.relative_to(html_dir).as_posix()
        manifest_files.append(
            {
                "variant": variant,
                "filename": dest_pdf.name,
                "path": rel_path,
                "size_bytes": dest_pdf.stat().st_size,
                "sha256": sha256_file(dest_pdf),
            }
        )

    manifest_path = target_dir / "artifacts.json"
    manifest_payload = {
        "project": project_name,
        "mode": mode,
        "version": version,
        "commit_sha": commit_sha,
        "built_at": built_at,
        "files": manifest_files,
    }
    manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")
    return bundled, manifest_path


def _find_built_latex_pdf(latex_build_dir: Path, latex_name: str) -> Path:
    expected = latex_build_dir / f"{latex_name}.pdf"
    if expected.is_file():
        return expected
    candidates = sorted(latex_build_dir.glob("*.pdf"))
    if len(candidates) == 1:
        return candidates[0]
    raise BuildError(
        f"Expected PDF '{expected.name}' in {latex_build_dir}, found: {[c.name for c in candidates]}"
    )


def _plan_pdf_steps(
    config: DoxtrConfig,
    *,
    scheme: str,
    build_root: Path,
    sphinx_bin: str,
    make_bin: str,
    extra_defines: Mapping[str, str],
    out_filename: str | None = None,
) -> tuple[Path, Path, list[str], list[str]]:
    dark_flag = "1" if scheme == "dark" else "0"
    latex_dir = build_root / f"latex-{scheme}"
    doctrees_dir = build_root / f"doctrees-latex-{scheme}"
    resolved_name = out_filename or (
        config.pdf.dark_filename if scheme == "dark" else config.pdf.light_filename
    )
    final_pdf = build_root / "latex" / resolved_name

    sphinx_cmd = [
        sphinx_bin,
        "-b",
        "latex",
        "-d",
        str(doctrees_dir),
        "-D",
        f"doxtr_color_scheme={scheme}",
        "-D",
        f"doxtr_dark_mode={dark_flag}",
    ]
    for key, value in sorted(extra_defines.items()):
        sphinx_cmd.extend(["-D", f"{key}={value}"])
    sphinx_cmd.extend([str(config.source_path), str(latex_dir)])

    make_cmd = [
        make_bin,
        "-C",
        str(latex_dir),
        "all-pdf",
        "LATEXOPTS=-interaction=nonstopmode",
    ]
    return latex_dir, final_pdf, sphinx_cmd, make_cmd


def _build_pdf_variant(
    config: DoxtrConfig,
    *,
    scheme: str,
    build_root: Path,
    sphinx_bin: str,
    make_bin: str,
    extra_defines: Mapping[str, str],
    runner: CommandRunner,
    commands: list[list[str]],
    env: Mapping[str, str] | None = None,
    target_pdf: Path | None = None,
) -> Path:
    latex_dir, default_pdf, sphinx_cmd, make_cmd = _plan_pdf_steps(
        config,
        scheme=scheme,
        build_root=build_root,
        sphinx_bin=sphinx_bin,
        make_bin=make_bin,
        extra_defines=extra_defines,
    )
    final_pdf = target_pdf if target_pdf is not None else default_pdf
    latex_dir.mkdir(parents=True, exist_ok=True)
    final_pdf.parent.mkdir(parents=True, exist_ok=True)

    commands.append(sphinx_cmd)
    invoke_runner(runner, sphinx_cmd, config.project_root, env=env)

    commands.append(make_cmd)
    invoke_runner(runner, make_cmd, config.project_root, env=env)

    produced_pdf = _find_built_latex_pdf(latex_dir, config.project.latex_name)
    if produced_pdf.resolve() != final_pdf.resolve():
        shutil.copy2(produced_pdf, final_pdf)
    return final_pdf


def _plan_html_cmd(
    config: DoxtrConfig,
    *,
    html_dir: Path,
    doctrees_dir: Path,
    sphinx_bin: str,
    extra_defines: Mapping[str, str],
    html_theme: str | None = None,
) -> list[str]:
    cmd = [
        sphinx_bin,
        "-b",
        "html",
        "-d",
        str(doctrees_dir),
    ]
    selected_theme = config.html.theme if html_theme is None else html_theme
    if selected_theme:
        cmd.extend(["-D", f"html_theme={selected_theme}"])
    for key, value in sorted(extra_defines.items()):
        cmd.extend(["-D", f"{key}={value}"])
    cmd.extend([str(config.source_path), str(html_dir)])
    return cmd


def _find_built_epub(epub_build_dir: Path, expected_name: str) -> Path:
    stem_name = expected_name if expected_name.endswith(".epub") else f"{expected_name}.epub"
    expected = epub_build_dir / stem_name
    if expected.is_file():
        return expected
    candidates = sorted(epub_build_dir.glob("*.epub"))
    if len(candidates) == 1:
        return candidates[0]
    raise BuildError(
        f"Expected EPUB '{expected.name}' in {epub_build_dir}, found: {[c.name for c in candidates]}"
    )


def verify_epub_archive(epub_path: Path, *, required_entries: Sequence[str] = ()) -> int:
    """Validate ZIP structure, required entries, and XML well-formedness in an EPUB archive."""
    if not epub_path.is_file():
        raise BuildError(f"Expected EPUB archive not found: {epub_path}")
    validated = 0
    try:
        with zipfile.ZipFile(epub_path) as zf:
            names = zf.namelist()
            name_set = set(names)
            for req in required_entries:
                if req not in name_set:
                    raise BuildError(f"Expected entry '{req}' not found in {epub_path}")
            for name in names:
                if name.endswith(_EPUB_XML_EXTENSIONS):
                    try:
                        ET.fromstring(zf.read(name))
                    except ET.ParseError as exc:
                        raise BuildError(
                            f"Malformed XML in EPUB entry '{name}' ({epub_path}): {exc}"
                        ) from exc
                    validated += 1
    except (OSError, zipfile.BadZipFile) as exc:
        raise BuildError(f"Unable to read EPUB archive {epub_path}: {exc}") from exc
    return validated


def _plan_epub_cmd(
    config: DoxtrConfig,
    *,
    epub_dir: Path,
    doctrees_dir: Path,
    sphinx_bin: str,
    extra_defines: Mapping[str, str],
    epub_theme: str | None = None,
) -> list[str]:
    selected_theme = config.epub.theme if epub_theme is None else epub_theme
    cmd = [
        sphinx_bin,
        "-b",
        "epub",
        "-d",
        str(doctrees_dir),
        "-D",
        "doxtr_color_scheme=auto",
        "-D",
        "doxtr_dark_mode=0",
    ]
    if selected_theme:
        cmd.extend(["-D", f"epub_theme={selected_theme}"])
    for key, value in sorted(extra_defines.items()):
        cmd.extend(["-D", f"{key}={value}"])
    cmd.extend([str(config.source_path), str(epub_dir)])
    return cmd


def build_epub_artifact(
    config: DoxtrConfig,
    *,
    epub_dir: Path,
    doctrees_dir: Path,
    sphinx_bin: str,
    extra_defines: Mapping[str, str],
    runner: CommandRunner,
    commands: list[list[str]],
    target_epub: Path | None = None,
    epub_theme: str | None = None,
    env: Mapping[str, str] | None = None,
    validate_xml: bool | None = None,
    required_entries: Sequence[str] = (),
) -> Path:
    """Build EPUB3 output with Sphinx, optionally copy to *target_epub*, and validate XML."""
    epub_dir.mkdir(parents=True, exist_ok=True)
    epub_cmd = _plan_epub_cmd(
        config,
        epub_dir=epub_dir,
        doctrees_dir=doctrees_dir,
        sphinx_bin=sphinx_bin,
        extra_defines=extra_defines,
        epub_theme=epub_theme,
    )
    commands.append(epub_cmd)
    invoke_runner(runner, epub_cmd, config.project_root, env=env)

    expected_name = config.epub.filename or f"{config.project.latex_name}.epub"
    built_epub = _find_built_epub(epub_dir, expected_name)
    final_epub = target_epub if target_epub is not None else epub_dir / expected_name
    final_epub.parent.mkdir(parents=True, exist_ok=True)
    if built_epub.resolve() != final_epub.resolve():
        shutil.copy2(built_epub, final_epub)

    should_validate = config.epub.validate_xml if validate_xml is None else validate_xml
    if should_validate:
        verify_epub_archive(final_epub, required_entries=required_entries)
    return final_epub


def _collect_planned_pdfs(
    config: DoxtrConfig, build_root: Path, *, skip_pdf: bool
) -> tuple[Path | None, Path | None]:
    if skip_pdf:
        return None, None
    light_pdf = build_root / "latex" / config.pdf.light_filename if config.pdf.light else None
    dark_pdf = build_root / "latex" / config.pdf.dark_filename if config.pdf.dark else None
    return light_pdf, dark_pdf


def _collect_planned_epub(
    config: DoxtrConfig, build_root: Path, *, mode: str, skip_epub: bool
) -> Path | None:
    if skip_epub or not config.epub.enabled:
        return None
    epub_dir = build_root / ("epub" if mode == "release" else "epub-test")
    epub_name = config.epub.filename or f"{config.project.latex_name}.epub"
    if not epub_name.endswith(".epub"):
        epub_name = f"{epub_name}.epub"
    return epub_dir / epub_name


def _merge_pdf_defines(
    base: Mapping[str, str], *, scheme: str, draft_text: str | None
) -> dict[str, str]:
    merged = dict(base)
    if draft_text:
        merged.update(build_draft_defines(draft_text, scheme=scheme))
    return merged


def _run_pipeline(
    config: DoxtrConfig,
    *,
    mode: str,
    meta: GitMetadata,
    version: str,
    stamp: str,
    build_root: Path,
    html_dir: Path,
    confluence_target: ConfluenceTargetConfig,
    confluence_enabled: bool,
    pdf_defines: Mapping[str, str],
    html_defines: Mapping[str, str],
    confluence_defines: Mapping[str, str],
    draft_text: str | None = None,
    epub_defines: Mapping[str, str] | None = None,
    dry_run: bool,
    skip_pdf: bool,
    skip_html: bool,
    skip_epub: bool = False,
    runner: CommandRunner,
    output_fn: Callable[[str], None],
    which_fn: WhichFn,
    http_session: Any | None,
) -> BuildReport:
    sphinx_bin = "sphinx-build" if dry_run else require_binary("sphinx-build", which_fn=which_fn)
    need_pdf = not skip_pdf and (config.pdf.light or config.pdf.dark)
    make_bin = "make" if dry_run or not need_pdf else require_binary("make", which_fn=which_fn)

    planned_light, planned_dark = _collect_planned_pdfs(config, build_root, skip_pdf=skip_pdf)
    planned_epub = _collect_planned_epub(config, build_root, mode=mode, skip_epub=skip_epub)
    epub_enabled = planned_epub is not None
    epub_extra_defines = epub_defines if epub_defines is not None else html_defines
    commands: list[list[str]] = []

    if dry_run:
        if not skip_pdf and config.pdf.light:
            _, _, s_cmd, m_cmd = _plan_pdf_steps(
                config,
                scheme="light",
                build_root=build_root,
                sphinx_bin=sphinx_bin,
                make_bin=make_bin,
                extra_defines=_merge_pdf_defines(
                    pdf_defines, scheme="light", draft_text=draft_text
                ),
            )
            commands.extend([s_cmd, m_cmd])
        if not skip_pdf and config.pdf.dark:
            _, _, s_cmd, m_cmd = _plan_pdf_steps(
                config,
                scheme="dark",
                build_root=build_root,
                sphinx_bin=sphinx_bin,
                make_bin=make_bin,
                extra_defines=_merge_pdf_defines(pdf_defines, scheme="dark", draft_text=draft_text),
            )
            commands.extend([s_cmd, m_cmd])
        if not skip_html:
            commands.append(
                _plan_html_cmd(
                    config,
                    html_dir=html_dir,
                    doctrees_dir=build_root / f"doctrees-html-{mode}",
                    sphinx_bin=sphinx_bin,
                    extra_defines=html_defines,
                )
            )
        if planned_epub is not None:
            commands.append(
                _plan_epub_cmd(
                    config,
                    epub_dir=planned_epub.parent,
                    doctrees_dir=build_root / f"doctrees-epub-{mode}",
                    sphinx_bin=sphinx_bin,
                    extra_defines=epub_extra_defines,
                )
            )
        if confluence_enabled:
            commands.append(
                build_confluence_sphinx_cmd(
                    config.source_path,
                    build_root / f"confluence-{mode}",
                    build_root / f"doctrees-confluence-{mode}",
                    confluence_target,
                    extra_defines=confluence_defines,
                    sphinx_build=sphinx_bin,
                )
            )
        output_fn(f"[dry-run] Planned {len(commands)} step(s) for '{mode}' ({stamp}):")
        for idx, cmd in enumerate(commands, start=1):
            output_fn(f"  {idx}. {' '.join(cmd)}")
        return BuildReport(
            mode=mode,
            version=version,
            stamp=stamp,
            light_pdf=planned_light,
            dark_pdf=planned_dark,
            html_dir=None if skip_html else html_dir,
            epub_path=planned_epub,
            confluence_dir=build_root / f"confluence-{mode}" if confluence_enabled else None,
            commands=commands,
            dry_run=True,
        )

    built_pdfs: list[tuple[str, Path]] = []
    light_pdf: Path | None = None
    dark_pdf: Path | None = None

    if not skip_pdf and config.pdf.light:
        light_pdf = _build_pdf_variant(
            config,
            scheme="light",
            build_root=build_root,
            sphinx_bin=sphinx_bin,
            make_bin=make_bin,
            extra_defines=_merge_pdf_defines(pdf_defines, scheme="light", draft_text=draft_text),
            runner=runner,
            commands=commands,
        )
        built_pdfs.append(("light", light_pdf))

    if not skip_pdf and config.pdf.dark:
        dark_pdf = _build_pdf_variant(
            config,
            scheme="dark",
            build_root=build_root,
            sphinx_bin=sphinx_bin,
            make_bin=make_bin,
            extra_defines=_merge_pdf_defines(pdf_defines, scheme="dark", draft_text=draft_text),
            runner=runner,
            commands=commands,
        )
        built_pdfs.append(("dark", dark_pdf))

    built_html_dir: Path | None = None
    bundled_pdfs: list[Path] = []
    manifest_path: Path | None = None
    if not skip_html:
        html_dir.mkdir(parents=True, exist_ok=True)
        html_cmd = _plan_html_cmd(
            config,
            html_dir=html_dir,
            doctrees_dir=build_root / f"doctrees-html-{mode}",
            sphinx_bin=sphinx_bin,
            extra_defines=html_defines,
        )
        commands.append(html_cmd)
        invoke_runner(runner, html_cmd, config.project_root)
        built_html_dir = html_dir

        if built_pdfs and config.pdf.copy_to_html_downloads:
            bundled_pdfs, manifest_path = bundle_pdf_downloads(
                html_dir,
                config.html.downloads_subdir,
                built_pdfs,
                project_name=config.project.name,
                mode=mode,
                version=version,
                commit_sha=meta.commit_sha,
                built_at=meta.utc_timestamp,
            )

    built_epub_path: Path | None = None
    if epub_enabled and planned_epub is not None:
        built_epub_path = build_epub_artifact(
            config,
            epub_dir=planned_epub.parent,
            doctrees_dir=build_root / f"doctrees-epub-{mode}",
            target_epub=planned_epub,
            sphinx_bin=sphinx_bin,
            extra_defines=epub_extra_defines,
            runner=runner,
            commands=commands,
        )

    confluence_dir: Path | None = None
    uploaded_attachments: list[str] = []
    if confluence_enabled:
        confluence_dir = build_root / f"confluence-{mode}"
        confluence_dir.mkdir(parents=True, exist_ok=True)
        conf_cmd = build_confluence_sphinx_cmd(
            config.source_path,
            confluence_dir,
            build_root / f"doctrees-confluence-{mode}",
            confluence_target,
            extra_defines=confluence_defines,
            sphinx_build=sphinx_bin,
        )
        commands.append(conf_cmd)
        invoke_runner(runner, conf_cmd, config.project_root)

        if confluence_target.attach_pdfs and built_pdfs:
            uploaded = upload_confluence_attachments(
                confluence_target,
                [p for _, p in built_pdfs],
                session=http_session,
                default_page_title=config.project.name,
            )
            uploaded_attachments = [item["file"] for item in uploaded]

    return BuildReport(
        mode=mode,
        version=version,
        stamp=stamp,
        light_pdf=light_pdf,
        dark_pdf=dark_pdf,
        html_dir=built_html_dir,
        epub_path=built_epub_path,
        manifest_path=manifest_path,
        bundled_pdfs=bundled_pdfs,
        confluence_dir=confluence_dir,
        uploaded_attachments=uploaded_attachments,
        commands=commands,
        dry_run=False,
    )


def run_release(
    config: DoxtrConfig,
    *,
    dry_run: bool = False,
    skip_pdf: bool = False,
    skip_html: bool = False,
    skip_epub: bool = False,
    skip_confluence: bool = False,
    output_dir: Path | None = None,
    runner: CommandRunner = default_runner,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    which_fn: WhichFn = shutil.which,
    http_session: Any | None = None,
) -> BuildReport:
    """Execute the gated ``doxtr release`` production build & publish pipeline."""
    meta = collect_git_metadata(config.project_root)
    version = resolve_release_version(meta, fallback=config.project.version)
    build_root = output_dir.resolve() if output_dir is not None else config.build_path
    html_dir = build_root / "html"
    confluence_target = config.confluence.release
    confluence_enabled = confluence_target.enabled and not skip_confluence

    planned_light, planned_dark = _collect_planned_pdfs(config, build_root, skip_pdf=skip_pdf)
    planned_epub = _collect_planned_epub(config, build_root, mode="release", skip_epub=skip_epub)
    attachment_names = [p.name for p in (planned_light, planned_dark) if p is not None]
    downloads_dir = (
        html_dir / config.html.downloads_subdir
        if not skip_html and config.pdf.copy_to_html_downloads and attachment_names
        else None
    )

    summary = ReleaseSummary(
        project_name=config.project.name,
        version=version,
        commit_sha=meta.commit_sha,
        branch=meta.branch,
        dirty=meta.dirty,
        light_pdf=planned_light,
        dark_pdf=planned_dark,
        html_dir=None if skip_html else html_dir,
        epub_path=planned_epub,
        downloads_dir=downloads_dir,
        confluence_enabled=confluence_enabled,
        confluence_server_url=confluence_target.server_url,
        confluence_space_key=confluence_target.space_key,
        confluence_parent_page=confluence_target.parent_page,
        confluence_attachments=attachment_names if confluence_target.attach_pdfs else [],
    )

    if dry_run:
        output_fn(
            summary_text := (
                f"[dry-run] Release Summary for {summary.project_name} v{summary.version}\n"
                + ("WARNING: dirty workspace\n" if summary.dirty else "")
            ).rstrip()
        )
        _ = summary_text
    else:
        confirm_release(summary, input_fn=input_fn, output_fn=output_fn)

    defines = {"release": version, "version": version}
    return _run_pipeline(
        config,
        mode="release",
        meta=meta,
        version=version,
        stamp=version,
        build_root=build_root,
        html_dir=html_dir,
        confluence_target=confluence_target,
        confluence_enabled=confluence_enabled,
        pdf_defines=defines,
        html_defines=defines,
        confluence_defines=defines,
        epub_defines=defines,
        dry_run=dry_run,
        skip_pdf=skip_pdf,
        skip_html=skip_html,
        skip_epub=skip_epub,
        runner=runner,
        output_fn=output_fn,
        which_fn=which_fn,
        http_session=http_session,
    )


def run_test(
    config: DoxtrConfig,
    *,
    dry_run: bool = False,
    skip_pdf: bool = False,
    skip_html: bool = False,
    skip_epub: bool = False,
    skip_confluence: bool = False,
    enable_confluence: bool = False,
    watermark: str | None = None,
    output_dir: Path | None = None,
    runner: CommandRunner = default_runner,
    output_fn: Callable[[str], None] = print,
    which_fn: WhichFn = shutil.which,
    http_session: Any | None = None,
) -> BuildReport:
    """Execute the safe staging ``doxtr test`` workflow targeting ``[confluence.test]`` only."""
    meta = collect_git_metadata(config.project_root)
    base_version = resolve_release_version(meta, fallback=config.project.version)
    detailed_stamp = format_test_stamp(meta, base_version=base_version)
    short_version = resolve_test_short_version(meta)

    build_root = output_dir.resolve() if output_dir is not None else config.build_path
    html_dir = build_root / "html-test"
    confluence_target = config.confluence.test
    confluence_enabled = (enable_confluence or confluence_target.enabled) and not skip_confluence

    pdf_defines = {
        "release": detailed_stamp,
        "version": short_version,
    }

    html_defines = {
        "release": detailed_stamp,
        "version": short_version,
        "html_theme_options.announcement_banner": f"TEST VERSION ({detailed_stamp}) — For Review Only",
    }

    epub_defines = {
        "release": detailed_stamp,
        "version": short_version,
    }

    confluence_defines = {
        "release": detailed_stamp,
        "version": short_version,
    }

    return _run_pipeline(
        config,
        mode="test",
        meta=meta,
        version=short_version,
        stamp=detailed_stamp,
        build_root=build_root,
        html_dir=html_dir,
        confluence_target=confluence_target,
        confluence_enabled=confluence_enabled,
        pdf_defines=pdf_defines,
        html_defines=html_defines,
        confluence_defines=confluence_defines,
        draft_text=watermark,
        epub_defines=epub_defines,
        dry_run=dry_run,
        skip_pdf=skip_pdf,
        skip_html=skip_html,
        skip_epub=skip_epub,
        runner=runner,
        output_fn=output_fn,
        which_fn=which_fn,
        http_session=http_session,
    )
