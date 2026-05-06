#!/usr/bin/env python3
"""PDF rendering tool — convert PDFs to PNGs for vision analysis.

Why this exists
---------------
``vision_analyze`` accepts only real image MIME types — PDFs are rejected.
Agents that need to inspect a PDF (e.g. Schmidt reading invoice PDFs) used
to ask Cece to render the PDF in headless Chromium via ``<embed>``, but
headless Chromium does NOT bundle the PDFium plugin: the embed renders the
literal text "Couldn't load plugin." and screenshots a blank error frame.

This tool replaces that workflow with a real rasterizer. It tries renderers
in this order: ``pdftoppm`` (Poppler — best quality, multi-page friendly) →
``pdftocairo`` (also Poppler) → ``sips`` (macOS built-in, single-page only).
The first available one wins.

Output
------
For a single-page PDF (or page=1 with sips), returns the path to the rendered
PNG. For multi-page renders via pdftoppm, returns paths to all pages.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Dict, List, Optional

from tools.registry import registry, tool_error


def _resolve_pdf_path(pdf_path: str) -> Path:
    """Expand and validate the input path. Errors loudly if missing."""
    p = Path(os.path.expanduser(pdf_path)).resolve()
    if not p.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    if not p.is_file():
        raise IsADirectoryError(f"Path is not a file: {pdf_path}")
    if p.suffix.lower() != ".pdf":
        raise ValueError(f"Expected a .pdf file, got: {p.suffix}")
    return p


def _resolve_output_path(pdf_path: Path, output_path: Optional[str], page: int) -> Path:
    """Decide where to write the PNG. Defaults to <pdf_dir>/<pdf_stem>_p<n>.png."""
    if output_path:
        out = Path(os.path.expanduser(output_path)).resolve()
        if out.is_dir():
            out = out / f"{pdf_path.stem}_p{page}.png"
        return out
    return pdf_path.parent / f"{pdf_path.stem}_p{page}.png"


def _render_with_pdftoppm(pdf: Path, out: Path, page: int, dpi: int) -> Path:
    """Render a single page via Poppler's pdftoppm. Output naming forced via
    a temp prefix so the result is exactly one predictable file."""
    with tempfile.TemporaryDirectory() as td:
        prefix = Path(td) / "render"
        cmd = [
            "pdftoppm",
            "-r", str(dpi),
            "-f", str(page),
            "-l", str(page),
            "-singlefile",
            "-png",
            str(pdf),
            str(prefix),
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
        produced = prefix.with_suffix(".png")
        if not produced.exists():
            raise RuntimeError(f"pdftoppm finished but no output at {produced}")
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(produced), str(out))
    return out


def _render_with_pdftocairo(pdf: Path, out: Path, page: int, dpi: int) -> Path:
    """Render via Poppler's pdftocairo. Same -singlefile pattern as pdftoppm."""
    with tempfile.TemporaryDirectory() as td:
        prefix = Path(td) / "render"
        cmd = [
            "pdftocairo",
            "-r", str(dpi),
            "-f", str(page),
            "-l", str(page),
            "-singlefile",
            "-png",
            str(pdf),
            str(prefix),
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
        produced = prefix.with_suffix(".png")
        if not produced.exists():
            raise RuntimeError(f"pdftocairo finished but no output at {produced}")
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(produced), str(out))
    return out


