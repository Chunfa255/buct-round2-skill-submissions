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


CONTENT_PH_TYPES = {"obj", "body", "pic", "tbl", "chart"}


def _extract_layout_placeholders(layout_root: ET.Element) -> List[Dict[str, Optional[str]]]:
    """Extract all <p:ph> (type, idx) definitions from a slideLayout XML root."""
    out: List[Dict[str, Optional[str]]] = []
    for ph in layout_root.iter(qn("p", "ph")):
        out.append(
            {
                "type": ph.attrib.get("type"),
                "idx": ph.attrib.get("idx"),
            }
        )
    return out


def _ph_types_compatible(slide_type: Optional[str], layout_type: Optional[str]) -> bool:
    st = slide_type or "obj"
    lt = layout_type or "obj"
    if st == lt:
        return True
    # In OOXML, a generic content placeholder (default type 'obj') can host body/pic/tbl/chart
    if lt == "obj" and st in CONTENT_PH_TYPES:
        return True
    if st == "obj" and lt in CONTENT_PH_TYPES:
        return True
    return False


def _resolve_slide_placeholder(
    ph: ET.Element,
    layout_phs: List[Dict[str, Optional[str]]],
) -> bool:
    """Return True iff slide <p:ph> validly resolves to a placeholder on its slideLayout."""
    s_type = ph.attrib.get("type")
    s_idx = ph.attrib.get("idx")

    if s_idx is not None:
        for lph in layout_phs:
            if lph["idx"] == s_idx and _ph_types_compatible(s_type, lph["type"]):
                return True
        return False

    # No idx specified on slide placeholder: match by type with layout ph lacking a conflicting idx
    for lph in layout_phs:
        if lph["idx"] in (None, "0"):
            if s_type is not None:
                if lph["type"] == s_type:
                    return True
            else:
                if lph["type"] in (None, "obj"):
                    return True
    return False


def _extract_chart_series_signature(chart_xml: bytes) -> Dict[str, Any]:
    """Extract normalized series titles, categories, and values from a c:chartSpace XML."""
    root = ET.fromstring(chart_xml)
    series_list: List[Dict[str, Any]] = []

    def _pts(parent: Optional[ET.Element]) -> List[Tuple[str, str]]:
        if parent is None:
            return []
        pts: List[Tuple[str, str]] = []
        for pt in parent.iter(qn("c", "pt")):
            v = pt.find(qn("c", "v"))
            pts.append((pt.attrib.get("idx", ""), (v.text or "").strip() if v is not None else ""))
        if not pts:
            for v in parent.iter(qn("c", "v")):
                pts.append(("", (v.text or "").strip()))
        return pts

    for ser in root.iter(qn("c", "ser")):
        tx = ser.find(qn("c", "tx"))
        tx_vals = [(v.text or "").strip() for v in tx.iter(qn("c", "v"))] if tx is not None else []
        tx_forms = [(f.text or "").strip() for f in tx.iter(qn("c", "f"))] if tx is not None else []
        series_list.append(
            {
                "tx_v": tx_vals,
                "tx_f": tx_forms,
                "cat": _pts(ser.find(qn("c", "cat"))),
                "val": _pts(ser.find(qn("c", "val"))),
                "xVal": _pts(ser.find(qn("c", "xVal"))),
                "yVal": _pts(ser.find(qn("c", "yVal"))),
            }
        )

    if not series_list:
        fallback_vals = [(v.text or "").strip() for v in root.iter(qn("c", "v"))]
        series_list.append({"fallback_v": fallback_vals})

    sig_json = json.dumps(series_list, ensure_ascii=False, sort_keys=True)
    return {
        "series": series_list,
        "series_sha256": sha256_bytes(sig_json.encode("utf-8")),
    }


