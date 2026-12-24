#!/usr/bin/env python3
"""Inspect a PPTX template or starting deck at the OOXML level.

Extracts masters, layouts, placeholders (resolving inherited master geometry),
theme fonts/colors, slide dimensions, and (optionally) existing slide content
and embedded media from a starting deck.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import shutil
import subprocess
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
    POTX_MAIN_CT,
    REL_TYPES,
    compute_effective_safe_box,
    emu_to_in,
    extract_xfrm,
    get_color_alpha,
    inspect_image_bytes,
    is_dark_color,
    is_full_bleed_shape,
    iter_spTree_shapes_with_xfrm,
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


def _read_xml(zf: zipfile.ZipFile, part: str) -> Optional[ET.Element]:
    if part not in zf.namelist():
        return None
    return ET.fromstring(zf.read(part))


def _read_rels(zf: zipfile.ZipFile, part: str) -> List[Dict[str, str]]:
    rp = rels_path_for(part)
    if rp not in zf.namelist():
        return []
    return parse_rels_bytes(zf.read(rp))


def _extract_theme_info(zf: zipfile.ZipFile, theme_part: str) -> Dict[str, Any]:
    root = _read_xml(zf, theme_part)
    if root is None:
        return {"part": theme_part, "present": False}
    raw = zf.read(theme_part)
    info: Dict[str, Any] = {
        "part": theme_part,
        "present": True,
        "name": root.attrib.get("name", ""),
        "sha256": sha256_bytes(raw),
        "colors": {},
        "fonts": {"major": {}, "minor": {}},
    }
    te = root.find(qn("a", "themeElements"))
    if te is None:
        return info
    clr = te.find(qn("a", "clrScheme"))
    if clr is not None:
        info["color_scheme_name"] = clr.attrib.get("name", "")
        for child in clr:
            tag = child.tag.split("}")[-1]
            srgb = child.find(qn("a", "srgbClr"))
            sysclr = child.find(qn("a", "sysClr"))
            if srgb is not None:
                info["colors"][tag] = "#" + srgb.attrib.get("val", "")
            elif sysclr is not None:
                info["colors"][tag] = "#" + sysclr.attrib.get("lastClr", sysclr.attrib.get("val", ""))
    fs = te.find(qn("a", "fontScheme"))
    if fs is not None:
        info["font_scheme_name"] = fs.attrib.get("name", "")
        for kind, elem_name in (("major", "majorFont"), ("minor", "minorFont")):
            fe = fs.find(qn("a", elem_name))
            if fe is None:
                continue
            for script in ("latin", "ea", "cs"):
                se = fe.find(qn("a", script))
                if se is not None:
                    tf = se.attrib.get("typeface", "")
                    if tf:
                        info["fonts"][kind][script] = tf
                    elif script == "ea":
                        info["fonts"][kind]["ea"] = ""
    info["empty_ea_font"] = any(
        info["fonts"].get(k, {}).get("ea", None) == "" or "ea" not in info["fonts"].get(k, {})
        for k in ("major", "minor")
    )
    return info


def _extract_clr_map(root: ET.Element, parent_clr_map: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    base = dict(parent_clr_map or DEFAULT_CLR_MAP)
    cm = root.find(qn("p", "clrMap"))
    if cm is not None:
        for k in DEFAULT_CLR_MAP:
            if k in cm.attrib:
                base[k] = cm.attrib[k]
    ovr = root.find(qn("p", "clrMapOvr"))
    if ovr is not None:
        ov_map = ovr.find(qn("a", "overrideClrMapping"))
        if ov_map is not None:
            for k in DEFAULT_CLR_MAP:
                if k in ov_map.attrib:
                    base[k] = ov_map.attrib[k]
    return base


def _extract_effective_bg(
    root: ET.Element,
    theme_colors: Dict[str, str],
    clr_map: Dict[str, str],
    fallback_bg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve p:cSld/p:bg background color and light/dark polarity."""
    cSld = root.find(qn("p", "cSld"))
    bg = cSld.find(qn("p", "bg")) if cSld is not None else None
    if bg is None:
        if fallback_bg is not None:
            return {**fallback_bg, "bg_source": f"inherited:{fallback_bg.get('bg_source', 'master')}"}
        bg_hex = theme_colors.get(clr_map.get("bg1", "lt1")) or "#FFFFFF"
        return {"bg_hex": bg_hex, "bg_source": "theme_bg1", "polarity": "dark" if is_dark_color(bg_hex) else "light"}
    bgPr = bg.find(qn("p", "bgPr"))
    if bgPr is not None:
        sf = bgPr.find(qn("a", "solidFill"))
        if sf is not None:
            hx = resolve_ooxml_color(sf, theme_colors, clr_map)
            if hx:
                return {"bg_hex": hx, "bg_source": "solid", "polarity": "dark" if is_dark_color(hx) else "light"}
        gf = bgPr.find(qn("a", "gradFill"))
        if gf is not None:
            stops = []
            for gs in gf.findall(".//" + qn("a", "gs")):
                c = resolve_ooxml_color(gs, theme_colors, clr_map)
                if c:
                    stops.append(hex_to_rgb(c))
            if stops:
                avg_r = sum(x[0] for x in stops) / len(stops)
                avg_g = sum(x[1] for x in stops) / len(stops)
                avg_b = sum(x[2] for x in stops) / len(stops)
                hx = "#" + rgb_to_hex(avg_r, avg_g, avg_b)
                return {"bg_hex": hx, "bg_source": "gradient", "polarity": "dark" if is_dark_color(hx) else "light"}
        if bgPr.find(qn("a", "blipFill")) is not None:
            # Image background: use clrMap bg1 polarity hint when inverted, never fabricate RGB
            bg1_hx = theme_colors.get(clr_map.get("bg1", "lt1")) or "#FFFFFF"
            return {"bg_hex": bg1_hx, "bg_source": "image", "polarity": "dark" if is_dark_color(bg1_hx) else "light"}
    bgRef = bg.find(qn("p", "bgRef"))
    if bgRef is not None:
        hx = resolve_ooxml_color(bgRef, theme_colors, clr_map)
        if hx:
            return {"bg_hex": hx, "bg_source": "bgRef", "polarity": "dark" if is_dark_color(hx) else "light"}
    if fallback_bg is not None:
        return {**fallback_bg, "bg_source": f"inherited:{fallback_bg.get('bg_source', 'master')}"}
    bg_hex = theme_colors.get(clr_map.get("bg1", "lt1")) or "#FFFFFF"
    return {"bg_hex": bg_hex, "bg_source": "theme_bg1", "polarity": "dark" if is_dark_color(bg_hex) else "light"}


