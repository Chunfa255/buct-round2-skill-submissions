#!/usr/bin/env python3
"""Independent OOXML verifier for academic PPTX template inheritance, editability, media, and evidence.

Pure Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ooxml_common import (
    REL_TYPES,
    emu_to_in,
    extract_xfrm,
    inspect_image_bytes,
    parse_rels_bytes,
    qn,
    rels_path_for,
    resolve_target,
    sha256_bytes,
    sha256_file,
)


def _read_rels(zf: zipfile.ZipFile, part: str) -> List[Dict[str, str]]:
    rp = rels_path_for(part)
    if rp not in zf.namelist():
        return []
    return parse_rels_bytes(zf.read(rp))


def _extract_part_hashes(pptx_path: Path) -> Dict[str, str]:
    hashes: Dict[str, str] = {}
    with zipfile.ZipFile(pptx_path, "r") as zf:
        for name in zf.namelist():
            if (
                name.startswith("ppt/slideMasters/slideMaster")
                or name.startswith("ppt/slideLayouts/slideLayout")
                or name.startswith("ppt/theme/theme")
            ) and name.endswith(".xml"):
                hashes[name] = sha256_bytes(zf.read(name))
    return hashes


def _count_pptx_native_charts(pptx_path: Path) -> Tuple[int, int]:
    """Return (chart_count, embedded_workbook_count) across all slides in pptx_path."""
    charts = 0
    workbooks = 0
    with zipfile.ZipFile(pptx_path, "r") as zf:
        names = set(zf.namelist())
        if "ppt/presentation.xml" not in names:
            return 0, 0
        pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
        pres_rels = {r["id"]: r for r in _read_rels(zf, "ppt/presentation.xml")}
        sldIdLst = pres_root.find(qn("p", "sldIdLst"))
        if sldIdLst is None:
            return 0, 0
        for sldId in sldIdLst.findall(qn("p", "sldId")):
            rel = pres_rels.get(sldId.attrib.get(qn("r", "id"), ""))
            if not rel:
                continue
            spart = resolve_target("ppt/presentation.xml", rel["target"])
            if spart not in names:
                continue
            sroot = ET.fromstring(zf.read(spart))
            srels = {r["id"]: r for r in _read_rels(zf, spart)}
            for ch in sroot.iter(qn("c", "chart")):
                crid = ch.attrib.get(qn("r", "id"), "")
                crel = srels.get(crid)
                if not crel:
                    continue
                cpart = resolve_target(spart, crel["target"])
                if cpart in names:
                    charts += 1
                    for r in _read_rels(zf, cpart):
                        if r.get("target_mode") == "External":
                            continue
                        tgt = resolve_target(cpart, r["target"])
                        if tgt in names and (
                            r["type"] in (REL_TYPES["package"], REL_TYPES["oleObject"])
                            or tgt.lower().endswith((".xlsx", ".xls"))
                        ):
                            workbooks += 1
    return charts, workbooks


def verify_pptx(
    pptx_path: Path,
    template_path: Optional[Path] = None,
    evidence_path: Optional[Path] = None,
    starting_deck_path: Optional[Path] = None,
    min_body_pt: float = 11.5,
) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    errors: List[str] = []
    warnings: List[str] = []

    if not pptx_path.exists():
        return {
            "status": "fail",
            "pptx": str(pptx_path),
            "errors": [f"Output PPTX does not exist: {pptx_path}"],
            "warnings": [],
            "checks": [],
        }

    template_hashes = _extract_part_hashes(template_path) if (template_path and template_path.exists()) else {}

    slide_reports: List[Dict[str, Any]] = []
    xml_checked = 0
    xml_failed: List[str] = []

    with zipfile.ZipFile(pptx_path, "r") as zf:
        bad_zip_member = zf.testzip()
        if bad_zip_member is not None:
            errors.append(f"Corrupted ZIP member: {bad_zip_member}")
        checks.append({"name": "zip_integrity", "passed": bad_zip_member is None})

        names = set(zf.namelist())
        for name in sorted(names):
            if name.endswith(".xml") or name.endswith(".rels"):
                xml_checked += 1
                try:
                    ET.fromstring(zf.read(name))
                except Exception as exc:
                    xml_failed.append(f"{name}: {exc}")
        if xml_failed:
            errors.append(f"Malformed XML parts: {xml_failed}")
        checks.append({"name": "xml_well_formed", "passed": len(xml_failed) == 0, "parts_checked": xml_checked})

        if "ppt/presentation.xml" not in names:
            errors.append("Missing ppt/presentation.xml")
            return {
                "status": "fail",
                "pptx": str(pptx_path),
                "errors": errors,
                "warnings": warnings,
                "checks": checks,
            }

        pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
        pres_rels = {r["id"]: r for r in _read_rels(zf, "ppt/presentation.xml")}
        sldSz = pres_root.find(qn("p", "sldSz"))
        slide_cx = int(sldSz.attrib.get("cx", 12192000)) if sldSz is not None else 12192000
        slide_cy = int(sldSz.attrib.get("cy", 6858000)) if sldSz is not None else 6858000

        sldIdLst = pres_root.find(qn("p", "sldIdLst"))
        sld_ids = sldIdLst.findall(qn("p", "sldId")) if sldIdLst is not None else []
        if not sld_ids:
            errors.append("Presentation has zero slides in sldIdLst")

        total_ph_bindings = 0
        total_editable_runs = 0
        total_images_verified = 0
        total_charts_verified = 0
        total_workbooks_verified = 0
        total_notes_verified = 0
        out_of_bounds_shapes = 0
        tiny_font_runs = 0
        distorted_images = 0
        broken_inheritance_count = 0
        template_mismatch_parts: List[str] = []

        ct_defaults: set[str] = set()
        ct_overrides: set[str] = set()
        if "[Content_Types].xml" in names:
            ct_root = ET.fromstring(zf.read("[Content_Types].xml"))
            for el in ct_root:
                if el.tag.endswith("Default"):
                    ct_defaults.add(el.attrib.get("Extension", "").lower())
                elif el.tag.endswith("Override"):
                    ct_overrides.add(el.attrib.get("PartName", ""))

        for idx, sldId in enumerate(sld_ids, start=1):
            rid = sldId.attrib.get(qn("r", "id"), "")
            rel = pres_rels.get(rid)
            if not rel:
                errors.append(f"Slide {idx}: missing presentation rel {rid}")
                broken_inheritance_count += 1
                continue
            slide_part = resolve_target("ppt/presentation.xml", rel["target"])
            if slide_part not in names:
                errors.append(f"Slide {idx}: missing part {slide_part}")
                broken_inheritance_count += 1
                continue

            sroot = ET.fromstring(zf.read(slide_part))
            srels = _read_rels(zf, slide_part)
            srels_by_id = {r["id"]: r for r in srels}

            # 1. Verify slide -> layout -> master -> theme chain
            layout_part = None
            master_part = None
            theme_part = None
            notes_part = None
            for r in srels:
                if r["type"] == REL_TYPES["slideLayout"]:
                    layout_part = resolve_target(slide_part, r["target"])
                elif r["type"] == REL_TYPES["notesSlide"]:
                    notes_part = resolve_target(slide_part, r["target"])

            chain_ok = True
            if not layout_part or layout_part not in names:
                chain_ok = False
                errors.append(f"Slide {idx} ({slide_part}): missing or broken slideLayout link")
            else:
                if template_hashes and layout_part in template_hashes:
                    if sha256_bytes(zf.read(layout_part)) != template_hashes[layout_part]:
                        template_mismatch_parts.append(layout_part)
                lrels = _read_rels(zf, layout_part)
                for lr in lrels:
                    if lr["type"] == REL_TYPES["slideMaster"]:
                        master_part = resolve_target(layout_part, lr["target"])
                        break
                if not master_part or master_part not in names:
                    chain_ok = False
                    errors.append(f"Slide {idx}: layout {layout_part} has broken slideMaster link")
                else:
                    if template_hashes and master_part in template_hashes:
                        if sha256_bytes(zf.read(master_part)) != template_hashes[master_part]:
                            template_mismatch_parts.append(master_part)
                    mrels = _read_rels(zf, master_part)
                    for mr in mrels:
                        if mr["type"] == REL_TYPES["theme"]:
                            theme_part = resolve_target(master_part, mr["target"])
                            break
                    if not theme_part or theme_part not in names:
                        chain_ok = False
                        errors.append(f"Slide {idx}: master {master_part} has broken theme link")
                    elif template_hashes and theme_part in template_hashes:
                        if sha256_bytes(zf.read(theme_part)) != template_hashes[theme_part]:
                            template_mismatch_parts.append(theme_part)

            if not chain_ok:
                broken_inheritance_count += 1

            # 2. Verify editability, placeholder bindings, bounds, fonts, images
            cSld = sroot.find(qn("p", "cSld"))
            spTree = cSld.find(qn("p", "spTree")) if cSld is not None else None
            ph_count = 0
            editable_text_chars = 0
            editable_runs = 0
            table_count = 0
            slide_images: List[Dict[str, Any]] = []
            slide_charts: List[Dict[str, Any]] = []
            slide_bounds_issues: List[str] = []
            slide_tiny_fonts: List[float] = []

            if spTree is not None:
                for elem in spTree:
                    ltag = elem.tag.split("}")[-1]
                    if ltag == "sp":
                        nv = elem.find(qn("p", "nvSpPr"))
                        cNvPr = nv.find(qn("p", "cNvPr")) if nv is not None else None
                        sname = cNvPr.attrib.get("name", "") if cNvPr is not None else ""
                        nvPr = nv.find(qn("p", "nvPr")) if nv is not None else None
                        ph = nvPr.find(qn("p", "ph")) if nvPr is not None else None
                        is_footer_like = (
                            (ph is not None and ph.attrib.get("type") in ("ftr", "sldNum", "dt"))
                            or "footer" in sname.lower()
                            or "page number" in sname.lower()
                            or "caption" in sname.lower()
                        )
                        if ph is not None:
                            ph_count += 1
                        bbox = extract_xfrm(elem)
                        if bbox:
                            tol = 12700  # 1pt rounding tolerance
                            if (
                                bbox["x"] < -tol
                                or bbox["y"] < -tol
                                or bbox["x"] + bbox["cx"] > slide_cx + tol
                                or bbox["y"] + bbox["cy"] > slide_cy + tol
                            ):
                                out_of_bounds_shapes += 1
                                slide_bounds_issues.append(f"{sname}: bbox={bbox}")
                        txBody = elem.find(qn("p", "txBody"))
                        if txBody is not None:
                            for r in txBody.iter(qn("a", "r")):
                                t = r.find(qn("a", "t"))
                                if t is not None and t.text and t.text.strip():
                                    editable_runs += 1
                                    editable_text_chars += len(t.text.strip())
                                    rPr = r.find(qn("a", "rPr"))
                                    if rPr is not None and "sz" in rPr.attrib and not is_footer_like:
                                        pt = int(rPr.attrib["sz"]) / 100.0
                                        if pt < min_body_pt:
                                            tiny_font_runs += 1
                                            slide_tiny_fonts.append(pt)
                    elif ltag == "pic":
                        nv = elem.find(qn("p", "nvPicPr"))
                        nvPr = nv.find(qn("p", "nvPr")) if nv is not None else None
                        if nvPr is not None and nvPr.find(qn("p", "ph")) is not None:
                            ph_count += 1
                        blipFill = elem.find(qn("p", "blipFill"))
                        blip = blipFill.find(qn("a", "blip")) if blipFill is not None else None
                        erid = blip.attrib.get(qn("r", "embed"), "") if blip is not None else ""
                        irel = srels_by_id.get(erid)
                        bbox = extract_xfrm(elem)
                        if not irel:
                            errors.append(f"Slide {idx}: picture missing relationship {erid}")
                            continue
                        mpart = resolve_target(slide_part, irel["target"])
                        if mpart not in names:
                            errors.append(f"Slide {idx}: missing media part {mpart}")
                            continue
                        insp = inspect_image_bytes(zf.read(mpart), mpart)
                        if not insp["valid"]:
                            errors.append(f"Slide {idx}: invalid embedded media {mpart} ({insp['error']})")
                            continue
                        total_images_verified += 1
                        dist = None
                        if bbox and bbox["cy"] > 0 and insp["height"]:
                            nat_ar = insp["width"] / float(insp["height"])
                            pl_ar = bbox["cx"] / float(bbox["cy"])
                            dist = round(abs(pl_ar - nat_ar) / nat_ar, 5)
                            if dist > 0.015:
                                distorted_images += 1
                                warnings.append(f"Slide {idx}: image {mpart} aspect distortion {dist:.3%} > 1.5%")
                        # Check for flattened full-slide screenshot anti-pattern
                        if bbox and bbox["cx"] >= slide_cx * 0.96 and bbox["cy"] >= slide_cy * 0.96 and editable_runs == 0:
                            warnings.append(f"Slide {idx}: full-slide image with zero editable text detected ({mpart})")
                        slide_images.append(
                            {
                                "media_part": mpart,
                                "format": insp["format"],
                                "pixel_size": [insp["width"], insp["height"]],
                                "aspect_distortion_ratio": dist,
                            }
                        )
                    elif ltag == "graphicFrame":
                        bbox_gf = extract_xfrm(elem)
                        if bbox_gf:
                            tol = 12700
                            if (
                                bbox_gf["x"] < -tol
                                or bbox_gf["y"] < -tol
                                or bbox_gf["x"] + bbox_gf["cx"] > slide_cx + tol
                                or bbox_gf["y"] + bbox_gf["cy"] > slide_cy + tol
                            ):
                                out_of_bounds_shapes += 1
                                slide_bounds_issues.append(f"graphicFrame: bbox={bbox_gf}")
                        tbl = elem.find(".//" + qn("a", "tbl"))
                        if tbl is not None:
                            table_count += 1
                            for t in tbl.iter(qn("a", "t")):
                                if t.text and t.text.strip():
                                    editable_runs += 1
                                    editable_text_chars += len(t.text.strip())
                        ch = elem.find(".//" + qn("c", "chart"))
                        if ch is not None:
                            crid = ch.attrib.get(qn("r", "id"), "")
                            crel = srels_by_id.get(crid)
                            if not crel:
                                errors.append(f"Slide {idx}: chart missing relationship {crid}")
                                continue
                            cpart = resolve_target(slide_part, crel["target"])
                            if cpart not in names:
                                errors.append(f"Slide {idx}: missing chart part {cpart}")
                                continue
                            if f"/{cpart}" not in ct_overrides:
                                errors.append(f"Slide {idx}: [Content_Types].xml missing Override for /{cpart}")
                            try:
                                croot = ET.fromstring(zf.read(cpart))
                            except Exception as exc:
                                errors.append(f"Slide {idx}: malformed chart XML {cpart}: {exc}")
                                continue
                            if not croot.tag.endswith("chartSpace"):
                                errors.append(f"Slide {idx}: chart part {cpart} root is not c:chartSpace")
                            ch_wbs: List[str] = []
                            for r in _read_rels(zf, cpart):
                                if r.get("target_mode") == "External":
                                    continue
                                dep = resolve_target(cpart, r["target"])
                                if dep not in names:
                                    errors.append(f"Slide {idx}: chart {cpart} missing related part {dep}")
                                    continue
                                if dep.lower().endswith(".xlsx"):
                                    if "xlsx" not in ct_defaults and f"/{dep}" not in ct_overrides:
                                        errors.append(f"Slide {idx}: [Content_Types].xml missing xlsx registration for {dep}")
                                    try:
                                        with zipfile.ZipFile(io.BytesIO(zf.read(dep)), "r") as wz:
                                            if wz.testzip() is not None:
                                                errors.append(f"Slide {idx}: corrupted embedded workbook {dep}")
                                            else:
                                                ch_wbs.append(dep)
                                                total_workbooks_verified += 1
                                    except Exception as exc:
                                        errors.append(f"Slide {idx}: invalid embedded workbook {dep}: {exc}")
                            total_charts_verified += 1
                            slide_charts.append(
                                {
                                    "chart_part": cpart,
                                    "embedded_workbooks": ch_wbs,
                                    "bbox": bbox_gf,
                                }
                            )

            total_ph_bindings += ph_count
            total_editable_runs += editable_runs

            # 3. Verify notesSlide link & content
            notes_ok = False
            notes_chars = 0
            if notes_part and notes_part in names:
                nroot = ET.fromstring(zf.read(notes_part))
                for t in nroot.iter(qn("a", "t")):
                    if t.text and t.text.strip():
                        notes_chars += len(t.text.strip())
                notes_ok = notes_chars > 0
                if notes_ok:
                    total_notes_verified += 1
            else:
                warnings.append(f"Slide {idx}: missing notesSlide link or part")

            if slide_bounds_issues:
                errors.append(f"Slide {idx}: outside slide bounds: " + "; ".join(slide_bounds_issues))
            if slide_tiny_fonts:
                warnings.append(f"Slide {idx}: body text below {min_body_pt} pt")
            if editable_runs == 0:
                errors.append(f"Slide {idx}: zero editable text runs (content may be missing or flattened)")

            slide_reports.append(
                {
                    "slide_index": idx,
                    "slide_part": slide_part,
                    "layout_part": layout_part,
                    "master_part": master_part,
                    "theme_part": theme_part,
                    "inheritance_chain_ok": chain_ok,
                    "placeholder_binding_count": ph_count,
                    "editable_text_runs": editable_runs,
                    "editable_text_chars": editable_text_chars,
                    "table_count": table_count,
                    "chart_count": len(slide_charts),
                    "charts": slide_charts,
                    "images": slide_images,
                    "notes_part": notes_part,
                    "notes_non_empty": notes_ok,
                    "bounds_issues": slide_bounds_issues,
                    "tiny_font_runs_pt": slide_tiny_fonts,
                }
            )

        if template_mismatch_parts:
            uniq = sorted(set(template_mismatch_parts))
            errors.append(f"Template inheritance SHA-256 mismatch on parts: {uniq}")

        src_chart_count = None
        src_wb_count = None
        chart_preservation_ok = True
        if starting_deck_path and starting_deck_path.exists():
            src_chart_count, src_wb_count = _count_pptx_native_charts(starting_deck_path)
            if src_chart_count > 0 and total_charts_verified < src_chart_count:
                chart_preservation_ok = False
                errors.append(
                    f"Native chart loss detected: starting deck ({starting_deck_path.name}) has "
                    f"{src_chart_count} native chart(s), but output has only {total_charts_verified}."
                )
            if src_wb_count > 0 and total_workbooks_verified < src_wb_count:
                chart_preservation_ok = False
                errors.append(
                    f"Embedded chart workbook loss detected: starting deck ({starting_deck_path.name}) has "
                    f"{src_wb_count} embedded workbook(s), but output has only {total_workbooks_verified}."
                )

        checks.extend(
            [
                {
                    "name": "native_charts_and_workbooks",
                    "passed": chart_preservation_ok,
                    "charts_verified": total_charts_verified,
                    "embedded_workbooks_verified": total_workbooks_verified,
                    "starting_deck_charts": src_chart_count,
                    "starting_deck_workbooks": src_wb_count,
                },
                {
                    "name": "slide_layout_master_theme_chain",
                    "passed": broken_inheritance_count == 0 and len(sld_ids) > 0,
                    "slides_checked": len(sld_ids),
                    "broken_count": broken_inheritance_count,
                },
                {
                    "name": "template_fingerprint_match",
                    "passed": len(template_mismatch_parts) == 0,
                    "template_checked": bool(template_hashes),
                    "mismatched_parts": sorted(set(template_mismatch_parts)),
                },
                {
                    "name": "content_editability",
                    "passed": total_editable_runs > 0 and all(s["editable_text_runs"] > 0 for s in slide_reports),
                    "total_editable_runs": total_editable_runs,
                    "total_placeholder_bindings": total_ph_bindings,
                },
                {
                    "name": "media_integrity_and_aspect_ratio",
                    "passed": distorted_images == 0,
                    "images_verified": total_images_verified,
                    "distorted_images": distorted_images,
                },
                {
                    "name": "bounds_and_font_floor",
                    "passed": out_of_bounds_shapes == 0 and tiny_font_runs == 0,
                    "out_of_bounds_shapes": out_of_bounds_shapes,
                    "tiny_font_runs": tiny_font_runs,
                    "min_body_pt": min_body_pt,
                },
                {
                    "name": "speaker_notes_present",
                    "passed": total_notes_verified == len(sld_ids) and len(sld_ids) > 0,
                    "notes_verified": total_notes_verified,
                    "slide_count": len(sld_ids),
                },
            ]
        )

    # Optional evidence map verification
    if evidence_path and evidence_path.exists():
        ev_data = json.loads(evidence_path.read_text(encoding="utf-8"))
        ev_slides = ev_data.get("slides", [])
        count_match = len(ev_slides) == len(slide_reports)
        missing_ev = [
            s["slide_index"]
            for s in ev_slides
            if s["slide_index"] > 1 and not s.get("source_evidence")
        ]
        if not count_match:
            errors.append(f"evidence_map slide count ({len(ev_slides)}) != PPTX slide count ({len(slide_reports)})")
        if missing_ev:
            warnings.append(f"Content slides without source_evidence entries: {missing_ev}")
        checks.append(
            {
                "name": "source_evidence_coverage",
                "passed": count_match and len(missing_ev) == 0,
                "evidence_slides": len(ev_slides),
                "missing_content_slide_indices": missing_ev,
            }
        )

    status = "fail" if errors else ("pass_with_warnings" if warnings else "pass")
    return {
        "status": status,
        "pptx": str(pptx_path),
        "pptx_sha256": sha256_file(pptx_path),
        "template_checked": str(template_path) if template_path else None,
        "slide_size_in": [emu_to_in(slide_cx), emu_to_in(slide_cy)],
        "slide_count": len(slide_reports),
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "slides": slide_reports,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify PPTX OOXML structure, template inheritance, editability, media, and evidence.")
    parser.add_argument("--pptx", required=True, help="Path to generated .pptx")
    parser.add_argument("--template", required=False, help="Path to original template .pptx for master/layout/theme SHA-256 verification")
    parser.add_argument("--evidence", required=False, help="Path to evidence_map.json")
    parser.add_argument("--starting-deck", required=False, help="Optional starting .pptx to verify no native charts/workbooks were lost")
    parser.add_argument("--out", required=False, help="Path to write verify_report.json")
    parser.add_argument("--min-body-pt", type=float, default=11.5, help="Minimum allowed explicit body font size in pt")
    args = parser.parse_args()

    res = verify_pptx(
        pptx_path=Path(args.pptx),
        template_path=Path(args.template) if args.template else None,
        evidence_path=Path(args.evidence) if args.evidence else None,
        starting_deck_path=Path(args.starting_deck) if args.starting_deck else None,
        min_body_pt=args.min_body_pt,
    )
    txt = json.dumps(res, ensure_ascii=False, indent=2)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(txt, encoding="utf-8")
        print(f"[verify_pptx] {res['status']} -> {out_p} (slides={res['slide_count']}, errors={len(res['errors'])}, warnings={len(res['warnings'])})")
    else:
        print(txt)
    return 0 if res["status"] != "fail" else 1


if __name__ == "__main__":
    raise SystemExit(main())