def _extract_workbook_signature(wb_bytes: bytes) -> Dict[str, Any]:
    """Extract SHA-256 and normalized worksheet cell values from an embedded .xlsx."""
    wb_sha = sha256_bytes(wb_bytes)
    sheets_cells: List[Tuple[str, List[Tuple[str, str]]]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(wb_bytes), "r") as wz:
            wnames = set(wz.namelist())
            shared_strings: List[str] = []
            if "xl/sharedStrings.xml" in wnames:
                ss_root = ET.fromstring(wz.read("xl/sharedStrings.xml"))
                for si in ss_root:
                    if si.tag.endswith("si"):
                        texts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                        shared_strings.append("".join(texts))
            for sname in sorted(n for n in wnames if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")):
                sroot = ET.fromstring(wz.read(sname))
                cells: List[Tuple[str, str]] = []
                for c_el in sroot.iter():
                    if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                        continue
                    ref = c_el.attrib.get("r", "")
                    ctype = c_el.attrib.get("t", "")
                    val_str = ""
                    if ctype == "inlineStr":
                        val_str = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t")
                    else:
                        v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                        if v_el is not None and v_el.text is not None:
                            raw_v = v_el.text.strip()
                            if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared_strings):
                                val_str = shared_strings[int(raw_v)]
                            else:
                                val_str = raw_v
                    if val_str != "":
                        cells.append((ref, val_str))
                sheets_cells.append((sname, cells))
    except Exception:
        pass
    cells_json = json.dumps(sheets_cells, ensure_ascii=False, sort_keys=True)
    return {
        "sha256": wb_sha,
        "cells": sheets_cells,
        "cells_sha256": sha256_bytes(cells_json.encode("utf-8")),
    }


def _extract_pptx_native_chart_details(pptx_path: Path) -> List[Dict[str, Any]]:
    """Extract native chart series and embedded workbook signatures across all slides in pptx_path."""
    details: List[Dict[str, Any]] = []
    with zipfile.ZipFile(pptx_path, "r") as zf:
        names = set(zf.namelist())
        if "ppt/presentation.xml" not in names:
            return details
        pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
        pres_rels = {r["id"]: r for r in _read_rels(zf, "ppt/presentation.xml")}
        sldIdLst = pres_root.find(qn("p", "sldIdLst"))
        if sldIdLst is None:
            return details
        for s_idx, sldId in enumerate(sldIdLst.findall(qn("p", "sldId")), start=1):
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
                if cpart not in names:
                    continue
                c_bytes = zf.read(cpart)
                try:
                    series_sig = _extract_chart_series_signature(c_bytes)
                except Exception:
                    series_sig = {"series": [], "series_sha256": ""}
                wb_sigs: List[Dict[str, Any]] = []
                for r in _read_rels(zf, cpart):
                    if r.get("target_mode") == "External":
                        continue
                    tgt = resolve_target(cpart, r["target"])
                    if tgt in names and (
                        r["type"] in (REL_TYPES["package"], REL_TYPES["oleObject"])
                        or tgt.lower().endswith((".xlsx", ".xls"))
                    ):
                        wb_sig = _extract_workbook_signature(zf.read(tgt))
                        wb_sig["part"] = tgt
                        wb_sigs.append(wb_sig)
                details.append(
                    {
                        "slide_index": s_idx,
                        "chart_part": cpart,
                        "chart_sha256": sha256_bytes(c_bytes),
                        "series_sig": series_sig,
                        "workbooks": wb_sigs,
                    }
                )
    return details


