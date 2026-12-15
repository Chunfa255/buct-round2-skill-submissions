#!/usr/bin/env python3
"""End-to-end single-command pipeline: inspect -> build -> verify -> render.

Produces editable PPTX, evidence_map.json, build_report.json, verify_report.json,
render_report.json, and pipeline_summary.json for audit and Harbor result assembly.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_academic_deck import build_deck
from inspect_template import inspect_pptx
from render_preview import render_pptx
from verify_pptx import verify_pptx


def run_pipeline(
    template_path: Path,
    spec_path: Path,
    out_dir: Path,
    pptx_name: str = "presentation.pptx",
    assets_dir: Path | None = None,
    starting_deck_path: Path | None = None,
    auto_split: bool = False,
    dpi: int = 150,
    allow_quicklook: bool = False,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_path = out_dir / "template_profile.json"
    pptx_path = out_dir / pptx_name
    build_report_path = out_dir / "build_report.json"
    evidence_path = out_dir / "evidence_map.json"
    verify_report_path = out_dir / "verify_report.json"
    render_dir = out_dir / "rendered"
    render_report_path = out_dir / "render_report.json"

    # Resolve starting_deck from CLI or spec["starting_deck"] if present
    eff_starting = starting_deck_path
    if eff_starting is None:
        try:
            spec_raw = json.loads(spec_path.read_text(encoding="utf-8"))
            sd = spec_raw.get("starting_deck")
            if sd:
                p = Path(sd)
                if not p.is_absolute():
                    for base in (assets_dir, spec_path.parent, spec_path.parent.parent):
                        if base is not None and (base / p).exists():
                            p = base / p
                            break
                eff_starting = p
        except Exception:
            eff_starting = None

    profile = inspect_pptx(template_path)
    profile_path.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")

    build_rep = build_deck(
        template_path=template_path,
        spec_path=spec_path,
        output_path=pptx_path,
        report_path=build_report_path,
        evidence_path=evidence_path,
        assets_dir=assets_dir,
        starting_deck_path=eff_starting,
        auto_split=auto_split,
    )

    verify_rep = verify_pptx(
        pptx_path=pptx_path,
        template_path=template_path,
        evidence_path=evidence_path,
        starting_deck_path=eff_starting,
    )
    verify_report_path.write_text(json.dumps(verify_rep, ensure_ascii=False, indent=2), encoding="utf-8")

    render_rep = render_pptx(
        pptx_path=pptx_path,
        out_dir=render_dir,
        dpi=dpi,
        expected_slides=build_rep["slide_count"],
        allow_quicklook=allow_quicklook,
    )
    render_report_path.write_text(json.dumps(render_rep, ensure_ascii=False, indent=2), encoding="utf-8")

    # Aggregate honest overall status & uncertainty
    uncertainty: List[str] = list(build_rep.get("uncertainty", []))
    uncertainty.extend(verify_rep.get("warnings", []))
    uncertainty.extend(render_rep.get("warnings", []))

    if verify_rep["status"] == "fail":
        overall_status = "failed_verification"
    elif build_rep["status"] == "partial_with_errors":
        overall_status = "partial_with_errors"
    elif build_rep["status"] == "partial_with_warnings" or verify_rep["status"] == "pass_with_warnings" or render_rep["render_status"] != "ok":
        overall_status = "partial_with_warnings"
    else:
        overall_status = "completed"

    summary: Dict[str, Any] = {
        "case_id": build_rep["case_id"],
        "overall_status": overall_status,
        "artifacts": {
            "pptx": str(pptx_path),
            "template_profile": str(profile_path),
            "evidence_map": str(evidence_path),
            "build_report": str(build_report_path),
            "verify_report": str(verify_report_path),
            "render_report": str(render_report_path),
            "rendered_pdf": render_rep.get("pdf_path"),
            "rendered_pngs": render_rep.get("png_paths", []),
        },
        "metrics": {
            "slide_count": build_rep["slide_count"],
            "template_masters": profile["master_count"],
            "template_layouts": profile["layout_count"],
            "build_status": build_rep["status"],
            "build_errors": build_rep["summary"]["error_count"],
            "build_warnings": build_rep["summary"]["warning_count"],
            "verify_status": verify_rep["status"],
            "verify_errors": len(verify_rep["errors"]),
            "verify_warnings": len(verify_rep["warnings"]),
            "render_status": render_rep["render_status"],
            "render_mode": render_rep["render_mode"],
        },
        "diagnostics": build_rep.get("diagnostics", []),
        "uncertainty": uncertainty,
    }

    summary_path = out_dir / "pipeline_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[run_pipeline] overall={overall_status} build={build_rep['status']} "
        f"verify={verify_rep['status']} render={render_rep['render_status']} -> {summary_path}"
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run full academic PPTX template adaptation pipeline.")
    parser.add_argument("--template", required=True, help="Target template .pptx")
    parser.add_argument("--spec", required=True, help="Deck spec JSON")
    parser.add_argument("--out-dir", required=True, help="Output directory")
    parser.add_argument("--pptx-name", default="presentation.pptx", help="Output PPTX filename")
    parser.add_argument("--assets-dir", required=False, help="Assets directory for charts/figures")
    parser.add_argument("--starting-deck", required=False, help="Optional starting .pptx deck for native chart migration and loss checking")
    parser.add_argument("--auto-split", action="store_true", help="Auto-split overflowing bullet slides")
    parser.add_argument("--dpi", type=int, default=150, help="PNG render DPI")
    parser.add_argument("--allow-quicklook", action="store_true", help="Enable macOS QuickLook single-thumbnail fallback")
    args = parser.parse_args()

    summary = run_pipeline(
        template_path=Path(args.template),
        spec_path=Path(args.spec),
        out_dir=Path(args.out_dir),
        pptx_name=args.pptx_name,
        assets_dir=Path(args.assets_dir) if args.assets_dir else None,
        starting_deck_path=Path(args.starting_deck) if args.starting_deck else None,
        auto_split=args.auto_split,
        dpi=args.dpi,
        allow_quicklook=args.allow_quicklook,
    )
    return 0 if summary["overall_status"] != "failed_verification" else 1


if __name__ == "__main__":
    raise SystemExit(main())