def _extract_lvl1_text_style(elem: Optional[ET.Element]) -> Tuple[Optional[float], Optional[str]]:
    """Extract default level-1 font size (pt) and alignment from a txBody or master txStyles entry."""
    if elem is None:
        return None, None
    candidates: List[ET.Element] = []
    lst = elem.find(qn("a", "lstStyle"))
    if lst is not None:
        for tag in ("lvl1pPr", "defPPr"):
            ppr = lst.find(qn("a", tag))
            if ppr is not None:
                candidates.append(ppr)
    for tag in ("lvl1pPr", "defPPr"):
        ppr = elem.find(qn("a", tag))
        if ppr is not None:
            candidates.append(ppr)
    first_p = elem.find(qn("a", "p"))
    if first_p is not None:
        ppr = first_p.find(qn("a", "pPr"))
        if ppr is not None:
            candidates.append(ppr)
    sz_pt: Optional[float] = None
    algn: Optional[str] = None
    for ppr in candidates:
        if algn is None and ppr.attrib.get("algn"):
            algn = ppr.attrib.get("algn")
        def_rpr = ppr.find(qn("a", "defRPr"))
        if sz_pt is None and def_rpr is not None and def_rpr.attrib.get("sz", "").isdigit():
            sz_pt = round(int(def_rpr.attrib["sz"]) / 100.0, 2)
    if sz_pt is None and first_p is not None:
        r = first_p.find(qn("a", "r"))
        rpr = r.find(qn("a", "rPr")) if r is not None else None
        if rpr is not None and rpr.attrib.get("sz", "").isdigit():
            sz_pt = round(int(rpr.attrib["sz"]) / 100.0, 2)
    return sz_pt, algn


def _extract_master_tx_styles(m_root: ET.Element) -> Dict[str, Tuple[Optional[float], Optional[str]]]:
    tx_styles = m_root.find(qn("p", "txStyles"))
    if tx_styles is None:
        return {}
    return {
        "title": _extract_lvl1_text_style(tx_styles.find(qn("p", "titleStyle"))),
        "body": _extract_lvl1_text_style(tx_styles.find(qn("p", "bodyStyle"))),
        "other": _extract_lvl1_text_style(tx_styles.find(qn("p", "otherStyle"))),
    }