def _workbooks_match(src_wbs: List[Dict[str, Any]], out_wbs: List[Dict[str, Any]]) -> bool:
    """Check that every source embedded workbook is matched by an output workbook with same sha256 or cells."""
    if not src_wbs:
        return True
    if len(out_wbs) < len(src_wbs):
        return False
    used: set[int] = set()
    for swb in src_wbs:
        matched_i = None
        for i, owb in enumerate(out_wbs):
            if i in used:
                continue
            if owb["sha256"] == swb["sha256"]:
                matched_i = i
                break
            if swb["cells"] and owb["cells_sha256"] == swb["cells_sha256"]:
                matched_i = i
                break
        if matched_i is None:
            return False
        used.add(matched_i)
    return True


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
        total_unresolved_ph = 0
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
        layout_ph_cache: Dict[str, List[Dict[str, Optional[str]]]] = {}
        out_chart_details: List[Dict[str, Any]] = []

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

            layout_phs: List[Dict[str, Optional[str]]] = []
            if layout_part and layout_part in names:
                if layout_part not in layout_ph_cache:
                    layout_ph_cache[layout_part] = _extract_layout_placeholders(ET.fromstring(zf.read(layout_part)))
                layout_phs = layout_ph_cache[layout_part]

            # 2. Verify editability, placeholder bindings, bounds, fonts, images
            cSld = sroot.find(qn("p", "cSld"))
            spTree = cSld.find(qn("p", "spTree")) if cSld is not None else None
            ph_count = 0
            slide_unresolved_phs: List[Dict[str, Optional[str]]] = []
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
                            if layout_part and not _resolve_slide_placeholder(ph, layout_phs):
                                slide_unresolved_phs.append(
                                    {
                                        "shape": sname,
                                        "type": ph.attrib.get("type"),
                                        "idx": ph.attrib.get("idx"),
                                    }
                                )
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
                        cNvPr = nv.find(qn("p", "cNvPr")) if nv is not None else None
                        pname = cNvPr.attrib.get("name", "") if cNvPr is not None else ""
                        nvPr = nv.find(qn("p", "nvPr")) if nv is not None else None
                        pic_ph = nvPr.find(qn("p", "ph")) if nvPr is not None else None
                        if pic_ph is not None:
                            ph_count += 1
                            if layout_part and not _resolve_slide_placeholder(pic_ph, layout_phs):
                                slide_unresolved_phs.append(
                                    {
                                        "shape": pname,
                                        "type": pic_ph.attrib.get("type"),
                                        "idx": pic_ph.attrib.get("idx"),
                                    }
                                )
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
                        nv_gf = elem.find(qn("p", "nvGraphicFramePr"))
                        cNvPr_gf = nv_gf.find(qn("p", "cNvPr")) if nv_gf is not None else None
                        gname = cNvPr_gf.attrib.get("name", "") if cNvPr_gf is not None else ""
                        nvPr_gf = nv_gf.find(qn("p", "nvPr")) if nv_gf is not None else None
                        gf_ph = nvPr_gf.find(qn("p", "ph")) if nvPr_gf is not None else None
                        if gf_ph is not None:
                            ph_count += 1
                            if layout_part and not _resolve_slide_placeholder(gf_ph, layout_phs):
                                slide_unresolved_phs.append(
                                    {
                                        "shape": gname,
                                        "type": gf_ph.attrib.get("type"),
                                        "idx": gf_ph.attrib.get("idx"),
                                    }
                                )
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
                                c_raw = zf.read(cpart)
                                croot = ET.fromstring(c_raw)
                            except Exception as exc:
                                errors.append(f"Slide {idx}: malformed chart XML {cpart}: {exc}")
                                continue
                            if not croot.tag.endswith("chartSpace"):
                                errors.append(f"Slide {idx}: chart part {cpart} root is not c:chartSpace")
                            series_sig = _extract_chart_series_signature(c_raw)
                            ch_wbs: List[str] = []
                            ch_wb_sigs: List[Dict[str, Any]] = []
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
                                        wb_raw = zf.read(dep)
                                        with zipfile.ZipFile(io.BytesIO(wb_raw), "r") as wz:
                                            if wz.testzip() is not None:
                                                errors.append(f"Slide {idx}: corrupted embedded workbook {dep}")
                                            else:
                                                ch_wbs.append(dep)
                                                wb_sig = _extract_workbook_signature(wb_raw)
                                                wb_sig["part"] = dep
                                                ch_wb_sigs.append(wb_sig)
                                                total_workbooks_verified += 1
                                    except Exception as exc:
                                        errors.append(f"Slide {idx}: invalid embedded workbook {dep}: {exc}")
                            total_charts_verified += 1
                            ch_entry = {
                                "slide_index": idx,
                                "chart_part": cpart,
                                "chart_sha256": sha256_bytes(c_raw),
                                "series_sha256": series_sig["series_sha256"],
                                "series_sig": series_sig,
                                "embedded_workbooks": ch_wbs,
                                "workbooks": ch_wb_sigs,
                                "bbox": bbox_gf,
                            }
                            out_chart_details.append(ch_entry)
                            slide_charts.append(
                                {
                                    "chart_part": cpart,
                                    "chart_sha256": ch_entry["chart_sha256"],
                                    "series_sha256": ch_entry["series_sha256"],
                                    "embedded_workbooks": ch_wbs,
                                    "bbox": bbox_gf,
                                }
                            )

            total_ph_bindings += ph_count
            total_unresolved_ph += len(slide_unresolved_phs)
            if slide_unresolved_phs:
                errors.append(
                    f"Slide {idx} ({slide_part}): unresolved placeholder binding(s) against {layout_part}: {slide_unresolved_phs}"
                )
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
                    "unresolved_placeholder_bindings": slide_unresolved_phs,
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
        src_chart_details: List[Dict[str, Any]] = []
        chart_preservation_ok = True
        if starting_deck_path and starting_deck_path.exists():
            src_chart_details = _extract_pptx_native_chart_details(starting_deck_path)
            src_chart_count = len(src_chart_details)
            src_wb_count = sum(len(c["workbooks"]) for c in src_chart_details)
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
            # Match each source chart by series content AND embedded workbook identity/content
            matched_out_indices: set[int] = set()
            for sc in src_chart_details:
                found_idx = None
                for oi, oc in enumerate(out_chart_details):
                    if oi in matched_out_indices:
                        continue
                    if (
                        oc["series_sha256"] == sc["series_sig"]["series_sha256"]
                        and _workbooks_match(sc["workbooks"], oc["workbooks"])
                    ):
                        found_idx = oi
                        break
                if found_idx is None:
                    chart_preservation_ok = False
                    errors.append(
                        f"Native chart series/workbook mismatch: starting deck slide {sc['slide_index']} "
                        f"chart '{sc['chart_part']}' (series_sha256={sc['series_sig']['series_sha256'][:12]}, "
                        f"workbooks={[w['sha256'][:12] for w in sc['workbooks']]}) not matched by any output chart "
                        f"(output charts={[(c['chart_part'], c['series_sha256'][:12], [w['sha256'][:12] for w in c['workbooks']]) for c in out_chart_details]})."
                    )
                else:
                    matched_out_indices.add(found_idx)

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
                    "passed": broken_inheritance_count == 0 and total_unresolved_ph == 0 and len(sld_ids) > 0,
                    "slides_checked": len(sld_ids),
                    "broken_count": broken_inheritance_count,
                    "unresolved_placeholder_count": total_unresolved_ph,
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

    # Optional evidence map verification (slide count, source_evidence, actual layout/master, and chart mappings)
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

        slide_by_idx = {s["slide_index"]: s for s in slide_reports}
        out_chart_by_slide_part = {(c["slide_index"], c["chart_part"]): c for c in out_chart_details}
        src_chart_by_part = {c["chart_part"]: c for c in src_chart_details}
        layout_mismatches: List[str] = []
        chart_mapping_mismatches: List[str] = []

        for ev_s in ev_slides:
            s_idx = ev_s.get("slide_index")
            actual_s = slide_by_idx.get(s_idx)
            if actual_s is None:
                continue
            ev_layout = ev_s.get("layout_part")
            if ev_layout and actual_s.get("layout_part") != ev_layout:
                msg = f"Slide {s_idx}: actual layout_part ({actual_s.get('layout_part')}) != evidence_map layout_part ({ev_layout})"
                layout_mismatches.append(msg)
                errors.append(msg)
            ev_master = ev_s.get("master_part")
            if ev_master and actual_s.get("master_part") != ev_master:
                msg = f"Slide {s_idx}: actual master_part ({actual_s.get('master_part')}) != evidence_map master_part ({ev_master})"
                layout_mismatches.append(msg)
                errors.append(msg)
            for ev_ch in ev_s.get("native_charts", []):
                if ev_ch.get("status") != "migrated_native":
                    continue
                dst_part = ev_ch.get("chart_part")
                actual_ch = out_chart_by_slide_part.get((s_idx, dst_part))
                if actual_ch is None:
                    msg = f"Slide {s_idx}: evidence_map chart '{dst_part}' not found on slide"
                    chart_mapping_mismatches.append(msg)
                    errors.append(msg)
                    continue
                if ev_ch.get("chart_sha256") and actual_ch["chart_sha256"] != ev_ch["chart_sha256"]:
                    msg = f"Slide {s_idx}: chart '{dst_part}' sha256 mismatch vs evidence_map"
                    chart_mapping_mismatches.append(msg)
                    errors.append(msg)
                src_part = ev_ch.get("source_chart_part")
                if src_part and src_part in src_chart_by_part:
                    sc = src_chart_by_part[src_part]
                    if (
                        actual_ch["series_sha256"] != sc["series_sig"]["series_sha256"]
                        or not _workbooks_match(sc["workbooks"], actual_ch["workbooks"])
                    ):
                        msg = f"Slide {s_idx}: chart '{dst_part}' does not match source chart '{src_part}' series/workbook"
                        chart_mapping_mismatches.append(msg)
                        errors.append(msg)

        checks.append(
            {
                "name": "source_evidence_coverage",
                "passed": count_match and len(missing_ev) == 0 and len(layout_mismatches) == 0 and len(chart_mapping_mismatches) == 0,
                "evidence_slides": len(ev_slides),
                "missing_content_slide_indices": missing_ev,
                "layout_mismatches": layout_mismatches,
                "chart_mapping_mismatches": chart_mapping_mismatches,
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
