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
    EMU_PER_INCH,
    REL_TYPES,
    emu_to_in,
    extract_xfrm,
    inspect_image_bytes,
    iter_spTree_shapes,
    parse_rels_bytes,
    qn,
    rels_path_for,
    resolve_target,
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
                if se is not None and se.attrib.get("typeface"):
                    info["fonts"][kind][script] = se.attrib["typeface"]
    return info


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
) -> Tuple[List[Dict[str, Any]], int]:
    """Extract placeholder descriptors (with inherited master geometry & font size) and decorative shape count."""
    cSld = root.find(qn("p", "cSld"))
    if cSld is None:
        return [], 0
    spTree = cSld.find(qn("p", "spTree"))
    if spTree is None:
        return [], 0

    placeholders: List[Dict[str, Any]] = []
    decorative_count = 0

    for sp in spTree:
        local_tag = sp.tag.split("}")[-1]
        if local_tag not in ("sp", "pic", "graphicFrame"):
            continue
        nv_tag = {"sp": "nvSpPr", "pic": "nvPicPr", "graphicFrame": "nvGraphicFramePr"}[local_tag]
        nv = sp.find(qn("p", nv_tag))
        if nv is None:
            decorative_count += 1
            continue
        cNvPr = nv.find(qn("p", "cNvPr"))
        nvPr = nv.find(qn("p", "nvPr"))
        ph = nvPr.find(qn("p", "ph")) if nvPr is not None else None
        if ph is None:
            decorative_count += 1
            continue

        raw_type = ph.attrib.get("type")
        raw_idx = ph.attrib.get("idx")
        norm_type = raw_type if raw_type else "obj"
        bbox = extract_xfrm(sp)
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
                "name": cNvPr.attrib.get("name", "") if cNvPr is not None else "",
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
    return placeholders, decorative_count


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
        fonts_used: List[str] = []

        # Collect explicit fonts on runs
        for rPr in sroot.iter(qn("a", "rPr")):
            for tag in ("latin", "ea", "cs"):
                fe = rPr.find(qn("a", tag))
                if fe is not None and fe.attrib.get("typeface"):
                    fonts_used.append(fe.attrib["typeface"])

        cSld = sroot.find(qn("p", "cSld"))
        spTree = cSld.find(qn("p", "spTree")) if cSld is not None else None
        if spTree is not None:
            for elem in iter_spTree_shapes(spTree):
                ltag = elem.tag.split("}")[-1]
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
                    rel_img = srels_by_id.get(embed_rid)
                    if rel_img:
                        media_part = resolve_target(slide_part, rel_img["target"])
                        img_info: Dict[str, Any] = {
                            "media_part": media_part,
                            "bbox": extract_xfrm(elem),
                        }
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
                            croot = _read_xml(zf, chart_part)
                            if croot is not None:
                                for cel in croot.iter():
                                    ctag = cel.tag.split("}")[-1]
                                    if ctag.endswith("Chart") and ctag not in chart_types:
                                        chart_types.append(ctag)
                                    elif ctag == "ser":
                                        series_count += 1
                            charts.append(
                                {
                                    "chart_index": len(charts),
                                    "name": cname,
                                    "chart_part": chart_part,
                                    "bbox": extract_xfrm(elem),
                                    "chart_types": chart_types,
                                    "series_count": series_count,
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

            master_tx_styles = _extract_master_tx_styles(m_root)
            master_phs, master_deco = _extract_placeholders_from_spTree(m_root, master_tx_styles=master_tx_styles)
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
                l_phs, l_deco = _extract_placeholders_from_spTree(
                    l_root, master_ph_map=master_ph_map, master_tx_styles=master_tx_styles
                )
                role = _classify_layout_role(l_name, l_type, l_phs)
                l_entry = {
                    "layout_index": len(all_layouts) + 1,
                    "part": l_part,
                    "master_part": master_part,
                    "name": l_name,
                    "ooxml_type": l_type,
                    "inferred_role": role,
                    "placeholders": l_phs,
                    "decorative_shape_count": l_deco,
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
                    "master_placeholders": master_phs,
                    "decorative_shape_count": master_deco,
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
