#!/usr/bin/env python3
"""Independent OOXML verifier for academic PPTX template inheritance, editability, media, and evidence.

Pure Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
from collections import Counter
import io
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ooxml_common import (
    DEFAULT_CLR_MAP,
    EMU_PER_INCH,
    PLACEHOLDER_LEAK_RE,
    POTX_MAIN_CT,
    REL_TYPES,
    boxes_overlap_ratio,
    bullet_plain_text,
    compute_evidence_binding_sha256,
    contrast_ratio,
    emu_to_in,
    extract_slide_canonical_content,
    extract_xfrm,
    get_color_alpha,
    inspect_image_bytes,
    is_dark_color,
    is_full_bleed_shape,
    iter_spTree_shapes_with_xfrm,
    normalize_source_evidence_list,
    normalize_text_for_hash,
    parse_rels_bytes,
    qn,
    rels_path_for,
    resolve_ooxml_color,
    resolve_target,
    rgb_to_hex,
    hex_to_rgb,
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


def _check_mc_ignorable(raw_xml: bytes, part_name: str) -> List[str]:
    """Return error messages for any mc:Ignorable prefix not declared on the XML root element."""
    errs: List[str] = []
    head = raw_xml.decode("utf-8", errors="ignore")[:8192]
    m_root = re.search(r"<[A-Za-z_][A-Za-z0-9._:-]*\b[^>]*>", head)
    if not m_root:
        return errs
    start_tag = m_root.group(0)
    m_ign = re.search(r'\b(?:mc:)?Ignorable="([^"]*)"', start_tag)
    if not m_ign:
        return errs
    declared = set(re.findall(r'xmlns:([A-Za-z_][A-Za-z0-9._-]*)="', start_tag))
    for tok in m_ign.group(1).split():
        if tok not in declared:
            errs.append(f"{part_name}: mc:Ignorable declares undeclared namespace prefix '{tok}'")
    return errs


def _load_theme_colors_from_part(zf: zipfile.ZipFile, theme_part: Optional[str]) -> Dict[str, str]:
    if not theme_part or theme_part not in zf.namelist():
        return {}
    try:
        root = ET.fromstring(zf.read(theme_part))
    except Exception:
        return {}
    colors: Dict[str, str] = {}
    clr = root.find(".//" + qn("a", "clrScheme"))
    if clr is not None:
        for ch in clr:
            tag = ch.tag.split("}")[-1]
            srgb = ch.find(qn("a", "srgbClr"))
            sysc = ch.find(qn("a", "sysClr"))
            if srgb is not None and srgb.attrib.get("val"):
                colors[tag] = "#" + srgb.attrib["val"].upper()
            elif sysc is not None:
                colors[tag] = "#" + (sysc.attrib.get("lastClr") or sysc.attrib.get("val") or "000000").upper()
    return colors


def _resolve_clr_map(root: ET.Element, parent: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    cm_out = dict(parent or DEFAULT_CLR_MAP)
    cm = root.find(qn("p", "clrMap"))
    if cm is not None:
        for k in DEFAULT_CLR_MAP:
            if k in cm.attrib:
                cm_out[k] = cm.attrib[k]
    ovr = root.find(qn("p", "clrMapOvr"))
    if ovr is not None:
        ovm = ovr.find(qn("a", "overrideClrMapping"))
        if ovm is not None:
            for k in DEFAULT_CLR_MAP:
                if k in ovm.attrib:
                    cm_out[k] = ovm.attrib[k]
    return cm_out


def _resolve_bg_hex(root: ET.Element, theme_colors: Dict[str, str], clr_map: Dict[str, str], fallback: Optional[str] = None) -> str:
    cSld = root.find(qn("p", "cSld"))
    bg = cSld.find(qn("p", "bg")) if cSld is not None else None
    if bg is not None:
        bgPr = bg.find(qn("p", "bgPr"))
        if bgPr is not None:
            sf = bgPr.find(qn("a", "solidFill"))
            if sf is not None:
                hx = resolve_ooxml_color(sf, theme_colors, clr_map)
                if hx:
                    return hx
            gf = bgPr.find(qn("a", "gradFill"))
            if gf is not None:
                stops = [resolve_ooxml_color(gs, theme_colors, clr_map) for gs in gf.findall(".//" + qn("a", "gs"))]
                stops_rgb = [hex_to_rgb(s) for s in stops if s]
                if stops_rgb:
                    return "#" + rgb_to_hex(
                        sum(x[0] for x in stops_rgb) / len(stops_rgb),
                        sum(x[1] for x in stops_rgb) / len(stops_rgb),
                        sum(x[2] for x in stops_rgb) / len(stops_rgb),
                    )
        bgRef = bg.find(qn("p", "bgRef"))
        if bgRef is not None:
            hx = resolve_ooxml_color(bgRef, theme_colors, clr_map)
            if hx:
                return hx
    if fallback:
        return fallback
    return theme_colors.get(clr_map.get("bg1", "lt1")) or "#FFFFFF"


def _extract_chart_series_signature(chart_xml: bytes, is_chart_ex: bool = False) -> Dict[str, Any]:
    """Extract normalized chart type, error bars, trendlines, axes, series titles, categories, and values."""
    root = ET.fromstring(chart_xml)
    series_list: List[Dict[str, Any]] = []
    chart_types: List[str] = []
    for cel in root.iter():
        ctag = cel.tag.split("}")[-1]
        if ctag.endswith("Chart") and ctag not in chart_types:
            chart_types.append(ctag)
    if is_chart_ex and not chart_types:
        chart_types.append("chartEx")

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

    axis_titles = []
    for ax_tag in ("catAx", "valAx", "dateAx", "serAx"):
        for ax in root.iter(qn("c", ax_tag)):
            t_el = ax.find(qn("c", "title"))
            if t_el is not None:
                txt = " ".join(t.text.strip() for t in t_el.iter(qn("a", "t")) if t.text and t.text.strip())
                if txt:
                    axis_titles.append(f"{ax_tag}:{txt}")

    for ser in root.iter(qn("c", "ser")):
        tx = ser.find(qn("c", "tx"))
        tx_vals = [(v.text or "").strip() for v in tx.iter(qn("c", "v"))] if tx is not None else []
        tx_forms = [(f.text or "").strip() for f in tx.iter(qn("c", "f"))] if tx is not None else []
        err_bars = []
        for eb in ser.findall(qn("c", "errBars")):
            ed = eb.find(qn("c", "errDir"))
            ebt = eb.find(qn("c", "errBarType"))
            evt = eb.find(qn("c", "errValType"))
            ev = eb.find(qn("c", "val"))
            err_bars.append(
                {
                    "dir": ed.attrib.get("val", "") if ed is not None else "",
                    "barType": ebt.attrib.get("val", "") if ebt is not None else "",
                    "valType": evt.attrib.get("val", "") if evt is not None else "",
                    "val": ev.attrib.get("val", "") if ev is not None else "",
                }
            )
        tl_count = len(ser.findall(qn("c", "trendline")))
        series_list.append(
            {
                "tx_v": tx_vals,
                "tx_f": tx_forms,
                "cat": _pts(ser.find(qn("c", "cat"))),
                "val": _pts(ser.find(qn("c", "val"))),
                "xVal": _pts(ser.find(qn("c", "xVal"))),
                "yVal": _pts(ser.find(qn("c", "yVal"))),
                "bubbleSize": _pts(ser.find(qn("c", "bubbleSize"))),
                "errBars": err_bars,
                "trendline_count": tl_count,
            }
        )

    if not series_list:
        fallback_vals = [(v.text or "").strip() for v in root.iter() if v.tag.endswith("}v") and v.text]
        series_list.append({"fallback_v": fallback_vals})

    payload = {
        "chart_types": sorted(chart_types),
        "axis_titles": axis_titles,
        "series": series_list,
    }
    sig_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return {
        "chart_types": sorted(chart_types),
        "axis_titles": axis_titles,
        "series": series_list,
        "series_sha256": sha256_bytes(sig_json.encode("utf-8")),
    }


def _extract_workbook_signature(wb_bytes: bytes) -> Dict[str, Any]:
    """Extract SHA-256 and normalized worksheet cell values/formulas from an embedded .xlsx."""
    wb_sha = sha256_bytes(wb_bytes)
    sheets_cells: List[Tuple[str, List[Tuple[str, str]]]] = []
    parse_error: Optional[str] = None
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
                        else:
                            f_el = next((ch for ch in c_el if ch.tag.endswith("}f") or ch.tag == "f"), None)
                            if f_el is not None and f_el.text:
                                val_str = "=" + f_el.text.strip()
                    if val_str != "":
                        cells.append((ref, val_str))
                sheets_cells.append((sname, cells))
    except Exception as exc:
        parse_error = str(exc)
    cells_json = json.dumps(sheets_cells, ensure_ascii=False, sort_keys=True)
    return {
        "sha256": wb_sha,
        "cells": sheets_cells,
        "cells_sha256": sha256_bytes(cells_json.encode("utf-8")),
        "parse_error": parse_error,
    }


def _extract_pptx_native_chart_details(pptx_path: Path) -> List[Dict[str, Any]]:
    """Extract native chart (c:chart and cx:chart) series and embedded workbook signatures across all slides."""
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
            cSld = sroot.find(qn("p", "cSld"))
            spTree = cSld.find(qn("p", "spTree")) if cSld is not None else None
            if spTree is None:
                continue
            for elem, _abs_box in iter_spTree_shapes_with_xfrm(spTree):
                if elem.tag.split("}")[-1] != "graphicFrame":
                    continue
                ch = elem.find(".//" + qn("c", "chart"))
                is_chart_ex = False
                if ch is None:
                    ch = elem.find(".//" + qn("cx", "chart"))
                    is_chart_ex = ch is not None
                if ch is None:
                    continue
                crid = ch.attrib.get(qn("r", "id"), "")
                crel = srels.get(crid)
                if not crel:
                    continue
                cpart = resolve_target(spart, crel["target"])
                if cpart not in names:
                    continue
                c_bytes = zf.read(cpart)
                try:
                    series_sig = _extract_chart_series_signature(c_bytes, is_chart_ex=is_chart_ex)
                except Exception:
                    series_sig = {"chart_types": [], "series": [], "series_sha256": ""}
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
                        "is_chart_ex": is_chart_ex,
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
    spec_path: Optional[Path] = None,
    min_body_pt: float = 11.5,
    min_table_pt: float = 9.5,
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

    template_missing_error = False
    if template_path is not None and not template_path.is_file():
        errors.append(f"Explicitly specified template does not exist: {template_path}")
        template_missing_error = True
    starting_missing_error = False
    if starting_deck_path is not None and not starting_deck_path.is_file():
        errors.append(f"Explicitly specified starting deck does not exist: {starting_deck_path}")
        starting_missing_error = True
    template_hashes = _extract_part_hashes(template_path) if (template_path and template_path.is_file()) else {}

    slide_reports: List[Dict[str, Any]] = []
    live_slide_content: Dict[int, Dict[str, Any]] = {}
    live_wb_sha_by_part: Dict[str, str] = {}
    layout_name_by_part: Dict[str, str] = {}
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

        pres_raw = zf.read("ppt/presentation.xml")
        ign_errors: List[str] = _check_mc_ignorable(pres_raw, "ppt/presentation.xml")
        pres_root = ET.fromstring(pres_raw)
        pres_rels = {r["id"]: r for r in _read_rels(zf, "ppt/presentation.xml")}
        sldSz = pres_root.find(qn("p", "sldSz"))
        slide_cx = int(sldSz.attrib.get("cx", 12192000)) if sldSz is not None else 12192000
        slide_cy = int(sldSz.attrib.get("cy", 6858000)) if sldSz is not None else 6858000

        sldIdLst = pres_root.find(qn("p", "sldIdLst"))
        sld_ids = sldIdLst.findall(qn("p", "sldId")) if sldIdLst is not None else []
        valid_sld_ids = {s.attrib.get("id", "") for s in sld_ids if s.attrib.get("id")}
        if not sld_ids:
            errors.append("Presentation has zero slides in sldIdLst")

        # Check dangling custom shows and p14:sectionLst slide ID references
        dangling_pres_refs: List[str] = []
        cust_lst = pres_root.find(qn("p", "custShowLst"))
        if cust_lst is not None:
            for s_el in cust_lst.iter(qn("p", "sld")):
                s_rid = s_el.attrib.get(qn("r", "id"), "")
                if s_rid and s_rid not in pres_rels:
                    dangling_pres_refs.append(f"custShowLst references missing rId '{s_rid}'")
        for sec_el in pres_root.iter():
            if sec_el.tag.endswith("}sectionLst"):
                for sid_el in sec_el.iter():
                    if sid_el.tag.endswith("}sldId"):
                        sid_val = sid_el.attrib.get("id", "")
                        if sid_val and sid_val not in valid_sld_ids:
                            dangling_pres_refs.append(f"sectionLst references missing slide id '{sid_val}'")
        if dangling_pres_refs:
            errors.extend(dangling_pres_refs)

        # Check all-parts dangling internal relationships
        dangling_rels: List[str] = []
        for rname in sorted(n for n in names if n.endswith(".rels")):
            if rname == "_rels/.rels":
                src_part = ""
            else:
                # e.g. ppt/slides/_rels/slide1.xml.rels -> ppt/slides/slide1.xml
                src_part = rname.replace("/_rels/", "/").rsplit(".rels", 1)[0]
            try:
                for rel_entry in parse_rels_bytes(zf.read(rname)):
                    if rel_entry.get("target_mode") == "External":
                        continue
                    raw_t = (rel_entry.get("target") or "").split("#", 1)[0]
                    if not raw_t:
                        continue
                    tgt_part = resolve_target(src_part, raw_t)
                    if tgt_part not in names:
                        dangling_rels.append(f"{rname} ({rel_entry.get('id')}) -> missing '{tgt_part}'")
            except Exception as exc:
                dangling_rels.append(f"{rname}: parse error {exc}")
        if dangling_rels:
            errors.append(f"Dangling internal relationship(s): {dangling_rels[:10]}")

        total_ph_bindings = 0
        total_unresolved_ph = 0
        total_editable_runs = 0
        total_images_verified = 0
        total_charts_verified = 0
        total_workbooks_verified = 0
        total_notes_verified = 0
        out_of_bounds_shapes = 0
        tiny_font_runs = 0
        tiny_table_font_runs = 0
        distorted_images = 0
        broken_inheritance_count = 0
        template_mismatch_parts: List[str] = []
        layout_ph_cache: Dict[str, List[Dict[str, Optional[str]]]] = {}
        layout_ctx_cache: Dict[str, Dict[str, Any]] = {}
        master_ctx_cache: Dict[str, Dict[str, Any]] = {}
        out_chart_details: List[Dict[str, Any]] = []
        referenced_charts: set[str] = set()
        referenced_embeddings: set[str] = set()
        referenced_media: set[str] = set()
        overlap_warnings_count = 0
        decor_occlusion_count = 0
        contrast_warnings_count = 0
        placeholder_leak_count = 0
        notes_echo_count = 0

        ct_defaults: set[str] = set()
        ct_overrides: set[str] = set()
        pres_main_ct: Optional[str] = None
        if "[Content_Types].xml" in names:
            ct_root = ET.fromstring(zf.read("[Content_Types].xml"))
            for el in ct_root:
                if el.tag.endswith("Default"):
                    ct_defaults.add(el.attrib.get("Extension", "").lower())
                elif el.tag.endswith("Override"):
                    pn = el.attrib.get("PartName", "")
                    ct_overrides.add(pn)
                    if pn == "/ppt/presentation.xml":
                        pres_main_ct = el.attrib.get("ContentType", "")
        if pptx_path.suffix.lower() == ".pptx" and pres_main_ct == POTX_MAIN_CT:
            errors.append("Output .pptx declares .potx template main ContentType instead of presentation.main+xml")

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

            slide_raw = zf.read(slide_part)
            ign_errors.extend(_check_mc_ignorable(slide_raw, slide_part))
            sroot = ET.fromstring(slide_raw)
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
            layout_ctx: Dict[str, Any] = {"bg_hex": "#FFFFFF", "theme_colors": {}, "clr_map": dict(DEFAULT_CLR_MAP), "decor": []}
            if layout_part and layout_part in names:
                if layout_part not in layout_ph_cache:
                    l_xml_root = ET.fromstring(zf.read(layout_part))
                    l_csld = l_xml_root.find(qn("p", "cSld"))
                    layout_name_by_part[layout_part] = l_csld.attrib.get("name", "") if l_csld is not None else ""
                    layout_ph_cache[layout_part] = _extract_layout_placeholders(l_xml_root)
                    m_ctx: Dict[str, Any] = {"bg_hex": "#FFFFFF", "theme_colors": {}, "clr_map": dict(DEFAULT_CLR_MAP), "decor": []}
                    if master_part and master_part in names:
                        if master_part not in master_ctx_cache:
                            m_xml_root = ET.fromstring(zf.read(master_part))
                            tcols = _load_theme_colors_from_part(zf, theme_part)
                            mcmap = _resolve_clr_map(m_xml_root)
                            mbg = _resolve_bg_hex(m_xml_root, tcols, mcmap)
                            m_decor: List[Dict[str, Any]] = []
                            m_sp = m_xml_root.find(qn("p", "cSld") + "/" + qn("p", "spTree"))
                            for mel, mb in iter_spTree_shapes_with_xfrm(m_sp):
                                mltag = mel.tag.split("}")[-1]
                                if mltag not in ("sp", "pic", "graphicFrame") or not mb or is_full_bleed_shape(mb, slide_cx, slide_cy):
                                    continue
                                mnvt = {"sp": "nvSpPr", "pic": "nvPicPr", "graphicFrame": "nvGraphicFramePr"}[mltag]
                                mnv = mel.find(qn("p", mnvt))
                                mnvPr = mnv.find(qn("p", "nvPr")) if mnv is not None else None
                                if mnvPr is not None and mnvPr.find(qn("p", "ph")) is not None:
                                    continue
                                mspPr = mel.find(qn("p", "spPr"))
                                msf = mspPr.find(qn("a", "solidFill")) if mspPr is not None else None
                                if mltag != "pic" and mspPr is not None and mspPr.find(qn("a", "noFill")) is not None:
                                    continue
                                m_alpha = get_color_alpha(msf) if msf is not None else 1.0
                                if m_alpha < 0.25:
                                    continue
                                mcnv = mnv.find(qn("p", "cNvPr")) if mnv is not None else None
                                m_decor.append({
                                    "name": mcnv.attrib.get("name", "master_decor") if mcnv is not None else "master_decor",
                                    "bbox": mb,
                                    "is_image": mltag == "pic",
                                    "fill_hex": resolve_ooxml_color(msf, tcols, mcmap) if msf is not None else None,
                                })
                            master_ctx_cache[master_part] = {"bg_hex": mbg, "theme_colors": tcols, "clr_map": mcmap, "decor": m_decor}
                        m_ctx = master_ctx_cache[master_part]
                    lcmap = _resolve_clr_map(l_xml_root, m_ctx["clr_map"])
                    lbg = _resolve_bg_hex(l_xml_root, m_ctx["theme_colors"], lcmap, fallback=m_ctx["bg_hex"])
                    show_msp = l_xml_root.attrib.get("showMasterSp", "1") != "0"
                    l_decor: List[Dict[str, Any]] = list(m_ctx["decor"]) if show_msp else []
                    l_sp = l_xml_root.find(qn("p", "cSld") + "/" + qn("p", "spTree"))
                    for lel, lb in iter_spTree_shapes_with_xfrm(l_sp):
                        lltag = lel.tag.split("}")[-1]
                        if lltag not in ("sp", "pic", "graphicFrame") or not lb or is_full_bleed_shape(lb, slide_cx, slide_cy):
                            continue
                        lnvt = {"sp": "nvSpPr", "pic": "nvPicPr", "graphicFrame": "nvGraphicFramePr"}[lltag]
                        lnv = lel.find(qn("p", lnvt))
                        lnvPr = lnv.find(qn("p", "nvPr")) if lnv is not None else None
                        if lnvPr is not None and lnvPr.find(qn("p", "ph")) is not None:
                            continue
                        lspPr = lel.find(qn("p", "spPr"))
                        lsf = lspPr.find(qn("a", "solidFill")) if lspPr is not None else None
                        if lltag != "pic" and lspPr is not None and lspPr.find(qn("a", "noFill")) is not None:
                            continue
                        l_alpha = get_color_alpha(lsf) if lsf is not None else 1.0
                        if l_alpha < 0.25:
                            continue
                        lcnv = lnv.find(qn("p", "cNvPr")) if lnv is not None else None
                        l_decor.append({
                            "name": lcnv.attrib.get("name", "layout_decor") if lcnv is not None else "layout_decor",
                            "bbox": lb,
                            "is_image": lltag == "pic",
                            "fill_hex": resolve_ooxml_color(lsf, m_ctx["theme_colors"], lcmap) if lsf is not None else None,
                        })
                    layout_ctx_cache[layout_part] = {"bg_hex": lbg, "theme_colors": m_ctx["theme_colors"], "clr_map": lcmap, "decor": l_decor}
                layout_phs = layout_ph_cache[layout_part]
                layout_ctx = layout_ctx_cache[layout_part]

            slide_clr_map = _resolve_clr_map(sroot, layout_ctx["clr_map"])
            slide_bg_hex = _resolve_bg_hex(sroot, layout_ctx["theme_colors"], slide_clr_map, fallback=layout_ctx["bg_hex"])
            slide_decor = layout_ctx["decor"]

            # 2. Verify editability, placeholder bindings, bounds, fonts, images, overlap, decor, contrast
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
            slide_tiny_table_fonts: List[float] = []
            content_boxes_for_overlap: List[Dict[str, Any]] = []
            slide_text_lines: List[str] = []
            slide_leaks: List[str] = []
            slide_contrast_issues: List[str] = []
            slide_decor_issues: List[str] = []
            slide_overlap_issues: List[str] = []

            # Also track images referenced by master/layout so we don't mark logos as orphaned media
            for ctx_part in (master_part, layout_part):
                if ctx_part and ctx_part in names:
                    for cr in _read_rels(zf, ctx_part):
                        if cr["type"] == REL_TYPES["image"] and cr.get("target_mode") != "External":
                            referenced_media.add(resolve_target(ctx_part, cr["target"]))

            if spTree is not None:
                for elem, bbox in iter_spTree_shapes_with_xfrm(spTree):
                    ltag = elem.tag.split("}")[-1]
                    if ltag == "sp":
                        nv = elem.find(qn("p", "nvSpPr"))
                        cNvPr = nv.find(qn("p", "cNvPr")) if nv is not None else None
                        sname = cNvPr.attrib.get("name", "") if cNvPr is not None else ""
                        nvPr = nv.find(qn("p", "nvPr")) if nv is not None else None
                        ph = nvPr.find(qn("p", "ph")) if nvPr is not None else None
                        is_ftr_or_num = ph is not None and ph.attrib.get("type") in ("ftr", "sldNum", "dt")
                        is_footer_like = (
                            is_ftr_or_num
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
                        spPr_el = elem.find(qn("p", "spPr"))
                        sp_fill_el = spPr_el.find(qn("a", "solidFill")) if spPr_el is not None else None
                        shape_bg_hex = resolve_ooxml_color(sp_fill_el, layout_ctx["theme_colors"], slide_clr_map) if sp_fill_el is not None else slide_bg_hex
                        if shape_bg_hex is None:
                            shape_bg_hex = slide_bg_hex
                        has_non_empty_text = False
                        if txBody is not None:
                            for p_el in txBody.findall(qn("a", "p")):
                                p_txt_parts: List[str] = []
                                for r in p_el.iter(qn("a", "r")):
                                    t = r.find(qn("a", "t"))
                                    if t is not None and t.text and t.text.strip():
                                        has_non_empty_text = True
                                        txt_s = t.text.strip()
                                        p_txt_parts.append(txt_s)
                                        editable_runs += 1
                                        editable_text_chars += len(txt_s)
                                        if PLACEHOLDER_LEAK_RE.search(txt_s):
                                            slide_leaks.append(f"{sname}: '{txt_s[:60]}'")
                                        rPr = r.find(qn("a", "rPr"))
                                        run_pt = None
                                        is_bold = False
                                        if rPr is not None:
                                            is_bold = rPr.attrib.get("b") == "1"
                                            if "sz" in rPr.attrib:
                                                run_pt = int(rPr.attrib["sz"]) / 100.0
                                                if not is_footer_like and run_pt < min_body_pt:
                                                    tiny_font_runs += 1
                                                    slide_tiny_fonts.append(run_pt)
                                            # Explicit run color WCAG contrast audit
                                            r_sf = rPr.find(qn("a", "solidFill"))
                                            if r_sf is not None:
                                                fg_hex = resolve_ooxml_color(r_sf, layout_ctx["theme_colors"], slide_clr_map)
                                                if fg_hex and shape_bg_hex:
                                                    # If footer/num sits inside a dark master footer band, measure against band fill!
                                                    eff_bg = shape_bg_hex
                                                    if is_footer_like and bbox and sp_fill_el is None:
                                                        for dz in slide_decor:
                                                            if dz.get("fill_hex") and boxes_overlap_ratio(bbox, dz["bbox"])[1] > 0.5:
                                                                eff_bg = dz["fill_hex"]
                                                                break
                                                    cr = contrast_ratio(fg_hex, eff_bg)
                                                    is_large = (run_pt is not None and (run_pt >= 18.0 or (is_bold and run_pt >= 14.0)))
                                                    req_cr = 3.0 if is_large else 4.5
                                                    if cr < req_cr:
                                                        slide_contrast_issues.append(f"{sname}: {fg_hex} on {eff_bg} = {cr:.2f}:1 (< {req_cr})")
                                p_joined = " ".join(p_txt_parts).strip()
                                if p_joined and not is_footer_like:
                                    slide_text_lines.append(p_joined)
                        if bbox and has_non_empty_text and not is_full_bleed_shape(bbox, slide_cx, slide_cy):
                            content_boxes_for_overlap.append({"name": sname, "bbox": bbox, "is_footer_like": is_footer_like, "is_ftr_or_num": is_ftr_or_num})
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
                        if not irel:
                            errors.append(f"Slide {idx}: picture missing relationship {erid}")
                            continue
                        mpart = resolve_target(slide_part, irel["target"])
                        if mpart not in names:
                            errors.append(f"Slide {idx}: missing media part {mpart}")
                            continue
                        referenced_media.add(mpart)
                        insp = inspect_image_bytes(zf.read(mpart), mpart)
                        if not insp["valid"]:
                            errors.append(f"Slide {idx}: invalid embedded media {mpart} ({insp['error']})")
                            continue
                        total_images_verified += 1
                        dist = None
                        eff_w = int(insp.get("display_width") or insp["width"])
                        eff_h = int(insp.get("display_height") or insp["height"])
                        if bbox and bbox["cy"] > 0 and eff_h:
                            nat_ar = eff_w / float(eff_h)
                            pl_ar = bbox["cx"] / float(bbox["cy"])
                            dist = round(abs(pl_ar - nat_ar) / nat_ar, 5)
                            if dist > 0.015:
                                distorted_images += 1
                                warnings.append(f"Slide {idx}: image {mpart} aspect distortion {dist:.3%} > 1.5%")
                        if bbox and not is_full_bleed_shape(bbox, slide_cx, slide_cy):
                            content_boxes_for_overlap.append({"name": pname or mpart, "bbox": bbox, "is_footer_like": False, "is_ftr_or_num": False})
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
                        bbox_gf = bbox
                        if bbox_gf:
                            tol = 12700
                            if (
                                bbox_gf["x"] < -tol
                                or bbox_gf["y"] < -tol
                                or bbox_gf["x"] + bbox_gf["cx"] > slide_cx + tol
                                or bbox_gf["y"] + bbox_gf["cy"] > slide_cy + tol
                            ):
                                out_of_bounds_shapes += 1
                                slide_bounds_issues.append(f"graphicFrame({gname}): bbox={bbox_gf}")
                            content_boxes_for_overlap.append({"name": gname or "graphicFrame", "bbox": bbox_gf, "is_footer_like": False, "is_ftr_or_num": False})
                        tbl = elem.find(".//" + qn("a", "tbl"))
                        if tbl is not None:
                            table_count += 1
                            row_h_sum = 0
                            for tr in tbl.findall(qn("a", "tr")):
                                if tr.attrib.get("h", "").isdigit():
                                    row_h_sum += int(tr.attrib["h"])
                                for tc in tr.findall(qn("a", "tc")):
                                    tcPr = tc.find(qn("a", "tcPr"))
                                    c_sf = tcPr.find(qn("a", "solidFill")) if tcPr is not None else None
                                    cell_bg = resolve_ooxml_color(c_sf, layout_ctx["theme_colors"], slide_clr_map) if c_sf is not None else slide_bg_hex
                                    for r in tc.iter(qn("a", "r")):
                                        t = r.find(qn("a", "t"))
                                        if t is not None and t.text and t.text.strip():
                                            txt_s = t.text.strip()
                                            editable_runs += 1
                                            editable_text_chars += len(txt_s)
                                            if PLACEHOLDER_LEAK_RE.search(txt_s):
                                                slide_leaks.append(f"table({gname}): '{txt_s[:60]}'")
                                            rPr = r.find(qn("a", "rPr"))
                                            if rPr is not None:
                                                c_pt = int(rPr.attrib["sz"]) / 100.0 if "sz" in rPr.attrib else None
                                                if c_pt is not None and c_pt < min_table_pt:
                                                    tiny_table_font_runs += 1
                                                    slide_tiny_table_fonts.append(c_pt)
                                                r_sf = rPr.find(qn("a", "solidFill"))
                                                if r_sf is not None and cell_bg:
                                                    cfg = resolve_ooxml_color(r_sf, layout_ctx["theme_colors"], slide_clr_map)
                                                    if cfg:
                                                        cr = contrast_ratio(cfg, cell_bg)
                                                        if cr < 4.5:
                                                            slide_contrast_issues.append(f"table({gname}): {cfg} on {cell_bg} = {cr:.2f}:1 (< 4.5)")
                            if bbox_gf and row_h_sum > 0 and bbox_gf["y"] + row_h_sum > slide_cy + 12700:
                                out_of_bounds_shapes += 1
                                slide_bounds_issues.append(f"table({gname}) row_h_sum exceeds slide height ({bbox_gf['y'] + row_h_sum} > {slide_cy})")
                        ch = elem.find(".//" + qn("c", "chart"))
                        is_chart_ex = False
                        if ch is None:
                            ch = elem.find(".//" + qn("cx", "chart"))
                            is_chart_ex = ch is not None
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
                            referenced_charts.add(cpart)
                            if f"/{cpart}" not in ct_overrides:
                                errors.append(f"Slide {idx}: [Content_Types].xml missing Override for /{cpart}")
                            try:
                                c_raw = zf.read(cpart)
                                croot = ET.fromstring(c_raw)
                            except Exception as exc:
                                errors.append(f"Slide {idx}: malformed chart XML {cpart}: {exc}")
                                continue
                            if not croot.tag.endswith("chartSpace"):
                                errors.append(f"Slide {idx}: chart part {cpart} root is not c:chartSpace/cx:chartSpace")
                            series_sig = _extract_chart_series_signature(c_raw, is_chart_ex=is_chart_ex)
                            ch_wbs: List[str] = []
                            ch_wb_sigs: List[Dict[str, Any]] = []
                            for r in _read_rels(zf, cpart):
                                if r.get("target_mode") == "External":
                                    continue
                                dep = resolve_target(cpart, r["target"])
                                if dep not in names:
                                    errors.append(f"Slide {idx}: chart {cpart} missing related part {dep}")
                                    continue
                                if dep.lower().endswith((".xlsx", ".xls")):
                                    referenced_embeddings.add(dep)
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
                                "is_chart_ex": is_chart_ex,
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
                                    "is_chart_ex": is_chart_ex,
                                    "chart_sha256": ch_entry["chart_sha256"],
                                    "series_sha256": ch_entry["series_sha256"],
                                    "embedded_workbooks": ch_wbs,
                                    "bbox": bbox_gf,
                                }
                            )

            # Check pairwise foreground shape overlap (> 15% of smaller box)
            for i in range(len(content_boxes_for_overlap)):
                for j in range(i + 1, len(content_boxes_for_overlap)):
                    a_it = content_boxes_for_overlap[i]
                    b_it = content_boxes_for_overlap[j]
                    _inter, ratio = boxes_overlap_ratio(a_it["bbox"], b_it["bbox"])
                    if ratio > 0.15:
                        overlap_warnings_count += 1
                        slide_overlap_issues.append(f"{a_it['name']} <-> {b_it['name']} ({ratio:.1%})")

            # Check foreground content occlusion against master/layout non-full-bleed decor shapes
            for item in content_boxes_for_overlap:
                for dz in slide_decor:
                    db = dz["bbox"]
                    # Allow footer/sldNum to sit intentionally inside a bottom footer band
                    if item["is_ftr_or_num"] or ("footer" in item["name"].lower()) or ("page number" in item["name"].lower()):
                        if db["y"] >= int(slide_cy * 0.78) and db["cx"] >= int(slide_cx * 0.60):
                            continue
                    _inter, ratio = boxes_overlap_ratio(item["bbox"], db)
                    if ratio > 0.12:
                        decor_occlusion_count += 1
                        slide_decor_issues.append(f"{item['name']} overlaps decor '{dz['name']}' ({ratio:.1%})")

            total_ph_bindings += ph_count
            total_unresolved_ph += len(slide_unresolved_phs)
            if slide_unresolved_phs:
                errors.append(
                    f"Slide {idx} ({slide_part}): unresolved placeholder binding(s) against {layout_part}: {slide_unresolved_phs}"
                )
            total_editable_runs += editable_runs

            # 3. Verify notesSlide link, content, and echo ratio
            notes_ok = False
            notes_chars = 0
            notes_joined = ""
            if notes_part and notes_part in names:
                nroot = ET.fromstring(zf.read(notes_part))
                nt_list: List[str] = []
                for t in nroot.iter(qn("a", "t")):
                    if t.text and t.text.strip():
                        nt_list.append(t.text.strip())
                        notes_chars += len(t.text.strip())
                notes_joined = "\n".join(nt_list)
                notes_ok = notes_chars > 0
                if notes_ok:
                    total_notes_verified += 1
                if notes_ok and len(slide_text_lines) >= 2:
                    notes_norm = re.sub(r"\s+", " ", notes_joined).strip().lower()
                    echoed = sum(1 for ln in slide_text_lines if len(ln) >= 12 and re.sub(r"\s+", " ", ln).strip().lower() in notes_norm)
                    if echoed >= max(2, int(round(len(slide_text_lines) * 0.75))):
                        notes_echo_count += 1
                        warnings.append(f"Slide {idx}: speaker notes appear to echo slide text verbatim ({echoed}/{len(slide_text_lines)} lines)")
            else:
                warnings.append(f"Slide {idx}: missing notesSlide link or part")

            if slide_bounds_issues:
                errors.append(f"Slide {idx}: outside slide bounds: " + "; ".join(slide_bounds_issues))
            if slide_tiny_fonts:
                warnings.append(f"Slide {idx}: body text below {min_body_pt} pt")
            if slide_tiny_table_fonts:
                warnings.append(f"Slide {idx}: table text below {min_table_pt} pt ({min(slide_tiny_table_fonts):.1f}pt)")
            if slide_overlap_issues:
                warnings.append(f"Slide {idx}: overlapping content shapes: " + "; ".join(slide_overlap_issues[:5]))
            if slide_decor_issues:
                warnings.append(f"Slide {idx}: content occludes master/layout decor: " + "; ".join(slide_decor_issues[:5]))
            if slide_contrast_issues:
                contrast_warnings_count += len(slide_contrast_issues)
                warnings.append(f"Slide {idx}: low WCAG contrast: " + "; ".join(slide_contrast_issues[:5]))
            if slide_leaks:
                placeholder_leak_count += len(slide_leaks)
                warnings.append(f"Slide {idx}: template placeholder leak(s): " + "; ".join(slide_leaks[:5]))
            if editable_runs == 0:
                errors.append(f"Slide {idx}: zero editable text runs (content may be missing or flattened)")

            n_xml_bytes = zf.read(notes_part) if (notes_part and notes_part in names) else None
            canon_live = extract_slide_canonical_content(
                slide_raw,
                n_xml_bytes,
                slide_part,
                srels_by_id,
                lambda p: zf.read(p) if p in names else None,
            )
            live_slide_content[idx] = canon_live
            for ch_s in slide_charts:
                for wp in ch_s.get("embedded_workbooks", []):
                    if wp in names and wp not in live_wb_sha_by_part:
                        live_wb_sha_by_part[wp] = sha256_bytes(zf.read(wp))

            slide_reports.append(
                {
                    "slide_index": idx,
                    "slide_part": slide_part,
                    "layout_part": layout_part,
                    "layout_name": layout_name_by_part.get(layout_part, "") if layout_part else "",
                    "master_part": master_part,
                    "theme_part": theme_part,
                    "bg_hex": slide_bg_hex,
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
                    "tiny_table_font_runs_pt": slide_tiny_table_fonts,
                    "overlap_issues": slide_overlap_issues,
                    "decor_occlusion_issues": slide_decor_issues,
                    "contrast_issues": slide_contrast_issues,
                    "placeholder_leaks": slide_leaks,
                }
            )

        if ign_errors:
            errors.extend(ign_errors)

        # Detect orphaned chart/embedding parts (potential stale template data leak)
        orphan_charts = sorted(n for n in names if n.startswith("ppt/charts/") and n.endswith(".xml") and not n.endswith(("style.xml", "colors.xml")) and not re.search(r"/(?:style|colors)\d+\.xml$", n) and n not in referenced_charts)
        orphan_embs = sorted(n for n in names if n.startswith("ppt/embeddings/") and n.lower().endswith((".xlsx", ".xls", ".bin")) and n not in referenced_embeddings)
        orphan_media = sorted(n for n in names if n.startswith("ppt/media/") and n not in referenced_media)
        if orphan_charts or orphan_embs:
            errors.append(f"Orphaned unreferenced chart/embedding parts retained: charts={orphan_charts}, embeddings={orphan_embs}")
        if orphan_media:
            warnings.append(f"Orphaned unreferenced media parts present: {orphan_media[:10]}")

        if template_mismatch_parts:
            uniq = sorted(set(template_mismatch_parts))
            errors.append(f"Template inheritance SHA-256 mismatch on parts: {uniq}")

        src_chart_count = None
        src_wb_count = None
        src_chart_details: List[Dict[str, Any]] = []
        chart_preservation_ok = True
        if starting_deck_path and starting_deck_path.is_file():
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
                    "passed": chart_preservation_ok and not starting_missing_error,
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
                    "passed": len(template_mismatch_parts) == 0 and not template_missing_error,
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
                    "notes_echo_warnings": notes_echo_count,
                },
                {
                    "name": "ooxml_package_hygiene",
                    "passed": len(ign_errors) == 0 and len(dangling_pres_refs) == 0 and len(dangling_rels) == 0 and not orphan_charts and not orphan_embs and pres_main_ct != POTX_MAIN_CT,
                    "ignorable_errors": len(ign_errors),
                    "dangling_pres_refs": len(dangling_pres_refs),
                    "dangling_rels": len(dangling_rels),
                    "orphan_charts": orphan_charts,
                    "orphan_embeddings": orphan_embs,
                },
                {
                    "name": "visual_layout_quality_advisory",
                    "passed": overlap_warnings_count == 0 and decor_occlusion_count == 0 and contrast_warnings_count == 0 and tiny_table_font_runs == 0 and placeholder_leak_count == 0,
                    "overlap_warnings": overlap_warnings_count,
                    "decor_occlusion_warnings": decor_occlusion_count,
                    "contrast_warnings": contrast_warnings_count,
                    "tiny_table_font_runs": tiny_table_font_runs,
                    "placeholder_leaks": placeholder_leak_count,
                },
            ]
        )

    actual_pptx_sha = sha256_file(pptx_path)
    ev_data: Optional[Dict[str, Any]] = None
    sp_data: Optional[Dict[str, Any]] = None
    ev_slides: List[Dict[str, Any]] = []
    ev_by_idx: Dict[int, Dict[str, Any]] = {}
    slide_by_idx = {s["slide_index"]: s for s in slide_reports}
    total_actual_slides = len(slide_reports)

    # Load and strictly validate explicit --evidence path (missing/invalid cannot silently pass)
    if evidence_path is not None:
        ev_load_errors: List[str] = []
        if not evidence_path.is_file():
            ev_load_errors.append(f"Explicitly specified evidence_map does not exist: {evidence_path}")
        else:
            try:
                loaded_ev = json.loads(evidence_path.read_text(encoding="utf-8"))
                if not isinstance(loaded_ev, dict):
                    ev_load_errors.append(f"evidence_map root must be a JSON object: {evidence_path}")
                else:
                    ev_data = loaded_ev
            except Exception as exc:
                ev_load_errors.append(f"Failed to parse evidence_map JSON ({evidence_path}): {exc}")
        if ev_load_errors:
            errors.extend(ev_load_errors)
            checks.append(
                {
                    "name": "source_evidence_coverage",
                    "passed": False,
                    "evidence_slides": 0,
                    "load_errors": ev_load_errors,
                }
            )

    # Load and strictly validate explicit --spec path (missing/invalid cannot silently pass)
    spec_load_errors: List[str] = []
    if spec_path is not None:
        if not spec_path.is_file():
            spec_load_errors.append(f"Explicitly specified spec JSON does not exist: {spec_path}")
        else:
            try:
                loaded_sp = json.loads(spec_path.read_text(encoding="utf-8"))
                if not isinstance(loaded_sp, dict):
                    spec_load_errors.append(f"spec root must be a JSON object: {spec_path}")
                else:
                    sp_data = loaded_sp
            except Exception as exc:
                spec_load_errors.append(f"Failed to parse spec JSON ({spec_path}): {exc}")
        if spec_load_errors:
            errors.extend(spec_load_errors)
            checks.append(
                {
                    "name": "spec_constraints",
                    "passed": False,
                    "violations": spec_load_errors,
                }
            )

    # Evidence map verification: exact 1..N coverage (zero dup/gap), immutable bindings, media/chart/notes/text hashes
    if ev_data is not None:
        raw_ev_slides = ev_data.get("slides")
        index_errors: List[str] = []
        binding_errors: List[str] = []
        missing_ev: List[int] = []
        layout_mismatches: List[str] = []
        chart_mapping_mismatches: List[str] = []
        figure_mapping_mismatches: List[str] = []

        if not isinstance(raw_ev_slides, list):
            index_errors.append("evidence_map.slides must be a list")
            ev_slides = []
        else:
            ev_slides = [x for x in raw_ev_slides if isinstance(x, dict)]
            if len(ev_slides) != len(raw_ev_slides):
                index_errors.append("evidence_map.slides contains non-object entry")

        count_match = len(ev_slides) == total_actual_slides
        if not count_match:
            index_errors.append(f"evidence_map slide count ({len(ev_slides)}) != PPTX slide count ({total_actual_slides})")
        if ev_data.get("slide_count") is not None and ev_data.get("slide_count") != total_actual_slides:
            index_errors.append(f"evidence_map.slide_count ({ev_data.get('slide_count')}) != PPTX slide count ({total_actual_slides})")

        raw_indices: List[int] = []
        for pos, ev_s in enumerate(ev_slides, start=1):
            s_idx = ev_s.get("slide_index")
            if isinstance(s_idx, bool) or not isinstance(s_idx, int):
                index_errors.append(f"evidence_map entry #{pos} has invalid non-integer slide_index: {s_idx!r}")
                continue
            raw_indices.append(s_idx)
            ev_by_idx.setdefault(s_idx, ev_s)

        idx_counts = Counter(raw_indices)
        dup_indices = sorted(k for k, v in idx_counts.items() if v > 1)
        expected_set = set(range(1, total_actual_slides + 1))
        missing_indices = sorted(expected_set - set(raw_indices))
        extra_indices = sorted(set(raw_indices) - expected_set)
        if dup_indices:
            index_errors.append(f"evidence_map contains duplicate slide_index value(s): {dup_indices}")
        if missing_indices:
            index_errors.append(f"evidence_map is missing slide_index value(s): {missing_indices}")
        if extra_indices:
            index_errors.append(f"evidence_map contains out-of-range slide_index value(s): {extra_indices}")
        errors.extend(index_errors)

        # Top-level immutable hashes when recorded in evidence_map
        if ev_data.get("pptx_sha256") and ev_data["pptx_sha256"] != actual_pptx_sha:
            msg = f"evidence_map pptx_sha256 mismatch: expected {ev_data['pptx_sha256'][:16]}..., got {actual_pptx_sha[:16]}... (PPTX modified after generation)"
            binding_errors.append(msg)
            errors.append(msg)
        if ev_data.get("evidence_binding_sha256"):
            recomputed_ev_sha = compute_evidence_binding_sha256(ev_data)
            if recomputed_ev_sha != ev_data["evidence_binding_sha256"]:
                msg = f"evidence_map internal binding hash mismatch (evidence_binding_sha256 tampered)"
                binding_errors.append(msg)
                errors.append(msg)
        if ev_data.get("template_sha256") and template_path and template_path.is_file():
            tpl_sha = sha256_file(template_path)
            if ev_data["template_sha256"] != tpl_sha:
                msg = f"evidence_map template_sha256 mismatch vs template '{template_path.name}'"
                binding_errors.append(msg)
                errors.append(msg)

        out_chart_by_slide_part = {(c["slide_index"], c["chart_part"]): c for c in out_chart_details}
        src_chart_by_part = {c["chart_part"]: c for c in src_chart_details}

        for ev_s in ev_slides:
            s_idx = ev_s.get("slide_index")
            if isinstance(s_idx, bool) or not isinstance(s_idx, int):
                continue
            if s_idx > 1 and not ev_s.get("source_evidence"):
                missing_ev.append(s_idx)
            actual_s = slide_by_idx.get(s_idx)
            if actual_s is None:
                continue
            if ev_s.get("slide_part") and actual_s.get("slide_part") != ev_s["slide_part"]:
                msg = f"Slide {s_idx}: actual slide_part ({actual_s.get('slide_part')}) != evidence_map slide_part ({ev_s['slide_part']})"
                binding_errors.append(msg)
                errors.append(msg)
            if ev_s.get("notes_part") and actual_s.get("notes_part") != ev_s["notes_part"]:
                msg = f"Slide {s_idx}: actual notes_part ({actual_s.get('notes_part')}) != evidence_map notes_part ({ev_s['notes_part']})"
                binding_errors.append(msg)
                errors.append(msg)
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

            # Per-slide immutable content/notes/figures/charts binding check
            cb = ev_s.get("content_binding")
            canon_live = live_slide_content.get(s_idx)
            if isinstance(cb, dict) and canon_live is not None:
                actual_b = canon_live["binding"]
                for field in (
                    "slide_xml_sha256",
                    "notes_xml_sha256",
                    "visible_text_sha256",
                    "table_text_sha256",
                    "notes_text_sha256",
                    "images",
                    "charts",
                    "content_sha256",
                ):
                    if field in cb and cb[field] != actual_b[field]:
                        msg = f"Slide {s_idx}: content_binding.{field} mismatch vs actual PPTX (content/notes/media tampered)"
                        binding_errors.append(msg)
                        errors.append(msg)

            # Per-figure media hash check
            if canon_live is not None:
                live_img_by_part = {im["media_part"]: im["sha256"] for im in canon_live["images"]}
                for ev_fig in ev_s.get("figures", []):
                    if not isinstance(ev_fig, dict) or ev_fig.get("status") != "embedded":
                        continue
                    mpart = ev_fig.get("media_part")
                    msha = ev_fig.get("media_sha256")
                    if mpart and mpart not in live_img_by_part:
                        msg = f"Slide {s_idx}: evidence_map figure '{mpart}' missing from slide"
                        figure_mapping_mismatches.append(msg)
                        errors.append(msg)
                    elif mpart and msha and live_img_by_part[mpart] != msha:
                        msg = f"Slide {s_idx}: figure '{mpart}' sha256 mismatch vs evidence_map"
                        figure_mapping_mismatches.append(msg)
                        errors.append(msg)

            # Per-chart & embedded workbook identity check
            for ev_ch in ev_s.get("native_charts", []):
                if not isinstance(ev_ch, dict) or ev_ch.get("status") != "migrated_native":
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
                wb_sha_map = ev_ch.get("embedded_workbook_sha256s")
                if isinstance(wb_sha_map, dict):
                    for wp, exp_sha in wb_sha_map.items():
                        act_sha = live_wb_sha_by_part.get(wp)
                        if act_sha != exp_sha:
                            msg = f"Slide {s_idx}: embedded workbook '{wp}' sha256 mismatch vs evidence_map"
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

        if missing_ev:
            warnings.append(f"Content slides without source_evidence entries: {missing_ev}")

        checks.append(
            {
                "name": "source_evidence_coverage",
                "passed": (
                    count_match
                    and len(index_errors) == 0
                    and len(missing_ev) == 0
                    and len(binding_errors) == 0
                    and len(layout_mismatches) == 0
                    and len(chart_mapping_mismatches) == 0
                    and len(figure_mapping_mismatches) == 0
                ),
                "evidence_slides": len(ev_slides),
                "duplicate_slide_indices": dup_indices,
                "missing_slide_indices": missing_indices,
                "extra_slide_indices": extra_indices,
                "missing_content_slide_indices": missing_ev,
                "binding_mismatches": binding_errors,
                "layout_mismatches": layout_mismatches,
                "figure_mapping_mismatches": figure_mapping_mismatches,
                "chart_mapping_mismatches": chart_mapping_mismatches,
            }
        )

    # Spec verification: slide count constraints, layout_locked, spec_sha256, source_evidence & live content consistency
    if sp_data is not None:
        c_dict = sp_data.get("constraints") if isinstance(sp_data.get("constraints"), dict) else {}
        spec_errs: List[str] = []
        spec_slides = sp_data.get("slides") if isinstance(sp_data.get("slides"), list) else []

        for opt in (sp_data, c_dict):
            for k in ("fixed_slide_count", "slide_count", "exact_slides"):
                v = opt.get(k)
                if v is not None and not isinstance(v, bool) and total_actual_slides != int(v):
                    spec_errs.append(f"Spec constraint {k}={v} violated (actual slides={total_actual_slides})")
            mv = opt.get("max_slides")
            if mv is not None and not isinstance(mv, bool) and total_actual_slides > int(mv):
                spec_errs.append(f"Spec constraint max_slides={mv} violated (actual slides={total_actual_slides})")

        # Map each 1-based spec slide index to its output slide index(es) (supports --auto-split)
        spec_to_out_slides: Dict[int, List[int]] = {}
        if ev_slides and all(
            isinstance(e.get("original_slide_index"), int) and not isinstance(e.get("original_slide_index"), bool)
            for e in ev_slides
        ):
            for e in ev_slides:
                oi = e["original_slide_index"]
                si = e.get("slide_index")
                if isinstance(si, int) and not isinstance(si, bool) and si in slide_by_idx:
                    spec_to_out_slides.setdefault(oi, []).append(si)
            for oi in spec_to_out_slides:
                spec_to_out_slides[oi] = sorted(set(spec_to_out_slides[oi]))
        elif len(spec_slides) == total_actual_slides:
            for oi in range(1, total_actual_slides + 1):
                spec_to_out_slides[oi] = [oi]

        # Validate spec <-> evidence_map identity & source_evidence locators
        if ev_data is not None:
            if ev_data.get("spec_sha256"):
                actual_spec_sha = sha256_bytes(spec_path.read_bytes())  # type: ignore[union-attr]
                if ev_data["spec_sha256"] != actual_spec_sha:
                    spec_errs.append(f"evidence_map spec_sha256 mismatch vs spec '{spec_path.name}'")  # type: ignore[union-attr]
            if sp_data.get("case_id") is not None and ev_data.get("case_id") is not None:
                if str(sp_data["case_id"]) != str(ev_data["case_id"]):
                    spec_errs.append(f"evidence_map case_id ({ev_data.get('case_id')}) != spec case_id ({sp_data.get('case_id')})")
            expected_spec_set = set(range(1, len(spec_slides) + 1))
            mapped_spec_set = set(spec_to_out_slides.keys())
            if spec_to_out_slides and mapped_spec_set != expected_spec_set:
                spec_errs.append(
                    f"evidence_map original_slide_index coverage mismatch: missing={sorted(expected_spec_set - mapped_spec_set)}, extra={sorted(mapped_spec_set - expected_spec_set)}"
                )

        # Cross-check layout_locked, source_evidence, title, claim, bullets, tables, and notes against live PPTX + evidence_map
        global_locked = any(
            bool(opt.get(k))
            for opt in (sp_data, c_dict)
            for k in ("layout_locked", "fixed_layout", "locked_layout")
        )
        for oi, s_spec in enumerate(spec_slides, start=1):
            if not isinstance(s_spec, dict):
                continue
            out_idxs = spec_to_out_slides.get(oi, [])
            if not out_idxs:
                spec_errs.append(f"Spec slide {oi} is not mapped to any output slide")
                continue

            slide_locked = global_locked or any(bool(s_spec.get(k)) for k in ("layout_locked", "fixed_layout", "locked_layout"))
            req_lay_name = s_spec.get("layout_name")
            if slide_locked and req_lay_name:
                for si in out_idxs:
                    act_lname = slide_by_idx[si].get("layout_name", "")
                    if act_lname.strip() != str(req_lay_name).strip():
                        spec_errs.append(
                            f"Spec slide {oi} (output slide {si}): layout_locked exact layout_name '{req_lay_name}' != actual '{act_lname}'"
                        )

            exp_title = normalize_text_for_hash(s_spec.get("title", ""))
            exp_claim = normalize_text_for_hash(s_spec.get("claim", "")) or exp_title
            exp_src_ev = normalize_source_evidence_list(s_spec.get("source_evidence", []))

            if ev_data is not None:
                for si in out_idxs:
                    ev_s = ev_by_idx.get(si)
                    if ev_s is None:
                        continue
                    act_ev_src = normalize_source_evidence_list(ev_s.get("source_evidence", []))
                    if act_ev_src != exp_src_ev:
                        spec_errs.append(
                            f"Output slide {si} (spec slide {oi}): evidence_map source_evidence does not match spec source_evidence"
                        )
                    ev_t = normalize_text_for_hash(ev_s.get("title", ""))
                    if len(out_idxs) > 1:
                        ev_t_base = re.sub(r"\s+\(\d+/\d+\)$", "", ev_t)
                        if ev_t_base != exp_title:
                            spec_errs.append(f"Output slide {si} (spec slide {oi}): evidence_map title '{ev_t}' != spec title '{exp_title}'")
                    elif ev_t != exp_title:
                        spec_errs.append(f"Output slide {si} (spec slide {oi}): evidence_map title '{ev_t}' != spec title '{exp_title}'")
                    ev_c = normalize_text_for_hash(ev_s.get("claim", ""))
                    if len(out_idxs) > 1 and not normalize_text_for_hash(s_spec.get("claim", "")):
                        ev_c = re.sub(r"\s+\(\d+/\d+\)$", "", ev_c)
                    if ev_c and exp_claim and ev_c != exp_claim:
                        spec_errs.append(f"Output slide {si} (spec slide {oi}): evidence_map claim mismatch vs spec")

            # Live PPTX content cross-check (catches tampering even if evidence_map hashes are stripped!)
            union_vis = " \n ".join(
                t for si in out_idxs for t in live_slide_content.get(si, {}).get("visible_texts", [])
            )
            union_notes = " \n ".join(
                t for si in out_idxs for t in live_slide_content.get(si, {}).get("notes_texts", [])
            )
            if exp_title and exp_title not in union_vis:
                spec_errs.append(f"Spec slide {oi} (output {out_idxs}): expected title '{exp_title[:80]}' missing or altered in PPTX")
            for b_key in ("bullets", "left_bullets", "right_bullets"):
                for b_item in s_spec.get(b_key) or []:
                    bt = normalize_text_for_hash(bullet_plain_text(b_item))
                    if bt and bt not in union_vis:
                        spec_errs.append(
                            f"Spec slide {oi} (output {out_idxs}): {b_key} text missing or altered in PPTX: '{bt[:80]}'"
                        )
            for h_key in ("subtitle", "meta_line", "left_heading", "right_heading"):
                ht = normalize_text_for_hash(s_spec.get(h_key, ""))
                if ht and ht not in union_vis:
                    spec_errs.append(
                        f"Spec slide {oi} (output {out_idxs}): {h_key} text missing or altered in PPTX: '{ht[:80]}'"
                    )
            tbl_spec = s_spec.get("table")
            if isinstance(tbl_spec, dict):
                live_row_set = {
                    tuple(row)
                    for si in out_idxs
                    for tbl in live_slide_content.get(si, {}).get("tables", [])
                    for row in tbl
                }
                if tbl_spec.get("headers"):
                    exp_hdr = tuple(normalize_text_for_hash(h) for h in tbl_spec["headers"])
                    if exp_hdr not in live_row_set:
                        spec_errs.append(f"Spec slide {oi} (output {out_idxs}): table header missing or altered in PPTX")
                for r_idx_t, r_vals in enumerate(tbl_spec.get("rows") or [], start=1):
                    exp_row = tuple(normalize_text_for_hash(c) for c in r_vals)
                    if exp_row not in live_row_set:
                        spec_errs.append(f"Spec slide {oi} (output {out_idxs}): table row {r_idx_t} missing or altered in PPTX")
            sp_notes_raw = str(s_spec.get("speaker_notes", "") or "").strip()
            if sp_notes_raw:
                for nline in sp_notes_raw.splitlines():
                    nn = normalize_text_for_hash(nline)
                    if nn and nn not in union_notes:
                        spec_errs.append(
                            f"Spec slide {oi} (output {out_idxs}): speaker_notes line missing or altered in PPTX: '{nn[:80]}'"
                        )

        if spec_errs:
            errors.extend(spec_errs)
            # Reflect spec <-> evidence/content mismatches in source_evidence_coverage check too
            ev_spec_mismatches = [
                msg for msg in spec_errs
                if not msg.startswith("Spec constraint ") and "layout_locked exact layout_name" not in msg
            ]
            if ev_spec_mismatches:
                for chk in checks:
                    if chk.get("name") == "source_evidence_coverage":
                        chk["passed"] = False
                        chk.setdefault("spec_evidence_mismatches", []).extend(ev_spec_mismatches)
        checks.append({"name": "spec_constraints", "passed": len(spec_errs) == 0, "violations": spec_errs})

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
    parser.add_argument("--spec", required=False, help="Optional deck_spec.json to verify slide count constraints")
    parser.add_argument("--out", required=False, help="Path to write verify_report.json")
    parser.add_argument("--min-body-pt", type=float, default=11.5, help="Minimum allowed explicit body font size in pt")
    parser.add_argument("--min-table-pt", type=float, default=9.5, help="Minimum allowed explicit table font size in pt")
    args = parser.parse_args()

    res = verify_pptx(
        pptx_path=Path(args.pptx),
        template_path=Path(args.template) if args.template else None,
        evidence_path=Path(args.evidence) if args.evidence else None,
        starting_deck_path=Path(args.starting_deck) if args.starting_deck else None,
        spec_path=Path(args.spec) if args.spec else None,
        min_body_pt=args.min_body_pt,
        min_table_pt=args.min_table_pt,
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