def _render_with_sips(pdf: Path, out: Path, page: int) -> Path:
    """Render the FIRST page only via macOS sips. Errors if page != 1.

    sips is page-blind for PDFs — it rasterizes whichever page Quick Look
    would surface, which is page 1. If the caller needs page 2+, fail loudly
    rather than silently rasterize the wrong page.
    """
    if page != 1:
        raise ValueError(
            "sips can only render page 1 of a PDF. Install Poppler "
            "(`brew install poppler`) to use pdftoppm/pdftocairo for "
            "multi-page renders."
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["sips", "-s", "format", "png", str(pdf), "--out", str(out)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    if not out.exists():
        raise RuntimeError(f"sips finished but no output at {out}")
    return out


def render_pdf_to_png(
    pdf_path: str,
    output_path: Optional[str] = None,
    page: int = 1,
    dpi: int = 200,
) -> Path:
    """Synchronous renderer; tries available backends in order. Returns the
    output Path on success or raises with a useful error.
    """
    pdf = _resolve_pdf_path(pdf_path)
    out = _resolve_output_path(pdf, output_path, page)

    if shutil.which("pdftoppm"):
        return _render_with_pdftoppm(pdf, out, page, dpi)
    if shutil.which("pdftocairo"):
        return _render_with_pdftocairo(pdf, out, page, dpi)
    if shutil.which("sips"):
        return _render_with_sips(pdf, out, page)

    raise RuntimeError(
        "No PDF renderer available. Install Poppler "
        "(`brew install poppler`) or run on macOS where `sips` is built-in."
    )


def check_pdf_requirements() -> bool:
    """At least one renderer must be on PATH. macOS always passes (sips)."""
    return any(shutil.which(b) for b in ("pdftoppm", "pdftocairo", "sips"))


PDF_TO_PNG_SCHEMA = {
    "name": "pdf_to_png",
    "description": (
        "Render a PDF page to a PNG file so it can be passed to vision_analyze. "
        "Use this whenever an agent needs to inspect a PDF — vision_analyze "
        "rejects PDFs natively, and rendering via headless Chromium <embed> "
        "produces a blank 'Couldn't load plugin' frame, not the actual page. "
        "Tries pdftoppm → pdftocairo → sips in order; on macOS the sips "
        "fallback is always available with no install required. Returns the "
        "absolute path of the generated PNG, ready to feed into vision_analyze."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "pdf_path": {
                "type": "string",
                "description": "Absolute or ~-relative path to the source PDF.",
            },
            "output_path": {
                "type": "string",
                "description": (
                    "Optional output PNG path. If omitted, writes "
                    "<pdf_dir>/<pdf_stem>_p<page>.png next to the source. If a "
                    "directory is given, writes the default filename inside it."
                ),
            },
            "page": {
                "type": "integer",
                "description": (
                    "1-indexed page number to render (default 1). Multi-page "
                    "renders require Poppler — sips can only render page 1."
                ),
                "default": 1,
            },
            "dpi": {
                "type": "integer",
                "description": (
                    "Render resolution for Poppler backends (default 200). "
                    "Ignored when sips is the active backend (sips uses its "
                    "own default rasterization)."
                ),
                "default": 200,
            },
        },
        "required": ["pdf_path"],
    },
}


async def _handle_pdf_to_png(args: Dict[str, Any], **kw: Any) -> str:
    pdf_path = args.get("pdf_path", "")
    output_path = args.get("output_path") or None
    page = int(args.get("page", 1) or 1)
    dpi = int(args.get("dpi", 200) or 200)
    if not pdf_path:
        return tool_error("pdf_path is required")
    try:
        result = render_pdf_to_png(pdf_path, output_path, page, dpi)
    except FileNotFoundError as e:
        return tool_error(str(e))
    except (ValueError, IsADirectoryError) as e:
        return tool_error(str(e))
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or b"").decode(errors="replace")[:500]
        return tool_error(f"renderer failed (rc={e.returncode}): {stderr}")
    except subprocess.TimeoutExpired:
        return tool_error("renderer timed out after 60s")
    except Exception as e:
        return tool_error(f"render failed: {e}")
    size = result.stat().st_size
    return (
        f"Rendered page {page} of {pdf_path} to {result} ({size} bytes). "
        f"Pass this path to vision_analyze."
    )


registry.register(
    name="pdf_to_png",
    toolset="vision",
    schema=PDF_TO_PNG_SCHEMA,
    handler=_handle_pdf_to_png,
    check_fn=check_pdf_requirements,
    is_async=True,
    emoji="📄",
)
