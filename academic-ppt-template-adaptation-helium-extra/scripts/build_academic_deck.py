#!/usr/bin/env python3
"""Build an editable, template-inheriting academic PPTX from a structured deck spec.

Pure Python 3.9+ stdlib OOXML engine:
- Preserves real template slideMasters, slideLayouts, theme, and placeholder bindings.
- Enforces readable typography ladder and explicit overflow detection/optional auto-split.
- Embeds validated charts/figures with strict aspect-ratio preservation; flags corrupted/missing figures explicitly.
- Supports editable OOXML tables, speaker notes, and per-slide source evidence mapping.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from inspect_template import inspect_pptx
from ooxml_common import (
    CHARTEX_CONTENT_TYPE,
    CONTENT_TYPES,
    EMU_PER_INCH,
    EMU_PER_PT,
    EXTRA_EXT_CONTENT_TYPES,
    IMAGE_EXT_CONTENT_TYPES,
    NS,
    POTX_MAIN_CT,
    PPTX_MAIN_CT,
    REL_TYPES,
    bullet_plain_text,
    capture_xml_ns_map,
    char_width_em,
    choose_font_size_ladder,
    compute_evidence_binding_sha256,
    contrast_ratio,
    detect_ooxml_lang,
    emu_to_in,
    ensure_contrast_color,
    estimate_paragraph_lines,
    extract_slide_canonical_content,
    fit_aspect_contain,
    inspect_image_bytes,
    is_dark_color,
    iter_spTree_shapes_with_xfrm,
    normalize_bullet_item,
    parse_rels_bytes,
    pick_readable_text_color,
    pt_to_hundredths,
    qn,
    rels_path_for,
    resolve_target,
    serialize_xml_with_ns,
    sha256_bytes,
    sha256_file,
)

TITLE_LADDER_PT = [28.0, 24.0, 20.0, 18.0]
COVER_TITLE_LADDER_PT = [36.0, 32.0, 28.0, 24.0]
SUBTITLE_LADDER_PT = [20.0, 18.0, 16.0, 14.0]
BODY_LADDER_PT = [18.0, 16.0, 14.0, 12.0]
TABLE_LADDER_PT = [13.0, 12.0, 11.0, 10.0]

# OOXML CT_Presentation child element order
PRES_CHILD_ORDER = [
    "sldMasterIdLst",
    "notesMasterIdLst",
    "handoutMasterIdLst",
    "sldIdLst",
    "sldSz",
    "notesSz",
    "smartTags",
    "embeddedFontLst",
    "custShowLst",
    "photoAlbum",
    "custDataLst",
    "kinsoku",
    "defaultTextStyle",
    "modifyVerifier",
    "extLst",
]


def _xml_bytes(root: ET.Element, orig_ns_map: Optional[Dict[str, str]] = None) -> bytes:
    if orig_ns_map is not None:
        return serialize_xml_with_ns(root, orig_ns_map)
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + ET.tostring(root, encoding="utf-8")


def _insert_pres_child(pres_root: ET.Element, elem: ET.Element) -> None:
    tag_local = elem.tag.split("}")[-1]
    target_rank = PRES_CHILD_ORDER.index(tag_local) if tag_local in PRES_CHILD_ORDER else 999
    insert_idx = len(list(pres_root))
    for i, child in enumerate(list(pres_root)):
        c_local = child.tag.split("}")[-1]
        c_rank = PRES_CHILD_ORDER.index(c_local) if c_local in PRES_CHILD_ORDER else 999
        if c_rank > target_rank:
            insert_idx = i
            break
    pres_root.insert(insert_idx, elem)


def _next_rid(rels: List[Dict[str, str]]) -> str:
    max_n = 0
    for r in rels:
        m = re.match(r"rId(\d+)$", r.get("id", ""))
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"rId{max_n + 1}"


def _build_rels_xml(rels: List[Dict[str, str]]) -> bytes:
    root = ET.Element(f"{{{NS['rel']}}}Relationships")
    for r in rels:
        attrs = {"Id": r["id"], "Type": r["type"], "Target": r["target"]}
        if r.get("target_mode"):
            attrs["TargetMode"] = r["target_mode"]
        ET.SubElement(root, f"{{{NS['rel']}}}Relationship", attrs)
    return _xml_bytes(root)


def _build_minimal_notes_master(theme_rel_target: str) -> Tuple[bytes, bytes]:
    """Create a valid minimal notesMaster1.xml and its .rels pointing to template theme."""
    nm = ET.Element(
        qn("p", "notesMaster"),
        {},
    )
    cSld = ET.SubElement(nm, qn("p", "cSld"))
    bg = ET.SubElement(cSld, qn("p", "bg"))
    bgRef = ET.SubElement(bg, qn("p", "bgRef"), {"idx": "1001"})
    ET.SubElement(bgRef, qn("a", "schemeClr"), {"val": "bg1"})
    spTree = ET.SubElement(cSld, qn("p", "spTree"))
    nvGrp = ET.SubElement(spTree, qn("p", "nvGrpSpPr"))
    ET.SubElement(nvGrp, qn("p", "cNvPr"), {"id": "1", "name": ""})
    ET.SubElement(nvGrp, qn("p", "cNvGrpSpPr"))
    ET.SubElement(nvGrp, qn("p", "nvPr"))
    grpSpPr = ET.SubElement(spTree, qn("p", "grpSpPr"))
    xfrm = ET.SubElement(grpSpPr, qn("a", "xfrm"))
    ET.SubElement(xfrm, qn("a", "off"), {"x": "0", "y": "0"})
    ET.SubElement(xfrm, qn("a", "ext"), {"cx": "0", "cy": "0"})
    ET.SubElement(xfrm, qn("a", "chOff"), {"x": "0", "y": "0"})
    ET.SubElement(xfrm, qn("a", "chExt"), {"cx": "0", "cy": "0"})

    # Slide image placeholder + notes body placeholder on notesMaster
    for sid, name, ph_type, ph_idx, box in (
        ("2", "Slide Image Placeholder 1", "sldImg", None, (685800, 1143000, 5486400, 3086100)),
        ("3", "Notes Placeholder 2", "body", "1", (685800, 4400550, 5486400, 4114800)),
    ):
        sp = ET.SubElement(spTree, qn("p", "sp"))
        nv = ET.SubElement(sp, qn("p", "nvSpPr"))
        ET.SubElement(nv, qn("p", "cNvPr"), {"id": sid, "name": name})
        cNvSp = ET.SubElement(nv, qn("p", "cNvSpPr"))
        ET.SubElement(cNvSp, qn("a", "spLocks"), {"noGrp": "1"})
        nvPr = ET.SubElement(nv, qn("p", "nvPr"))
        ph_attrs = {"type": ph_type}
        if ph_idx is not None:
            ph_attrs["idx"] = ph_idx
        ET.SubElement(nvPr, qn("p", "ph"), ph_attrs)
        spPr = ET.SubElement(sp, qn("p", "spPr"))
        sxf = ET.SubElement(spPr, qn("a", "xfrm"))
        ET.SubElement(sxf, qn("a", "off"), {"x": str(box[0]), "y": str(box[1])})
        ET.SubElement(sxf, qn("a", "ext"), {"cx": str(box[2]), "cy": str(box[3])})
        prst = ET.SubElement(spPr, qn("a", "prstGeom"), {"prst": "rect"})
        ET.SubElement(prst, qn("a", "avLst"))
        tx = ET.SubElement(sp, qn("p", "txBody"))
        ET.SubElement(tx, qn("a", "bodyPr"))
        ET.SubElement(tx, qn("a", "lstStyle"))
        ET.SubElement(tx, qn("a", "p"))

    ET.SubElement(
        nm,
        qn("p", "clrMap"),
        {
            "bg1": "lt1",
            "tx1": "dk1",
            "bg2": "lt2",
            "tx2": "dk2",
            "accent1": "accent1",
            "accent2": "accent2",
            "accent3": "accent3",
            "accent4": "accent4",
            "accent5": "accent5",
            "accent6": "accent6",
            "hlink": "hlink",
            "folHlink": "folHlink",
        },
    )
    nm_rels = _build_rels_xml(
        [{"id": "rId1", "type": REL_TYPES["theme"], "target": theme_rel_target}]
    )
    return _xml_bytes(nm), nm_rels


def _build_notes_slide(slide_rel_target: str, notes_master_rel_target: str, notes_lines: List[str]) -> Tuple[bytes, bytes]:
    ns_elem = ET.Element(qn("p", "notes"))
    cSld = ET.SubElement(ns_elem, qn("p", "cSld"))
    spTree = ET.SubElement(cSld, qn("p", "spTree"))
    nvGrp = ET.SubElement(spTree, qn("p", "nvGrpSpPr"))
    ET.SubElement(nvGrp, qn("p", "cNvPr"), {"id": "1", "name": ""})
    ET.SubElement(nvGrp, qn("p", "cNvGrpSpPr"))
    ET.SubElement(nvGrp, qn("p", "nvPr"))
    grpSpPr = ET.SubElement(spTree, qn("p", "grpSpPr"))
    xfrm = ET.SubElement(grpSpPr, qn("a", "xfrm"))
    ET.SubElement(xfrm, qn("a", "off"), {"x": "0", "y": "0"})
    ET.SubElement(xfrm, qn("a", "ext"), {"cx": "0", "cy": "0"})
    ET.SubElement(xfrm, qn("a", "chOff"), {"x": "0", "y": "0"})
    ET.SubElement(xfrm, qn("a", "chExt"), {"cx": "0", "cy": "0"})

    # Slide image placeholder
    sp1 = ET.SubElement(spTree, qn("p", "sp"))
    nv1 = ET.SubElement(sp1, qn("p", "nvSpPr"))
    ET.SubElement(nv1, qn("p", "cNvPr"), {"id": "2", "name": "Slide Image Placeholder 1"})
    c1 = ET.SubElement(nv1, qn("p", "cNvSpPr"))
    ET.SubElement(c1, qn("a", "spLocks"), {"noGrp": "1", "noRot": "1", "noChangeAspect": "1"})
    nvPr1 = ET.SubElement(nv1, qn("p", "nvPr"))
    ET.SubElement(nvPr1, qn("p", "ph"), {"type": "sldImg"})
    ET.SubElement(sp1, qn("p", "spPr"))

    # Notes body placeholder
    sp2 = ET.SubElement(spTree, qn("p", "sp"))
    nv2 = ET.SubElement(sp2, qn("p", "nvSpPr"))
    ET.SubElement(nv2, qn("p", "cNvPr"), {"id": "3", "name": "Notes Placeholder 2"})
    c2 = ET.SubElement(nv2, qn("p", "cNvSpPr"))
    ET.SubElement(c2, qn("a", "spLocks"), {"noGrp": "1"})
    nvPr2 = ET.SubElement(nv2, qn("p", "nvPr"))
    ET.SubElement(nvPr2, qn("p", "ph"), {"type": "body", "idx": "1"})
    ET.SubElement(sp2, qn("p", "spPr"))
    tx = ET.SubElement(sp2, qn("p", "txBody"))
    ET.SubElement(tx, qn("a", "bodyPr"))
    ET.SubElement(tx, qn("a", "lstStyle"))
    for line in (notes_lines or [""]):
        p = ET.SubElement(tx, qn("a", "p"))
        r = ET.SubElement(p, qn("a", "r"))
        ET.SubElement(r, qn("a", "rPr"), {"lang": detect_ooxml_lang(line), "dirty": "0"})
        t = ET.SubElement(r, qn("a", "t"))
        t.text = line

    rels = _build_rels_xml(
        [
            {"id": "rId1", "type": REL_TYPES["notesMaster"], "target": notes_master_rel_target},
            {"id": "rId2", "type": REL_TYPES["slide"], "target": slide_rel_target},
        ]
    )
    return _xml_bytes(ns_elem), rels


def _append_paragraphs(
    txBody: ET.Element,
    paragraphs: List[Any],
    font_pt: Optional[float] = None,
    bold: bool = False,
    italic: bool = False,
    color_hex: Optional[str] = None,
    scheme_color: Optional[str] = None,
    align: Optional[str] = None,
    is_bullet: bool = False,
    space_after_pt: float = 6.0,
    line_spacing_pct: int = 120000,
    ea_font_fallback: Optional[str] = None,
) -> None:
    def _emit_run(p_el: ET.Element, text_val: str, r_pt: Optional[float], r_bold: bool, r_italic: bool) -> None:
        r_lang = detect_ooxml_lang(text_val)
        r = ET.SubElement(p_el, qn("a", "r"))
        rPr_attrs: Dict[str, str] = {"lang": r_lang, "dirty": "0"}
        if r_pt is not None:
            rPr_attrs["sz"] = str(pt_to_hundredths(r_pt))
        if r_bold:
            rPr_attrs["b"] = "1"
        if r_italic:
            rPr_attrs["i"] = "1"
        rPr = ET.SubElement(r, qn("a", "rPr"), rPr_attrs)
        if color_hex:
            sf = ET.SubElement(rPr, qn("a", "solidFill"))
            ET.SubElement(sf, qn("a", "srgbClr"), {"val": color_hex.lstrip("#").upper()})
        elif scheme_color:
            sf = ET.SubElement(rPr, qn("a", "solidFill"))
            ET.SubElement(sf, qn("a", "schemeClr"), {"val": scheme_color})
        if ea_font_fallback and r_lang == "zh-CN":
            ET.SubElement(rPr, qn("a", "ea"), {"typeface": ea_font_fallback})
        t = ET.SubElement(r, qn("a", "t"))
        t.text = text_val

    for raw_para in paragraphs:
        if isinstance(raw_para, dict) and is_bullet:
            nb = normalize_bullet_item(raw_para)
            lvl = nb["level"]
            para_text = nb["text"]
            bold_prefix = nb["bold_prefix"]
        else:
            lvl = 0
            para_text = str(raw_para)
            bold_prefix = ""

        p = ET.SubElement(txBody, qn("a", "p"))
        pPr_attrs: Dict[str, str] = {}
        if align:
            pPr_attrs["algn"] = align
        if is_bullet:
            pPr_attrs["marL"] = str(228600 + lvl * 228600)
            pPr_attrs["indent"] = "-171450"
            if lvl > 0:
                pPr_attrs["lvl"] = str(lvl)
        pPr = ET.SubElement(p, qn("a", "pPr"), pPr_attrs)
        if line_spacing_pct:
            lnSpc = ET.SubElement(pPr, qn("a", "lnSpc"))
            ET.SubElement(lnSpc, qn("a", "spcPct"), {"val": str(line_spacing_pct)})
        if space_after_pt > 0:
            spcAft = ET.SubElement(pPr, qn("a", "spcAft"))
            ET.SubElement(spcAft, qn("a", "spcPts"), {"val": str(pt_to_hundredths(space_after_pt))})
        if is_bullet:
            bu_char = "•" if lvl == 0 else ("◦" if lvl == 1 else "▪")
            ET.SubElement(pPr, qn("a", "buChar"), {"char": bu_char})
        else:
            ET.SubElement(pPr, qn("a", "buNone"))

        eff_pt = (max(12.0, font_pt - lvl * 1.5) if (font_pt is not None and lvl > 0 and is_bullet) else font_pt)
        if bold_prefix:
            _emit_run(p, bold_prefix + (" " if para_text else ""), eff_pt, True, italic)
        lines = para_text.split("\n")
        for li, line in enumerate(lines):
            if li > 0:
                ET.SubElement(p, qn("a", "br"))
            if line or not bold_prefix:
                _emit_run(p, line, eff_pt, bold, italic)


def _make_placeholder_sp(
    shape_id: int,
    name: str,
    ph_raw_type: Optional[str],
    ph_idx: Optional[str],
    paragraphs: List[Any],
    font_pt: Optional[float] = None,
    bold: bool = False,
    color_hex: Optional[str] = None,
    is_bullet: bool = False,
    override_bbox: Optional[Dict[str, int]] = None,
    space_after_pt: float = 6.0,
    align: Optional[str] = None,
    heading: Optional[str] = None,
    ea_font_fallback: Optional[str] = None,
) -> ET.Element:
    """Create a real placeholder-bound <p:sp> inheriting from the slideLayout."""
    sp = ET.Element(qn("p", "sp"))
    nv = ET.SubElement(sp, qn("p", "nvSpPr"))
    ET.SubElement(nv, qn("p", "cNvPr"), {"id": str(shape_id), "name": name})
    cNvSp = ET.SubElement(nv, qn("p", "cNvSpPr"))
    ET.SubElement(cNvSp, qn("a", "spLocks"), {"noGrp": "1"})
    nvPr = ET.SubElement(nv, qn("p", "nvPr"))
    ph_attrs: Dict[str, str] = {}
    if ph_raw_type is not None:
        ph_attrs["type"] = ph_raw_type
    if ph_idx is not None:
        ph_attrs["idx"] = str(ph_idx)
    ET.SubElement(nvPr, qn("p", "ph"), ph_attrs)

    spPr = ET.SubElement(sp, qn("p", "spPr"))
    if override_bbox is not None:
        xfrm = ET.SubElement(spPr, qn("a", "xfrm"))
        ET.SubElement(xfrm, qn("a", "off"), {"x": str(override_bbox["x"]), "y": str(override_bbox["y"])})
        ET.SubElement(xfrm, qn("a", "ext"), {"cx": str(override_bbox["cx"]), "cy": str(override_bbox["cy"])})

    txBody = ET.SubElement(sp, qn("p", "txBody"))
    ET.SubElement(txBody, qn("a", "bodyPr"), {"wrap": "square"})
    ET.SubElement(txBody, qn("a", "lstStyle"))
    if heading:
        _append_paragraphs(
            txBody,
            [heading],
            font_pt=font_pt,
            bold=True,
            color_hex=color_hex,
            align=align,
            is_bullet=False,
            space_after_pt=space_after_pt,
            ea_font_fallback=ea_font_fallback,
        )
    if paragraphs or not heading:
        _append_paragraphs(
            txBody,
            paragraphs,
            font_pt=font_pt,
            bold=bold,
            color_hex=color_hex,
            align=align,
            is_bullet=is_bullet,
            space_after_pt=space_after_pt,
            ea_font_fallback=ea_font_fallback,
        )
    return sp


def _make_textbox_sp(
    shape_id: int,
    name: str,
    bbox: Dict[str, int],
    paragraphs: List[Any],
    font_pt: float,
    bold: bool = False,
    italic: bool = False,
    color_hex: Optional[str] = None,
    scheme_color: Optional[str] = "tx1",
    fill_hex: Optional[str] = None,
    border_hex: Optional[str] = None,
    align: Optional[str] = None,
    is_bullet: bool = False,
    space_after_pt: float = 5.0,
    heading: Optional[str] = None,
    ea_font_fallback: Optional[str] = None,
) -> ET.Element:
    """Create an explicit bounded editable textbox <p:sp>."""
    sp = ET.Element(qn("p", "sp"))
    nv = ET.SubElement(sp, qn("p", "nvSpPr"))
    ET.SubElement(nv, qn("p", "cNvPr"), {"id": str(shape_id), "name": name})
    ET.SubElement(nv, qn("p", "cNvSpPr"), {"txBox": "1"})
    ET.SubElement(nv, qn("p", "nvPr"))

    spPr = ET.SubElement(sp, qn("p", "spPr"))
    xfrm = ET.SubElement(spPr, qn("a", "xfrm"))
    ET.SubElement(xfrm, qn("a", "off"), {"x": str(bbox["x"]), "y": str(bbox["y"])})
    ET.SubElement(xfrm, qn("a", "ext"), {"cx": str(bbox["cx"]), "cy": str(bbox["cy"])})
    prst = ET.SubElement(spPr, qn("a", "prstGeom"), {"prst": "rect"})
    ET.SubElement(prst, qn("a", "avLst"))
    if fill_hex:
        sf = ET.SubElement(spPr, qn("a", "solidFill"))
        ET.SubElement(sf, qn("a", "srgbClr"), {"val": fill_hex.lstrip("#").upper()})
    else:
        ET.SubElement(spPr, qn("a", "noFill"))
    if border_hex:
        ln = ET.SubElement(spPr, qn("a", "ln"), {"w": "19050"})
        lsf = ET.SubElement(ln, qn("a", "solidFill"))
        ET.SubElement(lsf, qn("a", "srgbClr"), {"val": border_hex.lstrip("#").upper()})

    txBody = ET.SubElement(sp, qn("p", "txBody"))
    ET.SubElement(
        txBody,
        qn("a", "bodyPr"),
        {"wrap": "square", "lIns": "91440", "rIns": "91440", "tIns": "45720", "bIns": "45720"},
    )
    ET.SubElement(txBody, qn("a", "lstStyle"))
    if heading:
        _append_paragraphs(
            txBody,
            [heading],
            font_pt=font_pt,
            bold=True,
            italic=italic,
            color_hex=color_hex,
            scheme_color=None if color_hex else scheme_color,
            align=align,
            is_bullet=False,
            space_after_pt=space_after_pt,
            ea_font_fallback=ea_font_fallback,
        )
    if paragraphs or not heading:
        _append_paragraphs(
            txBody,
            paragraphs,
            font_pt=font_pt,
            bold=bold,
            italic=italic,
            color_hex=color_hex,
            scheme_color=None if color_hex else scheme_color,
            align=align,
            is_bullet=is_bullet,
            space_after_pt=space_after_pt,
            ea_font_fallback=ea_font_fallback,
        )
    return sp


def _make_pic_elem(
    shape_id: int,
    name: str,
    rel_id: str,
    bbox: Dict[str, int],
    ph_raw_type: Optional[str] = None,
    ph_idx: Optional[str] = None,
) -> ET.Element:
    pic = ET.Element(qn("p", "pic"))
    nv = ET.SubElement(pic, qn("p", "nvPicPr"))
    ET.SubElement(nv, qn("p", "cNvPr"), {"id": str(shape_id), "name": name})
    cNvPic = ET.SubElement(nv, qn("p", "cNvPicPr"))
    ET.SubElement(cNvPic, qn("a", "picLocks"), {"noChangeAspect": "1"})
    nvPr = ET.SubElement(nv, qn("p", "nvPr"))
    if ph_raw_type is not None or ph_idx is not None:
        attrs: Dict[str, str] = {}
        if ph_raw_type is not None:
            attrs["type"] = ph_raw_type
        if ph_idx is not None:
            attrs["idx"] = str(ph_idx)
        ET.SubElement(nvPr, qn("p", "ph"), attrs)

    blipFill = ET.SubElement(pic, qn("p", "blipFill"))
    ET.SubElement(blipFill, qn("a", "blip"), {qn("r", "embed"): rel_id})
    stretch = ET.SubElement(blipFill, qn("a", "stretch"))
    ET.SubElement(stretch, qn("a", "fillRect"))

    spPr = ET.SubElement(pic, qn("p", "spPr"))
    xfrm = ET.SubElement(spPr, qn("a", "xfrm"))
    ET.SubElement(xfrm, qn("a", "off"), {"x": str(bbox["x"]), "y": str(bbox["y"])})
    ET.SubElement(xfrm, qn("a", "ext"), {"cx": str(bbox["cx"]), "cy": str(bbox["cy"])})
    prst = ET.SubElement(spPr, qn("a", "prstGeom"), {"prst": "rect"})
    ET.SubElement(prst, qn("a", "avLst"))
    return pic


def _make_chart_graphic_frame(
    shape_id: int,
    name: str,
    rel_id: str,
    bbox: Dict[str, int],
    is_chart_ex: bool = False,
) -> ET.Element:
    """Create a native OOXML chart (c:chart or cx:chart) <p:graphicFrame> bound to a slide relationship."""
    gf = ET.Element(qn("p", "graphicFrame"))
    nv = ET.SubElement(gf, qn("p", "nvGraphicFramePr"))
    ET.SubElement(nv, qn("p", "cNvPr"), {"id": str(shape_id), "name": name})
    cNvG = ET.SubElement(nv, qn("p", "cNvGraphicFramePr"))
    ET.SubElement(cNvG, qn("a", "graphicFrameLocks"), {"noGrp": "1"})
    ET.SubElement(nv, qn("p", "nvPr"))

    xfrm = ET.SubElement(gf, qn("p", "xfrm"))
    ET.SubElement(xfrm, qn("a", "off"), {"x": str(bbox["x"]), "y": str(bbox["y"])})
    ET.SubElement(xfrm, qn("a", "ext"), {"cx": str(bbox["cx"]), "cy": str(bbox["cy"])})

    graphic = ET.SubElement(gf, qn("a", "graphic"))
    chart_ns = NS["cx"] if is_chart_ex else NS["c"]
    gd = ET.SubElement(graphic, qn("a", "graphicData"), {"uri": chart_ns})
    ET.SubElement(gd, qn("cx" if is_chart_ex else "c", "chart"), {qn("r", "id"): rel_id})
    return gf


def _fit_box_preserve_aspect(
    orig_bbox: Optional[Dict[str, int]],
    container: Dict[str, int],
) -> Dict[str, int]:
    """Place orig_bbox centered in container; keep original size if it fits, else scale proportionally."""
    if not orig_bbox or orig_bbox.get("cx", 0) <= 0 or orig_bbox.get("cy", 0) <= 0:
        return dict(container)
    ocx = int(orig_bbox["cx"])
    ocy = int(orig_bbox["cy"])
    ccx = int(container["cx"])
    ccy = int(container["cy"])
    if ocx <= ccx and ocy <= ccy:
        w, h = ocx, ocy
    else:
        scale = min(ccx / float(ocx), ccy / float(ocy))
        w = max(1, int(round(ocx * scale)))
        h = max(1, int(round(ocy * scale)))
    return {
        "x": container["x"] + (ccx - w) // 2,
        "y": container["y"] + (ccy - h) // 2,
        "cx": w,
        "cy": h,
    }


def _inspect_pptx_native_charts(pptx_path: Path) -> Dict[str, Any]:
    """Read all native OOXML charts and content types from a source PPTX."""
    by_slide: Dict[int, List[Dict[str, Any]]] = {}
    by_part: Dict[str, Dict[str, Any]] = {}
    ct_defaults: Dict[str, str] = {}
    ct_overrides: Dict[str, str] = {}

    with zipfile.ZipFile(pptx_path, "r") as zf:
        names = set(zf.namelist())
        if "[Content_Types].xml" in names:
            ct = ET.fromstring(zf.read("[Content_Types].xml"))
            for el in ct:
                if el.tag.endswith("Default"):
                    ext = el.attrib.get("Extension", "").lower()
                    ctype = el.attrib.get("ContentType", "")
                    if ext and ctype:
                        ct_defaults[ext] = ctype
                elif el.tag.endswith("Override"):
                    pn = el.attrib.get("PartName", "")
                    ctype = el.attrib.get("ContentType", "")
                    if pn and ctype:
                        ct_overrides[pn] = ctype

        if "ppt/presentation.xml" not in names:
            return {"by_slide": by_slide, "by_part": by_part, "ct_defaults": ct_defaults, "ct_overrides": ct_overrides}

        pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
        pres_rels_rp = rels_path_for("ppt/presentation.xml")
        pres_rels = {r["id"]: r for r in (parse_rels_bytes(zf.read(pres_rels_rp)) if pres_rels_rp in names else [])}
        sldIdLst = pres_root.find(qn("p", "sldIdLst"))
        if sldIdLst is None:
            return {"by_slide": by_slide, "by_part": by_part, "ct_defaults": ct_defaults, "ct_overrides": ct_overrides}

        for idx, sldId in enumerate(sldIdLst.findall(qn("p", "sldId")), start=1):
            rid = sldId.attrib.get(qn("r", "id"), "")
            rel = pres_rels.get(rid)
            if not rel:
                continue
            slide_part = resolve_target("ppt/presentation.xml", rel["target"])
            if slide_part not in names:
                continue
            sroot = ET.fromstring(zf.read(slide_part))
            srels_rp = rels_path_for(slide_part)
            srels_by_id = {r["id"]: r for r in (parse_rels_bytes(zf.read(srels_rp)) if srels_rp in names else [])}
            cSld = sroot.find(qn("p", "cSld"))
            spTree = cSld.find(qn("p", "spTree")) if cSld is not None else None
            if spTree is None:
                continue
            slide_charts: List[Dict[str, Any]] = []
            for elem, abs_bbox in iter_spTree_shapes_with_xfrm(spTree):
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
                crel = srels_by_id.get(crid)
                if not crel:
                    continue
                chart_part = resolve_target(slide_part, crel["target"])
                if chart_part not in names:
                    continue
                nvg = elem.find(qn("p", "nvGraphicFramePr"))
                cnv = nvg.find(qn("p", "cNvPr")) if nvg is not None else None
                cname = cnv.attrib.get("name", f"Chart {len(slide_charts) + 1}") if cnv is not None else f"Chart {len(slide_charts) + 1}"
                # Discover direct related parts (e.g., embedded xlsx)
                ch_rels_rp = rels_path_for(chart_part)
                ch_rels = parse_rels_bytes(zf.read(ch_rels_rp)) if ch_rels_rp in names else []
                workbooks = [
                    resolve_target(chart_part, r["target"])
                    for r in ch_rels
                    if r.get("target_mode") != "External"
                    and (r["type"] in (REL_TYPES["package"], REL_TYPES["oleObject"]) or r["target"].lower().endswith((".xlsx", ".xls")))
                ]
                entry = {
                    "source_pptx": str(pptx_path),
                    "source_slide_index": idx,
                    "chart_index": len(slide_charts),
                    "name": cname,
                    "chart_part": chart_part,
                    "is_chart_ex": is_chart_ex,
                    "bbox": abs_bbox,
                    "workbooks": workbooks,
                }
                slide_charts.append(entry)
                by_part[chart_part] = entry
            if slide_charts:
                by_slide[idx] = slide_charts

    return {"by_slide": by_slide, "by_part": by_part, "ct_defaults": ct_defaults, "ct_overrides": ct_overrides}


def _compute_table_col_widths(all_rows: List[List[str]], ncols: int, total_cx: int) -> List[int]:
    """Compute content-weighted column widths in EMU summing to total_cx."""
    if ncols <= 1:
        return [max(1, total_cx)]
    weights: List[float] = []
    for c in range(ncols):
        max_em = 2.0
        for r in all_rows:
            val = str(r[c]) if c < len(r) else ""
            w_em = sum(char_width_em(ch) for ch in val)
            if w_em > max_em:
                max_em = w_em
        weights.append(min(max(max_em, 2.5), 22.0) + 1.2)
    min_share = min(0.14, 0.60 / float(ncols))
    min_col_w = min(total_cx // ncols, max(int(0.50 * EMU_PER_INCH), int(round(total_cx * min_share))))
    rem_w = max(0, total_cx - min_col_w * ncols)
    w_sum = max(sum(weights), 1e-6)
    cols = [min_col_w + int(round(rem_w * (w / w_sum))) for w in weights]
    cols[-1] = max(1, total_cx - sum(cols[:-1]))
    return cols


def _plan_table_geometry(
    headers: List[str],
    rows: List[List[str]],
    total_cx: int,
    avail_tbl_cy: int,
) -> Dict[str, Any]:
    """Choose readable font_pt from TABLE_LADDER_PT and compute true wrapped row heights."""
    ncols = max(len(headers), max((len(r) for r in rows), default=0), 1)
    all_rows = ([headers] if headers else []) + rows
    nrows = max(len(all_rows), 1)
    col_widths = _compute_table_col_widths(all_rows, ncols, total_cx)
    mar_lr_emu = 68580 * 2  # tcPr marL + marR

    chosen_pt = TABLE_LADDER_PT[-1]
    chosen_min_rows: List[int] = []
    fits = False

    for pt in TABLE_LADDER_PT:
        base_row_h = int(round((pt * 1.38 + 8.0) * EMU_PER_PT))
        r_heights: List[int] = []
        for r_idx, r_vals in enumerate(all_rows):
            is_hdr = bool(headers) and r_idx == 0
            # Bold headers and substituted fonts render slightly wider in LibreOffice/PowerPoint.
            width_slack = 0.90 if is_hdr else 0.96
            max_lines = 1
            for c in range(ncols):
                val = str(r_vals[c]) if c < len(r_vals) else ""
                usable_w_pt = max((col_widths[c] - mar_lr_emu) / float(EMU_PER_PT), pt * 1.2) * width_slack
                lines_c = estimate_paragraph_lines(val, usable_w_pt, pt, 0.0)
                if lines_c > max_lines:
                    max_lines = lines_c
            wrapped_h = int(round((max_lines * pt * 1.24 + 8.5) * EMU_PER_PT))
            r_heights.append(max(base_row_h, wrapped_h))
        tot_cy = sum(r_heights)
        chosen_pt = pt
        chosen_min_rows = r_heights
        if tot_cy <= avail_tbl_cy:
            fits = True
            break

    min_total_cy = sum(chosen_min_rows)
    if min_total_cy < avail_tbl_cy:
        extra_per_row = min(int(round(0.08 * EMU_PER_INCH)), (avail_tbl_cy - min_total_cy) // nrows)
        final_rows = [rh + extra_per_row for rh in chosen_min_rows]
    else:
        final_rows = chosen_min_rows

    return {
        "font_pt": chosen_pt,
        "fits": fits,
        "col_widths": col_widths,
        "row_heights": final_rows,
        "min_total_cy": min_total_cy,
        "actual_tbl_cy": sum(final_rows),
    }


def _make_table_elem(
    shape_id: int,
    name: str,
    bbox: Dict[str, int],
    headers: List[str],
    rows: List[List[str]],
    font_pt: float,
    header_fill_hex: str,
    stripe_fill_hex: str = "F4F6FA",
    col_widths: Optional[List[int]] = None,
    row_heights: Optional[List[int]] = None,
    ea_font_fallback: Optional[str] = None,
) -> ET.Element:
    ncols = max(len(headers), max((len(r) for r in rows), default=0), 1)
    all_rows = ([headers] if headers else []) + rows
    nrows = max(len(all_rows), 1)
    eff_cols = col_widths if (col_widths and len(col_widths) == ncols) else _compute_table_col_widths(all_rows, ncols, bbox["cx"])
    if row_heights and len(row_heights) == nrows:
        eff_rows = row_heights
    else:
        default_rh = max(int(font_pt * 2.2 * EMU_PER_PT), min(bbox["cy"] // nrows, int(0.50 * EMU_PER_INCH)))
        eff_rows = [default_rh] * nrows
    eff_cy = sum(eff_rows)
    hdr_text_hex = pick_readable_text_color(header_fill_hex, "#FFFFFF", "#111827").lstrip("#")

    gf = ET.Element(qn("p", "graphicFrame"))
    nv = ET.SubElement(gf, qn("p", "nvGraphicFramePr"))
    ET.SubElement(nv, qn("p", "cNvPr"), {"id": str(shape_id), "name": name})
    cNvG = ET.SubElement(nv, qn("p", "cNvGraphicFramePr"))
    ET.SubElement(cNvG, qn("a", "graphicFrameLocks"), {"noGrp": "1"})
    ET.SubElement(nv, qn("p", "nvPr"))

    xfrm = ET.SubElement(gf, qn("p", "xfrm"))
    ET.SubElement(xfrm, qn("a", "off"), {"x": str(bbox["x"]), "y": str(bbox["y"])})
    ET.SubElement(xfrm, qn("a", "ext"), {"cx": str(bbox["cx"]), "cy": str(eff_cy)})

    graphic = ET.SubElement(gf, qn("a", "graphic"))
    gd = ET.SubElement(
        graphic,
        qn("a", "graphicData"),
        {"uri": "http://schemas.openxmlformats.org/drawingml/2006/table"},
    )
    tbl = ET.SubElement(gd, qn("a", "tbl"))
    ET.SubElement(tbl, qn("a", "tblPr"), {"firstRow": "1", "bandRow": "1"})

    tblGrid = ET.SubElement(tbl, qn("a", "tblGrid"))
    for cw in eff_cols:
        ET.SubElement(tblGrid, qn("a", "gridCol"), {"w": str(cw)})

    for r_idx, r_vals in enumerate(all_rows):
        tr = ET.SubElement(tbl, qn("a", "tr"), {"h": str(eff_rows[r_idx])})
        is_hdr = bool(headers) and r_idx == 0
        for c_idx in range(ncols):
            val = str(r_vals[c_idx]) if c_idx < len(r_vals) else ""
            tc = ET.SubElement(tr, qn("a", "tc"))
            tx = ET.SubElement(tc, qn("a", "txBody"))
            ET.SubElement(tx, qn("a", "bodyPr"), {"wrap": "square"})
            ET.SubElement(tx, qn("a", "lstStyle"))
            _append_paragraphs(
                tx,
                [val],
                font_pt=font_pt,
                bold=is_hdr,
                color_hex=hdr_text_hex if is_hdr else "1F2937",
                align="ctr" if (is_hdr or c_idx > 0) else "l",
                space_after_pt=0.0,
                line_spacing_pct=110000,
                ea_font_fallback=ea_font_fallback,
            )
            tcPr = ET.SubElement(
                tc,
                qn("a", "tcPr"),
                {"marL": "68580", "marR": "68580", "marT": "45720", "marB": "45720", "anchor": "ctr"},
            )
            if is_hdr:
                sf = ET.SubElement(tcPr, qn("a", "solidFill"))
                ET.SubElement(sf, qn("a", "srgbClr"), {"val": header_fill_hex.lstrip("#").upper()})
            elif r_idx % 2 == 0:
                sf = ET.SubElement(tcPr, qn("a", "solidFill"))
                ET.SubElement(sf, qn("a", "srgbClr"), {"val": stripe_fill_hex.lstrip("#").upper()})
            else:
                sf = ET.SubElement(tcPr, qn("a", "solidFill"))
                ET.SubElement(sf, qn("a", "srgbClr"), {"val": "FFFFFF"})
    return gf


def _infer_default_layout_role(s_spec: Dict[str, Any], s_idx: int) -> str:
    """Infer layout_role from actual slide payload when omitted; reserve title_cover for pure cover slides."""
    explicit_role = s_spec.get("layout_role")
    if explicit_role:
        return str(explicit_role)
    has_two_col = bool(
        s_spec.get("left_bullets")
        or s_spec.get("right_bullets")
        or str(s_spec.get("left_heading", "")).strip()
        or str(s_spec.get("right_heading", "")).strip()
    )
    if has_two_col:
        return "two_column"
    has_content_payload = bool(
        s_spec.get("bullets")
        or s_spec.get("table")
        or s_spec.get("figure")
        or s_spec.get("figures")
        or s_spec.get("native_chart")
        or s_spec.get("native_charts")
    )
    if has_content_payload:
        return "title_and_content"
    if s_idx == 1:
        return "title_cover"
    if str(s_spec.get("subtitle", "")).strip():
        return "section_header"
    return "title_and_content"


def _is_layout_locked(s_spec: Dict[str, Any], limits: Optional[List[Dict[str, Any]]] = None) -> bool:
    keys = ("layout_locked", "fixed_layout", "locked_layout")
    if any(bool(s_spec.get(k)) for k in keys):
        return True
    if limits:
        return any(bool(opt.get(k)) for opt in limits for k in keys)
    return False


def _select_layout(
    layouts: List[Dict[str, Any]],
    requested_role: str,
    requested_name: Optional[str],
    slide_index: int,
    diagnostics: List[Dict[str, Any]],
    layout_locked: bool = False,
    uncertainty: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Select the best real template slideLayout; enforce exact match when layout_locked=True."""
    if requested_name:
        req_clean = requested_name.strip()
        for lay in layouts:
            if lay["name"].strip() == req_clean:
                return lay, False
        if not layout_locked:
            for lay in layouts:
                if lay["name"].strip().lower() == req_clean.lower():
                    return lay, False
            for lay in layouts:
                if req_clean.lower() in lay["name"].strip().lower():
                    return lay, False
        else:
            # Strict exact match required when layout is locked
            chosen = next((lay for lay in layouts if lay["inferred_role"] == requested_role), layouts[0])
            msg = (
                f"Slide {slide_index}: layout_locked is enabled and exact layout_name '{requested_name}' "
                f"does not exist in template (available: {[l['name'] for l in layouts]})."
            )
            diagnostics.append(
                {
                    "code": "LOCKED_LAYOUT_NOT_FOUND",
                    "severity": "error",
                    "slide_index": slide_index,
                    "requested_role": requested_role,
                    "requested_name": requested_name,
                    "selected_layout_part": chosen["part"],
                    "selected_layout_name": chosen["name"],
                    "selected_layout_role": chosen["inferred_role"],
                    "message": msg,
                }
            )
            if uncertainty is not None:
                uncertainty.append(msg)
            return chosen, True

    for lay in layouts:
        if lay["inferred_role"] == requested_role:
            return lay, False

    if layout_locked:
        chosen = layouts[0]
        msg = (
            f"Slide {slide_index}: layout_locked is enabled and requested layout role '{requested_role}' "
            f"does not exist in template."
        )
        diagnostics.append(
            {
                "code": "LOCKED_LAYOUT_NOT_FOUND",
                "severity": "error",
                "slide_index": slide_index,
                "requested_role": requested_role,
                "requested_name": requested_name,
                "selected_layout_part": chosen["part"],
                "selected_layout_name": chosen["name"],
                "selected_layout_role": chosen["inferred_role"],
                "message": msg,
            }
        )
        if uncertainty is not None:
            uncertainty.append(msg)
        return chosen, True

    # Ordered fallback chains by requested role
    fallback_chains = {
        "title_cover": ["title_and_content", "title_only", "blank"],
        "section_header": ["title_cover", "title_only", "title_and_content", "blank"],
        "two_column": ["title_and_content", "figure_focus", "title_only", "blank"],
        "figure_focus": ["two_column", "title_and_content", "title_only", "blank"],
        "title_and_content": ["two_column", "figure_focus", "title_only", "blank"],
        "title_only": ["title_and_content", "blank"],
        "blank": ["title_only", "title_and_content"],
    }
    chosen = None
    for fb_role in fallback_chains.get(requested_role, ["title_and_content", "title_only", "blank"]):
        for lay in layouts:
            if lay["inferred_role"] == fb_role:
                chosen = lay
                break
        if chosen is not None:
            break
    if chosen is None:
        chosen = layouts[0]

    diagnostics.append(
        {
            "code": "MISSING_LAYOUT_FALLBACK",
            "severity": "warning",
            "slide_index": slide_index,
            "requested_role": requested_role,
            "requested_name": requested_name,
            "selected_layout_part": chosen["part"],
            "selected_layout_name": chosen["name"],
            "selected_layout_role": chosen["inferred_role"],
            "message": (
                f"Slide {slide_index}: requested layout (role='{requested_role}', name='{requested_name}') "
                f"not found in template; fell back to '{chosen['name']}' ({chosen['part']}) with safe-box adaptation."
            ),
        }
    )
    return chosen, True


