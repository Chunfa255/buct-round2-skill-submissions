#!/usr/bin/env python3
"""Render PPTX to real PDF and per-slide PNG previews using installed renderers.

Never fabricates PDF or PNG files: if LibreOffice / pdftoppm are unavailable,
records the exact gap honestly (and optionally runs macOS QuickLook thumbnail
preview clearly labeled as thumbnail-only).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ooxml_common import inspect_image_bytes


def _find_soffice() -> Optional[str]:
    for cand in ("soffice", "libreoffice"):
        p = shutil.which(cand)
        if p:
            return p
    return None


def _run_cmd(cmd: List[str], timeout: int = 120) -> Dict[str, Any]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {
            "cmd": cmd,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except Exception as exc:
        return {
            "cmd": cmd,
            "returncode": -1,
            "stdout": "",
            "stderr": str(exc),
        }


def render_pptx(
    pptx_path: Path,
    out_dir: Path,
    dpi: int = 150,
    expected_slides: Optional[int] = None,
    allow_quicklook: bool = False,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    report: Dict[str, Any] = {
        "pptx": str(pptx_path),
        "out_dir": str(out_dir),
        "render_status": "unavailable",
        "render_mode": None,
        "pdf_path": None,
        "png_paths": [],
        "expected_slides": expected_slides,
        "pdf_page_count": None,
        "pdf_fonts": [],
        "commands_run": [],
        "warnings": [],
        "cloud_repro_command": (
            f"soffice --headless --convert-to pdf --outdir {out_dir} {pptx_path} && "
            f"pdftoppm -png -r {dpi} {out_dir / (pptx_path.stem + '.pdf')} {out_dir / 'slide'}"
        ),
    }

    if not pptx_path.exists():
        report["warnings"].append(f"Input PPTX does not exist: {pptx_path}")
        return report

    soffice = _find_soffice()
    if soffice:
        with tempfile.TemporaryDirectory(prefix="lo_profile_") as prof_dir:
            cmd = [
                soffice,
                f"-env:UserInstallation=file://{prof_dir}",
                "--headless",
                "--norestore",
                "--convert-to",
                "pdf",
                "--outdir",
                str(out_dir),
                str(pptx_path),
            ]
            res = _run_cmd(cmd, timeout=180)
            report["commands_run"].append(res)
            pdf_cand = out_dir / f"{pptx_path.stem}.pdf"
            if res["returncode"] == 0 and pdf_cand.exists() and pdf_cand.stat().st_size > 0:
                report["pdf_path"] = str(pdf_cand)
                report["render_mode"] = "libreoffice_pdf"
                report["render_status"] = "pdf_only"

                # Inspect PDF page count & fonts if poppler tools exist
                pdfinfo = shutil.which("pdfinfo")
                if pdfinfo:
                    pi = _run_cmd([pdfinfo, str(pdf_cand)], timeout=30)
                    report["commands_run"].append(pi)
                    m = re.search(r"Pages:\s+(\d+)", pi["stdout"])
                    if m:
                        report["pdf_page_count"] = int(m.group(1))
                        if expected_slides is not None and report["pdf_page_count"] != expected_slides:
                            report["warnings"].append(
                                f"PDF page count ({report['pdf_page_count']}) != expected slide count ({expected_slides})"
                            )

                pdffonts = shutil.which("pdffonts")
                if pdffonts:
                    pf = _run_cmd([pdffonts, str(pdf_cand)], timeout=30)
                    report["commands_run"].append(pf)
                    if pf["returncode"] == 0:
                        lines = [ln for ln in pf["stdout"].splitlines()[2:] if ln.strip()]
                        report["pdf_fonts"] = lines

                # Render per-slide PNGs via pdftoppm
                pdftoppm = shutil.which("pdftoppm")
                if pdftoppm:
                    prefix = out_dir / "slide"
                    pr = _run_cmd([pdftoppm, "-png", "-r", str(dpi), str(pdf_cand), str(prefix)], timeout=180)
                    report["commands_run"].append(pr)
                    pngs = sorted(out_dir.glob("slide-*.png"))
                    valid_pngs = []
                    for p in pngs:
                        insp = inspect_image_bytes(p.read_bytes(), p.name)
                        if insp["valid"]:
                            valid_pngs.append(str(p))
                    report["png_paths"] = valid_pngs
                    if valid_pngs:
                        report["render_mode"] = "libreoffice_pdf_and_pdftoppm_png"
                        report["render_status"] = "ok"
                        if expected_slides is not None and len(valid_pngs) != expected_slides:
                            report["warnings"].append(
                                f"Rendered PNG count ({len(valid_pngs)}) != expected slide count ({expected_slides})"
                            )
                else:
                    report["warnings"].append("pdftoppm not found; PDF exported but per-slide PNG rasterization skipped.")
                return report
            else:
                report["warnings"].append(
                    f"LibreOffice PDF conversion failed (rc={res['returncode']}): {res['stderr'] or res['stdout']}"
                )
    else:
        report["warnings"].append(
            "LibreOffice (soffice/libreoffice) is not installed in this environment; full multi-page PDF export is unavailable."
        )

    # Secondary honest fallback: macOS QuickLook thumbnail preview (explicitly labeled thumbnail-only)
    qlmanage = shutil.which("qlmanage")
    if allow_quicklook and qlmanage:
        res = _run_cmd([qlmanage, "-t", "-s", "1280", "-o", str(out_dir), str(pptx_path)], timeout=10)
        report["commands_run"].append(res)
        ql_png = out_dir / f"{pptx_path.name}.png"
        if ql_png.exists() and ql_png.stat().st_size > 0:
            insp = inspect_image_bytes(ql_png.read_bytes(), ql_png.name)
            if insp["valid"]:
                report["png_paths"] = [str(ql_png)]
                report["render_mode"] = "macos_quicklook_thumbnail_only"
                report["render_status"] = "partial_thumbnail_only"
                report["warnings"].append(
                    "Produced macOS QuickLook single-thumbnail PNG only (NOT full multi-page PDF/per-slide PNG export). "
                    "Full slide-by-slide rendering must be verified with LibreOffice + pdftoppm."
                )
                return report
        report["warnings"].append(
            f"macOS qlmanage did not emit a valid PNG thumbnail (rc={res['returncode']}). No preview was fabricated."
        )

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Render PPTX to real PDF/PNG using installed system renderers.")
    parser.add_argument("--pptx", required=True, help="Input .pptx file")
    parser.add_argument("--out-dir", required=True, help="Directory for rendered outputs")
    parser.add_argument("--report", required=False, help="Path to write render_report.json")
    parser.add_argument("--dpi", type=int, default=150, help="PNG render DPI for pdftoppm")
    parser.add_argument("--expected-slides", type=int, required=False, help="Expected slide count for consistency check")
    parser.add_argument("--allow-quicklook", action="store_true", help="Enable macOS QuickLook single-thumbnail fallback (may hang in headless shells)")
    args = parser.parse_args()

    rep = render_pptx(
        pptx_path=Path(args.pptx),
        out_dir=Path(args.out_dir),
        dpi=args.dpi,
        expected_slides=args.expected_slides,
        allow_quicklook=args.allow_quicklook,
    )
    txt = json.dumps(rep, ensure_ascii=False, indent=2)
    if args.report:
        rp = Path(args.report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(txt, encoding="utf-8")
        print(f"[render_preview] status={rep['render_status']} mode={rep['render_mode']} -> {rp}")
    else:
        print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