def _extract_placeholders_from_spTree(
    root: ET.Element,
    master_ph_map: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
    master_tx_styles: Optional[Dict[str, Tuple[Optional[float], Optional[str]]]] = None,
    theme_colors: Optional[Dict[str, str]] = None,
    clr_map: Optional[Dict[str, str]] = None,
    slide_cx: int = 12192000,
    slide_cy: int = 6858000,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Extract placeholder descriptors (with inherited master geometry & font size) and decorative shapes."""
    cSld = root.find(qn("p", "cSld"))
    if cSld is None:
        return [], []
    spTree = cSld.find(qn("p", "spTree"))
    if spTree is None:
        return [], []

    placeholders: List[Dict[str, Any]] = []
    decor_shapes: List[Dict[str, Any]] = []
    tcols = theme_colors or {}
    cmap = clr_map or DEFAULT_CLR_MAP

    for sp, bbox in iter_spTree_shapes_with_xfrm(spTree):
        local_tag = sp.tag.split("}")[-1]
        if local_tag not in ("sp", "pic", "graphicFrame", "cxnSp"):
            continue
        nv_tag = {
            "sp": "nvSpPr",
            "pic": "nvPicPr",
            "graphicFrame": "nvGraphicFramePr",
            "cxnSp": "nvCxnSpPr",
        }[local_tag]
        nv = sp.find(qn("p", nv_tag))
        cNvPr = nv.find(qn("p", "cNvPr")) if nv is not None else None
        sname = cNvPr.attrib.get("name", "") if cNvPr is not None else ""
        nvPr = nv.find(qn("p", "nvPr")) if nv is not None else None
        ph = nvPr.find(qn("p", "ph")) if nvPr is not None else None
        if ph is None:
            spPr = sp.find(qn("p", "spPr"))
            sf = spPr.find(qn("a", "solidFill")) if spPr is not None else None
            fill_hex = resolve_ooxml_color(sf, tcols, cmap) if sf is not None else None
            alpha = get_color_alpha(sf) if sf is not None else 1.0
            has_no_fill = spPr is not None and spPr.find(qn("a", "noFill")) is not None
            # Record non-placeholder shapes/images with positive bounds
            if bbox and bbox.get("cx", 0) > 0 and bbox.get("cy", 0) > 0:
                has_text = bool(_extract_text_from_txBody(sp.find(qn("p", "txBody"))))
                is_img = local_tag == "pic"
                if is_img or not has_no_fill or has_text:
                    decor_shapes.append(
                        {
                            "name": sname,
                            "shape_tag": local_tag,
                            "bbox": bbox,
                            "bbox_in": {k: emu_to_in(v) for k, v in bbox.items()},
                            "is_image": is_img,
                            "is_full_bleed": is_full_bleed_shape(bbox, slide_cx, slide_cy),
                            "fill_hex": fill_hex,
                            "alpha": round(alpha, 3),
                        }
                    )
            continue

        raw_type = ph.attrib.get("type")
        raw_idx = ph.attrib.get("idx")
        norm_type = raw_type if raw_type else "obj"
        inherited_from_master = False

        own_sz_pt, own_algn = _extract_lvl1_text_style(sp.find(qn("p", "txBody")))
        cand = None
        if master_ph_map:
            cand = master_ph_map.get((norm_type, raw_idx or ""))
            if cand is None:
                fallback_types = {
                    "ctrTitle": ["title"],
                    "subTitle": ["body"],
                    "obj": ["body"],
                    "pic": ["body"],
                    "tbl": ["body"],
                    "chart": ["body"],
                }.get(norm_type, [])
                for ft in [norm_type] + fallback_types:
                    for (mt, _mi), mval in master_ph_map.items():
                        if mt == ft and mval.get("bbox"):
                            cand = mval
                            break
                    if cand:
                        break

        if bbox is None and cand and cand.get("bbox"):
            bbox = dict(cand["bbox"])
            inherited_from_master = True

        inh_sz_pt = own_sz_pt
        inh_algn = own_algn
        if cand:
            if inh_sz_pt is None:
                inh_sz_pt = cand.get("inherited_font_pt")
            if inh_algn is None:
                inh_algn = cand.get("inherited_align")
        if master_tx_styles and (inh_sz_pt is None or inh_algn is None):
            style_key = (
                "title"
                if norm_type in ("title", "ctrTitle")
                else ("body" if norm_type in ("body", "subTitle", "obj") else "other")
            )
            ms_sz, ms_algn = master_tx_styles.get(style_key, (None, None))
            if inh_sz_pt is None:
                inh_sz_pt = ms_sz
            if inh_algn is None:
                inh_algn = ms_algn

        placeholders.append(
            {
                "shape_tag": local_tag,
                "name": sname,
                "raw_type": raw_type,
                "type": norm_type,
                "idx": raw_idx,
                "bbox": bbox,
                "bbox_in": (
                    {k: emu_to_in(v) for k, v in bbox.items()} if bbox else None
                ),
                "bbox_inherited_from_master": inherited_from_master,
                "inherited_font_pt": inh_sz_pt,
                "inherited_align": inh_algn,
            }
        )
    return placeholders, decor_shapes


def _classify_layout_role(layout_name: str, layout_type: str, placeholders: List[Dict[str, Any]]) -> str:
    """Classify a slideLayout into a canonical academic presentation role."""
    types = [p["type"] for p in placeholders]
    content_phs = [p for p in placeholders if p["type"] in ("body", "obj", "tbl", "chart")]
    pic_phs = [p for p in placeholders if p["type"] == "pic"]
    has_title = any(t in ("title", "ctrTitle") for t in types)
    has_subtitle = "subTitle" in types
    name_l = (layout_name or "").lower()
    lt_l = (layout_type or "").lower()

    if lt_l == "title" or "ctrTitle" in types or (has_title and has_subtitle and not content_phs and not pic_phs):
        return "title_cover"
    if lt_l == "sechdr" or "section" in name_l or "章节" in name_l or "过渡" in name_l:
        return "section_header"
    if pic_phs and (content_phs or has_title):
        return "figure_focus"
    if lt_l in ("twoobj", "twotxtwotx", "txandtwoobj") or len(content_phs) >= 2:
        return "two_column"
    if "figure" in name_l or "picture" in name_l or "chart" in name_l or "图表" in name_l or "图文" in name_l:
        return "figure_focus"
    if lt_l == "objtx" or "two" in name_l or "dual" in name_l or "双栏" in name_l or "对比" in name_l:
        return "two_column"
    if has_title and len(content_phs) == 1:
        return "title_and_content"
    if lt_l == "titleonly" or (has_title and not content_phs and not pic_phs and not has_subtitle):
        return "title_only"
    if lt_l == "blank" or (not has_title and not content_phs and not pic_phs):
        return "blank"
    return "custom"


def _check_system_fonts(requested_fonts: List[str]) -> Dict[str, Any]:
    """Use fc-list if installed to audit font availability; report honestly if unavailable."""
    fc_list = shutil.which("fc-list")
    if not fc_list:
        return {
            "tool": None,
            "checked": False,
            "note": "fc-list not found in environment; font availability unverified locally",
            "requested_fonts": sorted(set(requested_fonts)),
            "available": [],
            "missing": [],
        }
    try:
        proc = subprocess.run([fc_list, ":", "family"], capture_output=True, text=True, timeout=10)
        installed_raw = set()
        for line in proc.stdout.splitlines():
            for fam in line.split(","):
                fam_c = fam.strip().lower()
                if fam_c:
                    installed_raw.add(fam_c)
        avail = []
        missing = []
        for f in sorted(set(requested_fonts)):
            if f.lower() in installed_raw:
                avail.append(f)
            else:
                missing.append(f)
        return {
            "tool": fc_list,
            "checked": True,
            "requested_fonts": sorted(set(requested_fonts)),
            "available": avail,
            "missing": missing,
        }
    except Exception as exc:
        return {
            "tool": fc_list,
            "checked": False,
            "note": f"fc-list failed: {exc}",
            "requested_fonts": sorted(set(requested_fonts)),
            "available": [],
            "missing": [],
        }


def _extract_text_from_txBody(txBody: Optional[ET.Element]) -> List[str]:
    if txBody is None:
        return []
    paras: List[str] = []
    for p in txBody.findall(qn("a", "p")):
        parts: List[str] = []
        for child in p:
            if child.tag == qn("a", "r"):
                t = child.find(qn("a", "t"))
                if t is not None and t.text:
                    parts.append(t.text)
            elif child.tag == qn("a", "br"):
                parts.append("\n")
            elif child.tag == qn("a", "fld"):
                t = child.find(qn("a", "t"))
                if t is not None and t.text:
                    parts.append(t.text)
        txt = "".join(parts).strip()
        if txt:
            paras.append(txt)
    return paras


def _extract_existing_slides(
    zf: zipfile.ZipFile,
    pres_root: ET.Element,
    pres_rels: Dict[str, Dict[str, str]],
    extract_media_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    slides_out: List[Dict[str, Any]] = []
    sldIdLst = pres_root.find(qn("p", "sldIdLst"))
    if sldIdLst is None:
        return slides_out

    if extract_media_dir is not None:
        extract_media_dir.mkdir(parents=True, exist_ok=True)

    for idx, sldId in enumerate(sldIdLst.findall(qn("p", "sldId")), start=1):
        rid = sldId.attrib.get(qn("r", "id"), "")
        rel = pres_rels.get(rid)
        if not rel:
            continue
        slide_part = resolve_target("ppt/presentation.xml", rel["target"])
        sroot = _read_xml(zf, slide_part)
        if sroot is None:
            continue
        srels = _read_rels(zf, slide_part)
        srels_by_id = {r["id"]: r for r in srels}

        layout_part = None
        notes_part = None
        for r in srels:
            if r["type"] == REL_TYPES["slideLayout"]:
                layout_part = resolve_target(slide_part, r["target"])
            elif r["type"] == REL_TYPES["notesSlide"]:
                notes_part = resolve_target(slide_part, r["target"])

        title_texts: List[str] = []
        body_texts: List[str] = []
        other_texts: List[str] = []
        tables: List[List[List[str]]] = []
        charts: List[Dict[str, Any]] = []
        images: List[Dict[str, Any]] = []
        equations: List[str] = []
        smartart_texts: List[str] = []
        connector_count = 0
        fonts_used: List[str] = []

        # Collect explicit fonts on runs
        for rPr in sroot.iter(qn("a", "rPr")):
            for tag in ("latin", "ea", "cs"):
                fe = rPr.find(qn("a", tag))
                if fe is not None and fe.attrib.get("typeface"):
                    fonts_used.append(fe.attrib["typeface"])

        # Collect OMML equations (m:oMath)
        for om in sroot.iter(qn("m", "oMath")):
            eq_txt = "".join(t.text or "" for t in om.iter(qn("m", "t"))).strip()
            if eq_txt:
                equations.append(eq_txt)

        # Collect SmartArt text if slide references a diagram data part
        for r in srels:
            if "diagramData" in r.get("type", "") and r.get("target_mode") != "External":
                dpart = resolve_target(slide_part, r["target"])
                droot = _read_xml(zf, dpart)
                if droot is not None:
                    dtxts = [t.text.strip() for t in droot.iter(qn("a", "t")) if t.text and t.text.strip()]
                    if dtxts:
                        smartart_texts.extend(dtxts)

        cSld = sroot.find(qn("p", "cSld"))
        spTree = cSld.find(qn("p", "spTree")) if cSld is not None else None
        if spTree is not None:
            for elem, abs_bbox in iter_spTree_shapes_with_xfrm(spTree):
                ltag = elem.tag.split("}")[-1]
                if ltag == "cxnSp":
                    connector_count += 1
                    continue
                if ltag == "sp":
                    nv = elem.find(qn("p", "nvSpPr"))
                    nvPr = nv.find(qn("p", "nvPr")) if nv is not None else None
                    ph = nvPr.find(qn("p", "ph")) if nvPr is not None else None
                    ph_type = ph.attrib.get("type", "obj") if ph is not None else None
                    paras = _extract_text_from_txBody(elem.find(qn("p", "txBody")))
                    if not paras:
                        continue
                    if ph_type in ("title", "ctrTitle"):
                        title_texts.extend(paras)
                    elif ph_type in ("body", "obj", "subTitle"):
                        body_texts.extend(paras)
                    elif ph_type in ("ftr", "sldNum", "dt"):
                        continue
                    else:
                        other_texts.extend(paras)
                elif ltag == "pic":
                    blipFill = elem.find(qn("p", "blipFill"))
                    blip = blipFill.find(qn("a", "blip")) if blipFill is not None else None
                    embed_rid = blip.attrib.get(qn("r", "embed"), "") if blip is not None else ""
                    src_rect = blipFill.find(qn("a", "srcRect")) if blipFill is not None else None
                    spPr_pic = elem.find(qn("p", "spPr"))
                    xf_pic = spPr_pic.find(qn("a", "xfrm")) if spPr_pic is not None else None
                    rel_img = srels_by_id.get(embed_rid)
                    if rel_img:
                        media_part = resolve_target(slide_part, rel_img["target"])
                        img_info: Dict[str, Any] = {
                            "media_part": media_part,
                            "bbox": abs_bbox,
                        }
                        if src_rect is not None and src_rect.attrib:
                            img_info["crop"] = {
                                k: round(int(v) / 100000.0, 4)
                                for k, v in src_rect.attrib.items()
                                if v.lstrip("-").isdigit()
                            }
                        if xf_pic is not None:
                            if xf_pic.attrib.get("rot"):
                                img_info["rot_deg"] = round(int(xf_pic.attrib["rot"]) / 60000.0, 2)
                            if xf_pic.attrib.get("flipH") == "1":
                                img_info["flip_h"] = True
                            if xf_pic.attrib.get("flipV") == "1":
                                img_info["flip_v"] = True
                        if media_part in zf.namelist():
                            raw_img = zf.read(media_part)
                            img_info["inspection"] = inspect_image_bytes(raw_img, media_part)
                            if extract_media_dir is not None:
                                out_name = f"slide{idx:02d}_{posixpath.basename(media_part)}"
                                out_path = extract_media_dir / out_name
                                out_path.write_bytes(raw_img)
                                img_info["extracted_path"] = str(out_path)
                        images.append(img_info)
                elif ltag == "graphicFrame":
                    tbl = elem.find(".//" + qn("a", "tbl"))
                    if tbl is not None:
                        rows: List[List[str]] = []
                        for tr in tbl.findall(qn("a", "tr")):
                            row: List[str] = []
                            for tc in tr.findall(qn("a", "tc")):
                                row.append(" ".join(_extract_text_from_txBody(tc.find(qn("a", "txBody")))))
                            rows.append(row)
                        if rows:
                            tables.append(rows)
                    ch = elem.find(".//" + qn("c", "chart"))
                    is_chart_ex = False
                    if ch is None:
                        ch = elem.find(".//" + qn("cx", "chart"))
                        is_chart_ex = ch is not None
                    if ch is not None:
                        crid = ch.attrib.get(qn("r", "id"), "")
                        rel_ch = srels_by_id.get(crid)
                        if rel_ch:
                            chart_part = resolve_target(slide_part, rel_ch["target"])
                            nvg = elem.find(qn("p", "nvGraphicFramePr"))
                            cnv = nvg.find(qn("p", "cNvPr")) if nvg is not None else None
                            cname = cnv.attrib.get("name", "") if cnv is not None else ""
                            c_rels = _read_rels(zf, chart_part)
                            rel_parts = []
                            for cr in c_rels:
                                if cr.get("target_mode") == "External":
                                    continue
                                rel_parts.append(
                                    {
                                        "id": cr["id"],
                                        "type": cr["type"],
                                        "part": resolve_target(chart_part, cr["target"]),
                                    }
                                )
                            chart_types: List[str] = []
                            series_count = 0
                            series_names: List[str] = []
                            categories: List[str] = []
                            has_err_bars = False
                            has_trendline = False
                            chart_title = ""
                            croot = _read_xml(zf, chart_part)
                            if croot is not None:
                                ct_el = croot.find(".//" + qn("c", "title"))
                                if ct_el is not None:
                                    chart_title = " ".join(
                                        t.text.strip() for t in ct_el.iter(qn("a", "t")) if t.text and t.text.strip()
                                    )
                                for cel in croot.iter():
                                    ctag = cel.tag.split("}")[-1]
                                    if (ctag.endswith("Chart") or (is_chart_ex and ctag == "series")) and ctag not in chart_types:
                                        if ctag != "series":
                                            chart_types.append(ctag)
                                    if ctag == "errBars":
                                        has_err_bars = True
                                    elif ctag == "trendline":
                                        has_trendline = True
                                    elif ctag == "ser" or (is_chart_ex and ctag == "series"):
                                        series_count += 1
                                        tx = cel.find(qn("c", "tx"))
                                        if tx is not None:
                                            vs = [v.text.strip() for v in tx.iter(qn("c", "v")) if v.text and v.text.strip()]
                                            if vs:
                                                series_names.append(vs[0])
                                        if not categories:
                                            cat = cel.find(qn("c", "cat"))
                                            if cat is not None:
                                                categories = [
                                                    v.text.strip() for v in cat.iter(qn("c", "v")) if v.text and v.text.strip()
                                                ][:30]
                                if is_chart_ex and not chart_types:
                                    chart_types.append("chartEx")
                            charts.append(
                                {
                                    "chart_index": len(charts),
                                    "name": cname,
                                    "chart_part": chart_part,
                                    "is_chart_ex": is_chart_ex,
                                    "title": chart_title,
                                    "bbox": abs_bbox,
                                    "chart_types": chart_types,
                                    "series_count": series_count,
                                    "series_names": series_names,
                                    "categories": categories,
                                    "has_error_bars": has_err_bars,
                                    "has_trendline": has_trendline,
                                    "related_parts": rel_parts,
                                }
                            )

        notes_text: List[str] = []
        if notes_part:
            nroot = _read_xml(zf, notes_part)
            if nroot is not None:
                for sp in nroot.iter(qn("p", "sp")):
                    nv = sp.find(qn("p", "nvSpPr"))
                    nvPr = nv.find(qn("p", "nvPr")) if nv is not None else None
                    ph = nvPr.find(qn("p", "ph")) if nvPr is not None else None
                    if ph is not None and ph.attrib.get("type") == "body":
                        notes_text.extend(_extract_text_from_txBody(sp.find(qn("p", "txBody"))))

        slides_out.append(
            {
                "slide_index": idx,
                "part": slide_part,
                "layout_part": layout_part,
                "title": " ".join(title_texts),
                "body": body_texts,
                "other_text": other_texts,
                "tables": tables,
                "charts": charts,
                "images": images,
                "equations": equations,
                "smartart_text": smartart_texts,
                "connector_count": connector_count,
                "notes": "\n".join(notes_text),
                "explicit_fonts": sorted(set(fonts_used)),
            }
        )
    return slides_out


def inspect_pptx(pptx_path: Path, extract_deck_dir: Optional[Path] = None) -> Dict[str, Any]:
    if not pptx_path.exists():
        raise FileNotFoundError(f"PPTX not found: {pptx_path}")

    with zipfile.ZipFile(pptx_path, "r") as zf:
        pres_root = _read_xml(zf, "ppt/presentation.xml")
        if pres_root is None:
            raise ValueError("Missing ppt/presentation.xml — not a valid PPTX")

        sldSz = pres_root.find(qn("p", "sldSz"))
        slide_cx = int(sldSz.attrib.get("cx", 12192000)) if sldSz is not None else 12192000
        slide_cy = int(sldSz.attrib.get("cy", 6858000)) if sldSz is not None else 6858000
        aspect = round(slide_cx / float(slide_cy), 4)
        aspect_label = "16:9" if abs(aspect - 16 / 9) < 0.05 else ("4:3" if abs(aspect - 4 / 3) < 0.05 else f"{aspect}:1")

        pres_rels_list = _read_rels(zf, "ppt/presentation.xml")
        pres_rels = {r["id"]: r for r in pres_rels_list}

        masters: List[Dict[str, Any]] = []
        all_layouts: List[Dict[str, Any]] = []
        requested_fonts: List[str] = []

        sldMasterIdLst = pres_root.find(qn("p", "sldMasterIdLst"))
        master_ids = sldMasterIdLst.findall(qn("p", "sldMasterId")) if sldMasterIdLst is not None else []

        # Detect .potx template main content type, custom shows, and sections
        is_potx = pptx_path.suffix.lower() == ".potx"
        if "[Content_Types].xml" in zf.namelist():
            ct_xml = _read_xml(zf, "[Content_Types].xml")
            if ct_xml is not None:
                for el in ct_xml:
                    if el.tag.endswith("Override") and el.attrib.get("PartName") == "/ppt/presentation.xml":
                        if el.attrib.get("ContentType") == POTX_MAIN_CT:
                            is_potx = True
        has_custom_shows = pres_root.find(qn("p", "custShowLst")) is not None
        has_sections = any(el.tag.endswith("sectionLst") for el in pres_root.iter())
        has_table_styles = "ppt/tableStyles.xml" in zf.namelist()

        for m_idx, mid in enumerate(master_ids, start=1):
            m_rid = mid.attrib.get(qn("r", "id"), "")
            m_rel = pres_rels.get(m_rid)
            if not m_rel:
                continue
            master_part = resolve_target("ppt/presentation.xml", m_rel["target"])
            m_root = _read_xml(zf, master_part)
            if m_root is None:
                continue
            m_raw = zf.read(master_part)
            m_rels = _read_rels(zf, master_part)
            m_rels_by_id = {r["id"]: r for r in m_rels}

            # Theme linked from master
            theme_info: Dict[str, Any] = {"present": False}
            for r in m_rels:
                if r["type"] == REL_TYPES["theme"]:
                    tpart = resolve_target(master_part, r["target"])
                    theme_info = _extract_theme_info(zf, tpart)
                    for kind in ("major", "minor"):
                        for _sc, fname in theme_info.get("fonts", {}).get(kind, {}).items():
                            if fname and not fname.startswith("+"):
                                requested_fonts.append(fname)
                    break

            theme_colors = theme_info.get("colors", {})
            master_clr_map = _extract_clr_map(m_root)
            master_bg = _extract_effective_bg(m_root, theme_colors, master_clr_map)

            master_tx_styles = _extract_master_tx_styles(m_root)
            master_phs, master_decor = _extract_placeholders_from_spTree(
                m_root,
                master_tx_styles=master_tx_styles,
                theme_colors=theme_colors,
                clr_map=master_clr_map,
                slide_cx=slide_cx,
                slide_cy=slide_cy,
            )
            master_ph_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for p in master_phs:
                master_ph_map[(p["type"], p["idx"] or "")] = p

            # Layouts linked from master
            layout_entries: List[Dict[str, Any]] = []
            sldLayoutIdLst = m_root.find(qn("p", "sldLayoutIdLst"))
            layout_id_elems = sldLayoutIdLst.findall(qn("p", "sldLayoutId")) if sldLayoutIdLst is not None else []
            for l_idx, lid in enumerate(layout_id_elems, start=1):
                l_rid = lid.attrib.get(qn("r", "id"), "")
                l_rel = m_rels_by_id.get(l_rid)
                if not l_rel:
                    continue
                l_part = resolve_target(master_part, l_rel["target"])
                l_root = _read_xml(zf, l_part)
                if l_root is None:
                    continue
                cSld = l_root.find(qn("p", "cSld"))
                l_name = cSld.attrib.get("name", "") if cSld is not None else ""
                l_type = l_root.attrib.get("type", "")
                show_master_sp = l_root.attrib.get("showMasterSp", "1") != "0"
                l_clr_map = _extract_clr_map(l_root, parent_clr_map=master_clr_map)
                l_bg = _extract_effective_bg(l_root, theme_colors, l_clr_map, fallback_bg=master_bg)
                l_phs, l_decor = _extract_placeholders_from_spTree(
                    l_root,
                    master_ph_map=master_ph_map,
                    master_tx_styles=master_tx_styles,
                    theme_colors=theme_colors,
                    clr_map=l_clr_map,
                    slide_cx=slide_cx,
                    slide_cy=slide_cy,
                )
                combined_decor = (master_decor if show_master_sp else []) + l_decor
                title_cand = next((p.get("bbox") for p in l_phs if p["type"] in ("title", "ctrTitle") and p.get("bbox")), None)
                safe_info = compute_effective_safe_box(slide_cx, slide_cy, title_cand, combined_decor)
                safe_box = {k: safe_info[k] for k in ("x", "y", "cx", "cy")}
                role = _classify_layout_role(l_name, l_type, l_phs)
                l_entry = {
                    "layout_index": len(all_layouts) + 1,
                    "part": l_part,
                    "master_part": master_part,
                    "name": l_name,
                    "ooxml_type": l_type,
                    "inferred_role": role,
                    "show_master_sp": show_master_sp,
                    "clr_map": l_clr_map,
                    "effective_bg": l_bg,
                    "polarity": l_bg["polarity"],
                    "placeholders": l_phs,
                    "decorative_shape_count": len(l_decor),
                    "decor_zones": combined_decor,
                    "safe_content_box": safe_box,
                    "safe_content_box_in": {k: emu_to_in(v) for k, v in safe_box.items()},
                    "avoided_decor": safe_info["avoided_decor"],
                    "footer_band": safe_info["footer_band"],
                    "sha256": sha256_bytes(zf.read(l_part)),
                }
                layout_entries.append(l_entry)
                all_layouts.append(l_entry)

            masters.append(
                {
                    "master_index": m_idx,
                    "part": master_part,
                    "sha256": sha256_bytes(m_raw),
                    "theme": theme_info,
                    "clr_map": master_clr_map,
                    "effective_bg": master_bg,
                    "polarity": master_bg["polarity"],
                    "master_placeholders": master_phs,
                    "decorative_shape_count": len(master_decor),
                    "decor_zones": master_decor,
                    "layout_count": len(layout_entries),
                }
            )

        extract_media_dir = (extract_deck_dir / "media") if extract_deck_dir else None
        existing_slides = _extract_existing_slides(zf, pres_root, pres_rels, extract_media_dir=extract_media_dir)
        for s in existing_slides:
            requested_fonts.extend(s.get("explicit_fonts", []))

        role_coverage: Dict[str, List[str]] = {}
        for lay in all_layouts:
            role_coverage.setdefault(lay["inferred_role"], []).append(lay["part"])

        profile: Dict[str, Any] = {
            "source_pptx": str(pptx_path),
            "source_sha256": sha256_file(pptx_path),
            "is_potx": is_potx,
            "has_custom_shows": has_custom_shows,
            "has_sections": has_sections,
            "has_table_styles": has_table_styles,
            "slide_size": {
                "cx_emu": slide_cx,
                "cy_emu": slide_cy,
                "width_in": emu_to_in(slide_cx),
                "height_in": emu_to_in(slide_cy),
                "aspect_ratio": aspect,
                "aspect_label": aspect_label,
            },
            "master_count": len(masters),
            "layout_count": len(all_layouts),
            "existing_slide_count": len(existing_slides),
            "role_coverage": role_coverage,
            "masters": masters,
            "layouts": all_layouts,
            "font_audit": _check_system_fonts(requested_fonts),
            "existing_slides": existing_slides,
        }

        if extract_deck_dir is not None:
            extract_deck_dir.mkdir(parents=True, exist_ok=True)
            (extract_deck_dir / "starting_deck_extract.json").write_text(
                json.dumps(
                    {
                        "source_pptx": str(pptx_path),
                        "slide_count": len(existing_slides),
                        "slides": existing_slides,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

        return profile


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect PPTX template masters, layouts, placeholders, theme, and optional starting slides.")
    parser.add_argument("--pptx", required=True, help="Path to template or starting deck .pptx")
    parser.add_argument("--out", required=False, help="Output JSON profile path (prints to stdout if omitted)")
    parser.add_argument(
        "--extract-deck-dir",
        required=False,
        help="Optional directory to extract existing slides text/notes/media from a starting deck",
    )
    args = parser.parse_args()

    profile = inspect_pptx(
        Path(args.pptx),
        extract_deck_dir=Path(args.extract_deck_dir) if args.extract_deck_dir else None,
    )
    text = json.dumps(profile, ensure_ascii=False, indent=2)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8")
        print(f"[inspect_template] Wrote profile to {out_p} (masters={profile['master_count']}, layouts={profile['layout_count']}, existing_slides={profile['existing_slide_count']})")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