def _safe_content_box(
    slide_cx: int,
    slide_cy: int,
    title_ph: Optional[Dict[str, Any]],
    layout: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    if layout and layout.get("safe_content_box"):
        scb = dict(layout["safe_content_box"])
        if title_ph and title_ph.get("bbox"):
            tb = title_ph["bbox"]
            min_top = tb["y"] + tb["cy"] + int(round(slide_cy * 0.03))
            if min_top > scb["y"]:
                delta = min_top - scb["y"]
                scb["y"] = min_top
                scb["cy"] = max(int(round(slide_cy * 0.35)), scb["cy"] - delta)
        return scb
    margin_x = int(round(slide_cx * 0.06))
    margin_bottom = int(round(slide_cy * 0.10))
    top_y = int(round(slide_cy * 0.20))
    if title_ph and title_ph.get("bbox"):
        tb = title_ph["bbox"]
        top_y = max(top_y, tb["y"] + tb["cy"] + int(round(slide_cy * 0.03)))
    return {
        "x": margin_x,
        "y": top_y,
        "cx": slide_cx - 2 * margin_x,
        "cy": max(int(round(slide_cy * 0.35)), slide_cy - top_y - margin_bottom),
    }


def _should_stack_table_below_bullets(
    table_payload: Dict[str, Any],
    bullets_list: List[Any],
    work_box: Dict[str, int],
) -> bool:
    """Stack short bullets above a full-width table when a half-width cell would cramp wide tables."""
    headers = table_payload.get("headers") or []
    rows = table_payload.get("rows") or []
    ncols = max(len(headers), max((len(r) for r in rows), default=0), 1)
    if not bullets_list or len(bullets_list) > 4:
        return False
    # Wide tables (>= 4 cols) or narrow slides (< 11 in) benefit from full-width stacking.
    return ncols >= 4 or work_box["cx"] < int(10.5 * EMU_PER_INCH)


def _estimate_bullets_stack_height(
    bullets_list: List[Any],
    box_cx: int,
    max_cy: int,
) -> int:
    plain = [bullet_plain_text(b) for b in bullets_list]
    ev = choose_font_size_ladder(plain, box_cx, max_cy, [16.0, 14.0, 13.0, 12.0], is_bullet=True)
    needed_emu = int(round(float(ev["required_h_pt"]) * EMU_PER_PT)) + 137160  # padding + bottom inset
    return max(int(round(0.65 * EMU_PER_INCH)), min(needed_emu, int(round(max_cy * 0.38))))


def _find_placeholders_by_role(layout: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {
        "title": [],
        "subtitle": [],
        "content": [],
        "pic": [],
        "footer": [],
        "sldNum": [],
        "dt": [],
    }
    for ph in layout.get("placeholders", []):
        t = ph["type"]
        if t in ("title", "ctrTitle"):
            groups["title"].append(ph)
        elif t == "subTitle":
            groups["subtitle"].append(ph)
        elif t in ("body", "obj", "tbl", "chart"):
            groups["content"].append(ph)
        elif t == "pic":
            groups["pic"].append(ph)
        elif t == "ftr":
            groups["footer"].append(ph)
        elif t == "sldNum":
            groups["sldNum"].append(ph)
        elif t == "dt":
            groups["dt"].append(ph)

    # Sort content placeholders left-to-right, then top-to-bottom for deterministic column order
    groups["content"].sort(
        key=lambda p: (
            p["bbox"]["x"] if p.get("bbox") else 0,
            p["bbox"]["y"] if p.get("bbox") else 0,
            int(p["idx"]) if (p.get("idx") and str(p["idx"]).isdigit()) else 999,
        )
    )
    return groups


def _split_locked(options):
    return (options.get("allow_split") is False or options.get("allow_extra_slides") is False
            or any(options.get(k) for k in ("fixed_slide_count", "slide_count", "exact_slides",
                                            "layout_locked", "fixed_layout", "locked_layout")))


def _estimate_caption_reservation(
    caption: str,
    box_cx_emu: int,
    font_pt: float = 10.5,
) -> Tuple[int, int]:
    """Compute wrapped caption box height and gap (in EMU) shared by pagination and placement."""
    cap_text = str(caption or "").strip()
    if not cap_text:
        return 0, 0
    # Account for textbox lIns + rIns (182880 EMU) and conservative italic/substitution width margin.
    usable_w_pt = max((box_cx_emu - 182880) / float(EMU_PER_PT), 24.0) * 0.90
    lines = estimate_paragraph_lines(cap_text, usable_w_pt, font_pt)
    line_h_pt = font_pt * 1.30
    # Top/bottom insets (91440 EMU) + safety margin so wrapped lines never intrude into footer/page number.
    cap_h_emu = int(round(lines * line_h_pt * EMU_PER_PT)) + 91440 + int(round(0.08 * EMU_PER_INCH))
    cap_h_emu = max(int(round(0.36 * EMU_PER_INCH)), cap_h_emu)
    cap_gap_emu = int(round(0.06 * EMU_PER_INCH))
    return cap_h_emu, cap_gap_emu


def _extract_slide_count_constraints(limits: List[Dict[str, Any]]) -> Tuple[List[Tuple[str, int]], List[int]]:
    """Return (exact_constraints[(key, value)], max_constraints[value]) from spec/constraints."""
    exact_list: List[Tuple[str, int]] = []
    max_list: List[int] = []
    for opt in limits:
        if not isinstance(opt, dict):
            continue
        for k in ("fixed_slide_count", "slide_count", "exact_slides"):
            val = opt.get(k)
            if val is not None and not isinstance(val, bool):
                exact_list.append((k, int(val)))
        mv = opt.get("max_slides")
        if mv is not None and not isinstance(mv, bool):
            max_list.append(int(mv))
    return exact_list, max_list


def _table_chunks(slide, layout, cx, cy):
    """Paginate only standalone tables and tables paired with one body block."""
    table = slide["table"]
    rows = table.get("rows") or []
    if len(rows) < 2 or any(slide.get(k) for k in (
            "figure", "figures", "native_chart", "native_charts", "left_bullets",
            "right_bullets", "left_heading", "right_heading", "show_claim_banner")):
        return []
    title = _find_placeholders_by_role(layout)["title"]
    box = _safe_content_box(cx, cy, title[0] if title else None, layout=layout)
    width = box["cx"]
    avail_h = box["cy"]
    if slide.get("bullets"):
        gap = min(round(0.25 * EMU_PER_INCH), box["cy"] // 5)
        if _should_stack_table_below_bullets(table, slide["bullets"], box):
            top_h = _estimate_bullets_stack_height(slide["bullets"], box["cx"], box["cy"])
            avail_h = max(int(round(0.50 * EMU_PER_INCH)), box["cy"] - top_h - gap)
        else:
            width = (width - gap) // 2
    cap_h, cap_gap = _estimate_caption_reservation(str(table.get("caption", "")), width, font_pt=10.5)
    height = avail_h - cap_h - cap_gap
    if height < int(round(0.50 * EMU_PER_INCH)):
        return []
    headers = [str(v) for v in table.get("headers", [])]

    def fits(group):
        return _plan_table_geometry(headers, [[str(v) for v in row] for row in group],
                                    width, height)["fits"]

    if fits(rows):
        return []
    chunks, current = [], []
    for row in rows:
        if fits(current + [row]):
            current.append(row)
        else:
            if not current or not fits([row]):
                return []  # Keep the original for explicit overflow reporting.
            chunks.append(current)
            current = [row]
    chunks.append(current)
    # Avoid a sparse last page. Recheck because column widths depend on the rows.
    n = len(chunks)
    balanced = [rows[i*len(rows)//n:(i+1)*len(rows)//n] for i in range(n)]
    return balanced if all(fits(group) for group in balanced) else chunks


def _preprocess_auto_split(
    slides_spec: List[Dict[str, Any]],
    template_profile: Dict[str, Any],
    auto_split: bool,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Optionally split overflowing tables or bullet-only slides into continuation slides."""
    if not auto_split:
        return slides_spec, []

    slide_cx = template_profile["slide_size"]["cx_emu"]
    slide_cy = template_profile["slide_size"]["cy_emu"]
    layouts = template_profile["layouts"]
    expanded: List[Dict[str, Any]] = []
    split_events: List[Dict[str, Any]] = []

    has_position_lock = any(
        s.get("lock_position") is True or s.get("fixed_slide_index") is not None
        for s in slides_spec
    )
    for orig_idx, s in enumerate(slides_spec, start=1):
        if _split_locked(s):
            expanded.append(s)
            continue
        if has_position_lock and any(
            later.get("lock_position") is True or later.get("fixed_slide_index") is not None
            for later in slides_spec[orig_idx:]
        ):
            expanded.append(s)
            continue
        role = _infer_default_layout_role(s, orig_idx)
        if s.get("table") and role in ("title_and_content", "two_column", "custom", "title_only"):
            layout, fallback = _select_layout(layouts, role, s.get("layout_name"), orig_idx, [])
            chunks = [] if fallback and s.get("layout_name") else _table_chunks(s, layout, slide_cx, slide_cy)
            if chunks:
                for page, group in enumerate(chunks, 1):
                    expanded.append(dict(s, title=f"{s.get('title', '')} ({page}/{len(chunks)})",
                                         table=dict(s["table"], rows=group), _split_from_slide=orig_idx))
                split_events.append(dict(code="AUTO_SPLIT_TABLE", severity="info",
                                         original_slide_index=orig_idx, split_count=len(chunks),
                                         data_rows_per_slide=[len(group) for group in chunks],
                                         message=f"Slide {orig_idx}: table continued on {len(chunks)} slides."))
                continue
        bullets = s.get("bullets") or []
        has_media = bool(s.get("figures") or s.get("figure") or s.get("native_charts") or s.get("native_chart") or s.get("table") or s.get("left_bullets") or s.get("right_bullets"))
        if role not in ("title_and_content", "custom") or has_media or len(bullets) < 2:
            expanded.append(s)
            continue

        # Estimate box using matching layout or safe content box
        match_lay = next((l for l in layouts if l["inferred_role"] == role), layouts[0])
        phs = _find_placeholders_by_role(match_lay)
        if phs["content"] and phs["content"][0].get("bbox"):
            box = phs["content"][0]["bbox"]
        else:
            box = _safe_content_box(slide_cx, slide_cy, phs["title"][0] if phs["title"] else None, layout=match_lay)

        plain_bullets = [bullet_plain_text(b) for b in bullets]
        ev = choose_font_size_ladder(plain_bullets, box["cx"], box["cy"], BODY_LADDER_PT, is_bullet=True)
        if ev["fits"]:
            expanded.append(s)
            continue

        # Greedily partition bullets into chunks that fit at >= min floor (BODY_LADDER_PT[-1])
        chunks: List[List[Any]] = []
        cur: List[Any] = []
        for b in bullets:
            trial = cur + [b]
            tev = choose_font_size_ladder([bullet_plain_text(x) for x in trial], box["cx"], box["cy"], BODY_LADDER_PT, is_bullet=True)
            if cur and not tev["fits"]:
                chunks.append(cur)
                cur = [b]
            else:
                cur = trial
        if cur:
            chunks.append(cur)

        if len(chunks) <= 1:
            expanded.append(s)
            continue

        total_parts = len(chunks)
        for pi, ch in enumerate(chunks, start=1):
            ns = dict(s)
            ns["title"] = f"{s.get('title', '')} ({pi}/{total_parts})"
            ns["bullets"] = ch
            ns["_split_from_slide"] = orig_idx
            expanded.append(ns)
        split_events.append(
            {
                "code": "AUTO_SPLIT_OVERFLOW",
                "severity": "info",
                "original_slide_index": orig_idx,
                "original_title": s.get("title", ""),
                "split_count": total_parts,
                "message": f"Original slide {orig_idx} overflowed at min body font {BODY_LADDER_PT[-1]}pt; split into {total_parts} slides.",
            }
        )

    return expanded, split_events


def _extract_figure_mentions(texts: List[str]) -> List[str]:
    found: List[str] = []
    joined = "\n".join(texts)
    for m in re.finditer(r"(?:Fig(?:ure)?\.?\s*|图\s*)(\d+[A-Za-z]?)", joined, re.IGNORECASE):
        found.append(m.group(1).lower())
    return sorted(set(found))


def build_deck(
    template_path: Path,
    spec_path: Path,
    output_path: Path,
    report_path: Optional[Path] = None,
    evidence_path: Optional[Path] = None,
    assets_dir: Optional[Path] = None,
    starting_deck_path: Optional[Path] = None,
    auto_split: bool = False,
) -> Dict[str, Any]:
    template_profile = inspect_pptx(template_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if assets_dir is None:
        assets_dir = spec_path.parent

    def _resolve_input_path(raw: str) -> Path:
        p = Path(raw)
        if p.is_absolute():
            return p
        for base in (assets_dir, spec_path.parent, spec_path.parent.parent):
            if base is not None and (base / p).exists():
                return (base / p).resolve()
        return (assets_dir / p).resolve()

    if starting_deck_path is None and spec.get("starting_deck"):
        starting_deck_path = _resolve_input_path(str(spec["starting_deck"]))
    elif starting_deck_path is not None:
        starting_deck_path = starting_deck_path.resolve()

    source_chart_cache: Dict[Path, Dict[str, Any]] = {}

    def _get_source_charts(src_path: Path) -> Dict[str, Any]:
        rp = src_path.resolve()
        if rp not in source_chart_cache:
            source_chart_cache[rp] = _inspect_pptx_native_charts(rp)
        return source_chart_cache[rp]

    if starting_deck_path and starting_deck_path.exists():
        _get_source_charts(starting_deck_path)

    slide_cx = template_profile["slide_size"]["cx_emu"]
    slide_cy = template_profile["slide_size"]["cy_emu"]
    layouts = template_profile["layouts"]
    if not layouts:
        raise ValueError(f"Template {template_path} contains zero slideLayouts!")

    master_by_part: Dict[str, Dict[str, Any]] = {m["part"]: m for m in template_profile.get("masters", [])}
    theme_colors = {}
    if template_profile["masters"]:
        theme_colors = template_profile["masters"][0].get("theme", {}).get("colors", {})
    accent1 = theme_colors.get("accent1", "#1B365D")
    dk1 = theme_colors.get("dk1", "#1F2937")
    dk2 = theme_colors.get("dk2", "#4B5563")

    diagnostics: List[Dict[str, Any]] = []
    uncertainty: List[str] = []
    if template_profile.get("is_potx"):
        diagnostics.append(
            {
                "code": "POTX_CONVERTED_TO_PPTX",
                "severity": "info",
                "slide_index": None,
                "message": "Target template is a .potx package; converted presentation main content type to .pptx.",
            }
        )

    # Font audit warning if fc-list reported missing theme fonts
    fa = template_profile.get("font_audit", {})
    if fa.get("checked") and fa.get("missing"):
        diagnostics.append(
            {
                "code": "FONT_FALLBACK_RISK",
                "severity": "warning",
                "slide_index": None,
                "missing_fonts": fa["missing"],
                "message": f"Template fonts missing on current host: {', '.join(fa['missing'])}; PDF/PNG export may substitute fonts.",
            }
        )
        uncertainty.append(f"Host missing template fonts: {', '.join(fa['missing'])}; verify rendered line wraps after export.")
    elif not fa.get("checked"):
        uncertainty.append("Font availability could not be audited automatically (fc-list not installed in this environment).")

    raw_slides = spec.get("slides", [])
    constraints = spec.get("constraints") or {}
    limits = [spec] + ([constraints] if isinstance(constraints, dict) else [])
    exact_constraints, max_constraints = _extract_slide_count_constraints(limits)

    # 1. Pre-split (initial) slide count constraint checks
    recorded_count_errors: set[str] = set()
    if len({val for _, val in exact_constraints}) > 1:
        msg = f"Conflicting exact slide count constraints: {exact_constraints}"
        diagnostics.append({"code": "SLIDE_COUNT_CONSTRAINT_CONFLICT", "severity": "error", "stage": "initial", "message": msg})
        uncertainty.append(msg)
        recorded_count_errors.add(msg)
    for key, target in exact_constraints:
        if target <= 0:
            msg = f"Invalid slide count constraint {key}={target} (must be >= 1)."
            diagnostics.append({"code": "SLIDE_COUNT_CONSTRAINT_VIOLATION", "severity": "error", "stage": "initial", "constraint": key, "expected": target, "actual": len(raw_slides), "message": msg})
            uncertainty.append(msg)
            recorded_count_errors.add(msg)
        elif len(raw_slides) != target:
            msg = f"Initial slide count ({len(raw_slides)}) conflicts with {key}={target}."
            diagnostics.append({"code": "SLIDE_COUNT_CONSTRAINT_VIOLATION", "severity": "error", "stage": "initial", "constraint": key, "expected": target, "actual": len(raw_slides), "message": msg})
            uncertainty.append(msg)
            recorded_count_errors.add(msg)
        for max_lim in max_constraints:
            if target > max_lim:
                msg = f"Conflicting constraints: {key}={target} exceeds max_slides={max_lim}."
                if msg not in recorded_count_errors:
                    diagnostics.append({"code": "SLIDE_COUNT_CONSTRAINT_CONFLICT", "severity": "error", "stage": "initial", "message": msg})
                    uncertainty.append(msg)
                    recorded_count_errors.add(msg)
    for max_lim in max_constraints:
        if len(raw_slides) > max_lim:
            msg = f"Initial slide count ({len(raw_slides)}) exceeds max_slides={max_lim}."
            diagnostics.append({"code": "SLIDE_COUNT_CONSTRAINT_VIOLATION", "severity": "error", "stage": "initial", "constraint": "max_slides", "max_slides": max_lim, "actual": len(raw_slides), "message": msg})
            uncertainty.append(msg)
            recorded_count_errors.add(msg)

    enabled = auto_split and not any(_split_locked(opt) for opt in limits)
    slides_spec, split_events = _preprocess_auto_split(raw_slides, template_profile, auto_split=enabled)
    if split_events and any(len(slides_spec) > max_lim for max_lim in max_constraints):
        slides_spec, split_events = raw_slides, []

    # 2. Post-split (final) slide count constraint checks (independent of initial check)
    for key, target in exact_constraints:
        if target > 0 and len(slides_spec) != target:
            msg = f"Final slide count ({len(slides_spec)}) does not match required {key}={target}."
            diagnostics.append({"code": "SLIDE_COUNT_CONSTRAINT_VIOLATION", "severity": "error", "stage": "final", "constraint": key, "expected": target, "actual": len(slides_spec), "message": msg})
            uncertainty.append(msg)
    for max_lim in max_constraints:
        if len(slides_spec) > max_lim:
            msg = f"Final slide count ({len(slides_spec)}) exceeds max_slides={max_lim}."
            diagnostics.append({"code": "SLIDE_COUNT_CONSTRAINT_VIOLATION", "severity": "error", "stage": "final", "constraint": "max_slides", "max_slides": max_lim, "actual": len(slides_spec), "message": msg})
            uncertainty.append(msg)

    # A continuation must not shift implicit source chart indices downstream.
    original_indices = {id(slide): i for i, slide in enumerate(raw_slides, 1)}
    diagnostics.extend(split_events)
    if split_events:
        for final_i, s_obj in enumerate(slides_spec, start=1):
            orig_i = original_indices.get(id(s_obj))
            if orig_i is not None and orig_i != final_i and _is_layout_locked(s_obj, limits):
                diagnostics.append(
                    {
                        "code": "LOCKED_SLIDE_SHIFTED",
                        "severity": "info",
                        "original_slide_index": orig_i,
                        "final_slide_index": final_i,
                        "message": f"Slide originally at index {orig_i} (layout_locked=true) moved to index {final_i} due to earlier continuation slide(s).",
                    }
                )

    deck_footer = spec.get("footer_text", spec.get("deck_title", ""))
    case_id = spec.get("case_id", "unknown")

    # Collect new zip entries
    new_parts: Dict[str, bytes] = {}
    media_exts_used: set[str] = set()
    extra_ct_defaults: Dict[str, str] = {}
    extra_ct_overrides: Dict[str, str] = {}
    migrated_chart_keys: set[Tuple[Path, str]] = set()
    copied_source_parts: Dict[Tuple[Path, str], str] = {}
    slide_records: List[Dict[str, Any]] = []
    evidence_records: List[Dict[str, Any]] = []
    template_rule_map: List[Dict[str, Any]] = []
    used_layouts_summary: Dict[str, Dict[str, Any]] = {}

    with zipfile.ZipFile(template_path, "r") as zf_in:
        template_member_names = set(zf_in.namelist())
        pres_raw_bytes = zf_in.read("ppt/presentation.xml")
        pres_orig_ns = capture_xml_ns_map(pres_raw_bytes)
        pres_root = ET.fromstring(pres_raw_bytes)
        pres_rels = parse_rels_bytes(zf_in.read("ppt/_rels/presentation.xml.rels"))
        ct_root = ET.fromstring(zf_in.read("[Content_Types].xml"))

        # Check if template already has a notesMaster
        notes_master_part = None
        for r in pres_rels:
            if r["type"] == REL_TYPES["notesMaster"]:
                notes_master_part = resolve_target("ppt/presentation.xml", r["target"])
                break
        if notes_master_part is None:
            notes_master_part = "ppt/notesMasters/notesMaster1.xml"
            theme_part = "ppt/theme/theme1.xml"
            if template_profile["masters"] and template_profile["masters"][0]["theme"].get("present"):
                theme_part = template_profile["masters"][0]["theme"]["part"]
            theme_rel = posixpath.relpath(theme_part, posixpath.dirname(notes_master_part))
            nm_xml, nm_rels = _build_minimal_notes_master(theme_rel)
            new_parts[notes_master_part] = nm_xml
            new_parts[rels_path_for(notes_master_part)] = nm_rels
            nm_rid = _next_rid(pres_rels)
            pres_rels.append({"id": nm_rid, "type": REL_TYPES["notesMaster"], "target": "notesMasters/notesMaster1.xml"})
            nm_id_lst = pres_root.find(qn("p", "notesMasterIdLst"))
            if nm_id_lst is None:
                nm_id_lst = ET.Element(qn("p", "notesMasterIdLst"))
                _insert_pres_child(pres_root, nm_id_lst)
            ET.SubElement(nm_id_lst, qn("p", "notesMasterId"), {qn("r", "id"): nm_rid})

        # Strip old slides from presentation.xml & presentation.xml.rels
        old_slide_rel_ids = {r["id"] for r in pres_rels if r["type"] == REL_TYPES["slide"]}
        old_slide_ids: set[str] = set()
        pres_rels = [r for r in pres_rels if r["id"] not in old_slide_rel_ids]
        sldIdLst = pres_root.find(qn("p", "sldIdLst"))
        if sldIdLst is None:
            sldIdLst = ET.Element(qn("p", "sldIdLst"))
            _insert_pres_child(pres_root, sldIdLst)
        else:
            for ch in list(sldIdLst):
                if ch.attrib.get("id"):
                    old_slide_ids.add(ch.attrib["id"])
                sldIdLst.remove(ch)

        # Clean dangling custom shows (prevents LibreOffice CustomShowContext SIGABRT crash!)
        cust_show_lst = pres_root.find(qn("p", "custShowLst"))
        if cust_show_lst is not None:
            for cs in list(cust_show_lst):
                if cs.tag == qn("p", "custShow"):
                    cs_sld_lst = cs.find(qn("p", "sldLst"))
                    if cs_sld_lst is not None:
                        for s_el in list(cs_sld_lst):
                            if s_el.attrib.get(qn("r", "id"), "") in old_slide_rel_ids:
                                cs_sld_lst.remove(s_el)
                        if len(list(cs_sld_lst)) == 0:
                            cust_show_lst.remove(cs)
                elif cs.tag == qn("p", "custShowLst"):
                    pass
            if len(list(cust_show_lst)) == 0:
                pres_root.remove(cust_show_lst)

        # Clean dangling p14:sectionLst slide ID references so removed sample slides don't hijack new IDs
        ext_lst = pres_root.find(qn("p", "extLst"))
        if ext_lst is not None:
            for ext_el in list(ext_lst):
                sec_lst = ext_el.find(qn("p14", "sectionLst"))
                if sec_lst is not None:
                    for sec in list(sec_lst):
                        s_id_lst = sec.find(qn("p14", "sldIdLst"))
                        if s_id_lst is not None:
                            for sid_el in list(s_id_lst):
                                if sid_el.attrib.get("id", "") in old_slide_ids or old_slide_ids:
                                    s_id_lst.remove(sid_el)
                            if len(list(s_id_lst)) == 0:
                                sec_lst.remove(sec)
                    if len(list(sec_lst)) == 0:
                        ext_el.remove(sec_lst)
                if len(list(ext_el)) == 0:
                    ext_lst.remove(ext_el)
            if len(list(ext_lst)) == 0:
                pres_root.remove(ext_lst)

        def _alloc_part_name(preferred: str) -> str:
            """Return preferred zip part name if unused in template/new_parts, else a collision-free sibling."""
            used = template_member_names | set(new_parts.keys())
            if preferred not in used:
                return preferred
            dirname, basename = posixpath.split(preferred)
            stem, ext = posixpath.splitext(basename)
            m = re.match(r"^(.*?)(\d+)$", stem)
            prefix = m.group(1) if m else stem + "_"
            idx_num = int(m.group(2)) + 1 if m else 1
            while True:
                cand = posixpath.join(dirname, f"{prefix}{idx_num}{ext}") if dirname else f"{prefix}{idx_num}{ext}"
                if cand not in used:
                    return cand
                idx_num += 1

        def _copy_part_recursive(
            zf_src: zipfile.ZipFile,
            src_pptx_resolved: Path,
            src_part: str,
            src_info: Dict[str, Any],
            force_new_part: bool = False,
        ) -> Tuple[str, List[str]]:
            """Copy src_part and all its transitive internal .rels parts into new_parts."""
            cache_key = (src_pptx_resolved, src_part)
            if not force_new_part and cache_key in copied_source_parts:
                return copied_source_parts[cache_key], []

            dst_part = _alloc_part_name(src_part)
            if cache_key not in copied_source_parts:
                copied_source_parts[cache_key] = dst_part
            new_parts[dst_part] = zf_src.read(src_part)
            copied_list = [dst_part]

            # Propagate Content-Type metadata from source package
            src_ov = src_info["ct_overrides"].get(f"/{src_part}")
            if src_ov:
                extra_ct_overrides[f"/{dst_part}"] = src_ov
            elif dst_part.startswith("ppt/charts/chartEx") and dst_part.endswith(".xml"):
                extra_ct_overrides[f"/{dst_part}"] = CHARTEX_CONTENT_TYPE
            elif dst_part.startswith("ppt/charts/style") and dst_part.endswith(".xml"):
                extra_ct_overrides[f"/{dst_part}"] = CONTENT_TYPES["chartStyle"]
            elif dst_part.startswith("ppt/charts/colors") and dst_part.endswith(".xml"):
                extra_ct_overrides[f"/{dst_part}"] = CONTENT_TYPES["chartColorStyle"]
            elif dst_part.startswith("ppt/charts/") and dst_part.endswith(".xml"):
                extra_ct_overrides[f"/{dst_part}"] = CONTENT_TYPES["chart"]
            ext = posixpath.splitext(dst_part)[1].lstrip(".").lower()
            if ext in src_info["ct_defaults"]:
                extra_ct_defaults[ext] = src_info["ct_defaults"][ext]
            elif ext in EXTRA_EXT_CONTENT_TYPES:
                extra_ct_defaults[ext] = EXTRA_EXT_CONTENT_TYPES[ext]

            src_rels_path = rels_path_for(src_part)
            src_names = set(zf_src.namelist())
            if src_rels_path in src_names:
                orig_rels_bytes = zf_src.read(src_rels_path)
                rels_list = parse_rels_bytes(orig_rels_bytes)
                rewritten_rels: List[Dict[str, str]] = []
                any_target_changed = False
                for r in rels_list:
                    if r.get("target_mode") == "External":
                        rewritten_rels.append(r)
                        continue
                    dep_src = resolve_target(src_part, r["target"])
                    if dep_src in src_names:
                        dep_dst, sub_copied = _copy_part_recursive(
                            zf_src,
                            src_pptx_resolved,
                            dep_src,
                            src_info,
                            force_new_part=force_new_part,
                        )
                        copied_list.extend(sub_copied)
                        new_rel_target = posixpath.relpath(dep_dst, posixpath.dirname(dst_part))
                        if new_rel_target != r["target"]:
                            any_target_changed = True
                        rewritten_rels.append({**r, "target": new_rel_target})
                    else:
                        rewritten_rels.append(r)
                dst_rels_path = rels_path_for(dst_part)
                if not any_target_changed and dst_part == src_part:
                    new_parts[dst_rels_path] = orig_rels_bytes
                else:
                    new_parts[dst_rels_path] = _build_rels_xml(rewritten_rels)
                copied_list.append(dst_rels_path)
            return dst_part, copied_list

        next_slide_num_id = 256
        total_slides = len(slides_spec)

        for s_idx, s_spec in enumerate(slides_spec, start=1):
            req_role = _infer_default_layout_role(s_spec, s_idx)
            req_name = s_spec.get("layout_name")
            locked_flag = _is_layout_locked(s_spec, limits)
            layout, used_fallback_layout = _select_layout(
                layouts,
                req_role,
                req_name,
                s_idx,
                diagnostics,
                layout_locked=locked_flag,
                uncertainty=uncertainty,
            )
            eff_role = layout["inferred_role"] if (req_name and not s_spec.get("layout_role")) else req_role
            ph_groups = _find_placeholders_by_role(layout)
            l_master = master_by_part.get(layout["master_part"], {})
            l_theme = l_master.get("theme", {})
            l_colors = l_theme.get("colors", theme_colors)
            l_accent1 = l_colors.get("accent1", accent1)
            l_dk1 = l_colors.get("dk1", dk1)
            l_dk2 = l_colors.get("dk2", dk2)
            l_bg_info = layout.get("effective_bg") or {"bg_hex": "#FFFFFF", "polarity": "light"}
            l_bg_hex = l_bg_info.get("bg_hex", "#FFFFFF")
            l_polarity = l_bg_info.get("polarity", "light")
            l_is_dark = l_polarity == "dark"
            l_empty_ea = bool(l_theme.get("empty_ea_font", False))
            ea_fb = "Noto Sans CJK SC" if l_empty_ea else None
            # WCAG-safe foreground colors per layout polarity
            l_body_fg = ensure_contrast_color("#E2E8F0" if l_is_dark else l_dk1, l_bg_hex, 4.5)
            l_muted_fg = ensure_contrast_color("#CBD5E1" if l_is_dark else l_dk2, l_bg_hex, 4.5)
            l_title_fg = ensure_contrast_color(
                "#FFFFFF" if l_is_dark else l_accent1,
                l_bg_hex,
                3.0,
            )
            l_hdr_text_fg = pick_readable_text_color(l_accent1, "#FFFFFF", "#111827")
            l_decor_zones = layout.get("decor_zones", [])
            l_footer_band = layout.get("footer_band")
            l_avoided_decor = layout.get("avoided_decor", [])
            used_layouts_summary[layout["part"]] = {
                "layout_name": layout["name"],
                "master_part": layout["master_part"],
                "polarity": l_polarity,
                "bg_hex": l_bg_hex,
                "accent1": l_accent1,
                "table_header_text_fg": l_hdr_text_fg,
                "table_header_contrast": contrast_ratio(l_hdr_text_fg, l_accent1),
            }

            margin_x = int(round(slide_cx * 0.06))
            ph_bboxes = [p["bbox"] for p in layout.get("placeholders", []) if p.get("bbox")]
            max_ph_right = max((b["x"] + b["cx"] for b in ph_bboxes), default=slide_cx)
            layout_grid_unscaled = bool(ph_bboxes) and (max_ph_right < int(slide_cx * 0.82))
            safe_for_title = _safe_content_box(slide_cx, slide_cy, None, layout=layout)
            title_x_left = max(margin_x, safe_for_title["x"])
            # Avoid top-right logos when sizing fallback or overridden title boxes
            title_x_right = slide_cx - margin_x
            for dz in l_decor_zones:
                db = dz.get("bbox")
                if not db or dz.get("is_full_bleed"):
                    continue
                if db["y"] + db["cy"] <= int(slide_cy * 0.24) and db["x"] >= int(slide_cx * 0.65) and db["cx"] <= int(slide_cx * 0.30):
                    title_x_right = min(title_x_right, db["x"] - int(round(slide_cx * 0.015)))
            title_safe_cx = max(int(slide_cx * 0.45), title_x_right - title_x_left)

            slide_part = f"ppt/slides/slide{s_idx}.xml"
            notes_part = f"ppt/notesSlides/notesSlide{s_idx}.xml"
            layout_rel_target = posixpath.relpath(layout["part"], posixpath.dirname(slide_part))
            notes_rel_target = posixpath.relpath(notes_part, posixpath.dirname(slide_part))

            slide_rels: List[Dict[str, str]] = [
                {"id": "rId1", "type": REL_TYPES["slideLayout"], "target": layout_rel_target},
                {"id": "rId2", "type": REL_TYPES["notesSlide"], "target": notes_rel_target},
            ]

            sld = ET.Element(qn("p", "sld"))
            cSld = ET.SubElement(sld, qn("p", "cSld"))
            spTree = ET.SubElement(cSld, qn("p", "spTree"))
            nvGrp = ET.SubElement(spTree, qn("p", "nvGrpSpPr"))
            ET.SubElement(nvGrp, qn("p", "cNvPr"), {"id": "1", "name": ""})
            ET.SubElement(nvGrp, qn("p", "cNvGrpSpPr"))
            ET.SubElement(nvGrp, qn("p", "nvPr"))
            grpSpPr = ET.SubElement(spTree, qn("p", "grpSpPr"))
            gxf = ET.SubElement(grpSpPr, qn("a", "xfrm"))
            ET.SubElement(gxf, qn("a", "off"), {"x": "0", "y": "0"})
            ET.SubElement(gxf, qn("a", "ext"), {"cx": "0", "cy": "0"})
            ET.SubElement(gxf, qn("a", "chOff"), {"x": "0", "y": "0"})
            ET.SubElement(gxf, qn("a", "chExt"), {"cx": "0", "cy": "0"})

            shape_id = 2
            bound_placeholders: List[Dict[str, Any]] = []
            text_fit_records: List[Dict[str, Any]] = []
            figure_records: List[Dict[str, Any]] = []
            chart_records: List[Dict[str, Any]] = []

            # 1. Title
            title_text = s_spec.get("title", "").strip()
            title_ph = ph_groups["title"][0] if ph_groups["title"] else None
            eff_title_ph_for_safe = title_ph
            title_ladder = COVER_TITLE_LADDER_PT if eff_role == "title_cover" else TITLE_LADDER_PT
            if title_text:
                if title_ph:
                    raw_tbox = title_ph.get("bbox")
                    need_decor_shift = False
                    shift_y = raw_tbox["y"] if raw_tbox else int(slide_cy * 0.05)
                    shift_x = raw_tbox["x"] if raw_tbox else title_x_left
                    shift_cx = raw_tbox["cx"] if raw_tbox else title_safe_cx
                    shift_cy = raw_tbox["cy"] if raw_tbox else int(slide_cy * 0.13)
                    if raw_tbox and not l_is_dark:
                        for dz in l_decor_zones:
                            db = dz.get("bbox")
                            if not db or dz.get("is_full_bleed") or dz.get("alpha", 1.0) < 0.25:
                                continue
                            # Check overlap with top header bar or compact top-right logo
                            if db["y"] + db["cy"] <= int(slide_cy * 0.24):
                                ix0 = max(shift_x, db["x"])
                                iy0 = max(shift_y, db["y"])
                                ix1 = min(shift_x + shift_cx, db["x"] + db["cx"])
                                iy1 = min(shift_y + shift_cy, db["y"] + db["cy"])
                                if ix1 > ix0 + 19050 and iy1 > iy0 + 19050:
                                    if db["cx"] >= int(slide_cx * 0.50):
                                        shift_y = max(shift_y, db["y"] + db["cy"] + int(round(slide_cy * 0.015)))
                                        need_decor_shift = True
                                    elif db["x"] >= int(slide_cx * 0.65):
                                        new_cx = (db["x"] - int(round(slide_cx * 0.015))) - shift_x
                                        if new_cx >= int(slide_cx * 0.45):
                                            shift_cx = new_cx
                                            need_decor_shift = True
                    if raw_tbox and layout_grid_unscaled and (raw_tbox["x"] + raw_tbox["cx"]) < int(slide_cx * 0.82):
                        title_override_box: Optional[Dict[str, int]] = {
                            "x": title_x_left,
                            "y": shift_y,
                            "cx": title_safe_cx,
                            "cy": shift_cy,
                        }
                        tbox = title_override_box
                    elif need_decor_shift:
                        title_override_box = {
                            "x": max(shift_x, title_x_left),
                            "y": shift_y,
                            "cx": min(shift_cx, slide_cx - margin_x - max(shift_x, title_x_left)),
                            "cy": shift_cy,
                        }
                        tbox = title_override_box
                        eff_title_ph_for_safe = {**title_ph, "bbox": title_override_box}
                    else:
                        title_override_box = None
                        tbox = raw_tbox or {
                            "x": title_x_left,
                            "y": int(slide_cy * 0.05),
                            "cx": title_safe_cx,
                            "cy": int(slide_cy * 0.13),
                        }
                    inh_tpt = title_ph.get("inherited_font_pt")
                    eff_title_ladder = list(title_ladder)
                    if inh_tpt is not None and float(inh_tpt) > eff_title_ladder[0]:
                        eff_title_ladder = [float(inh_tpt)] + eff_title_ladder
                    tev = choose_font_size_ladder([title_text], tbox["cx"], tbox["cy"], eff_title_ladder, line_spacing=1.18, para_space_after_pt=0.0)
                    if (
                        inh_tpt is not None
                        and title_ladder[-1] <= float(inh_tpt) <= float(tev["font_pt"])
                        and tev["fits"]
                    ):
                        explicit_tpt: Optional[float] = None
                        eff_tpt = float(inh_tpt)
                    else:
                        explicit_tpt = float(tev["font_pt"])
                        eff_tpt = explicit_tpt
                    text_fit_records.append({"slot": "title", "inherited_font_pt": inh_tpt, "effective_font_pt": eff_tpt, **tev})
                    if not tev["fits"]:
                        diagnostics.append(
                            {
                                "code": "TEXT_OVERFLOW",
                                "severity": "warning",
                                "slide_index": s_idx,
                                "slot": "title",
                                "font_pt": tev["font_pt"],
                                "required_lines": tev["required_lines"],
                                "max_lines": tev["max_lines"],
                                "overflow_ratio": tev["overflow_ratio"],
                                "message": f"Slide {s_idx} title overflows container even at floor {tev['font_pt']}pt (ratio={tev['overflow_ratio']}). Shorten title instead of shrinking further.",
                            }
                        )
                    spTree.append(
                        _make_placeholder_sp(
                            shape_id,
                            title_ph["name"] or "Title",
                            title_ph["raw_type"],
                            title_ph["idx"],
                            [title_text],
                            font_pt=explicit_tpt,
                            bold=False,
                            color_hex=l_title_fg if l_is_dark else None,
                            is_bullet=False,
                            override_bbox=title_override_box,
                            space_after_pt=0.0,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    bound_placeholders.append({"slot": "title", "type": title_ph["type"], "idx": title_ph["idx"]})
                    shape_id += 1
                else:
                    diagnostics.append(
                        {
                            "code": "MISSING_PLACEHOLDER_FALLBACK",
                            "severity": "warning",
                            "slide_index": s_idx,
                            "slot": "title",
                            "message": f"Slide {s_idx}: layout '{layout['name']}' has no title placeholder; placed bounded title textbox.",
                        }
                    )
                    tbox = {
                        "x": title_x_left,
                        "y": int(slide_cy * 0.05),
                        "cx": title_safe_cx,
                        "cy": int(slide_cy * 0.12),
                    }
                    tev = choose_font_size_ladder([title_text], tbox["cx"], tbox["cy"], title_ladder, line_spacing=1.18, para_space_after_pt=0.0)
                    text_fit_records.append({"slot": "title", **tev})
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            "Fallback Title",
                            tbox,
                            [title_text],
                            font_pt=float(tev["font_pt"]),
                            bold=True,
                            color_hex=l_title_fg,
                            space_after_pt=0.0,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    shape_id += 1

            # 2. Subtitle (cover / section slides)
            subtitle_text = s_spec.get("subtitle", "").strip()
            author_meta = s_spec.get("meta_line", "").strip()
            sub_lines = [x for x in (subtitle_text, author_meta) if x]
            if sub_lines:
                sub_ph = ph_groups["subtitle"][0] if ph_groups["subtitle"] else (
                    ph_groups["content"][0] if (eff_role in ("title_cover", "section_header") and ph_groups["content"]) else None
                )
                if sub_ph:
                    raw_sbox = sub_ph.get("bbox")
                    if raw_sbox and layout_grid_unscaled and (raw_sbox["x"] + raw_sbox["cx"]) < int(slide_cx * 0.82):
                        sub_override_box: Optional[Dict[str, int]] = {
                            "x": max(int(slide_cx * 0.08), safe_for_title["x"]),
                            "y": raw_sbox["y"],
                            "cx": min(int(slide_cx * 0.84), safe_for_title["cx"]),
                            "cy": raw_sbox["cy"],
                        }
                        sbox = sub_override_box
                    else:
                        sub_override_box = None
                        sbox = raw_sbox or {
                            "x": max(int(slide_cx * 0.08), safe_for_title["x"]),
                            "y": int(slide_cy * 0.52),
                            "cx": min(int(slide_cx * 0.84), safe_for_title["cx"]),
                            "cy": int(slide_cy * 0.28),
                        }
                    sev = choose_font_size_ladder(sub_lines, sbox["cx"], sbox["cy"], SUBTITLE_LADDER_PT, line_spacing=1.25)
                    inh_spt = sub_ph.get("inherited_font_pt")
                    if (
                        inh_spt is not None
                        and SUBTITLE_LADDER_PT[-1] <= float(inh_spt) <= float(sev["font_pt"])
                        and sev["fits"]
                    ):
                        explicit_spt: Optional[float] = None
                        eff_spt = float(inh_spt)
                    else:
                        explicit_spt = float(sev["font_pt"])
                        eff_spt = explicit_spt
                    text_fit_records.append({"slot": "subtitle", "inherited_font_pt": inh_spt, "effective_font_pt": eff_spt, **sev})
                    spTree.append(
                        _make_placeholder_sp(
                            shape_id,
                            sub_ph["name"] or "Subtitle",
                            sub_ph["raw_type"],
                            sub_ph["idx"],
                            sub_lines,
                            font_pt=explicit_spt,
                            color_hex=l_muted_fg if l_is_dark else None,
                            is_bullet=False,
                            override_bbox=sub_override_box,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    bound_placeholders.append({"slot": "subtitle", "type": sub_ph["type"], "idx": sub_ph["idx"]})
                    shape_id += 1
                else:
                    sbox = {
                        "x": max(int(slide_cx * 0.08), safe_for_title["x"]),
                        "y": int(slide_cy * 0.50),
                        "cx": min(int(slide_cx * 0.84), safe_for_title["cx"]),
                        "cy": int(slide_cy * 0.26),
                    }
                    sev = choose_font_size_ladder(sub_lines, sbox["cx"], sbox["cy"], SUBTITLE_LADDER_PT, line_spacing=1.25)
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            "Fallback Subtitle",
                            sbox,
                            sub_lines,
                            font_pt=float(sev["font_pt"]),
                            color_hex=l_muted_fg,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    shape_id += 1

            # 3. Main Content: bullets, two-column, figures, tables
            safe_box = _safe_content_box(slide_cx, slide_cy, eff_title_ph_for_safe, layout=layout)
            claim_banner = s_spec.get("claim", "").strip()
            # Optional top takeaway/claim callout strip inside safe box if distinct from title on content slides
            work_box = dict(safe_box)
            if claim_banner and eff_role not in ("title_cover", "section_header") and s_spec.get("show_claim_banner", False):
                banner_h = int(round(0.45 * EMU_PER_INCH))
                bbox_banner = {"x": work_box["x"], "y": work_box["y"], "cx": work_box["cx"], "cy": banner_h}
                banner_fill = "1E293B" if l_is_dark else "EEF2F7"
                banner_fg = ensure_contrast_color(l_accent1, "#" + banner_fill, 4.5)
                spTree.append(
                    _make_textbox_sp(
                        shape_id,
                        "Slide Takeaway",
                        bbox_banner,
                        [claim_banner],
                        font_pt=13.0,
                        bold=True,
                        color_hex=banner_fg,
                        fill_hex=banner_fill,
                        border_hex=l_accent1,
                        space_after_pt=0.0,
                        ea_font_fallback=ea_fb,
                    )
                )
                shape_id += 1
                gap = int(round(0.12 * EMU_PER_INCH))
                work_box = {
                    "x": work_box["x"],
                    "y": work_box["y"] + banner_h + gap,
                    "cx": work_box["cx"],
                    "cy": max(int(round(1.5 * EMU_PER_INCH)), work_box["cy"] - banner_h - gap),
                }

            figs_in: List[Dict[str, Any]] = []
            if s_spec.get("figure"):
                figs_in.append(s_spec["figure"])
            if s_spec.get("figures"):
                figs_in.extend(s_spec["figures"])

            native_charts_in: List[Dict[str, Any]] = []
            if s_spec.get("native_chart"):
                native_charts_in.append(s_spec["native_chart"])
            if s_spec.get("native_charts"):
                native_charts_in.extend(s_spec["native_charts"])

            bullets = list(s_spec.get("bullets") or [])
            left_bullets = list(s_spec.get("left_bullets") or [])
            right_bullets = list(s_spec.get("right_bullets") or [])
            left_heading = s_spec.get("left_heading", "").strip()
            right_heading = s_spec.get("right_heading", "").strip()
            table_spec = s_spec.get("table")

            def _place_bullets_block(
                slot_name: str,
                items: List[Any],
                heading: str,
                ph: Optional[Dict[str, Any]],
                fallback_box: Dict[str, int],
                override_ph_box: Optional[Dict[str, int]] = None,
            ) -> None:
                nonlocal shape_id
                plain_paras = ([heading] if heading else []) + [bullet_plain_text(it) for it in items]
                if not plain_paras:
                    return
                box = override_ph_box or (ph.get("bbox") if (ph and ph.get("bbox")) else fallback_box)
                inh_bpt = ph.get("inherited_font_pt") if ph else None
                eff_ladder = list(BODY_LADDER_PT)
                if inh_bpt is not None and float(inh_bpt) > eff_ladder[0]:
                    eff_ladder = [float(inh_bpt)] + eff_ladder
                ev = choose_font_size_ladder(plain_paras, box["cx"], box["cy"], eff_ladder, is_bullet=True)
                text_fit_records.append({"slot": slot_name, "inherited_font_pt": inh_bpt, **ev})
                if not ev["fits"]:
                    diagnostics.append(
                        {
                            "code": "TEXT_OVERFLOW",
                            "severity": "warning",
                            "slide_index": s_idx,
                            "slot": slot_name,
                            "font_pt": ev["font_pt"],
                            "required_lines": ev["required_lines"],
                            "max_lines": ev["max_lines"],
                            "overflow_ratio": ev["overflow_ratio"],
                            "message": (
                                f"Slide {s_idx} ({slot_name}) text overflows container at floor {ev['font_pt']}pt "
                                f"({ev['required_lines']}/{ev['max_lines']} lines, ratio={ev['overflow_ratio']}). "
                                "Condense bullets or rerun with --auto-split."
                            ),
                        }
                    )
                    uncertainty.append(
                        f"Slide {s_idx} ({slot_name}) exceeds box capacity at {ev['font_pt']}pt floor (ratio={ev['overflow_ratio']}); visual verification required."
                    )
                if ph is not None:
                    spTree.append(
                        _make_placeholder_sp(
                            shape_id,
                            ph["name"] or slot_name,
                            ph["raw_type"],
                            ph["idx"],
                            items,
                            font_pt=float(ev["font_pt"]),
                            color_hex=l_body_fg if l_is_dark else None,
                            is_bullet=bool(items),
                            override_bbox=override_ph_box,
                            heading=heading or None,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    bound_placeholders.append({"slot": slot_name, "type": ph["type"], "idx": ph["idx"]})
                else:
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            f"Fallback {slot_name}",
                            box,
                            items,
                            font_pt=float(ev["font_pt"]),
                            color_hex=l_body_fg,
                            is_bullet=bool(items),
                            heading=heading or None,
                            ea_font_fallback=ea_fb,
                        )
                    )
                shape_id += 1

            def _place_figure(
                fig_spec: Dict[str, Any],
                fig_idx: int,
                container_box: Dict[str, int],
                pic_ph: Optional[Dict[str, Any]] = None,
            ) -> None:
                nonlocal shape_id
                fig_id = fig_spec.get("id", f"Fig.{fig_idx}")
                caption = fig_spec.get("caption", "").strip()
                src_ref = fig_spec.get("source_ref", "")
                raw_path = fig_spec.get("path", "")
                fpath = Path(raw_path)
                if not fpath.is_absolute():
                    cand = assets_dir / fpath
                    if cand.exists():
                        fpath = cand
                    else:
                        fpath = spec_path.parent / fpath

                cap_text = (f"{fig_id}: {caption}" if (caption and not caption.lower().startswith(fig_id.lower())) else caption)
                cap_h, cap_gap = _estimate_caption_reservation(cap_text, container_box["cx"], font_pt=10.5)
                img_box = {
                    "x": container_box["x"],
                    "y": container_box["y"],
                    "cx": container_box["cx"],
                    "cy": max(int(round(0.8 * EMU_PER_INCH)), container_box["cy"] - cap_h - cap_gap),
                }

                if not raw_path or not fpath.exists():
                    err_reason = "file_not_found"
                    diagnostics.append(
                        {
                            "code": "CORRUPTED_OR_MISSING_FIGURE",
                            "severity": "error",
                            "slide_index": s_idx,
                            "figure_id": fig_id,
                            "path": str(fpath),
                            "reason": err_reason,
                            "message": f"Slide {s_idx}: figure '{fig_id}' not found at '{fpath}'. Inserted explicit editable error callout.",
                        }
                    )
                    uncertainty.append(f"Slide {s_idx}: figure '{fig_id}' missing ({fpath}); not fabricated.")
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            f"Missing Figure {fig_id}",
                            container_box,
                            [
                                f"[MISSING FIGURE: {fig_id}]",
                                f"Expected path: {raw_path}",
                                f"Source ref: {src_ref or 'unspecified'}",
                                "Action: Supply valid PNG/JPEG asset and rebuild.",
                            ],
                            font_pt=12.0,
                            bold=True,
                            color_hex="991B1B",
                            fill_hex="FEF2F2",
                            border_hex="DC2626",
                            align="ctr",
                        )
                    )
                    shape_id += 1
                    figure_records.append({"id": fig_id, "status": "missing", "reason": err_reason, "path": str(fpath)})
                    return

                raw_bytes = fpath.read_bytes()
                insp = inspect_image_bytes(raw_bytes, fpath.name)
                if not insp["valid"]:
                    err_reason = str(insp["error"])
                    diagnostics.append(
                        {
                            "code": "CORRUPTED_OR_MISSING_FIGURE",
                            "severity": "error",
                            "slide_index": s_idx,
                            "figure_id": fig_id,
                            "path": str(fpath),
                            "reason": err_reason,
                            "message": f"Slide {s_idx}: figure '{fig_id}' is corrupted/unreadable ({err_reason}). Inserted explicit editable error callout instead of broken media.",
                        }
                    )
                    uncertainty.append(f"Slide {s_idx}: figure '{fig_id}' failed integrity check ({err_reason}); replaced by editable error callout.")
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            f"Corrupted Figure {fig_id}",
                            container_box,
                            [
                                f"[CORRUPTED FIGURE: {fig_id}]",
                                f"File: {fpath.name} | Reason: {err_reason}",
                                f"Source ref: {src_ref or 'unspecified'}",
                                "Action: Re-export chart cleanly (PNG/JPEG) and rebuild.",
                            ],
                            font_pt=12.0,
                            bold=True,
                            color_hex="991B1B",
                            fill_hex="FEF2F2",
                            border_hex="DC2626",
                            align="ctr",
                        )
                    )
                    shape_id += 1
                    figure_records.append({"id": fig_id, "status": "corrupted", "reason": err_reason, "path": str(fpath)})
                    return

                img_fmt = str(insp["format"])
                ext = "jpg" if img_fmt == "jpeg" else img_fmt
                if ext in ("svg", "webp"):
                    diagnostics.append(
                        {
                            "code": f"{ext.upper()}_COMPATIBILITY_NOTE",
                            "severity": "info",
                            "slide_index": s_idx,
                            "figure_id": fig_id,
                            "message": f"Slide {s_idx}: figure '{fig_id}' is {ext.upper()}; consider 300-DPI PNG backup if target renderer lacks {ext.upper()} support.",
                        }
                    )
                exif_o = insp.get("exif_orientation")
                if exif_o and exif_o != 1:
                    diagnostics.append(
                        {
                            "code": "EXIF_ORIENTATION_RISK",
                            "severity": "warning",
                            "slide_index": s_idx,
                            "figure_id": fig_id,
                            "exif_orientation": exif_o,
                            "message": f"Slide {s_idx}: figure '{fig_id}' has EXIF Orientation={exif_o}; used display dimensions for aspect fit, recommend baking rotation into pixels.",
                        }
                    )
                    uncertainty.append(f"Slide {s_idx}: figure '{fig_id}' carries EXIF Orientation={exif_o}; confirm rendered rotation.")
                media_exts_used.add(ext)
                media_name = f"fig_s{s_idx:02d}_{fig_idx}.{ext}"
                media_part = f"ppt/media/{media_name}"
                new_parts[media_part] = raw_bytes

                img_rid = _next_rid(slide_rels)
                slide_rels.append(
                    {
                        "id": img_rid,
                        "type": REL_TYPES["image"],
                        "target": f"../media/{media_name}",
                    }
                )
                eff_w = int(insp.get("display_width") or insp["width"])
                eff_h = int(insp.get("display_height") or insp["height"])
                placed = fit_aspect_contain(
                    eff_w,
                    eff_h,
                    img_box["x"],
                    img_box["y"],
                    img_box["cx"],
                    img_box["cy"],
                )
                if placed["effective_dpi"] < 96.0:
                    diagnostics.append(
                        {
                            "code": "LOW_RES_FIGURE",
                            "severity": "warning",
                            "slide_index": s_idx,
                            "figure_id": fig_id,
                            "effective_dpi": placed["effective_dpi"],
                            "message": f"Slide {s_idx}: figure '{fig_id}' placed at low effective DPI ({placed['effective_dpi']} DPI < 96).",
                        }
                    )
                spTree.append(
                    _make_pic_elem(
                        shape_id,
                        f"Figure {fig_id}",
                        img_rid,
                        placed,
                        ph_raw_type=pic_ph["raw_type"] if pic_ph else None,
                        ph_idx=pic_ph["idx"] if pic_ph else None,
                    )
                )
                if pic_ph:
                    bound_placeholders.append({"slot": f"figure_{fig_idx}", "type": pic_ph["type"], "idx": pic_ph["idx"]})
                shape_id += 1

                if caption:
                    cap_y = placed["y"] + placed["cy"] + cap_gap
                    cap_box = {
                        "x": container_box["x"],
                        "y": min(cap_y, container_box["y"] + container_box["cy"] - cap_h),
                        "cx": container_box["cx"],
                        "cy": cap_h,
                    }
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            f"Caption {fig_id}",
                            cap_box,
                            [cap_text],
                            font_pt=10.5,
                            italic=True,
                            color_hex=l_muted_fg,
                            align="ctr",
                            space_after_pt=0.0,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    shape_id += 1

                figure_records.append(
                    {
                        "id": fig_id,
                        "status": "embedded",
                        "media_part": media_part,
                        "media_sha256": sha256_bytes(raw_bytes),
                        "format": img_fmt,
                        "pixel_size": [insp["width"], insp["height"]],
                        "placed_bbox_in": {k: emu_to_in(placed[k]) for k in ("x", "y", "cx", "cy")},
                        "aspect_distortion_ratio": placed["aspect_distortion_ratio"],
                        "effective_dpi": placed["effective_dpi"],
                        "source_ref": src_ref,
                    }
                )

            def _place_native_chart(
                ch_spec: Dict[str, Any],
                ch_idx: int,
                container_box: Dict[str, int],
            ) -> None:
                nonlocal shape_id
                ch_id = ch_spec.get("id", f"Chart.{ch_idx}")
                caption = ch_spec.get("caption", "").strip()
                src_ref = ch_spec.get("source_ref", "")
                raw_src = ch_spec.get("source_pptx")
                src_pptx = _resolve_input_path(str(raw_src)) if raw_src else starting_deck_path

                if src_pptx is None or not src_pptx.exists():
                    diagnostics.append(
                        {
                            "code": "MISSING_NATIVE_CHART",
                            "severity": "error",
                            "slide_index": s_idx,
                            "chart_id": ch_id,
                            "source_pptx": str(src_pptx) if src_pptx else None,
                            "message": f"Slide {s_idx}: native chart '{ch_id}' source PPTX not found ({src_pptx}). Inserted explicit editable error callout.",
                        }
                    )
                    uncertainty.append(f"Slide {s_idx}: native chart '{ch_id}' source PPTX missing ({src_pptx}); not fabricated.")
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            f"Missing Chart {ch_id}",
                            container_box,
                            [f"[MISSING NATIVE CHART: {ch_id}]", f"Source PPTX not found: {src_pptx}"],
                            font_pt=12.0,
                            bold=True,
                            color_hex="991B1B",
                            fill_hex="FEF2F2",
                            border_hex="DC2626",
                            align="ctr",
                        )
                    )
                    shape_id += 1
                    chart_records.append({"id": ch_id, "status": "missing_source_pptx", "source_pptx": str(src_pptx)})
                    return

                src_resolved = src_pptx.resolve()
                src_info = _get_source_charts(src_resolved)
                entry = None
                if ch_spec.get("chart_part"):
                    entry = src_info["by_part"].get(str(ch_spec["chart_part"]).lstrip("/"))
                else:
                    src_slide = int(ch_spec.get("source_slide_index", original_indices.get(id(s_spec), s_idx)))
                    sub_idx = int(ch_spec.get("chart_index", 0))
                    cand_list = src_info["by_slide"].get(src_slide, [])
                    if 0 <= sub_idx < len(cand_list):
                        entry = cand_list[sub_idx]

                if entry is None:
                    diagnostics.append(
                        {
                            "code": "MISSING_NATIVE_CHART",
                            "severity": "error",
                            "slide_index": s_idx,
                            "chart_id": ch_id,
                            "source_pptx": str(src_resolved),
                            "message": f"Slide {s_idx}: native chart '{ch_id}' not found in '{src_resolved}' (spec={ch_spec}). Inserted explicit editable error callout.",
                        }
                    )
                    uncertainty.append(f"Slide {s_idx}: native chart '{ch_id}' could not be located in {src_resolved}.")
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            f"Missing Chart {ch_id}",
                            container_box,
                            [f"[MISSING NATIVE CHART: {ch_id}]", f"Not found in: {src_resolved.name}"],
                            font_pt=12.0,
                            bold=True,
                            color_hex="991B1B",
                            fill_hex="FEF2F2",
                            border_hex="DC2626",
                            align="ctr",
                        )
                    )
                    shape_id += 1
                    chart_records.append({"id": ch_id, "status": "not_found", "source_pptx": str(src_resolved)})
                    return

                already_placed_chart = (src_resolved, entry["chart_part"]) in migrated_chart_keys
                with zipfile.ZipFile(src_resolved, "r") as zf_src:
                    dst_chart_part, copied_parts = _copy_part_recursive(
                        zf_src,
                        src_resolved,
                        entry["chart_part"],
                        src_info,
                        force_new_part=already_placed_chart,
                    )
                    chart_sha = sha256_bytes(new_parts[dst_chart_part])

                migrated_chart_keys.add((src_resolved, entry["chart_part"]))

                cap_text = (f"{ch_id}: {caption}" if (caption and not caption.lower().startswith(ch_id.lower())) else caption)
                cap_h, cap_gap = _estimate_caption_reservation(cap_text, container_box["cx"], font_pt=10.5)
                ch_area = {
                    "x": container_box["x"],
                    "y": container_box["y"],
                    "cx": container_box["cx"],
                    "cy": max(
                        int(round(1.0 * EMU_PER_INCH)),
                        container_box["cy"] - cap_h - cap_gap,
                    ),
                }
                placed_box = _fit_box_preserve_aspect(entry.get("bbox"), ch_area)
                ch_rid = _next_rid(slide_rels)
                is_cex = bool(entry.get("is_chart_ex", False))
                if is_cex:
                    diagnostics.append(
                        {
                            "code": "CHARTEX_RENDERER_NOTE",
                            "severity": "info",
                            "slide_index": s_idx,
                            "chart_id": ch_id,
                            "source_chart_part": entry["chart_part"],
                            "message": (
                                f"Slide {s_idx}: migrated Office 2016+ chartEx ('{ch_id}') natively for PowerPoint; "
                                "note LibreOffice may display an unsupported chart-type placeholder when rendering previews."
                            ),
                        }
                    )
                    uncertainty.append(
                        f"Slide {s_idx}: chartEx '{ch_id}' preserved natively at OOXML level; verify visually in Microsoft PowerPoint (LibreOffice may not render chartEx types)."
                    )
                slide_rels.append(
                    {
                        "id": ch_rid,
                        "type": REL_TYPES["chartEx"] if is_cex else REL_TYPES["chart"],
                        "target": posixpath.relpath(dst_chart_part, posixpath.dirname(slide_part)),
                    }
                )
                spTree.append(
                    _make_chart_graphic_frame(
                        shape_id,
                        entry.get("name") or f"Chart {ch_id}",
                        ch_rid,
                        placed_box,
                        is_chart_ex=is_cex,
                    )
                )
                shape_id += 1

                if caption:
                    cap_y = placed_box["y"] + placed_box["cy"] + cap_gap
                    cap_box = {
                        "x": container_box["x"],
                        "y": min(cap_y, container_box["y"] + container_box["cy"] - cap_h),
                        "cx": container_box["cx"],
                        "cy": cap_h,
                    }
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            f"Caption {ch_id}",
                            cap_box,
                            [cap_text],
                            font_pt=10.5,
                            italic=True,
                            color_hex=l_muted_fg,
                            align="ctr",
                            space_after_pt=0.0,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    shape_id += 1

                wb_parts = [p for p in copied_parts if p.startswith("ppt/embeddings/")]
                if not wb_parts and entry.get("workbooks"):
                    wb_parts = [copied_source_parts.get((src_resolved, w), w) for w in entry["workbooks"]]
                wb_shas = {wp: sha256_bytes(new_parts[wp]) for wp in wb_parts if wp in new_parts}
                chart_records.append(
                    {
                        "id": ch_id,
                        "status": "migrated_native",
                        "source_pptx": str(src_resolved),
                        "source_slide_index": entry["source_slide_index"],
                        "source_chart_part": entry["chart_part"],
                        "chart_part": dst_chart_part,
                        "chart_sha256": chart_sha,
                        "copied_parts": copied_parts,
                        "embedded_workbooks": wb_parts,
                        "embedded_workbook_sha256s": wb_shas,
                        "placed_bbox_in": {k: emu_to_in(placed_box[k]) for k in ("x", "y", "cx", "cy")},
                        "source_ref": src_ref,
                    }
                )

            def _place_table_block(
                tbl_payload: Dict[str, Any],
                container_box: Dict[str, int],
                is_mixed: bool,
            ) -> None:
                nonlocal shape_id
                headers = [str(h) for h in tbl_payload.get("headers", [])]
                data = [[str(c) for c in r] for r in tbl_payload.get("rows", [])]
                caption = str(tbl_payload.get("caption", "")).strip()
                cap_h, cap_gap = _estimate_caption_reservation(caption, container_box["cx"], font_pt=10.5)
                avail_tbl_cy = max(int(round(0.50 * EMU_PER_INCH)), container_box["cy"] - cap_h - cap_gap)

                plan = _plan_table_geometry(headers, data, container_box["cx"], avail_tbl_cy)
                actual_tbl_cy = int(plan["actual_tbl_cy"])
                tbl_box = {
                    "x": container_box["x"],
                    "y": container_box["y"],
                    "cx": container_box["cx"],
                    "cy": actual_tbl_cy,
                }
                text_fit_records.append(
                    {
                        "slot": "table",
                        "fits": bool(plan["fits"]),
                        "font_pt": plan["font_pt"],
                        "row_count": len(plan["row_heights"]),
                        "required_h_pt": round(plan["min_total_cy"] / float(EMU_PER_PT), 2),
                        "usable_h_pt": round(avail_tbl_cy / float(EMU_PER_PT), 2),
                    }
                )
                spTree.append(
                    _make_table_elem(
                        shape_id,
                        "Data Table",
                        tbl_box,
                        headers,
                        data,
                        float(plan["font_pt"]),
                        l_accent1,
                        col_widths=plan["col_widths"],
                        row_heights=plan["row_heights"],
                        ea_font_fallback=ea_fb,
                    )
                )
                shape_id += 1

                if caption:
                    cap_box = {
                        "x": container_box["x"],
                        "y": container_box["y"] + actual_tbl_cy + cap_gap,
                        "cx": container_box["cx"],
                        "cy": cap_h,
                    }
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            "Table Caption",
                            cap_box,
                            [caption],
                            font_pt=10.5,
                            italic=True,
                            color_hex=l_muted_fg,
                            space_after_pt=0.0,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    shape_id += 1

                total_needed = int(plan["min_total_cy"]) + cap_h + cap_gap
                if total_needed > container_box["cy"]:
                    err_code = "MIXED_LAYOUT_OVERFLOW" if is_mixed else "TABLE_OVERFLOW"
                    msg = (
                        f"Slide {s_idx}: table ({len(plan['row_heights'])} rows at {plan['font_pt']}pt floor) "
                        f"exceeds {'mixed ' if is_mixed else ''}layout capacity "
                        f"({round(total_needed / float(EMU_PER_INCH), 2)} in > {round(container_box['cy'] / float(EMU_PER_INCH), 2)} in). "
                        "Split rows across slides or summarize instead of overflowing."
                    )
                    diagnostics.append(
                        {
                            "code": err_code,
                            "severity": "error",
                            "slide_index": s_idx,
                            "slot": "table",
                            "row_count": len(plan["row_heights"]),
                            "font_pt": plan["font_pt"],
                            "message": msg,
                        }
                    )
                    uncertainty.append(msg)

            # Dispatch content placement based on slide content structure
            gutter = int(round(0.25 * EMU_PER_INCH))
            # A single priority chain can erase coexisting evidence. Allocate
            # each requested block a cell before emitting any slide shapes.
            texts = [(slot, items, heading) for slot, items, heading in (
                ("left_column", left_bullets, left_heading),
                ("right_column", right_bullets, right_heading),
                ("body", bullets, ""),
            ) if items or heading]
            mixed = (table_spec and (texts or figs_in or native_charts_in)
                     or native_charts_in and (figs_in or left_bullets or right_bullets)
                     or (left_bullets or right_bullets) and (figs_in or bullets)
                     or len(figs_in) > 1 and bullets)
            if mixed:
                # Smart full-width stacking for wide tables paired with short bullets (no other media)
                if (
                    table_spec
                    and bullets
                    and not figs_in
                    and not native_charts_in
                    and not left_bullets
                    and not right_bullets
                    and not left_heading
                    and not right_heading
                    and _should_stack_table_below_bullets(table_spec, bullets, work_box)
                ):
                    gap = min(gutter, work_box["cy"] // 5)
                    top_h = _estimate_bullets_stack_height(bullets, work_box["cx"], work_box["cy"])
                    top_box = {"x": work_box["x"], "y": work_box["y"], "cx": work_box["cx"], "cy": top_h}
                    bot_box = {
                        "x": work_box["x"],
                        "y": work_box["y"] + top_h + gap,
                        "cx": work_box["cx"],
                        "cy": max(int(round(0.8 * EMU_PER_INCH)), work_box["cy"] - top_h - gap),
                    }
                    top_ph = ph_groups["content"][0] if ph_groups["content"] else None
                    _place_bullets_block("body", bullets, "", top_ph, top_box, override_ph_box=top_box if top_ph else None)
                    _place_table_block(table_spec, bot_box, is_mixed=True)
                else:
                    blocks = [("text", t) for t in texts]
                    if table_spec:
                        blocks.append(("table", table_spec))
                    blocks.extend(("chart", item) for item in enumerate(native_charts_in, 1))
                    blocks.extend(("figure", item) for item in enumerate(figs_in, 1))
                    rows = (len(blocks) + 1) // 2
                    gap = min(gutter, work_box["cy"] // (rows * 5))
                    height = (work_box["cy"] - gap * (rows - 1)) // rows
                    width = (work_box["cx"] - gap) // 2
                    for i, (kind, payload) in enumerate(blocks):
                        cell = dict(x=work_box["x"] + i % 2 * (width + gap),
                                    y=work_box["y"] + i // 2 * (height + gap),
                                    cx=work_box["cx"] if i == len(blocks)-1 and i%2 == 0 else width,
                                    cy=height)
                        needed = 0
                        if kind == "text":
                            ph = ph_groups["content"][i] if i < len(ph_groups["content"]) else None
                            _place_bullets_block(*payload, ph, cell, override_ph_box=cell)
                        elif kind == "table":
                            _place_table_block(payload, cell, is_mixed=True)
                        else:
                            idx, obj = payload
                            cap_txt = str(obj.get("caption", "")).strip()
                            cap_h_need, cap_gap_need = _estimate_caption_reservation(cap_txt, cell["cx"], font_pt=10.5)
                            needed = int((1.0 if kind == "chart" else 0.8) * EMU_PER_INCH) + cap_h_need + cap_gap_need
                            if kind == "chart":
                                _place_native_chart(obj, idx, cell)
                            else:
                                _place_figure(obj, idx, cell)
                        if needed > cell["cy"]:
                            msg = f"Slide {s_idx}: {kind} exceeds mixed layout capacity. Reduce content or redistribute within the slide limit."
                            diagnostics.append(dict(code="MIXED_LAYOUT_OVERFLOW", severity="error",
                                                    slide_index=s_idx, slot=kind, message=msg))
                            uncertainty.append(msg)
            elif native_charts_in and bullets:
                left_w = int(round((work_box["cx"] - gutter) * 0.44))
                right_w = work_box["cx"] - gutter - left_w
                text_box = {"x": work_box["x"], "y": work_box["y"], "cx": left_w, "cy": work_box["cy"]}
                ch_box = {"x": work_box["x"] + left_w + gutter, "y": work_box["y"], "cx": right_w, "cy": work_box["cy"]}
                left_ph = ph_groups["content"][0] if ph_groups["content"] else None
                if bullets:
                    _place_bullets_block("body", bullets, "", left_ph, text_box, override_ph_box=text_box if left_ph else None)
                sub_h = (ch_box["cy"] - (gutter // 2) * (len(native_charts_in) - 1)) // len(native_charts_in)
                for ci, cg in enumerate(native_charts_in, start=1):
                    sub_box = {
                        "x": ch_box["x"],
                        "y": ch_box["y"] + (ci - 1) * (sub_h + gutter // 2),
                        "cx": ch_box["cx"],
                        "cy": sub_h,
                    }
                    _place_native_chart(cg, ci, sub_box)
            elif native_charts_in:
                nch = len(native_charts_in)
                cw = (work_box["cx"] - gutter * (nch - 1)) // nch
                for ci, cg in enumerate(native_charts_in, start=1):
                    cbox = {
                        "x": work_box["x"] + (ci - 1) * (cw + gutter),
                        "y": work_box["y"],
                        "cx": cw,
                        "cy": work_box["cy"],
                    }
                    _place_native_chart(cg, ci, cbox)
            elif left_bullets or right_bullets or left_heading or right_heading:
                # Two-column text layout
                col_w = (work_box["cx"] - gutter) // 2
                left_box = {"x": work_box["x"], "y": work_box["y"], "cx": col_w, "cy": work_box["cy"]}
                right_box = {"x": work_box["x"] + col_w + gutter, "y": work_box["y"], "cx": col_w, "cy": work_box["cy"]}
                if len(ph_groups["content"]) >= 2:
                    l_ov = left_box if layout_grid_unscaled else None
                    r_ov = right_box if layout_grid_unscaled else None
                    _place_bullets_block("left_column", left_bullets, left_heading, ph_groups["content"][0], left_box, override_ph_box=l_ov)
                    _place_bullets_block("right_column", right_bullets, right_heading, ph_groups["content"][1], right_box, override_ph_box=r_ov)
                else:
                    diagnostics.append(
                        {
                            "code": "MISSING_PLACEHOLDER_FALLBACK",
                            "severity": "warning",
                            "slide_index": s_idx,
                            "slot": "two_column",
                            "message": f"Slide {s_idx}: template layout '{layout['name']}' has {len(ph_groups['content'])} content placeholder(s); adapted to two non-overlapping safe columns.",
                        }
                    )
                    first_ph = ph_groups["content"][0] if ph_groups["content"] else None
                    _place_bullets_block("left_column", left_bullets, left_heading, first_ph, left_box, override_ph_box=left_box if first_ph else None)
                    _place_bullets_block("right_column", right_bullets, right_heading, None, right_box)
            elif figs_in and bullets:
                # Combined text/table + figure layout
                left_ph = ph_groups["content"][0] if ph_groups["content"] else None
                pic_ph = ph_groups["pic"][0] if ph_groups["pic"] else (ph_groups["content"][1] if len(ph_groups["content"]) >= 2 else None)
                if left_ph and left_ph.get("bbox") and pic_ph and pic_ph.get("bbox"):
                    text_box = left_ph["bbox"]
                    fig_box = pic_ph["bbox"]
                    if bullets:
                        _place_bullets_block("body", bullets, "", left_ph, text_box)
                    _place_figure(figs_in[0], 1, fig_box, pic_ph=pic_ph if pic_ph["type"] == "pic" else None)
                else:
                    # 46% text left, 54% figure right inside safe content box
                    left_w = int(round((work_box["cx"] - gutter) * 0.46))
                    right_w = work_box["cx"] - gutter - left_w
                    text_box = {"x": work_box["x"], "y": work_box["y"], "cx": left_w, "cy": work_box["cy"]}
                    fig_box = {"x": work_box["x"] + left_w + gutter, "y": work_box["y"], "cx": right_w, "cy": work_box["cy"]}
                    if bullets:
                        _place_bullets_block("body", bullets, "", left_ph, text_box, override_ph_box=text_box if left_ph else None)
                    if len(figs_in) == 1:
                        _place_figure(figs_in[0], 1, fig_box, pic_ph=None)
                    else:
                        sub_h = (fig_box["cy"] - gutter // 2) // len(figs_in)
                        for fi, fg in enumerate(figs_in, start=1):
                            sub_box = {
                                "x": fig_box["x"],
                                "y": fig_box["y"] + (fi - 1) * (sub_h + gutter // 2),
                                "cx": fig_box["cx"],
                                "cy": sub_h,
                            }
                            _place_figure(fg, fi, sub_box, pic_ph=None)
            elif figs_in:
                # Figure-only slide (1 or multi-figure side-by-side)
                if len(figs_in) == 1:
                    pic_ph = ph_groups["pic"][0] if ph_groups["pic"] else (ph_groups["content"][0] if ph_groups["content"] else None)
                    fbox = pic_ph["bbox"] if (pic_ph and pic_ph.get("bbox")) else work_box
                    _place_figure(figs_in[0], 1, fbox, pic_ph=pic_ph if (pic_ph and pic_ph["type"] == "pic") else None)
                else:
                    nfig = len(figs_in)
                    fw = (work_box["cx"] - gutter * (nfig - 1)) // nfig
                    for fi, fg in enumerate(figs_in, start=1):
                        fbox = {
                            "x": work_box["x"] + (fi - 1) * (fw + gutter),
                            "y": work_box["y"],
                            "cx": fw,
                            "cy": work_box["cy"],
                        }
                        _place_figure(fg, fi, fbox, pic_ph=None)
            elif table_spec:
                # Table-focused slide
                _place_table_block(table_spec, dict(work_box), is_mixed=False)
            elif bullets:
                body_ph = ph_groups["content"][0] if ph_groups["content"] else None
                body_overlaps_decor = False
                if body_ph and body_ph.get("bbox") and not l_is_dark:
                    bb = body_ph["bbox"]
                    for dz in l_decor_zones:
                        db = dz.get("bbox")
                        if not db or dz.get("is_full_bleed") or dz.get("alpha", 1.0) < 0.25:
                            continue
                        ix0, iy0 = max(bb["x"], db["x"]), max(bb["y"], db["y"])
                        ix1, iy1 = min(bb["x"] + bb["cx"], db["x"] + db["cx"]), min(bb["y"] + bb["cy"], db["y"] + db["cy"])
                        if ix1 > ix0 + 19050 and iy1 > iy0 + 19050:
                            body_overlaps_decor = True
                            break
                body_ov = work_box if (body_ph and (layout_grid_unscaled or body_overlaps_decor or eff_title_ph_for_safe is not title_ph)) else None
                _place_bullets_block("body", bullets, "", body_ph, work_box, override_ph_box=body_ov)

            # 4. Consistent Footer & Page Number across non-cover slides
            if eff_role != "title_cover":
                src_list = s_spec.get("source_evidence") or []
                short_src = ""
                if src_list:
                    first_src = src_list[0]
                    if isinstance(first_src, dict):
                        short_src = first_src.get("locator", first_src.get("section", ""))
                    else:
                        short_src = str(first_src)
                footer_line = deck_footer
                if short_src:
                    footer_line = f"{deck_footer}  |  Source: {short_src}" if deck_footer else f"Source: {short_src}"

                fph = ph_groups["footer"][0] if ph_groups["footer"] else None
                nph = ph_groups["sldNum"][0] if ph_groups["sldNum"] else None
                f_raw = fph.get("bbox") if fph else None
                n_raw = nph.get("bbox") if nph else None
                footer_wraps_narrow = False
                if f_raw and footer_line:
                    f_usable_pt = max((f_raw["cx"] - 182880) / float(EMU_PER_PT), 24.0)
                    footer_wraps_narrow = estimate_paragraph_lines(footer_line, f_usable_pt, 9.5) > 1

                band_box = l_footer_band.get("bbox") if isinstance(l_footer_band, dict) else None
                band_fill = (l_footer_band.get("fill_hex") if isinstance(l_footer_band, dict) else None) or l_bg_hex
                ftr_color_hex = (
                    pick_readable_text_color(band_fill, "#FFFFFF", "#111827")
                    if band_box
                    else l_muted_fg
                )
                use_band_pos = band_box is not None and band_box.get("cy", 0) >= int(0.30 * EMU_PER_INCH)
                realign_footer_bar = layout_grid_unscaled or footer_wraps_narrow or use_band_pos
                default_bar_y = (
                    band_box["y"] + (band_box["cy"] - int(round(0.32 * EMU_PER_INCH))) // 2
                    if use_band_pos
                    else slide_cy - int(round(0.45 * EMU_PER_INCH))
                )
                default_bar_cy = int(round(0.32 * EMU_PER_INCH))
                ftr_left_x = max(margin_x, safe_box["x"]) if (not use_band_pos and safe_box["x"] > margin_x) else margin_x
                num_cx = int(round(slide_cx * 0.12))
                num_x = slide_cx - margin_x - num_cx
                ftr_cx = max(int(slide_cx * 0.45), num_x - ftr_left_x - int(round(0.15 * EMU_PER_INCH)))

                # Pick 9.5pt if footer fits in 1 line, else step down to 8.5pt (footer floor) or expand height safely
                ftr_font_pt = 9.5
                if footer_line:
                    f_w_pt = max((ftr_cx - 182880) / float(EMU_PER_PT), 48.0)
                    if estimate_paragraph_lines(footer_line, f_w_pt, 9.5) > 1:
                        if estimate_paragraph_lines(footer_line, f_w_pt, 8.5) == 1:
                            ftr_font_pt = 8.5
                        else:
                            est_lines = estimate_paragraph_lines(footer_line, f_w_pt, 8.5)
                            ftr_font_pt = 8.5
                            needed_h = min(int(round(0.55 * EMU_PER_INCH)), int(round(est_lines * 8.5 * 1.25 * EMU_PER_PT)) + 45720)
                            if needed_h > default_bar_cy:
                                default_bar_y = max(slide_cy - needed_h - int(0.05 * EMU_PER_INCH), default_bar_y - (needed_h - default_bar_cy))
                                default_bar_cy = needed_h

                if fph:
                    ftr_override = (
                        {
                            "x": ftr_left_x,
                            "y": default_bar_y if use_band_pos else (f_raw["y"] if (f_raw and default_bar_cy <= f_raw["cy"]) else default_bar_y),
                            "cx": ftr_cx,
                            "cy": default_bar_cy if (use_band_pos or not f_raw or default_bar_cy > f_raw["cy"]) else f_raw["cy"],
                        }
                        if realign_footer_bar
                        else None
                    )
                    spTree.append(
                        _make_placeholder_sp(
                            shape_id,
                            fph["name"] or "Footer",
                            fph["raw_type"],
                            fph["idx"],
                            [footer_line],
                            font_pt=ftr_font_pt,
                            color_hex=ftr_color_hex if use_band_pos else None,
                            override_bbox=ftr_override,
                            space_after_pt=0.0,
                            align="l" if realign_footer_bar else None,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    bound_placeholders.append({"slot": "footer", "type": fph["type"], "idx": fph["idx"]})
                    shape_id += 1
                elif footer_line:
                    fbox = {
                        "x": ftr_left_x,
                        "y": default_bar_y,
                        "cx": ftr_cx,
                        "cy": default_bar_cy,
                    }
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            "Consistent Footer",
                            fbox,
                            [footer_line],
                            font_pt=ftr_font_pt,
                            color_hex=ftr_color_hex,
                            space_after_pt=0.0,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    shape_id += 1

                page_label = f"{s_idx} / {total_slides}"
                if nph:
                    num_override = (
                        {
                            "x": num_x,
                            "y": default_bar_y if use_band_pos else (n_raw["y"] if n_raw else (f_raw["y"] if f_raw else default_bar_y)),
                            "cx": num_cx,
                            "cy": default_bar_cy if use_band_pos else (n_raw["cy"] if n_raw else (f_raw["cy"] if f_raw else default_bar_cy)),
                        }
                        if realign_footer_bar
                        else None
                    )
                    spTree.append(
                        _make_placeholder_sp(
                            shape_id,
                            nph["name"] or "Slide Number",
                            nph["raw_type"],
                            nph["idx"],
                            [page_label],
                            font_pt=9.5,
                            color_hex=ftr_color_hex if use_band_pos else None,
                            override_bbox=num_override,
                            space_after_pt=0.0,
                            align="r" if realign_footer_bar else None,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    bound_placeholders.append({"slot": "sldNum", "type": nph["type"], "idx": nph["idx"]})
                    shape_id += 1
                else:
                    nbox = {
                        "x": num_x,
                        "y": default_bar_y,
                        "cx": num_cx,
                        "cy": default_bar_cy,
                    }
                    spTree.append(
                        _make_textbox_sp(
                            shape_id,
                            "Consistent Page Number",
                            nbox,
                            [page_label],
                            font_pt=9.5,
                            color_hex=ftr_color_hex,
                            align="r",
                            space_after_pt=0.0,
                            ea_font_fallback=ea_fb,
                        )
                    )
                    shape_id += 1

            # 5. Figure reference consistency check
            all_slide_texts = (
                [title_text, subtitle_text, claim_banner]
                + [bullet_plain_text(b) for b in bullets]
                + [bullet_plain_text(b) for b in left_bullets]
                + [bullet_plain_text(b) for b in right_bullets]
            )
            mentioned_figs = _extract_figure_mentions(all_slide_texts)
            attached_fig_nums = []
            for fg in figs_in + native_charts_in:
                m = re.search(r"(\d+[A-Za-z]?)", str(fg.get("id", "")))
                if m:
                    attached_fig_nums.append(m.group(1).lower())
            unmatched_mentions = [fn for fn in mentioned_figs if fn not in attached_fig_nums]
            if unmatched_mentions and (figs_in or native_charts_in):
                diagnostics.append(
                    {
                        "code": "FIGURE_REF_MISMATCH",
                        "severity": "warning",
                        "slide_index": s_idx,
                        "mentioned_in_text": mentioned_figs,
                        "attached_figures": attached_fig_nums,
                        "message": f"Slide {s_idx} text cites Fig(s) {unmatched_mentions} which do not match attached figure ID(s) {attached_fig_nums}.",
                    }
                )

            # 6. Source evidence check + Speaker Notes slide
            src_evidence = s_spec.get("source_evidence") or []
            if not src_evidence and eff_role not in ("title_cover", "section_header"):
                diagnostics.append(
                    {
                        "code": "MISSING_SOURCE_EVIDENCE",
                        "severity": "warning",
                        "slide_index": s_idx,
                        "message": f"Slide {s_idx} ('{title_text}') has no source_evidence entries; add section/page/figure locator.",
                    }
                )

            notes_lines: List[str] = []
            sp_notes = s_spec.get("speaker_notes", "").strip()
            preserve_verbatim = bool(s_spec.get("preserve_notes_verbatim", spec.get("preserve_notes_verbatim", False)))
            if preserve_verbatim and sp_notes:
                notes_lines.extend(sp_notes.splitlines())
            else:
                if sp_notes:
                    notes_lines.extend(sp_notes.splitlines())
                if claim_banner:
                    notes_lines.append(f"[Slide Claim] {claim_banner}")
                if src_evidence:
                    notes_lines.append("[Source Evidence]")
                    for ev_item in src_evidence:
                        if isinstance(ev_item, dict):
                            loc = ev_item.get("locator", ev_item.get("section", ""))
                            quote = ev_item.get("fact", ev_item.get("quote", ""))
                            notes_lines.append(f"- {loc}: {quote}" if quote else f"- {loc}")
                        else:
                            notes_lines.append(f"- {ev_item}")
            if not notes_lines:
                notes_lines = [f"Slide {s_idx}: {title_text}"]

            notes_master_rel = posixpath.relpath(notes_master_part, posixpath.dirname(notes_part))
            back_slide_rel = posixpath.relpath(slide_part, posixpath.dirname(notes_part))
            notes_xml, notes_rels_xml = _build_notes_slide(back_slide_rel, notes_master_rel, notes_lines)

            new_parts[slide_part] = _xml_bytes(sld)
            new_parts[rels_path_for(slide_part)] = _build_rels_xml(slide_rels)
            new_parts[notes_part] = notes_xml
            new_parts[rels_path_for(notes_part)] = notes_rels_xml

            # Register slide in presentation.xml + presentation.xml.rels
            s_rid = _next_rid(pres_rels)
            pres_rels.append({"id": s_rid, "type": REL_TYPES["slide"], "target": f"slides/slide{s_idx}.xml"})
            ET.SubElement(sldIdLst, qn("p", "sldId"), {"id": str(next_slide_num_id), qn("r", "id"): s_rid})
            next_slide_num_id += 1

            slide_records.append(
                {
                    "slide_index": s_idx,
                    "slide_part": slide_part,
                    "notes_part": notes_part,
                    "title": title_text,
                    "requested_role": req_role,
                    "layout_part": layout["part"],
                    "layout_name": layout["name"],
                    "master_part": layout["master_part"],
                    "used_fallback_layout": used_fallback_layout,
                    "bound_placeholders": bound_placeholders,
                    "text_fit": text_fit_records,
                    "figures": figure_records,
                    "native_charts": chart_records,
                    "has_table": bool(table_spec),
                }
            )
            orig_slide_idx = original_indices.get(id(s_spec), s_spec.get("_split_from_slide"))
            evidence_records.append(
                {
                    "slide_index": s_idx,
                    "original_slide_index": orig_slide_idx,
                    "slide_part": slide_part,
                    "notes_part": notes_part,
                    "title": title_text,
                    "claim": claim_banner or title_text,
                    "layout_part": layout["part"],
                    "master_part": layout["master_part"],
                    "source_evidence": src_evidence,
                    "figures": [
                        {
                            "id": fr["id"],
                            "status": fr["status"],
                            "media_part": fr.get("media_part"),
                            "media_sha256": fr.get("media_sha256"),
                            "source_ref": fr.get("source_ref", ""),
                        }
                        for fr in figure_records
                    ],
                    "native_charts": [
                        {
                            "id": cr["id"],
                            "status": cr["status"],
                            "source_chart_part": cr.get("source_chart_part"),
                            "chart_part": cr.get("chart_part"),
                            "chart_sha256": cr.get("chart_sha256"),
                            "embedded_workbooks": cr.get("embedded_workbooks", []),
                            "embedded_workbook_sha256s": cr.get("embedded_workbook_sha256s", {}),
                            "source_ref": cr.get("source_ref", ""),
                        }
                        for cr in chart_records
                    ],
                }
            )
            template_rule_map.append(
                {
                    "slide_index": s_idx,
                    "requested_role": req_role,
                    "requested_name": req_name,
                    "layout_part": layout["part"],
                    "layout_name": layout["name"],
                    "master_part": layout["master_part"],
                    "polarity": l_polarity,
                    "effective_bg": l_bg_hex,
                    "safe_content_box_in": {k: emu_to_in(safe_box[k]) for k in ("x", "y", "cx", "cy")},
                    "avoided_decor": l_avoided_decor,
                    "used_footer_band": use_band_pos if eff_role != "title_cover" else False,
                    "fallback_used": used_fallback_layout,
                    "placeholders_bound": bound_placeholders,
                    "applied_colors": {
                        "title_fg": l_title_fg,
                        "body_fg": l_body_fg,
                        "muted_fg": l_muted_fg,
                        "table_header_fill": l_accent1,
                        "table_header_text": l_hdr_text_fg,
                    },
                }
            )

        # Anti-silent-loss check: verify every native chart in starting_deck was explicitly migrated
        if starting_deck_path and starting_deck_path.exists():
            src_resolved = starting_deck_path.resolve()
            src_info = _get_source_charts(src_resolved)
            for s_num, ch_list in sorted(src_info["by_slide"].items()):
                for entry in ch_list:
                    if (src_resolved, entry["chart_part"]) not in migrated_chart_keys:
                        diagnostics.append(
                            {
                                "code": "UNMIGRATED_NATIVE_CHART",
                                "severity": "error",
                                "slide_index": s_num,
                                "source_pptx": str(src_resolved),
                                "source_chart_part": entry["chart_part"],
                                "embedded_workbooks": entry["workbooks"],
                                "message": (
                                    f"Starting deck slide {s_num} contains native chart '{entry['chart_part']}' "
                                    f"(workbooks={entry['workbooks']}) which was NOT migrated to the output deck. "
                                    "Declare 'native_chart' in deck_spec.json to preserve editable OOXML chart + workbook."
                                ),
                            }
                        )
                        uncertainty.append(
                            f"Unmigrated native chart from starting deck slide {s_num}: {entry['chart_part']} (workbooks={entry['workbooks']})."
                        )

        # Update [Content_Types].xml
        # Convert .potx main content type to .pptx when emitting a presentation deck
        for ov in list(ct_root):
            if ov.tag.endswith("Override"):
                pn = ov.attrib.get("PartName", "")
                if pn == "/ppt/presentation.xml" and ov.attrib.get("ContentType") == POTX_MAIN_CT:
                    ov.set("ContentType", PPTX_MAIN_CT)
                if pn.startswith("/ppt/slides/slide") or pn.startswith("/ppt/notesSlides/notesSlide"):
                    ct_root.remove(ov)
        existing_defaults = {
            el.attrib.get("Extension", "").lower()
            for el in ct_root
            if el.tag.endswith("Default")
        }
        for ext in sorted(media_exts_used):
            if ext not in existing_defaults and ext in IMAGE_EXT_CONTENT_TYPES:
                ET.SubElement(
                    ct_root,
                    f"{{{NS['ct']}}}Default",
                    {"Extension": ext, "ContentType": IMAGE_EXT_CONTENT_TYPES[ext]},
                )
                existing_defaults.add(ext)
        for ext, ctype in sorted(extra_ct_defaults.items()):
            if ext not in existing_defaults:
                ET.SubElement(
                    ct_root,
                    f"{{{NS['ct']}}}Default",
                    {"Extension": ext, "ContentType": ctype},
                )
                existing_defaults.add(ext)
        existing_overrides = {
            el.attrib.get("PartName", "")
            for el in ct_root
            if el.tag.endswith("Override")
        }
        for part_name_ov, ctype in sorted(extra_ct_overrides.items()):
            if part_name_ov not in existing_overrides:
                ET.SubElement(
                    ct_root,
                    f"{{{NS['ct']}}}Override",
                    {"PartName": part_name_ov, "ContentType": ctype},
                )
                existing_overrides.add(part_name_ov)
        if f"/{notes_master_part}" not in existing_overrides:
            ET.SubElement(
                ct_root,
                f"{{{NS['ct']}}}Override",
                {"PartName": f"/{notes_master_part}", "ContentType": CONTENT_TYPES["notesMaster"]},
            )
        for rec in slide_records:
            ET.SubElement(
                ct_root,
                f"{{{NS['ct']}}}Override",
                {"PartName": f"/{rec['slide_part']}", "ContentType": CONTENT_TYPES["slide"]},
            )
            ET.SubElement(
                ct_root,
                f"{{{NS['ct']}}}Override",
                {"PartName": f"/{rec['notes_part']}", "ContentType": CONTENT_TYPES["notesSlide"]},
            )

        new_parts["ppt/presentation.xml"] = _xml_bytes(pres_root, orig_ns_map=pres_orig_ns)
        new_parts["ppt/_rels/presentation.xml.rels"] = _build_rels_xml(pres_rels)

        # Assemble candidate package (excluding replaced slides/notesSlides) and prune unreachable template parts
        candidate_parts: Dict[str, bytes] = {}
        template_infolist: Dict[str, zipfile.ZipInfo] = {}
        for item in zf_in.infolist():
            name = item.filename
            if name.startswith("ppt/slides/") or name.startswith("ppt/notesSlides/"):
                continue
            template_infolist[name] = item
            if name not in new_parts:
                candidate_parts[name] = zf_in.read(name)
        for part_name, part_bytes in new_parts.items():
            candidate_parts[part_name] = part_bytes

        # Reachability traversal from package roots (_rels/.rels -> presentation.xml -> masters/layouts/themes/slides/charts/embeddings)
        reachable: set[str] = {"[Content_Types].xml"}
        visited_parts: set[str] = set()
        queue: List[str] = [""]
        if "ppt/presentation.xml" in candidate_parts:
            queue.append("ppt/presentation.xml")

        while queue:
            cur = queue.pop(0)
            if cur in visited_parts:
                continue
            visited_parts.add(cur)
            if cur and cur in candidate_parts:
                reachable.add(cur)
            rp = rels_path_for(cur)
            if rp in candidate_parts:
                reachable.add(rp)
                try:
                    rels_entries = parse_rels_bytes(candidate_parts[rp])
                except Exception:
                    rels_entries = []
                for r in rels_entries:
                    if r.get("target_mode") == "External":
                        continue
                    raw_tgt = (r.get("target") or "").split("#", 1)[0]
                    if not raw_tgt:
                        continue
                    tgt = resolve_target(cur, raw_tgt)
                    if tgt in candidate_parts and tgt not in visited_parts:
                        queue.append(tgt)

        # Prune [Content_Types].xml overrides & unused workbook/chart defaults for unreachable parts
        for ov in list(ct_root):
            if ov.tag.endswith("Override"):
                pn = ov.attrib.get("PartName", "").lstrip("/")
                if pn and pn not in reachable:
                    ct_root.remove(ov)
        reachable_exts = {
            posixpath.splitext(p)[1].lstrip(".").lower()
            for p in reachable
            if "." in posixpath.basename(p)
        }
        for el in list(ct_root):
            if el.tag.endswith("Default"):
                ext_val = el.attrib.get("Extension", "").lower()
                if ext_val in ("xlsx", "xls", "bin") and ext_val not in reachable_exts:
                    ct_root.remove(el)

        candidate_parts["[Content_Types].xml"] = _xml_bytes(ct_root)

        # Write output PPTX containing only reachable parts (preserving valid master/layout/theme relationships)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf_out:
            for part_name in sorted(reachable):
                if part_name in new_parts or part_name == "[Content_Types].xml":
                    zf_out.writestr(part_name, candidate_parts[part_name])
                elif part_name in template_infolist:
                    zf_out.writestr(template_infolist[part_name], candidate_parts[part_name])
                elif part_name in candidate_parts:
                    zf_out.writestr(part_name, candidate_parts[part_name])

    err_count = sum(1 for d in diagnostics if d.get("severity") == "error")
    warn_count = sum(1 for d in diagnostics if d.get("severity") == "warning")
    if err_count > 0:
        status = "partial_with_errors"
    elif warn_count > 0:
        status = "partial_with_warnings"
    else:
        status = "ok"

    report: Dict[str, Any] = {
        "case_id": case_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "template_pptx": str(template_path),
        "template_sha256": template_profile["source_sha256"],
        "spec_json": str(spec_path),
        "output_pptx": str(output_path),
        "slide_count": len(slide_records),
        "summary": {
            "error_count": err_count,
            "warning_count": warn_count,
            "info_count": sum(1 for d in diagnostics if d.get("severity") == "info"),
            "fallback_layout_slides": sum(1 for r in slide_records if r["used_fallback_layout"]),
            "embedded_figures": sum(1 for r in slide_records for f in r["figures"] if f["status"] == "embedded"),
            "failed_figures": sum(1 for r in slide_records for f in r["figures"] if f["status"] != "embedded"),
            "migrated_native_charts": sum(1 for r in slide_records for c in r.get("native_charts", []) if c["status"] == "migrated_native"),
            "failed_native_charts": sum(1 for r in slide_records for c in r.get("native_charts", []) if c["status"] != "migrated_native"),
        },
        "diagnostics": diagnostics,
        "uncertainty": uncertainty,
        "slides": slide_records,
    }

    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if evidence_path:
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        # Bind every slide's actual written XML, visible text, tables, notes, figures, and charts immutably.
        with zipfile.ZipFile(output_path, "r") as zf_ev:
            ev_names = set(zf_ev.namelist())
            for ev_rec in evidence_records:
                sp = ev_rec["slide_part"]
                np = ev_rec["notes_part"]
                s_xml = zf_ev.read(sp)
                n_xml = zf_ev.read(np) if np in ev_names else None
                rp = rels_path_for(sp)
                s_rels = {r["id"]: r for r in (parse_rels_bytes(zf_ev.read(rp)) if rp in ev_names else [])}
                canon = extract_slide_canonical_content(
                    s_xml,
                    n_xml,
                    sp,
                    s_rels,
                    lambda p: zf_ev.read(p) if p in ev_names else None,
                )
                ev_rec["content_binding"] = canon["binding"]
                # Ensure embedded workbook sha256s reflect actual written zip members
                for ch_rec in ev_rec.get("native_charts", []):
                    if ch_rec.get("status") == "migrated_native":
                        ch_rec["embedded_workbook_sha256s"] = {
                            wp: sha256_bytes(zf_ev.read(wp))
                            for wp in ch_rec.get("embedded_workbooks", [])
                            if wp in ev_names
                        }

        font_color_layout_mapping = {
            "masters": [
                {
                    "master_part": m["part"],
                    "theme_fonts": m.get("theme", {}).get("fonts", {}),
                    "empty_ea_font": bool(m.get("theme", {}).get("empty_ea_font", False)),
                    "theme_colors": m.get("theme", {}).get("colors", {}),
                    "effective_bg": m.get("effective_bg", {}),
                }
                for m in template_profile.get("masters", [])
            ],
            "layouts_used": used_layouts_summary,
        }
        ev_payload: Dict[str, Any] = {
            "schema_version": 2,
            "case_id": case_id,
            "deck_title": spec.get("deck_title", ""),
            "source_documents": spec.get("source_documents", []),
            "slide_count": len(evidence_records),
            "pptx_sha256": sha256_file(output_path),
            "spec_sha256": sha256_bytes(spec_path.read_bytes()),
            "spec_filename": spec_path.name,
            "template_sha256": template_profile["source_sha256"],
            "slides": evidence_records,
            "template_rule_map": template_rule_map,
            "font_color_layout_mapping": font_color_layout_mapping,
        }
        ev_payload["evidence_binding_sha256"] = compute_evidence_binding_sha256(ev_payload)
        evidence_path.write_text(
            json.dumps(ev_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    print(
        f"[build_academic_deck] Built {output_path} ({len(slide_records)} slides, status={status}, "
        f"errors={err_count}, warnings={warn_count})"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Build an editable template-inheriting academic PPTX.")
    parser.add_argument("--template", required=True, help="Path to target template .pptx")
    parser.add_argument("--spec", required=True, help="Path to deck_spec.json")
    parser.add_argument("--output", required=True, help="Path to output .pptx")
    parser.add_argument("--report", required=False, help="Path to build_report.json")
    parser.add_argument("--evidence-out", required=False, help="Path to evidence_map.json")
    parser.add_argument("--assets-dir", required=False, help="Base directory for figure assets")
    parser.add_argument("--starting-deck", required=False, help="Optional starting .pptx deck for native chart migration and loss checking")
    parser.add_argument("--auto-split", action="store_true", help="Allow continuation pages for overflowing bullets and simple tables")
    args = parser.parse_args()

    report = build_deck(
        template_path=Path(args.template),
        spec_path=Path(args.spec),
        output_path=Path(args.output),
        report_path=Path(args.report) if args.report else None,
        evidence_path=Path(args.evidence_out) if args.evidence_out else None,
        assets_dir=Path(args.assets_dir) if args.assets_dir else None,
        starting_deck_path=Path(args.starting_deck) if args.starting_deck else None,
        auto_split=args.auto_split,
    )
    return 2 if report["status"] == "partial_with_errors" else 0


if __name__ == "__main__":
    raise SystemExit(main())
