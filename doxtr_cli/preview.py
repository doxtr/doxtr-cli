"""Theme preview artifact orchestration for ``doxtr preview``."""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .builders import (
    CommandRunner,
    WhichFn,
    _build_pdf_variant,
    _plan_epub_cmd,
    _plan_html_cmd,
    _plan_pdf_steps,
    build_draft_defines,
    build_epub_artifact,
    default_runner,
    invoke_runner,
    require_binary,
)
from .config import DoxtrConfig
from .errors import BuildError
from .screenshot import capture_page_screenshots

PreviewArtifacts = Literal["all", "pdf", "html", "epub"]
ScreenshotFn = Callable[..., tuple[Path, Path]]
VerifyPdfFn = Callable[[Path, Sequence[str]], None]
RasterizePdfFn = Callable[[Path, Sequence[str], Path], Path]

_VALID_ARTIFACT_CHOICES: tuple[PreviewArtifacts, ...] = ("all", "pdf", "html", "epub")
_PLACEHOLDER_RE = re.compile(r"\{[^}]+\}")


@dataclass
class PreviewReport:
    """Structured outcome returned by :func:`run_preview`."""

    out_dir: Path
    prefix: str
    theme_name: str
    theme_version: str
    light_pdf: Path | None = None
    dark_pdf: Path | None = None
    light_pdf_png: Path | None = None
    dark_pdf_png: Path | None = None
    html_light_png: Path | None = None
    html_dark_png: Path | None = None
    epub_path: Path | None = None
    epub_light_png: Path | None = None
    epub_dark_png: Path | None = None
    commands: list[list[str]] = field(default_factory=list)
    dry_run: bool = False


def resolve_theme_version(
    theme_name: str,
    explicit_version: str | None,
    fallback: str,
    *,
    extra_candidates: Sequence[str] = (),
) -> str:
    """Resolve the active theme version via explicit flag, package metadata, or fallback."""
    if explicit_version is not None and explicit_version.strip():
        return explicit_version.strip()

    raw_candidates = [theme_name, *extra_candidates]
    candidates: list[str] = []
    for item in raw_candidates:
        cleaned = item.strip()
        if not cleaned:
            continue
        for variant in (cleaned, cleaned.replace("_", "-")):
            if variant not in candidates:
                candidates.append(variant)

    for dist_name in candidates:
        try:
            return importlib_metadata.version(dist_name)
        except importlib_metadata.PackageNotFoundError:
            continue
    return fallback


def _resolve_theme_label(
    config: DoxtrConfig,
    *,
    theme_name: str | None,
    theme_ext: str | None,
    html_theme: str | None,
    epub_theme: str | None,
) -> str:
    if theme_name and theme_name.strip():
        return theme_name.strip()
    if theme_ext and theme_ext.strip():
        first_ext = [part.strip() for part in theme_ext.split(",") if part.strip()]
        if first_ext:
            return first_ext[0]
    if html_theme and html_theme.strip():
        return html_theme.strip()
    if epub_theme and epub_theme.strip():
        return epub_theme.strip()
    if config.html.theme:
        return config.html.theme
    return config.project.name


def _normalize_preview_pages(raw_page: str) -> tuple[str, str]:
    cleaned = raw_page.strip() or "index"
    for ext in (".xhtml", ".html", ".rst", ".md"):
        if cleaned.endswith(ext):
            cleaned = cleaned[: -len(ext)]
            break
    cleaned = cleaned.strip("/") or "index"
    return f"{cleaned}.html", f"{cleaned}.xhtml"


def _expected_draft_tokens(
    draft_text: str | None, theme_name: str, theme_version: str
) -> tuple[str, ...]:
    if draft_text is None:
        return ("PREVIEW", f"{theme_name} v{theme_version}")
    tokens = [
        segment.strip(" \t\r\n—-:")
        for segment in _PLACEHOLDER_RE.split(draft_text)
        if segment.strip(" \t\r\n—-:")
    ]
    return tuple(tokens) if tokens else (draft_text,)


