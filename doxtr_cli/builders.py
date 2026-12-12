"""Build pipeline orchestration for ``doxtr build``, ``release``, ``test``, ``bundle``, and ``clean``."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from .config import ConfluenceTargetConfig, DoxtrConfig
from .confluence import (
    build_confluence_sphinx_cmd,
    upload_confluence_attachments,
)
from .errors import BuildError, ConfigError, MissingBinaryError
from .git_meta import (
    GitMetadata,
    collect_git_metadata,
    format_test_stamp,
    resolve_release_version,
    resolve_test_short_version,
)
from .prompts import ReleaseSummary, confirm_release, format_release_summary
from .verify import (
    sha256_file as sha256_file,
)
from .verify import (
    verify_build,
)
from .verify import (
    verify_epub_archive as verify_epub_archive,
)

VALID_BUILD_TARGETS: frozenset[str] = frozenset(
    {
        "all",
        "site",
        "html",
        "pdf",
        "pdf-light",
        "pdf-dark",
        "epub",
        "epub-auto",
        "epub-light",
        "epub-dark",
        "bundle",
    }
)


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
    """Structured outcome returned by ``run_build``, ``run_release``, and ``run_test``."""

    mode: str
    version: str
    stamp: str
    light_pdf: Path | None = None
    dark_pdf: Path | None = None
    html_dir: Path | None = None
    epub_path: Path | None = None
    epub_paths: dict[str, Path] = field(default_factory=dict)
    manifest_path: Path | None = None
    bundled_pdfs: list[Path] = field(default_factory=list)
    bundled_artifacts: list[Path] = field(default_factory=list)
    extra_builder_dirs: dict[str, Path] = field(default_factory=dict)
    confluence_dir: Path | None = None
    uploaded_attachments: list[str] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)
    dry_run: bool = False
    verified: bool = False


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
    """Build scheme-aware ``-D doxtr_draft.*`` overrides for ``doxtr-pdf-layout-core``."""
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


def clean_build_dir(
    config: DoxtrConfig,
    *,
    output_dir: Path | None = None,
    dry_run: bool = False,
    output_fn: Callable[[str], None] = print,
) -> Path:
    """Safely remove the resolved build directory before or between builds."""
    target = (output_dir.resolve() if output_dir is not None else config.build_path).resolve()
    project_root = config.project_root.resolve()
    source_path = config.source_path.resolve()

    if project_root.is_relative_to(target) or source_path.is_relative_to(target):
        raise ConfigError(
            f"Refusing to delete unsafe build directory '{target}': "
            "it overlaps with project root or source directory."
        )

    if dry_run:
        output_fn(f"[dry-run] Would remove build directory: {target}")
        return target

    if target.exists():
        output_fn(f"Cleaning build directory: {target}")
        shutil.rmtree(target)
    else:
        output_fn(f"Build directory already clean: {target}")
    return target


def bundle_downloads(
    html_dir: Path,
    downloads_subdir: str,
    artifacts: Sequence[tuple[str, Path]],
    *,
    project_name: str,
    mode: str,
    version: str,
    commit_sha: str,
    built_at: str,
    write_nojekyll: bool = True,
) -> tuple[list[Path], Path]:
    """Copy downloadable PDF/EPUB artifacts into HTML downloads and write ``artifacts.json``."""
    html_dir.mkdir(parents=True, exist_ok=True)
    if write_nojekyll:
        (html_dir / ".nojekyll").write_text("", encoding="utf-8")

    target_dir = html_dir / downloads_subdir if downloads_subdir else html_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    bundled: list[Path] = []
    manifest_files: list[dict[str, Any]] = []
    for variant, src_artifact in artifacts:
        if not src_artifact.is_file() or src_artifact.stat().st_size == 0:
            raise BuildError(
                f"Expected built artifact for '{variant}' not found or empty: {src_artifact}"
            )
        dest_artifact = target_dir / src_artifact.name
        if src_artifact.resolve() != dest_artifact.resolve():
            shutil.copy2(src_artifact, dest_artifact)
        bundled.append(dest_artifact)
        rel_path = dest_artifact.relative_to(html_dir).as_posix()
        manifest_files.append(
            {
                "variant": variant,
                "filename": dest_artifact.name,
                "path": rel_path,
                "size_bytes": dest_artifact.stat().st_size,
                "sha256": sha256_file(dest_artifact),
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
    return bundle_downloads(
        html_dir,
        downloads_subdir,
        pdfs,
        project_name=project_name,
        mode=mode,
        version=version,
        commit_sha=commit_sha,
        built_at=built_at,
        write_nojekyll=False,
    )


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


def resolve_slice_context(
    config: DoxtrConfig,
    slice_ref: str,
    *,
    output_dir: Path | None = None,
) -> tuple[DoxtrConfig, Path, Path | None, dict[str, str]]:
    """Resolve a ``doxtr-slice`` profile and adapt *config* & ``build_root``."""
    try:
        from doxtr_slice.config import discover_slice_config, load_slice_config
        from doxtr_slice.exceptions import SliceError
        from doxtr_slice.sphinx_ext.shim import conf_has_doxtr_slice
    except ImportError as exc:
        raise ConfigError(
            "doxtr-slice is required for --slice builds. Install it with: pip install doxtr-slice"
        ) from exc

    try:
        slice_path = discover_slice_config(
            slice_ref,
            config.project_root,
            slices_dir=config.slices.directory,
        )
        slice_cfg = load_slice_config(slice_path)
    except SliceError as exc:
        raise ConfigError(str(exc)) from exc

    slice_name = slice_cfg.slice.name
    latex_name = slice_cfg.output.latex_name or slice_name
    build_root = (
        output_dir.resolve()
        if output_dir is not None
        else (config.build_path / config.slices.build_subdir / slice_name).resolve()
    )

    adapted = replace(
        config,
        project=replace(
            config.project,
            name=slice_name,
            version=slice_cfg.slice.version or config.project.version,
            latex_name=latex_name,
        ),
        html=replace(
            config.html,
            theme=slice_cfg.output.html_theme or config.html.theme,
        ),
        pdf=replace(
            config.pdf,
            light_filename=f"{latex_name}-light.pdf",
            dark_filename=f"{latex_name}-dark.pdf",
        ),
        epub=replace(
            config.epub,
            theme=slice_cfg.output.epub_theme or config.epub.theme,
            filename=f"{latex_name}.epub",
            light_filename=f"{latex_name}-light.epub",
            dark_filename=f"{latex_name}-dark.epub",
        ),
        verify=replace(
            config.verify,
            required_html_pages=("index.html",),
        ),
    )

    conf_dir: Path | None = None
    if not conf_has_doxtr_slice(config.source_path / "conf.py"):
        conf_dir = (build_root / ".slice-conf").resolve()

    slice_defines = {"slice_config": str(slice_path.resolve())}
    return adapted, build_root, conf_dir, slice_defines


def _plan_pdf_steps(
    config: DoxtrConfig,
    *,
    scheme: str,
    build_root: Path,
    sphinx_bin: str,
    make_bin: str,
    extra_defines: Mapping[str, str],
    out_filename: str | None = None,
    conf_dir: Path | None = None,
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
    ]
    if conf_dir is not None:
        sphinx_cmd.extend(["-c", str(conf_dir)])
    sphinx_cmd.extend(
        [
            "-D",
            f"doxtr_color_scheme={scheme}",
            "-D",
            f"doxtr_dark_mode={dark_flag}",
        ]
    )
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
    conf_dir: Path | None = None,
) -> Path:
    latex_dir, default_pdf, sphinx_cmd, make_cmd = _plan_pdf_steps(
        config,
        scheme=scheme,
        build_root=build_root,
        sphinx_bin=sphinx_bin,
        make_bin=make_bin,
        extra_defines=extra_defines,
        conf_dir=conf_dir,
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
    conf_dir: Path | None = None,
) -> list[str]:
    cmd = [
        sphinx_bin,
        "-b",
        "html",
        "-d",
        str(doctrees_dir),
    ]
    if conf_dir is not None:
        cmd.extend(["-c", str(conf_dir)])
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


def _plan_epub_cmd(
    config: DoxtrConfig,
    *,
    epub_dir: Path,
    doctrees_dir: Path,
    sphinx_bin: str,
    extra_defines: Mapping[str, str],
    epub_theme: str | None = None,
    scheme: str = "auto",
    basename: str | None = None,
    conf_dir: Path | None = None,
) -> list[str]:
    if scheme not in {"auto", "light", "dark"}:
        raise ConfigError(f"Invalid EPUB scheme '{scheme}'. Expected 'auto', 'light', or 'dark'.")
    selected_theme = config.epub.theme if epub_theme is None else epub_theme
    dark_flag = "1" if scheme == "dark" else "0"
    merged_defines = dict(extra_defines)
    if basename and "epub_basename" not in merged_defines:
        merged_defines["epub_basename"] = basename

    cmd = [
        sphinx_bin,
        "-b",
        "epub",
        "-d",
        str(doctrees_dir),
    ]
    if conf_dir is not None:
        cmd.extend(["-c", str(conf_dir)])
    cmd.extend(
        [
            "-D",
            f"doxtr_color_scheme={scheme}",
            "-D",
            f"doxtr_dark_mode={dark_flag}",
        ]
    )
    if selected_theme:
        cmd.extend(["-D", f"epub_theme={selected_theme}"])
    for key, value in sorted(merged_defines.items()):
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
    scheme: str = "auto",
    basename: str | None = None,
    expected_filename: str | None = None,
    env: Mapping[str, str] | None = None,
    validate_xml: bool | None = None,
    required_entries: Sequence[str] = (),
    conf_dir: Path | None = None,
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
        scheme=scheme,
        basename=basename,
        conf_dir=conf_dir,
    )
    commands.append(epub_cmd)
    invoke_runner(runner, epub_cmd, config.project_root, env=env)

    expected_name = (
        expected_filename
        or (f"{basename}.epub" if basename else None)
        or config.epub.filename
        or f"{config.project.latex_name}.epub"
    )
    built_epub = _find_built_epub(epub_dir, expected_name)
    final_epub = target_epub if target_epub is not None else epub_dir / expected_name
    final_epub.parent.mkdir(parents=True, exist_ok=True)
    if built_epub.resolve() != final_epub.resolve():
        shutil.copy2(built_epub, final_epub)

    should_validate = config.epub.validate_xml if validate_xml is None else validate_xml
    if should_validate:
        verify_epub_archive(final_epub, required_entries=required_entries)
    return final_epub


def _plan_generic_sphinx_cmd(
    config: DoxtrConfig,
    *,
    builder: str,
    out_dir: Path,
    doctrees_dir: Path,
    sphinx_bin: str,
    extra_defines: Mapping[str, str],
    conf_dir: Path | None = None,
) -> list[str]:
    cmd = [
        sphinx_bin,
        "-b",
        builder,
        "-d",
        str(doctrees_dir),
    ]
    if conf_dir is not None:
        cmd.extend(["-c", str(conf_dir)])
    for key, value in sorted(extra_defines.items()):
        cmd.extend(["-D", f"{key}={value}"])
    cmd.extend([str(config.source_path), str(out_dir)])
    return cmd


def _resolve_pdf_variants(
    config: DoxtrConfig, *, skip_pdf: bool, pdf_variants: Sequence[str] | None
) -> tuple[str, ...]:
    if skip_pdf:
        return ()
    if pdf_variants is not None:
        return tuple(pdf_variants)
    selected: list[str] = []
    if config.pdf.light:
        selected.append("light")
    if config.pdf.dark:
        selected.append("dark")
    return tuple(selected)


def _resolve_epub_variants(
    config: DoxtrConfig, *, skip_epub: bool, epub_variants: Sequence[str] | None
) -> tuple[str, ...]:
    if skip_epub:
        return ()
    if epub_variants is not None:
        return tuple(epub_variants)
    return config.enabled_epub_variants()


def _collect_planned_pdfs(
    config: DoxtrConfig,
    build_root: Path,
    *,
    skip_pdf: bool,
    pdf_variants: Sequence[str] | None = None,
) -> tuple[Path | None, Path | None]:
    active = set(_resolve_pdf_variants(config, skip_pdf=skip_pdf, pdf_variants=pdf_variants))
    light_pdf = build_root / "latex" / config.pdf.light_filename if "light" in active else None
    dark_pdf = build_root / "latex" / config.pdf.dark_filename if "dark" in active else None
    return light_pdf, dark_pdf


def _collect_planned_epubs(
    config: DoxtrConfig,
    build_root: Path,
    *,
    mode: str,
    skip_epub: bool,
    epub_variants: Sequence[str] | None = None,
) -> dict[str, Path]:
    variants = _resolve_epub_variants(config, skip_epub=skip_epub, epub_variants=epub_variants)
    if not variants:
        return {}
    epub_dir = build_root / ("epub-test" if mode == "test" else "epub")
    return {variant: epub_dir / config.epub_variant_filename(variant) for variant in variants}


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
    extra_builder_defines: Mapping[str, str] | None = None,
    pdf_variants: Sequence[str] | None = None,
    epub_variants: Sequence[str] | None = None,
    extra_builders: Sequence[str] = (),
    clean: bool = False,
    verify: bool = False,
    dry_run: bool = False,
    skip_pdf: bool = False,
    skip_html: bool = False,
    skip_epub: bool = False,
    skip_bundle: bool = False,
    write_nojekyll: bool | None = None,
    runner: CommandRunner,
    output_fn: Callable[[str], None],
    which_fn: WhichFn,
    http_session: Any | None,
    conf_dir: Path | None = None,
) -> BuildReport:
    sphinx_bin = "sphinx-build" if dry_run else require_binary("sphinx-build", which_fn=which_fn)
    active_pdf_variants = _resolve_pdf_variants(
        config, skip_pdf=skip_pdf, pdf_variants=pdf_variants
    )
    active_epub_variants = _resolve_epub_variants(
        config, skip_epub=skip_epub, epub_variants=epub_variants
    )
    need_pdf = bool(active_pdf_variants)
    make_bin = "make" if dry_run or not need_pdf else require_binary("make", which_fn=which_fn)

    planned_light, planned_dark = _collect_planned_pdfs(
        config, build_root, skip_pdf=skip_pdf, pdf_variants=active_pdf_variants
    )
    planned_epubs = _collect_planned_epubs(
        config, build_root, mode=mode, skip_epub=skip_epub, epub_variants=active_epub_variants
    )
    first_planned_epub = next(iter(planned_epubs.values()), None)
    epub_extra_defines = epub_defines if epub_defines is not None else html_defines
    extra_defs = dict(extra_builder_defines or html_defines)
    resolved_nojekyll = config.html.nojekyll if write_nojekyll is None else write_nojekyll
    commands: list[list[str]] = []

    if clean:
        clean_build_dir(config, output_dir=build_root, dry_run=dry_run, output_fn=output_fn)

    if conf_dir is not None and not dry_run:
        from doxtr_slice.sphinx_ext.shim import create_conf_shim

        conf_dir = create_conf_shim(config.source_path, conf_dir)

    if dry_run:
        for scheme in active_pdf_variants:
            _, _, s_cmd, m_cmd = _plan_pdf_steps(
                config,
                scheme=scheme,
                build_root=build_root,
                sphinx_bin=sphinx_bin,
                make_bin=make_bin,
                extra_defines=_merge_pdf_defines(pdf_defines, scheme=scheme, draft_text=draft_text),
                conf_dir=conf_dir,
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
                    conf_dir=conf_dir,
                )
            )
        for variant, target_epub in planned_epubs.items():
            work_dir = (
                target_epub.parent
                if len(planned_epubs) == 1 and variant == "auto"
                else build_root / f"epub-{mode}-{variant}"
            )
            commands.append(
                _plan_epub_cmd(
                    config,
                    epub_dir=work_dir,
                    doctrees_dir=build_root / f"doctrees-epub-{mode}-{variant}",
                    sphinx_bin=sphinx_bin,
                    extra_defines=epub_extra_defines,
                    scheme=variant,
                    basename=target_epub.stem,
                    conf_dir=conf_dir,
                )
            )
        for builder in extra_builders:
            commands.append(
                _plan_generic_sphinx_cmd(
                    config,
                    builder=builder,
                    out_dir=build_root / builder,
                    doctrees_dir=build_root / f"doctrees-{builder}",
                    sphinx_bin=sphinx_bin,
                    extra_defines=extra_defs,
                    conf_dir=conf_dir,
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
            epub_path=first_planned_epub,
            epub_paths=planned_epubs,
            confluence_dir=build_root / f"confluence-{mode}" if confluence_enabled else None,
            commands=commands,
            dry_run=True,
        )

    built_pdfs: list[tuple[str, Path]] = []
    light_pdf: Path | None = None
    dark_pdf: Path | None = None

    for scheme in active_pdf_variants:
        output_fn(f"Building PDF ({scheme})...")
        built_pdf = _build_pdf_variant(
            config,
            scheme=scheme,
            build_root=build_root,
            sphinx_bin=sphinx_bin,
            make_bin=make_bin,
            extra_defines=_merge_pdf_defines(pdf_defines, scheme=scheme, draft_text=draft_text),
            runner=runner,
            commands=commands,
            conf_dir=conf_dir,
        )
        built_pdfs.append((scheme, built_pdf))
        if scheme == "light":
            light_pdf = built_pdf
        elif scheme == "dark":
            dark_pdf = built_pdf

    built_html_dir: Path | None = None
    if not skip_html:
        output_fn("Building HTML...")
        html_dir.mkdir(parents=True, exist_ok=True)
        html_cmd = _plan_html_cmd(
            config,
            html_dir=html_dir,
            doctrees_dir=build_root / f"doctrees-html-{mode}",
            sphinx_bin=sphinx_bin,
            extra_defines=html_defines,
            conf_dir=conf_dir,
        )
        commands.append(html_cmd)
        invoke_runner(runner, html_cmd, config.project_root)
        if resolved_nojekyll:
            (html_dir / ".nojekyll").write_text("", encoding="utf-8")
        built_html_dir = html_dir

    built_epubs: dict[str, Path] = {}
    for variant, target_epub in planned_epubs.items():
        output_fn(f"Building EPUB3 ({variant})...")
        work_dir = (
            target_epub.parent
            if len(planned_epubs) == 1 and variant == "auto"
            else build_root / f"epub-{mode}-{variant}"
        )
        doctrees_dir = (
            build_root / f"doctrees-epub-{mode}"
            if len(planned_epubs) == 1 and variant == "auto"
            else build_root / f"doctrees-epub-{mode}-{variant}"
        )
        built_epub = build_epub_artifact(
            config,
            epub_dir=work_dir,
            doctrees_dir=doctrees_dir,
            target_epub=target_epub,
            sphinx_bin=sphinx_bin,
            extra_defines=epub_extra_defines,
            scheme=variant,
            basename=target_epub.stem,
            expected_filename=target_epub.name,
            runner=runner,
            commands=commands,
            conf_dir=conf_dir,
        )
        built_epubs[variant] = built_epub

    bundled_artifacts: list[Path] = []
    bundled_pdfs: list[Path] = []
    manifest_path: Path | None = None
    if built_html_dir is not None and not skip_bundle:
        download_specs: list[tuple[str, Path]] = []
        if built_pdfs and config.pdf.copy_to_html_downloads:
            pdf_variant_prefix = len(built_epubs) > 0 and config.epub.copy_to_html_downloads
            for scheme, pdf_path in built_pdfs:
                label = f"pdf-{scheme}" if pdf_variant_prefix else scheme
                download_specs.append((label, pdf_path))
        if built_epubs and config.epub.copy_to_html_downloads:
            for variant, epub_file in built_epubs.items():
                download_specs.append((f"epub-{variant}", epub_file))
        if download_specs:
            output_fn(f"Bundling {len(download_specs)} download artifact(s)...")
            bundled_artifacts, manifest_path = bundle_downloads(
                built_html_dir,
                config.html.downloads_subdir,
                download_specs,
                project_name=config.project.name,
                mode=mode,
                version=version,
                commit_sha=meta.commit_sha,
                built_at=meta.utc_timestamp,
                write_nojekyll=resolved_nojekyll,
            )
            pdf_names = {p.name for _, p in built_pdfs}
            bundled_pdfs = [p for p in bundled_artifacts if p.name in pdf_names]

    extra_builder_dirs: dict[str, Path] = {}
    for builder in extra_builders:
        output_fn(f"Building Sphinx target '{builder}'...")
        out_dir = build_root / builder
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = _plan_generic_sphinx_cmd(
            config,
            builder=builder,
            out_dir=out_dir,
            doctrees_dir=build_root / f"doctrees-{builder}",
            sphinx_bin=sphinx_bin,
            extra_defines=extra_defs,
            conf_dir=conf_dir,
        )
        commands.append(cmd)
        invoke_runner(runner, cmd, config.project_root)
        extra_builder_dirs[builder] = out_dir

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

    verified = False
    if verify:
        verify_build(
            config,
            build_root=build_root,
            html_dir=built_html_dir,
            mode=mode,
            check_html=not skip_html,
            check_pdf=bool(built_pdfs),
            check_epub=bool(built_epubs),
            check_downloads=None if (built_html_dir is not None and not skip_bundle) else False,
            pdf_variants=active_pdf_variants,
            epub_variants=active_epub_variants,
            output_fn=output_fn,
        )
        verified = True

    return BuildReport(
        mode=mode,
        version=version,
        stamp=stamp,
        light_pdf=light_pdf,
        dark_pdf=dark_pdf,
        html_dir=built_html_dir,
        epub_path=next(iter(built_epubs.values()), None),
        epub_paths=built_epubs,
        manifest_path=manifest_path,
        bundled_pdfs=bundled_pdfs,
        bundled_artifacts=bundled_artifacts,
        extra_builder_dirs=extra_builder_dirs,
        confluence_dir=confluence_dir,
        uploaded_attachments=uploaded_attachments,
        commands=commands,
        dry_run=False,
        verified=verified,
    )


def run_bundle(
    config: DoxtrConfig,
    *,
    output_dir: Path | None = None,
    html_dir: Path | None = None,
    mode: str = "build",
    strict: bool = True,
    write_nojekyll: bool | None = None,
    dry_run: bool = False,
    output_fn: Callable[[str], None] = print,
) -> tuple[list[Path], Path | None]:
    """Bundle already-built PDF and EPUB artifacts into HTML downloads and write ``artifacts.json``."""
    meta = collect_git_metadata(config.project_root)
    version = resolve_release_version(meta, fallback=config.project.version)
    build_root = output_dir.resolve() if output_dir is not None else config.build_path
    default_html = "html-test" if mode == "test" else "html"
    resolved_html_dir = html_dir.resolve() if html_dir is not None else (build_root / default_html)
    resolved_nojekyll = config.html.nojekyll if write_nojekyll is None else write_nojekyll
    epub_dir = build_root / ("epub-test" if mode == "test" else "epub")

    candidates: list[tuple[str, Path]] = []
    if config.pdf.copy_to_html_downloads:
        if config.pdf.light:
            candidates.append(("pdf-light", build_root / "latex" / config.pdf.light_filename))
        if config.pdf.dark:
            candidates.append(("pdf-dark", build_root / "latex" / config.pdf.dark_filename))
    if config.epub.enabled and config.epub.copy_to_html_downloads:
        for variant in config.enabled_epub_variants():
            candidates.append((f"epub-{variant}", epub_dir / config.epub_variant_filename(variant)))

    selected: list[tuple[str, Path]] = []
    for label, src in candidates:
        if src.is_file() and src.stat().st_size > 0:
            selected.append((label, src))
        elif strict:
            raise BuildError(f"Expected built artifact for '{label}' not found or empty: {src}")

    if dry_run:
        output_fn(
            f"[dry-run] Would bundle {len(selected)} artifact(s) into "
            f"{resolved_html_dir / config.html.downloads_subdir}:"
        )
        for label, src in selected:
            output_fn(f"  - {label}: {src}")
        return [
            p for _, p in selected
        ], resolved_html_dir / config.html.downloads_subdir / "artifacts.json"

    bundled, manifest_path = bundle_downloads(
        resolved_html_dir,
        config.html.downloads_subdir,
        selected,
        project_name=config.project.name,
        mode=mode,
        version=version,
        commit_sha=meta.commit_sha,
        built_at=meta.utc_timestamp,
        write_nojekyll=resolved_nojekyll,
    )
    output_fn(f"Bundled {len(bundled)} artifact(s) into {manifest_path.parent}")
    return bundled, manifest_path


def _parse_build_targets(
    config: DoxtrConfig,
    *,
    targets: Sequence[str],
    builders: Sequence[str],
    skip_pdf: bool,
    skip_html: bool,
    skip_epub: bool,
    skip_bundle: bool,
) -> tuple[bool, tuple[str, ...], tuple[str, ...], bool, bool]:
    """Translate high-level target names into pipeline flags and variant tuples.

    Returns ``(bundle_only, pdf_variants, epub_variants, eff_skip_html, eff_skip_bundle)``.
    """
    cleaned_targets = [t.strip().lower() for t in targets if t.strip()]
    for t in cleaned_targets:
        if t not in VALID_BUILD_TARGETS:
            raise ConfigError(
                f"Unknown build target '{t}'. Valid targets: {', '.join(sorted(VALID_BUILD_TARGETS))}. "
                "Use '--builder <name>' for arbitrary Sphinx builders."
            )

    target_set = set(cleaned_targets)
    if target_set == {"bundle"} and not builders:
        return True, (), (), True, False

    full_site = (not target_set and not builders) or bool(target_set & {"all", "site"})
    if full_site:
        pdfs = _resolve_pdf_variants(config, skip_pdf=skip_pdf, pdf_variants=None)
        epubs = _resolve_epub_variants(config, skip_epub=skip_epub, epub_variants=None)
        return False, pdfs, epubs, skip_html, skip_bundle

    want_html = "html" in target_set and not skip_html
    pdf_list: list[str] = []
    if not skip_pdf:
        if "pdf" in target_set:
            configured = _resolve_pdf_variants(config, skip_pdf=False, pdf_variants=None)
            pdf_list.extend(configured or ("light", "dark"))
        if "pdf-light" in target_set and "light" not in pdf_list:
            pdf_list.append("light")
        if "pdf-dark" in target_set and "dark" not in pdf_list:
            pdf_list.append("dark")

    epub_list: list[str] = []
    if not skip_epub:
        if "epub" in target_set:
            configured_epubs = config.enabled_epub_variants()
            epub_list.extend(configured_epubs or ("auto",))
        for ev in ("auto", "light", "dark"):
            if f"epub-{ev}" in target_set and ev not in epub_list:
                epub_list.append(ev)

    eff_skip_bundle = skip_bundle or (want_html is False and "bundle" not in target_set)
    return False, tuple(pdf_list), tuple(epub_list), not want_html, eff_skip_bundle


def run_build(
    config: DoxtrConfig,
    *,
    targets: Sequence[str] = (),
    builders: Sequence[str] = (),
    defines: Mapping[str, str] | None = None,
    clean: bool = False,
    dry_run: bool = False,
    skip_pdf: bool = False,
    skip_html: bool = False,
    skip_epub: bool = False,
    skip_bundle: bool = False,
    verify: bool = False,
    write_nojekyll: bool | None = None,
    output_dir: Path | None = None,
    slice_ref: str | None = None,
    runner: CommandRunner = default_runner,
    output_fn: Callable[[str], None] = print,
    which_fn: WhichFn = shutil.which,
) -> BuildReport:
    """Execute non-interactive local or CI build pipeline without Confluence publishing."""
    conf_dir: Path | None = None
    slice_defines: dict[str, str] = {}
    if slice_ref is not None and slice_ref.strip():
        config, build_root, conf_dir, slice_defines = resolve_slice_context(
            config,
            slice_ref,
            output_dir=output_dir,
        )
    else:
        build_root = output_dir.resolve() if output_dir is not None else config.build_path

    meta = collect_git_metadata(config.project_root)
    version = resolve_release_version(meta, fallback=config.project.version)
    html_dir = build_root / "html"

    bundle_only, pdf_variants, epub_variants, eff_skip_html, eff_skip_bundle = _parse_build_targets(
        config,
        targets=targets,
        builders=builders,
        skip_pdf=skip_pdf,
        skip_html=skip_html,
        skip_epub=skip_epub,
        skip_bundle=skip_bundle,
    )

    if bundle_only:
        if clean:
            clean_build_dir(config, output_dir=build_root, dry_run=dry_run, output_fn=output_fn)
        bundled, manifest_path = run_bundle(
            config,
            output_dir=build_root,
            html_dir=html_dir,
            mode="build",
            strict=True,
            write_nojekyll=write_nojekyll,
            dry_run=dry_run,
            output_fn=output_fn,
        )
        verified = False
        if verify and not dry_run:
            verify_build(
                config,
                build_root=build_root,
                html_dir=html_dir,
                mode="build",
                output_fn=output_fn,
            )
            verified = True
        return BuildReport(
            mode="build",
            version=version,
            stamp=version,
            html_dir=html_dir,
            manifest_path=manifest_path,
            bundled_artifacts=bundled,
            dry_run=dry_run,
            verified=verified,
        )

    extra_defines = {**dict(defines or {}), **slice_defines}
    return _run_pipeline(
        config,
        mode="build",
        meta=meta,
        version=version,
        stamp=version,
        build_root=build_root,
        html_dir=html_dir,
        confluence_target=config.confluence.release,
        confluence_enabled=False,
        pdf_defines=extra_defines,
        html_defines=extra_defines,
        confluence_defines=extra_defines,
        epub_defines=extra_defines,
        extra_builder_defines=extra_defines,
        pdf_variants=pdf_variants,
        epub_variants=epub_variants,
        extra_builders=tuple(builders),
        clean=clean,
        verify=verify,
        dry_run=dry_run,
        skip_pdf=not pdf_variants,
        skip_html=eff_skip_html,
        skip_epub=not epub_variants,
        skip_bundle=eff_skip_bundle,
        write_nojekyll=write_nojekyll,
        runner=runner,
        output_fn=output_fn,
        which_fn=which_fn,
        http_session=None,
        conf_dir=conf_dir,
    )


def run_release(
    config: DoxtrConfig,
    *,
    dry_run: bool = False,
    yes: bool = False,
    clean: bool = False,
    verify: bool = False,
    defines: Mapping[str, str] | None = None,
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
    """Execute the ``doxtr release`` production build & publish pipeline."""
    meta = collect_git_metadata(config.project_root)
    version = resolve_release_version(meta, fallback=config.project.version)
    build_root = output_dir.resolve() if output_dir is not None else config.build_path
    html_dir = build_root / "html"
    confluence_target = config.confluence.release
    confluence_enabled = confluence_target.enabled and not skip_confluence

    planned_light, planned_dark = _collect_planned_pdfs(config, build_root, skip_pdf=skip_pdf)
    planned_epubs = _collect_planned_epubs(config, build_root, mode="release", skip_epub=skip_epub)
    first_epub = next(iter(planned_epubs.values()), None)
    attachment_names = [p.name for p in (planned_light, planned_dark) if p is not None]
    downloads_dir = (
        html_dir / config.html.downloads_subdir
        if not skip_html
        and (
            (config.pdf.copy_to_html_downloads and attachment_names)
            or (config.epub.copy_to_html_downloads and bool(planned_epubs))
        )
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
        epub_path=first_epub,
        epub_paths=tuple(planned_epubs.values()),
        downloads_dir=downloads_dir,
        confluence_enabled=confluence_enabled,
        confluence_server_url=confluence_target.server_url,
        confluence_space_key=confluence_target.space_key,
        confluence_parent_page=confluence_target.parent_page,
        confluence_attachments=attachment_names if confluence_target.attach_pdfs else [],
    )

    if dry_run:
        output_fn(
            (
                f"[dry-run] Release Summary for {summary.project_name} v{summary.version}\n"
                + ("WARNING: dirty workspace\n" if summary.dirty else "")
            ).rstrip()
        )
    elif yes:
        output_fn(format_release_summary(summary))
    else:
        confirm_release(summary, input_fn=input_fn, output_fn=output_fn)

    merged_defines = {"release": version, "version": version, **dict(defines or {})}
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
        pdf_defines=merged_defines,
        html_defines=merged_defines,
        confluence_defines=merged_defines,
        epub_defines=merged_defines,
        clean=clean,
        verify=verify,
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
    clean: bool = False,
    verify: bool = False,
    defines: Mapping[str, str] | None = None,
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
    extra = dict(defines or {})

    pdf_defines = {
        "release": detailed_stamp,
        "version": short_version,
        **extra,
    }

    html_defines = {
        "release": detailed_stamp,
        "version": short_version,
        "html_theme_options.announcement_banner": f"TEST VERSION ({detailed_stamp}) — For Review Only",
        **extra,
    }

    epub_defines = {
        "release": detailed_stamp,
        "version": short_version,
        **extra,
    }

    confluence_defines = {
        "release": detailed_stamp,
        "version": short_version,
        **extra,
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
        clean=clean,
        verify=verify,
        dry_run=dry_run,
        skip_pdf=skip_pdf,
        skip_html=skip_html,
        skip_epub=skip_epub,
        runner=runner,
        output_fn=output_fn,
        which_fn=which_fn,
        http_session=http_session,
    )
