"""Post-build verification for HTML, bundled web fonts, PDF, EPUB3, and downloads."""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .config import DoxtrConfig
from .errors import BuildError

_EPUB_XML_EXTENSIONS = (".xhtml", ".svg", ".opf", ".xml", ".ncx")
_CSS_URL_RE = re.compile(r"url\(([^)]+)\)")


@dataclass
class VerifyReport:
    """Structured outcome returned by :func:`verify_build`."""

    checks_passed: list[str] = field(default_factory=list)
    html_dir: Path | None = None
    pdfs_verified: list[Path] = field(default_factory=list)
    epubs_verified: list[Path] = field(default_factory=list)
    manifest_path: Path | None = None
    html_font_urls: int = 0


def sha256_file(path: Path) -> str:
    """Return lowercase hexadecimal SHA-256 digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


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


def _extract_font_urls(css_text: str) -> list[str]:
    urls: list[str] = []
    for raw in _CSS_URL_RE.findall(css_text):
        cleaned = raw.strip().strip("'\"")
        cleaned = cleaned.split("#", 1)[0].split("?", 1)[0].strip()
        if not cleaned or cleaned.startswith(("data:", "http://", "https://")):
            continue
        if cleaned.startswith("fonts/") or "/fonts/" in cleaned:
            urls.append(cleaned)
    return urls


def _verify_html(
    config: DoxtrConfig,
    html_dir: Path,
    errors: list[str],
    checks_passed: list[str],
) -> int:
    if not html_dir.is_dir():
        errors.append(f"Built HTML directory not found: {html_dir}")
        return 0

    for rel_page in config.verify.required_html_pages:
        page_path = html_dir / rel_page
        if not page_path.is_file() or page_path.stat().st_size == 0:
            errors.append(f"Missing or empty HTML page: {page_path}")
        else:
            checks_passed.append(f"html:{rel_page}")

    if config.html.nojekyll:
        nojekyll = html_dir / ".nojekyll"
        if not nojekyll.exists():
            errors.append(f"Missing GitHub Pages marker file: {nojekyll}")
        else:
            checks_passed.append("html:.nojekyll")

    font_urls_count = 0
    if config.verify.check_html_fonts:
        static_dir = html_dir / "_static"
        fonts_dir = static_dir / "fonts"
        for font_name in config.verify.required_fonts:
            font_path = fonts_dir / font_name
            if not font_path.is_file() or font_path.stat().st_size == 0:
                errors.append(f"Missing or empty HTML bundled font: {font_path}")
            else:
                checks_passed.append(f"html-font:{font_name}")

        tokens_css = static_dir / "doxtr-tokens.css"
        if tokens_css.is_file():
            css_text = tokens_css.read_text(encoding="utf-8")
            font_urls = _extract_font_urls(css_text)
            font_urls_count = len(font_urls)
            if config.verify.required_fonts and "@font-face" not in css_text:
                errors.append(f"Expected '@font-face' rules in {tokens_css}")
            if font_urls_count < config.verify.min_html_font_urls:
                errors.append(
                    f"Expected at least {config.verify.min_html_font_urls} font URL(s) in "
                    f"{tokens_css}, found {font_urls_count}"
                )
            for rel_url in font_urls:
                resolved = static_dir / rel_url.lstrip("/")
                if not resolved.is_file() or resolved.stat().st_size == 0:
                    errors.append(
                        f"CSS font URL '{rel_url}' in {tokens_css} is missing: {resolved}"
                    )
            if font_urls:
                checks_passed.append(f"html-css-fonts:{font_urls_count}")

    return font_urls_count


def _verify_pdfs(
    config: DoxtrConfig,
    build_root: Path,
    variants: Sequence[str],
    errors: list[str],
    checks_passed: list[str],
) -> list[Path]:
    verified: list[Path] = []
    for variant in variants:
        if variant not in {"light", "dark"}:
            errors.append(f"Invalid PDF variant to verify: '{variant}'")
            continue
        filename = config.pdf.light_filename if variant == "light" else config.pdf.dark_filename
        pdf_path = build_root / "latex" / filename
        if not pdf_path.is_file() or pdf_path.stat().st_size == 0:
            errors.append(f"Missing or empty PDF ({variant}): {pdf_path}")
            continue
        try:
            with pdf_path.open("rb") as fh:
                header = fh.read(5)
        except OSError as exc:
            errors.append(f"Unable to read PDF {pdf_path}: {exc}")
            continue
        if not header.startswith(b"%PDF-"):
            errors.append(f"Invalid PDF header in {pdf_path}: expected '%PDF-'")
            continue
        verified.append(pdf_path)
        checks_passed.append(f"pdf:{variant}:{pdf_path.name}")
    return verified


def _verify_epubs(
    config: DoxtrConfig,
    epub_dir: Path,
    variants: Sequence[str],
    errors: list[str],
    checks_passed: list[str],
) -> list[Path]:
    verified: list[Path] = []
    for variant in variants:
        filename = config.epub_variant_filename(variant)
        epub_path = epub_dir / filename
        if not epub_path.is_file() or epub_path.stat().st_size == 0:
            errors.append(f"Missing or empty EPUB ({variant}): {epub_path}")
            continue

        if config.verify.check_epub_xml:
            try:
                verify_epub_archive(epub_path)
                checks_passed.append(f"epub-xml:{epub_path.name}")
            except BuildError as exc:
                errors.append(str(exc))
                continue

        try:
            with zipfile.ZipFile(epub_path) as zf:
                infos = {info.filename: info for info in zf.infolist()}
                if "_static/doxtr-epub-tokens.css" in infos and "_static/doxtr-core.js" in infos:
                    errors.append(
                        f"Disallowed JS asset '_static/doxtr-core.js' found in EPUB {epub_path}"
                    )

                if config.verify.check_epub_fonts:
                    for font_name in config.verify.required_fonts:
                        entry = f"_static/fonts/{font_name}"
                        info = infos.get(entry)
                        if info is None or info.file_size == 0:
                            errors.append(f"Missing or empty EPUB font '{entry}' in {epub_path}")
                        else:
                            checks_passed.append(f"epub-font:{epub_path.name}:{font_name}")

                    if "_static/doxtr-epub-tokens.css" in infos:
                        epub_css = zf.read("_static/doxtr-epub-tokens.css").decode(
                            "utf-8", errors="replace"
                        )
                        if config.verify.required_fonts and "@font-face" not in epub_css:
                            errors.append(
                                f"Expected '@font-face' rules in '_static/doxtr-epub-tokens.css' of {epub_path}"
                            )
                        for rel_url in _extract_font_urls(epub_css):
                            entry = f"_static/{rel_url.lstrip('/')}"
                            info = infos.get(entry)
                            if info is None or info.file_size == 0:
                                errors.append(
                                    f"EPUB CSS font URL '{rel_url}' missing in {epub_path} ({entry})"
                                )
        except (OSError, zipfile.BadZipFile) as exc:
            errors.append(f"Unable to inspect EPUB archive {epub_path}: {exc}")
            continue

        verified.append(epub_path)
        checks_passed.append(f"epub:{variant}:{epub_path.name}")
    return verified


def _verify_downloads_manifest(
    config: DoxtrConfig,
    html_dir: Path,
    expected_filenames: Sequence[str],
    errors: list[str],
    checks_passed: list[str],
) -> Path | None:
    target_dir = (
        html_dir / config.html.downloads_subdir if config.html.downloads_subdir else html_dir
    )
    manifest_path = target_dir / "artifacts.json"
    if not manifest_path.is_file():
        errors.append(f"Missing downloads manifest: {manifest_path}")
        return None

    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"Invalid downloads manifest {manifest_path}: {exc}")
        return None

    files_list = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(files_list, list):
        errors.append(f"Downloads manifest {manifest_path} missing valid 'files' list")
        return None

    found_names: set[str] = set()
    for entry in files_list:
        if not isinstance(entry, dict):
            errors.append(f"Invalid entry in downloads manifest {manifest_path}: {entry!r}")
            continue
        rel_path = entry.get("path")
        filename = entry.get("filename")
        expected_size = entry.get("size_bytes")
        expected_sha = entry.get("sha256")
        if not isinstance(rel_path, str) or not isinstance(filename, str):
            errors.append(f"Manifest entry missing path/filename in {manifest_path}")
            continue
        found_names.add(filename)
        artifact_path = html_dir / rel_path
        if not artifact_path.is_file():
            errors.append(f"Manifest artifact missing on disk: {artifact_path}")
            continue
        actual_size = artifact_path.stat().st_size
        if actual_size == 0:
            errors.append(f"Manifest artifact is empty: {artifact_path}")
        if isinstance(expected_size, int) and actual_size != expected_size:
            errors.append(
                f"Manifest size mismatch for {artifact_path}: expected {expected_size}, got {actual_size}"
            )
        actual_sha = sha256_file(artifact_path)
        if not isinstance(expected_sha, str) or actual_sha != expected_sha:
            errors.append(
                f"Manifest sha256 mismatch for {artifact_path}: expected {expected_sha}, got {actual_sha}"
            )

    for expected in expected_filenames:
        if expected not in found_names:
            errors.append(f"Expected download artifact '{expected}' missing from {manifest_path}")

    checks_passed.append(f"downloads:{manifest_path.name}")
    return manifest_path


def verify_build(
    config: DoxtrConfig,
    *,
    build_root: Path | None = None,
    html_dir: Path | None = None,
    mode: str = "build",
    check_html: bool = True,
    check_pdf: bool = True,
    check_epub: bool = True,
    check_downloads: bool | None = None,
    pdf_variants: Sequence[str] | None = None,
    epub_variants: Sequence[str] | None = None,
    output_fn: Callable[[str], None] = print,
) -> VerifyReport:
    """Verify built HTML, bundled fonts, PDFs, EPUB3 archives, and downloads manifest."""
    resolved_build_root = build_root.resolve() if build_root is not None else config.build_path
    default_html_name = "html-test" if mode == "test" else "html"
    resolved_html_dir = (
        html_dir.resolve() if html_dir is not None else (resolved_build_root / default_html_name)
    )

    errors: list[str] = []
    checks_passed: list[str] = []
    html_font_urls = 0

    if check_html:
        html_font_urls = _verify_html(config, resolved_html_dir, errors, checks_passed)

    active_pdf_variants = (
        tuple(pdf_variants)
        if pdf_variants is not None
        else tuple(
            v for v, enabled in (("light", config.pdf.light), ("dark", config.pdf.dark)) if enabled
        )
    )
    pdfs_verified: list[Path] = []
    if check_pdf and active_pdf_variants:
        pdfs_verified = _verify_pdfs(
            config, resolved_build_root, active_pdf_variants, errors, checks_passed
        )

    active_epub_variants = (
        tuple(epub_variants) if epub_variants is not None else config.enabled_epub_variants()
    )
    epubs_verified: list[Path] = []
    if check_epub and active_epub_variants:
        epub_dir = resolved_build_root / ("epub-test" if mode == "test" else "epub")
        epubs_verified = _verify_epubs(
            config, epub_dir, active_epub_variants, errors, checks_passed
        )

    should_check_downloads = (
        config.verify.check_downloads if check_downloads is None else check_downloads
    )
    manifest_path: Path | None = None
    if should_check_downloads and check_html:
        expected_downloads: list[str] = []
        if check_pdf and config.pdf.copy_to_html_downloads:
            for variant in active_pdf_variants:
                expected_downloads.append(
                    config.pdf.light_filename if variant == "light" else config.pdf.dark_filename
                )
        if check_epub and config.epub.copy_to_html_downloads and active_epub_variants:
            for variant in active_epub_variants:
                expected_downloads.append(config.epub_variant_filename(variant))
        if expected_downloads:
            manifest_path = _verify_downloads_manifest(
                config, resolved_html_dir, expected_downloads, errors, checks_passed
            )

    if errors:
        bullet_list = "\n".join(f"  - {err}" for err in errors)
        raise BuildError(f"Build verification failed ({len(errors)} error(s)):\n{bullet_list}")

    output_fn(
        f"Verified {len(checks_passed)} check(s): "
        f"html={'yes' if check_html else 'skipped'}, "
        f"pdfs={len(pdfs_verified)}, "
        f"epubs={len(epubs_verified)}, "
        f"manifest={'yes' if manifest_path else 'none'}."
    )
    return VerifyReport(
        checks_passed=checks_passed,
        html_dir=resolved_html_dir if check_html else None,
        pdfs_verified=pdfs_verified,
        epubs_verified=epubs_verified,
        manifest_path=manifest_path,
        html_font_urls=html_font_urls,
    )