def verify_pdf_draft_margin(
    pdf_path: Path,
    expected_tokens: Sequence[str],
    *,
    which_fn: WhichFn = shutil.which,
) -> None:
    """Verify expected draft watermark tokens are present in the opening PDF pages."""
    if not expected_tokens:
        return
    pdftotext_bin = require_binary("pdftotext", which_fn=which_fn)
    proc = subprocess.run(
        [pdftotext_bin, "-f", "1", "-l", "3", str(pdf_path), "-"],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise BuildError(f"pdftotext failed on {pdf_path}: {proc.stderr.strip()}")
    extracted = proc.stdout
    missing = [token for token in expected_tokens if token not in extracted]
    if missing:
        raise BuildError(
            f"Expected draft margin token(s) {missing!r} not found in {pdf_path}. "
            f"Extracted:\n{extracted[:400]}"
        )


def find_pdf_preview_page(
    pdf_path: Path,
    markers: Sequence[str],
    *,
    default_page: int = 6,
    which_fn: WhichFn = shutil.which,
) -> int:
    """Locate the first dense body PDF page matching *markers* (excluding TOC dot leaders)."""
    pdfinfo_bin = require_binary("pdfinfo", which_fn=which_fn)
    pdftotext_bin = require_binary("pdftotext", which_fn=which_fn)

    info_proc = subprocess.run(
        [pdfinfo_bin, str(pdf_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if info_proc.returncode != 0:
        raise BuildError(f"pdfinfo failed on {pdf_path}: {info_proc.stderr.strip()}")

    pages = 1
    for line in info_proc.stdout.splitlines():
        if line.startswith("Pages:"):
            pages = int(line.split(":", 1)[1].strip())
            break

    if markers:
        page_texts: dict[int, str] = {}
        for marker in markers:
            for page_num in range(1, pages + 1):
                if page_num not in page_texts:
                    txt_proc = subprocess.run(
                        [
                            pdftotext_bin,
                            "-f",
                            str(page_num),
                            "-l",
                            str(page_num),
                            str(pdf_path),
                            "-",
                        ],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    if txt_proc.returncode != 0:
                        raise BuildError(
                            f"pdftotext failed on page {page_num} of {pdf_path}: {txt_proc.stderr.strip()}"
                        )
                    page_texts[page_num] = txt_proc.stdout
                txt = page_texts[page_num]
                if marker in txt and ". . . ." not in txt:
                    return page_num

    return min(default_page, pages)


def rasterize_pdf_page(
    pdf_path: Path,
    page: int,
    out_png: Path,
    *,
    dpi: int = 150,
    which_fn: WhichFn = shutil.which,
) -> Path:
    """Render 1-indexed PDF *page* to a single PNG file via ``pdftoppm``."""
    pdftoppm_bin = require_binary("pdftoppm", which_fn=which_fn)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="doxtr-pdfpng-") as tmp_str:
        prefix_path = Path(tmp_str) / "page"
        proc = subprocess.run(
            [
                pdftoppm_bin,
                "-png",
                "-r",
                str(dpi),
                "-f",
                str(page),
                "-l",
                str(page),
                "-singlefile",
                str(pdf_path),
                str(prefix_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise BuildError(f"pdftoppm failed on {pdf_path}: {proc.stderr.strip()}")
        produced = Path(f"{prefix_path}.png")
        if not produced.is_file():
            raise BuildError(f"Expected PNG output missing after pdftoppm: {produced}")
        shutil.copy2(produced, out_png)
    return out_png.resolve()


def _find_and_rasterize_pdf(
    pdf_path: Path,
    markers: Sequence[str],
    out_png: Path,
    *,
    which_fn: WhichFn = shutil.which,
) -> Path:
    page_num = find_pdf_preview_page(pdf_path, markers, which_fn=which_fn)
    return rasterize_pdf_page(pdf_path, page_num, out_png, which_fn=which_fn)


def run_preview(
    config: DoxtrConfig,
    *,
    theme_ext: str | None = None,
    html_theme: str | None = None,
    epub_theme: str | None = None,
    theme_name: str | None = None,
    theme_version: str | None = None,
    artifacts: str = "all",
    out_dir: Path | None = None,
    prefix: str | None = None,
    page: str | None = None,
    draft_text: str | None = None,
    no_draft: bool = False,
    pdf_pngs: bool = False,
    skip_screenshots: bool = False,
    chromium: Path | str | None = None,
    dry_run: bool = False,
    runner: CommandRunner = default_runner,
    which_fn: WhichFn = shutil.which,
    output_fn: Callable[[str], None] = print,
    screenshot_fn: ScreenshotFn | None = None,
    verify_pdf_fn: VerifyPdfFn | None = None,
    rasterize_pdf_fn: RasterizePdfFn | None = None,
) -> PreviewReport:
    """Build theme preview artifacts (light/dark PDFs, HTML & EPUB screenshots)."""
    if artifacts not in _VALID_ARTIFACT_CHOICES:
        raise BuildError(
            f"Invalid --artifacts value '{artifacts}'. Expected one of: {', '.join(_VALID_ARTIFACT_CHOICES)}."
        )

    resolved_theme_name = _resolve_theme_label(
        config,
        theme_name=theme_name,
        theme_ext=theme_ext,
        html_theme=html_theme,
        epub_theme=epub_theme,
    )
    ext_items = [part.strip() for part in (theme_ext or "").split(",") if part.strip()]
    resolved_theme_version = resolve_theme_version(
        resolved_theme_name,
        theme_version,
        config.project.version,
        extra_candidates=(*ext_items, html_theme or "", epub_theme or ""),
    )

    resolved_out_dir = (
        out_dir.resolve() if out_dir is not None else (config.build_path / "previews").resolve()
    )
    slug = re.sub(r"[^a-z0-9._-]+", "-", resolved_theme_name.lower()).strip("-") or "theme"
    resolved_prefix = (
        prefix.strip() if prefix and prefix.strip() else f"{config.project.latex_name}-{slug}"
    )
    html_page, epub_page = _normalize_preview_pages(
        page if page is not None else config.preview.page
    )

    want_pdf = artifacts in {"all", "pdf"}
    want_html = artifacts in {"all", "html"}
    want_epub = artifacts in {"all", "epub"}

    resolved_html_theme = (
        html_theme if html_theme is not None else ("" if ext_items else config.html.theme)
    )
    resolved_epub_theme = (
        epub_theme if epub_theme is not None else ("" if ext_items else config.epub.theme)
    )

    base_env: dict[str, str] = {}
    if theme_ext is not None:
        base_env["DOXTR_THEME_EXT"] = theme_ext
        base_env["DOXAMPLES_THEME_EXT"] = theme_ext
    if html_theme is not None:
        base_env["DOXTR_HTML_THEME"] = html_theme
        base_env["DOXAMPLES_HTML_THEME"] = html_theme
    if epub_theme is not None:
        base_env["DOXTR_EPUB_THEME"] = epub_theme
        base_env["DOXAMPLES_EPUB_THEME"] = epub_theme

    effective_draft_text = (
        None
        if no_draft
        else (draft_text or f"PREVIEW — {{date}} — {resolved_theme_name} v{resolved_theme_version}")
    )
    draft_tokens = _expected_draft_tokens(draft_text, resolved_theme_name, resolved_theme_version)

    planned_light_pdf = resolved_out_dir / f"{resolved_prefix}-light.pdf" if want_pdf else None
    planned_dark_pdf = resolved_out_dir / f"{resolved_prefix}-dark.pdf" if want_pdf else None
    want_pdf_pngs = want_pdf and (pdf_pngs or artifacts == "pdf")
    planned_light_pdf_png = (
        resolved_out_dir / f"{resolved_prefix}-light.png" if want_pdf_pngs else None
    )
    planned_dark_pdf_png = (
        resolved_out_dir / f"{resolved_prefix}-dark.png" if want_pdf_pngs else None
    )

    html_suffix = "-html" if artifacts == "all" else ""
    epub_suffix = "-epub" if artifacts == "all" else ""
    planned_html_light = (
        resolved_out_dir / f"{resolved_prefix}{html_suffix}-light.png"
        if want_html and not skip_screenshots
        else None
    )
    planned_html_dark = (
        resolved_out_dir / f"{resolved_prefix}{html_suffix}-dark.png"
        if want_html and not skip_screenshots
        else None
    )
    planned_epub = resolved_out_dir / f"{resolved_prefix}.epub" if want_epub else None
    planned_epub_light = (
        resolved_out_dir / f"{resolved_prefix}{epub_suffix}-light.png"
        if want_epub and not skip_screenshots
        else None
    )
    planned_epub_dark = (
        resolved_out_dir / f"{resolved_prefix}{epub_suffix}-dark.png"
        if want_epub and not skip_screenshots
        else None
    )

    sphinx_bin = "sphinx-build" if dry_run else require_binary("sphinx-build", which_fn=which_fn)
    make_bin = "make" if dry_run or not want_pdf else require_binary("make", which_fn=which_fn)
    commands: list[list[str]] = []

    if dry_run:
        preview_tmp = config.build_path / "preview-tmp"
        if want_pdf:
            for scheme in ("light", "dark"):
                defines = (
                    build_draft_defines(effective_draft_text, scheme=scheme)
                    if effective_draft_text
                    else {}
                )
                _, _, s_cmd, m_cmd = _plan_pdf_steps(
                    config,
                    scheme=scheme,
                    build_root=preview_tmp,
                    sphinx_bin=sphinx_bin,
                    make_bin=make_bin,
                    extra_defines=defines,
                )
                commands.extend([s_cmd, m_cmd])
        if want_html:
            commands.append(
                _plan_html_cmd(
                    config,
                    html_dir=preview_tmp / "html",
                    doctrees_dir=preview_tmp / "doctrees-html",
                    sphinx_bin=sphinx_bin,
                    extra_defines={"doxtr_color_scheme": "auto", "doxtr_dark_mode": "0"},
                    html_theme=resolved_html_theme,
                )
            )
        if want_epub:
            commands.append(
                _plan_epub_cmd(
                    config,
                    epub_dir=preview_tmp / "epub",
                    doctrees_dir=preview_tmp / "doctrees-epub",
                    sphinx_bin=sphinx_bin,
                    extra_defines={},
                    epub_theme=resolved_epub_theme,
                )
            )
        output_fn(
            f"[dry-run] Planned {len(commands)} preview build command(s) for "
            f"{resolved_theme_name} v{resolved_theme_version} -> {resolved_out_dir}:"
        )
        for idx, cmd in enumerate(commands, start=1):
            output_fn(f"  {idx}. {' '.join(cmd)}")
        return PreviewReport(
            out_dir=resolved_out_dir,
            prefix=resolved_prefix,
            theme_name=resolved_theme_name,
            theme_version=resolved_theme_version,
            light_pdf=planned_light_pdf,
            dark_pdf=planned_dark_pdf,
            light_pdf_png=planned_light_pdf_png,
            dark_pdf_png=planned_dark_pdf_png,
            html_light_png=planned_html_light,
            html_dark_png=planned_html_dark,
            epub_path=planned_epub,
            epub_light_png=planned_epub_light,
            epub_dark_png=planned_epub_dark,
            commands=commands,
            dry_run=True,
        )

    resolved_out_dir.mkdir(parents=True, exist_ok=True)
    verifier = verify_pdf_fn or (
        lambda pdf, toks: verify_pdf_draft_margin(pdf, toks, which_fn=which_fn)
    )
    rasterizer = rasterize_pdf_fn or (
        lambda pdf, markers, png: _find_and_rasterize_pdf(pdf, markers, png, which_fn=which_fn)
    )
    shooter = screenshot_fn or capture_page_screenshots

    light_pdf_out: Path | None = None
    dark_pdf_out: Path | None = None
    light_pdf_png_out: Path | None = None
    dark_pdf_png_out: Path | None = None
    html_light_out: Path | None = None
    html_dark_out: Path | None = None
    epub_out: Path | None = None
    epub_light_out: Path | None = None
    epub_dark_out: Path | None = None

    with tempfile.TemporaryDirectory(prefix="doxtr-preview-") as tmp_str:
        tmp = Path(tmp_str)

        if want_pdf:
            for scheme in ("light", "dark"):
                target_pdf = planned_dark_pdf if scheme == "dark" else planned_light_pdf
                assert target_pdf is not None
                defines = (
                    build_draft_defines(effective_draft_text, scheme=scheme)
                    if effective_draft_text
                    else {}
                )
                built = _build_pdf_variant(
                    config,
                    scheme=scheme,
                    build_root=tmp,
                    sphinx_bin=sphinx_bin,
                    make_bin=make_bin,
                    extra_defines=defines,
                    runner=runner,
                    commands=commands,
                    env={
                        **base_env,
                        "DOXTR_COLOR_SCHEME": scheme,
                        "DOXAMPLES_COLOR_SCHEME": scheme,
                    },
                    target_pdf=target_pdf,
                )
                if effective_draft_text:
                    verifier(built, draft_tokens)
                if scheme == "light":
                    light_pdf_out = built
                    if planned_light_pdf_png is not None:
                        light_pdf_png_out = rasterizer(
                            built, config.preview.pdf_markers, planned_light_pdf_png
                        )
                else:
                    dark_pdf_out = built
                    if planned_dark_pdf_png is not None:
                        dark_pdf_png_out = rasterizer(
                            built, config.preview.pdf_markers, planned_dark_pdf_png
                        )

        if want_html:
            html_dir = tmp / "html"
            html_dir.mkdir(parents=True, exist_ok=True)
            html_cmd = _plan_html_cmd(
                config,
                html_dir=html_dir,
                doctrees_dir=tmp / "doctrees-html",
                sphinx_bin=sphinx_bin,
                extra_defines={"doxtr_color_scheme": "auto", "doxtr_dark_mode": "0"},
                html_theme=resolved_html_theme,
            )
            commands.append(html_cmd)
            invoke_runner(
                runner,
                html_cmd,
                config.project_root,
                env={**base_env, "DOXTR_COLOR_SCHEME": "auto", "DOXAMPLES_COLOR_SCHEME": "auto"},
            )
            if not skip_screenshots and planned_html_light and planned_html_dark:
                html_light_out, html_dark_out = shooter(
                    kind="html",
                    input_path=html_dir,
                    page=html_page,
                    light_out=planned_html_light,
                    dark_out=planned_html_dark,
                    viewport=(
                        config.preview.html_viewport_width,
                        config.preview.html_viewport_height,
                    ),
                    device_scale_factor=config.preview.device_scale_factor,
                    chromium_path=chromium,
                    which_fn=which_fn,
                )

        if want_epub and planned_epub is not None:
            epub_out = build_epub_artifact(
                config,
                epub_dir=tmp / "epub",
                doctrees_dir=tmp / "doctrees-epub",
                target_epub=planned_epub,
                sphinx_bin=sphinx_bin,
                extra_defines={},
                epub_theme=resolved_epub_theme,
                env={**base_env, "DOXTR_COLOR_SCHEME": "auto", "DOXAMPLES_COLOR_SCHEME": "auto"},
                runner=runner,
                commands=commands,
                validate_xml=True,
                required_entries=(epub_page,),
            )
            if not skip_screenshots and planned_epub_light and planned_epub_dark:
                epub_light_out, epub_dark_out = shooter(
                    kind="epub",
                    input_path=epub_out,
                    page=epub_page,
                    light_out=planned_epub_light,
                    dark_out=planned_epub_dark,
                    viewport=(
                        config.preview.epub_viewport_width,
                        config.preview.epub_viewport_height,
                    ),
                    device_scale_factor=config.preview.device_scale_factor,
                    chromium_path=chromium,
                    which_fn=which_fn,
                )

    return PreviewReport(
        out_dir=resolved_out_dir,
        prefix=resolved_prefix,
        theme_name=resolved_theme_name,
        theme_version=resolved_theme_version,
        light_pdf=light_pdf_out,
        dark_pdf=dark_pdf_out,
        light_pdf_png=light_pdf_png_out,
        dark_pdf_png=dark_pdf_png_out,
        html_light_png=html_light_out,
        html_dark_png=html_dark_out,
        epub_path=epub_out,
        epub_light_png=epub_light_out,
        epub_dark_png=epub_dark_out,
        commands=commands,
        dry_run=False,
    )
