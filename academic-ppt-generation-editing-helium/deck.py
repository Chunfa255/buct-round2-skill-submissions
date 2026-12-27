"""Evidence-bound academic PowerPoint generation, local editing, cross-template
adaptation, lossless native OOXML object preservation (charts + style/color/xlsx,
cropped/rotated pictures, merged tables, OMML equations, lines/groups),
declarative native chart & table creation, slide-by-slide semantic diffing,
layout/WCAG-contrast/font/axis/pacing/notes-echo auditing, PDF text/table/figure
extraction, rollback, and dynamic output_contract finalization.

All relative paths inside a plan.json are resolved relative to the plan file.
"""
import argparse
import difflib
import hashlib
import io
import zipfile
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import unicodedata
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData, XyChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.opc.package import Part
from pptx.opc.packuri import PackURI
from pptx.oxml.ns import qn
from pptx.parts.chart import ChartPart
from pptx.parts.embeddedpackage import EmbeddedXlsxPart
from pptx.shapes.shapetree import SlideShapeFactory
from pptx.util import Inches, Pt

EMU_PER_INCH = 914400
DEFAULT_REVIEW_REMINDER = (
    "Review scientific meaning, figures, template and visual layout before delivery"
)
PROTECTED_PLACEHOLDER_TYPES = (
    PP_PLACEHOLDER.FOOTER,
    PP_PLACEHOLDER.DATE,
    PP_PLACEHOLDER.SLIDE_NUMBER,
    PP_PLACEHOLDER.HEADER,
)
METRIC_COMPATIBLE_SUBS = {
    "calibri": {"carlito", "calibri"},
    "calibri light": {"carlito", "calibri"},
    "cambria": {"caladea", "cambria"},
    "arial": {"liberationsans", "arial", "helveticaneue", "helvetica", "dejavusans"},
    "times new roman": {"liberationserif", "timesnewroman", "times"},
    "courier new": {"liberationmono", "couriernew", "courier"},
    "georgia": {"gelasio", "georgia", "liberationserif"},
    "verdana": {"dejavusans", "liberationsans", "verdana"},
}
COMPLETE_STATUSES = {"ok", "completed", "success", "done"}
AUDIT_FILES = (
    "plan.json",
    "checks.json",
    "fonts.json",
    "diff.json",
    "evidence.json",
    "deck.pptx",
    "deck.pdf",
)
ALLOWED_PAGE_KEYS = {
    "role",
    "claim",
    "sources",
    "layout",
    "slots",
    "notes",
    "picture",
    "pictures",
    "cells",
    "tables",
    "charts",
    "reason",
    "keep",
    "source_slide",
    "preserve_tables",
    "preserve_pictures",
    "preserve_charts",
    "preserve_shapes",
    "preserve_equations",
    "preserve_text_boxes",
    "preserved_table_box",
    "preserved_table_boxes",
    "preserved_picture_box",
    "preserved_picture_boxes",
    "native_boxes",
    "exclude_source_shapes",
    "inherit_text",
    "inherit_notes",
    "allow_unsupported_skip",
    "derived_numbers",
    "equations",
    "uncertainty",
    # populated at build time:
    "preserved_pictures",
    "preserved_native",
    "created_tables",
    "created_charts",
    "sha256",
}

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A14_NS = "http://schemas.microsoft.com/office/drawing/2010/main"
DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
NS_MAP = {"a": A_NS, "c": C_NS, "p": P_NS, "r": R_NS, "m": M_NS, "a14": A14_NS, "dgm": DGM_NS}

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[.'/-][A-Za-z0-9]+)*")
SUBSET_PREFIX_RE = re.compile(r"^[A-Z]{6}\+")
# Number extraction: handle unary minus only in true numeric contexts (NOT hyphenated words like at-most-20-ms).
# Supports thousands separators (1,234.5), scientific notation (1.2e-5), unicode minus, and % / ‰ suffixes.
SUPERSCRIPT_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
SUPERSCRIPT_SEQ_RE = re.compile(r"(10)([⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+)")
SCI_POWER_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[×xX\*]\s*10\^\s*\(?([−+-]?\d+)\)?")
POW10_RE = re.compile(r"(?<![\d×xX\*A-Za-z])10\^\s*\(?([−+-]?\d+)\)?")

NUM_TOKEN_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[{=<>≤≥:;,~≈±+*/×÷\"'“”‘’。、「」『』【】《》—–‐^|]))([−+-]?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?:([eE][+-]?\d+))?([%‰]?)"
    r"|(?:(?<=^)|(?<=[\s(\[{=<>≤≥:;,~≈±+*/×÷\"'“”‘’。、「」『』【】《》—–‐^|]))([−+-]?)\.(\d+)(?:([eE][+-]?\d+))?([%‰]?)"
    r"|(?<=[A-Za-z_-])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?:([eE][+-]?\d+))?([%‰]?)"
)
CAPTION_RE = re.compile(
    r"^(Figure|Fig\.?|Table|Equation|Eq\.?|图|表|式)\s*\(?\d+", re.I
)
CHART_TYPE_MAP = {
    "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "column_clustered": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "column_stacked": XL_CHART_TYPE.COLUMN_STACKED,
    "bar": XL_CHART_TYPE.BAR_CLUSTERED,
    "bar_clustered": XL_CHART_TYPE.BAR_CLUSTERED,
    "bar_stacked": XL_CHART_TYPE.BAR_STACKED,
    "line": XL_CHART_TYPE.LINE_MARKERS,
    "line_plain": XL_CHART_TYPE.LINE,
    "line_markers": XL_CHART_TYPE.LINE_MARKERS,
    "scatter": XL_CHART_TYPE.XY_SCATTER_LINES,
    "xy": XL_CHART_TYPE.XY_SCATTER_LINES,
    "pie": XL_CHART_TYPE.PIE,
}



def _xpath(el, expr: str):
    if el is None:
        return []
    return etree.XPath(expr, namespaces=NS_MAP)(el)

def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf8"))


def save_json(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(p: Path) -> str:
    return sha_bytes(p.read_bytes())


def check(ok, message: str):
    if not ok:
        raise ValueError(message)


def parse_hex_rgb(hex_str: str):
    if not isinstance(hex_str, str):
        return None
    h = hex_str.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) == 6 and re.fullmatch(r"[0-9A-Fa-f]{6}", h):
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return None


def rgb_tuple_to_color(rgb_t):
    return RGBColor(rgb_t[0], rgb_t[1], rgb_t[2])


def relative_luminance(rgb):
    def chan(v):
        x = v / 255.0
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)


def wcag_contrast_ratio(fg_rgb, bg_rgb) -> float:
    l1 = relative_luminance(fg_rgb)
    l2 = relative_luminance(bg_rgb)
    hi, lo = max(l1, l2), min(l1, l2)
    return round((hi + 0.05) / (lo + 0.05), 2)


def _canon_sci_exp(exp_str: str) -> str:
    if not exp_str:
        return ""
    try:
        ev = int(exp_str[1:].replace("\u2212", "-"))
        return f"e{ev}"
    except Exception:
        return exp_str.lower()


def extract_numbers(text: str) -> set:
    """Extract normalized numeric tokens without misreading hyphens in words as minus signs.
    Handles quotes, CJK punctuation, dashes, leading decimals, superscript exponents (10⁻⁵),
    and scientific notation (1.2×10^-5 == 1.2e-5 != 1.2×10^5).
    """
    if not text:
        return set()
    pre = SUPERSCRIPT_SEQ_RE.sub(lambda m: f"{m.group(1)}^{m.group(2).translate(SUPERSCRIPT_TRANS)}", text)
    norm = unicodedata.normalize("NFKC", pre).replace("\u2212", "-")
    tokens = set()

    def _repl_sci(m):
        mant = m.group(1)
        exp = int(m.group(2).replace("\u2212", "-"))
        tokens.add(f"{mant}e{exp}")
        return " "

    def _repl_pow10(m):
        exp = int(m.group(1).replace("\u2212", "-"))
        tokens.add(f"1e{exp}")
        return " "

    norm = SCI_POWER_RE.sub(_repl_sci, norm)
    norm = POW10_RE.sub(_repl_pow10, norm)

    for m in NUM_TOKEN_RE.finditer(norm):
        if m.group(2) is not None:
            sign = "" if (m.group(1) or "") in ("", "+") else "-"
            ip, fp, exp, suf = m.group(2), m.group(3), m.group(4) or "", m.group(5) or ""
        elif m.group(7) is not None:
            sign = "" if (m.group(6) or "") in ("", "+") else "-"
            ip, fp, exp, suf = "0", m.group(7), m.group(8) or "", m.group(9) or ""
        else:
            sign = ""
            ip, fp, exp, suf = m.group(10), m.group(11), m.group(12) or "", m.group(13) or ""
        ip_clean = ip.replace(",", "")
        exp_c = _canon_sci_exp(exp)
        num = f"{sign}{ip_clean}" + (f".{fp}" if fp else "") + exp_c + suf
        if re.fullmatch(r"-?\d+\.0+([%‰]?)", num):
            num = re.sub(r"\.0+", "", num)
        if num in ("-0", "-0.0"):
            num = "0"
        tokens.add(num)
    return tokens


def is_pic(s) -> bool:
    return etree.QName(s._element).localname == "pic"


def shape_omml_texts(s) -> list:
    """Extract plain-text representations of any OMML equations inside a shape."""
    exprs = []
    for om in _xpath(s._element, ".//m:oMath"):
        parts = _xpath(om, ".//m:t/text()")
        txt = "".join(parts).strip()
        if txt:
            exprs.append(txt)
    return exprs


def has_omml(s) -> bool:
    return bool(_xpath(s._element, ".//m:oMath|.//m:oMathPara|.//a14:m"))


def all_layouts(pr: Presentation):
    return [layout for master in pr.slide_masters for layout in master.slide_layouts]


def resolve_layout(pr: Presentation, spec):
    lays = all_layouts(pr)
    if isinstance(spec, int):
        check(0 <= spec < len(lays), f"layout index {spec} out of range (0..{len(lays)-1})")
        return lays[spec]
    if isinstance(spec, str):
        for layout in lays:
            if layout.name == spec:
                return layout
        names = [f"{i}:{l.name}" for i, l in enumerate(lays)]
        raise ValueError(f"layout '{spec}' not found; available: {names}")
    raise ValueError(f"invalid layout spec: {spec!r}")


def shape_key(s) -> str:
    return f"p{s.placeholder_format.idx}" if s.is_placeholder else f"s{s.shape_id}"


def bbox_in(s):
    return [round((v or 0) / EMU_PER_INCH, 3) for v in (s.left, s.top, s.width, s.height)]


def shape_picture_sha(s):
    if is_pic(s):
        try:
            return sha_bytes(s.image.blob)
        except Exception:
            return None
    return None


def picture_crop_info(s):
    if not is_pic(s):
        return None
    try:
        cl = float(s.crop_left or 0.0)
        cr = float(s.crop_right or 0.0)
        ct = float(s.crop_top or 0.0)
        cb = float(s.crop_bottom or 0.0)
        rot = float(s.rotation or 0.0)
        xfrm = _xpath(s._element, ".//a:xfrm")
        flip_h = any(x.get("flipH") in ("1", "true") for x in xfrm)
        flip_v = any(x.get("flipV") in ("1", "true") for x in xfrm)
        return {
            "crop": [round(cl, 4), round(ct, 4), round(cr, 4), round(cb, 4)],
            "rotation": round(rot, 2),
            "flip_h": flip_h,
            "flip_v": flip_v,
        }
    except Exception:
        return None


def table_merge_origins(tbl):
    return [
        [r, c, cell.span_height, cell.span_width]
        for r, row in enumerate(tbl.rows)
        for c, cell in enumerate(row.cells)
        if cell.is_merge_origin
    ]


def _fmt_chart_scalar(val) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    txt = str(val).strip()
    if re.fullmatch(r"[+-]?\d+\.0+", txt):
        return re.sub(r"\.0+", "", txt)
    return txt


def _extract_series_cache_values(ser_el, tag: str) -> list:
    """Read real data values from a chart series child (e.g. xVal, yVal, val, bubbleSize, cat, tx).
    Reads ONLY numeric/string caches and literals inside the series, never automatic axis ticks.
    """
    vals = []
    nodes = _xpath(
        ser_el,
        f"./c:{tag}//c:numCache/c:pt/c:v"
        f"|./c:{tag}//c:numLit/c:pt/c:v"
        f"|./c:{tag}//c:strCache/c:pt/c:v"
        f"|./c:{tag}//c:strLit/c:pt/c:v"
        + (f"|./c:{tag}/c:v" if tag == "tx" else ""),
    )
    for node in nodes:
        if node.text and node.text.strip():
            vals.append(_fmt_chart_scalar(node.text.strip()))
    return vals


def chart_summary(s):
    part = s.chart.part
    rels = []
    has_external = False
    xlsx_sha = None
    for rel in part.rels.values():
        info = {"reltype": rel.reltype.rsplit("/", 1)[-1], "external": bool(rel.is_external)}
        if rel.is_external:
            has_external = True
            info["target"] = str(rel.target_ref)
        else:
            info["partname"] = str(rel.target_part.partname)
            info["sha256"] = sha_bytes(rel.target_part.blob)
            if rel.reltype == RT.PACKAGE and str(rel.target_part.partname).lower().endswith(".xlsx"):
                xlsx_sha = info["sha256"]
        rels.append(info)

    title_text = ""
    try:
        if s.chart.has_title:
            title_text = s.chart.chart_title.text_frame.text.strip()
    except Exception:
        pass
    ctype = ""
    try:
        ctype = str(s.chart.chart_type)
    except Exception:
        pass
    series_info = []
    try:
        for ser in s.chart.series:
            vals = []
            try:
                vals = [v for v in ser.values]
            except Exception:
                pass
            x_vals = _extract_series_cache_values(ser._element, "xVal")
            if not x_vals and hasattr(ser, "x_values"):
                try:
                    x_vals = [_fmt_chart_scalar(v) for v in ser.x_values if v is not None]
                except Exception:
                    pass
            entry = {"name": ser.name, "values_count": len(vals), "values": vals[:12]}
            if x_vals:
                entry["x_values_count"] = len(x_vals)
                entry["x_values"] = x_vals[:12]
            bubble_vals = _extract_series_cache_values(ser._element, "bubbleSize")
            if bubble_vals:
                entry["bubble_sizes"] = bubble_vals[:12]
            series_info.append(entry)
    except Exception:
        pass
    y_min = None
    y_max = None
    try:
        va = s.chart.value_axis
        y_min = va.minimum_scale
        y_max = va.maximum_scale
    except Exception:
        pass
    return {
        "chart_type": ctype,
        "title": title_text,
        "series": series_info,
        "value_axis_min": y_min,
        "value_axis_max": y_max,
        "chart_xml_sha256": sha_bytes(part.blob),
        "xlsx_sha256": xlsx_sha,
        "has_embedded_xlsx": xlsx_sha is not None,
        "has_external_rel": has_external,
        "rels": rels,
    }


def chart_visible_text(s) -> str:
    """Extract all real data-bearing text and numeric tokens from a native chart:
    title, axis titles, series names, categories, xVal/yVal/val/bubbleSize caches & literals
    (supporting scatter/bubble charts and multi-plot XML). Never includes automatic axis ticks.
    """
    parts = []
    try:
        if s.chart.has_title and s.chart.chart_title.text_frame:
            parts.append(s.chart.chart_title.text_frame.text)
    except Exception:
        pass
    try:
        # Include explicit axis titles (NEVER automatic tick values or scaling bounds!)
        for ax_t in _xpath(s.chart._chartSpace, "./c:chart/c:plotArea/*[self::c:valAx or self::c:catAx or self::c:serAx or self::c:dateAx]/c:title//a:t"):
            if ax_t.text and ax_t.text.strip():
                parts.append(ax_t.text.strip())
    except Exception:
        pass
    try:
        plot_area = _xpath(s.chart._chartSpace, "./c:chart/c:plotArea")
        ser_els = _xpath(plot_area[0], ".//c:ser") if plot_area else []
    except Exception:
        ser_els = []

    if ser_els:
        for ser_el in ser_els:
            for tag in ("tx", "cat", "xVal", "yVal", "val", "bubbleSize"):
                parts.extend(_extract_series_cache_values(ser_el, tag))
            # Also catch explicit custom data-label rich text overrides if present
            for txt_node in _xpath(ser_el, ".//c:dLbl/c:tx/c:rich//a:t"):
                if txt_node.text and txt_node.text.strip():
                    parts.append(txt_node.text.strip())
    else:
        try:
            for cat in s.chart.plots[0].categories:
                parts.append(_fmt_chart_scalar(cat))
        except Exception:
            pass

    # Fallback via python-pptx series API (e.g. if a series exposes x_values/values without caches)
    try:
        for ser in s.chart.series:
            if ser.name and str(ser.name) not in parts:
                parts.append(str(ser.name))
            ser_el = getattr(ser, "_element", None)
            has_x_cache = bool(ser_el is not None and _extract_series_cache_values(ser_el, "xVal"))
            if not has_x_cache and hasattr(ser, "x_values"):
                try:
                    for v in ser.x_values:
                        s_v = _fmt_chart_scalar(v)
                        if s_v:
                            parts.append(s_v)
                except Exception:
                    pass
            has_y_cache = bool(
                ser_el is not None
                and (_extract_series_cache_values(ser_el, "yVal") or _extract_series_cache_values(ser_el, "val"))
            )
            if not has_y_cache:
                try:
                    for v in ser.values:
                        s_v = _fmt_chart_scalar(v)
                        if s_v:
                            parts.append(s_v)
                except Exception:
                    pass
    except Exception:
        pass
    return " ".join(p for p in parts if p)


def chart_is_bar_or_column(s) -> bool:
    try:
        t = str(s.chart.chart_type).upper()
        return ("BAR" in t or "COLUMN" in t) and "STACKED_100" not in t
    except Exception:
        return False


def extract_theme_colors(master):
    colors = {}
    try:
        for rel in master.part.rels.values():
            if "theme" in rel.reltype:
                root = etree.fromstring(rel.target_part.blob)
                for cs in _xpath(root, ".//a:clrScheme"):
                    for child in cs:
                        tag = etree.QName(child).localname
                        srgb = _xpath(child, ".//a:srgbClr/@val")
                        if srgb:
                            rgb = parse_hex_rgb(srgb[0])
                            if rgb:
                                colors[tag] = rgb
                        else:
                            sys_last = _xpath(child, ".//a:sysClr/@lastClr")
                            if sys_last:
                                rgb = parse_hex_rgb(sys_last[0])
                                if rgb:
                                    colors[tag] = rgb
                break
    except Exception:
        pass
    return colors


def extract_theme_fonts(master):
    fonts = {"major": [], "minor": []}
    try:
        for rel in master.part.rels.values():
            if "theme" in rel.reltype:
                root = etree.fromstring(rel.target_part.blob)
                for tag, key in (("majorFont", "major"), ("minorFont", "minor")):
                    vals = []
                    for sub in ("latin", "ea", "cs"):
                        for el in _xpath(root, f".//a:{tag}/a:{sub}"):
                            tf = el.get("typeface")
                            if tf and tf not in vals:
                                vals.append(tf)
                    fonts[key] = vals
    except Exception:
        pass
    return fonts


def resolve_solid_rgb_from_el(el, theme_colors: dict):
    """Resolve an RGB tuple from a solidFill/rPr/bgPr element."""
    if el is None:
        return None
    srgb = _xpath(el, ".//a:srgbClr/@val")
    if srgb:
        return parse_hex_rgb(srgb[0])
    scheme = _xpath(el, ".//a:schemeClr/@val")
    if scheme:
        sname = scheme[0]
        alias = {"tx1": "dk1", "tx2": "dk2", "bg1": "lt1", "bg2": "lt2"}.get(sname, sname)
        return theme_colors.get(sname) or theme_colors.get(alias)
    return None


def effective_bg_rgb(sl, theme_colors: dict):
    """Resolve effective slide background RGB walking slide -> layout -> master -> theme lt1."""
    chain = [sl._element]
    try:
        chain.append(sl.slide_layout._element)
        chain.append(sl.slide_layout.slide_master._element)
    except Exception:
        pass
    for root in chain:
        bg_els = _xpath(root, "./p:cSld/p:bg/p:bgPr")
        if bg_els:
            solid = _xpath(bg_els[0], "./a:solidFill")
            if solid:
                rgb = resolve_solid_rgb_from_el(solid[0], theme_colors)
                if rgb:
                    return rgb
    return theme_colors.get("lt1", (255, 255, 255))


def bg_polarity(rgb) -> str:
    return "dark" if relative_luminance(rgb) < 0.35 else "light"


def master_hashes(pr: Presentation):
    hashes = []
    for idx, m in enumerate(pr.slide_masters):
        h = hashlib.sha256()
        h.update(etree.tostring(m._element, method="c14n"))
        for layout in m.slide_layouts:
            h.update(etree.tostring(layout._element, method="c14n"))
        tc = extract_theme_colors(m)
        hashes.append(
            {
                "index": idx,
                "name": m.name,
                "layouts_count": len(m.slide_layouts),
                "sha256": h.hexdigest(),
                "theme_fonts": extract_theme_fonts(m),
                "theme_colors": {k: f"#{v[0]:02X}{v[1]:02X}{v[2]:02X}" for k, v in tc.items()},
            }
        )
    return hashes


def collect_declared_fonts(pr: Presentation):
    declared = set()
    for m in pr.slide_masters:
        tf = extract_theme_fonts(m)
        for lst in tf.values():
            for f in lst:
                if f and not f.startswith("+"):
                    declared.add(f)
    for sl in pr.slides:
        for s in sl.shapes:
            if s.has_text_frame:
                for p in s.text_frame.paragraphs:
                    if p.font.name:
                        declared.add(p.font.name)
                    for r in p.runs:
                        if r.font.name:
                            declared.add(r.font.name)
            if s.has_table:
                for cell in s.table.iter_cells():
                    for p in cell.text_frame.paragraphs:
                        if p.font.name:
                            declared.add(p.font.name)
                        for r in p.runs:
                            if r.font.name:
                                declared.add(r.font.name)
    return sorted(declared)


def shape_unsupported_reason(s):
    """Return a non-None reason string ONLY for genuinely untransferable native objects."""
    el = s._element
    local = etree.QName(el).localname
    if _xpath(el, ".//dgm:relIds"):
        return "SmartArt diagram"
    if _xpath(el, ".//p:oleObj"):
        return "OLE embedded object"
    if _xpath(el, ".//a:videoFile|.//a:audioFile"):
        return "video/audio media"
    if is_pic(s) and _xpath(el, ".//a:blip/@r:link"):
        return "externally linked picture"
    if local == "graphicFrame" and not (s.has_chart or s.has_table):
        return f"unsupported graphicFrame ({s.shape_type})"
    if s.has_chart:
        for rel in s.chart.part.rels.values():
            if rel.is_external:
                return f"chart with external link ({rel.target_ref})"
    return None


def inspect_shapes(sl):
    out = {}
    for s in sl.shapes:
        k = shape_key(s)
        stype = str(s.placeholder_format.type) if s.is_placeholder else str(s.shape_type)
        if s.has_table:
            merges = table_merge_origins(s.table)
            desc = f"table {len(s.table.rows)}x{len(s.table.columns)}" + (
                f" merges={merges}" if merges else ""
            )
        elif s.has_chart:
            cs = chart_summary(s)
            desc = (
                f"chart {cs['chart_type']} title={cs['title']!r} "
                f"xlsx={cs['has_embedded_xlsx']} ext={cs['has_external_rel']}"
            )
        elif is_pic(s):
            try:
                with Image.open(io.BytesIO(s.image.blob)) as im:
                    pw, ph = im.size
                h = sha_bytes(s.image.blob)[:12]
                ci = picture_crop_info(s) or {}
                extras = []
                if any(v != 0 for v in ci.get("crop", [])):
                    extras.append(f"crop={ci['crop']}")
                if ci.get("rotation"):
                    extras.append(f"rot={ci['rotation']}")
                desc = f"picture {pw}x{ph} sha256={h}" + (" " + " ".join(extras) if extras else "")
            except Exception:
                desc = "picture"
        elif has_omml(s):
            eqs = shape_omml_texts(s)
            txt = s.text.strip() if s.has_text_frame else ""
            desc = f"omml={eqs}" + (f" text={txt!r}" if txt else "")
        elif s.has_text_frame:
            desc = s.text
        else:
            reason = shape_unsupported_reason(s)
            desc = f"UNSUPPORTED: {reason}" if reason else ""
        out[k] = [s.name, stype, desc, bbox_in(s)]
    return out


def safe_content_rect(pr: Presentation, sl):
    """Compute a safe bounding box inside the slide avoiding title, footer, and edge margins."""
    margin_x = int(0.5 * EMU_PER_INCH)
    top_y = int(1.65 * EMU_PER_INCH)
    bottom_y = pr.slide_height - int(0.75 * EMU_PER_INCH)
    for s in sl.shapes:
        if s.is_placeholder:
            ptype = s.placeholder_format.type
            if ptype in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
                top_y = max(top_y, int((s.top or 0) + (s.height or 0) + 0.15 * EMU_PER_INCH))
            elif ptype in PROTECTED_PLACEHOLDER_TYPES:
                bottom_y = min(bottom_y, int((s.top or pr.slide_height) - 0.12 * EMU_PER_INCH))
    width = max(int(2.0 * EMU_PER_INCH), pr.slide_width - 2 * margin_x)
    height = max(int(1.5 * EMU_PER_INCH), bottom_y - top_y)
    return margin_x, top_y, width, height


def inspect_presentation(pr: Presentation):
    slide_details = []
    for i, sl in enumerate(pr.slides, 1):
        notes_text = ""
        if sl.has_notes_slide and sl.notes_slide.notes_text_frame:
            notes_text = sl.notes_slide.notes_text_frame.text.strip()
        tc = extract_theme_colors(sl.slide_layout.slide_master)
        bg = effective_bg_rgb(sl, tc)
        tables = []
        charts = []
        pictures = []
        equations = []
        unsupported = []
        for s in sl.shapes:
            if s.has_table:
                tables.append(
                    {
                        "key": shape_key(s),
                        "name": s.name,
                        "rows": len(s.table.rows),
                        "cols": len(s.table.columns),
                        "merges": table_merge_origins(s.table),
                        "bbox_in": bbox_in(s),
                    }
                )
            elif s.has_chart:
                cs = chart_summary(s)
                cs.update({"key": shape_key(s), "name": s.name, "bbox_in": bbox_in(s)})
                charts.append(cs)
            elif is_pic(s):
                pictures.append(
                    {
                        "key": shape_key(s),
                        "name": s.name,
                        "sha256": shape_picture_sha(s),
                        "bbox_in": bbox_in(s),
                        "transform": picture_crop_info(s),
                    }
                )
            if has_omml(s):
                equations.append(
                    {
                        "key": shape_key(s),
                        "name": s.name,
                        "expressions": shape_omml_texts(s),
                        "bbox_in": bbox_in(s),
                    }
                )
            ur = shape_unsupported_reason(s)
            if ur:
                unsupported.append({"key": shape_key(s), "name": s.name, "reason": ur})
        has_transition = bool(_xpath(sl._element, "./p:transition|./p:timing"))
        safe_l, safe_t, safe_w, safe_h = safe_content_rect(pr, sl)
        slide_details.append(
            {
                "page": i,
                "layout_name": sl.slide_layout.name,
                "bg_rgb": f"#{bg[0]:02X}{bg[1]:02X}{bg[2]:02X}",
                "bg_polarity": bg_polarity(bg),
                "safe_content_box_in": [
                    round(x / EMU_PER_INCH, 3) for x in (safe_l, safe_t, safe_w, safe_h)
                ],
                "shape_count": len(sl.shapes),
                "has_notes": bool(notes_text),
                "notes_preview": notes_text[:160],
                "has_transition_or_timing": has_transition,
                "tables": tables,
                "charts": charts,
                "pictures": pictures,
                "equations": equations,
                "unsupported_objects": unsupported,
            }
        )
    layout_details = []
    for idx, l in enumerate(all_layouts(pr)):
        tc = extract_theme_colors(l.slide_master)
        bg = effective_bg_rgb(l, tc)
        layout_details.append(
            {
                "index": idx,
                "name": l.name,
                "bg_rgb": f"#{bg[0]:02X}{bg[1]:02X}{bg[2]:02X}",
                "bg_polarity": bg_polarity(bg),
            }
        )
    return {
        "meta": {
            "slide_width_in": round(pr.slide_width / EMU_PER_INCH, 3),
            "slide_height_in": round(pr.slide_height / EMU_PER_INCH, 3),
            "slide_count": len(pr.slides),
            "masters": master_hashes(pr),
            "declared_fonts": collect_declared_fonts(pr),
            "layout_polarities": layout_details,
        },
        "layouts": [(l.name, inspect_shapes(l)) for l in all_layouts(pr)],
        "slides": [inspect_shapes(s) for s in pr.slides],
        "slide_details": slide_details,
    }


def native_state(sl):
    records = []
    for s in sl.shapes:
        if s.has_table or s.has_chart or has_omml(s) or not (s.has_text_frame or is_pic(s)):
            item = {
                "key": shape_key(s),
                "name": s.name,
                "xml_sha256": sha_bytes(s._element.xml.encode("utf8")),
            }
            if s.has_table:
                item["kind"] = "table"
                item["merges"] = table_merge_origins(s.table)
                item["rows"] = [[c.text for c in r.cells] for r in s.table.rows]
            elif s.has_chart:
                item["kind"] = "chart"
                cs = chart_summary(s)
                item["chart_sha256"] = cs["chart_xml_sha256"]
                item["xlsx_sha256"] = cs["xlsx_sha256"]
                item["parts"] = [r["sha256"] for r in cs["rels"] if not r["external"] and "sha256" in r]
            elif has_omml(s):
                item["kind"] = "equation"
                item["expressions"] = shape_omml_texts(s)
            else:
                item["kind"] = str(s.shape_type)
            records.append(item)
    return records


def snapshot(sl) -> str:
    h = hashlib.sha256()
    h.update(etree.tostring(sl._element, method="c14n"))
    if sl.has_notes_slide:
        h.update(etree.tostring(sl.notes_slide._element, method="c14n"))
    pic_hashes = sorted(
        f"{shape_key(s)}:{shape_picture_sha(s)}"
        for s in sl.shapes
        if is_pic(s)
    )
    if pic_hashes:
        h.update(("|".join(pic_hashes)).encode("utf8"))
    for s in sl.shapes:
        if s.has_chart:
            h.update(s.chart.part.blob)
            for rel in sorted(s.chart.part.rels.values(), key=lambda r: r.rId):
                if not rel.is_external:
                    h.update(rel.target_part.blob)
    return h.hexdigest()


def extract_slide_state(sl):
    slots = {}
    tables = {}
    pictures = []
    equations = []
    for s in sl.shapes:
        k = shape_key(s)
        if s.has_table:
            tables[k] = [[cell.text for cell in row.cells] for row in s.table.rows]
        elif is_pic(s):
            blob = s.image.blob
            try:
                with Image.open(io.BytesIO(blob)) as im:
                    pw, ph = im.size
            except Exception:
                pw, ph = 0, 0
            pictures.append(
                {
                    "key": k,
                    "name": s.name,
                    "sha256": sha_bytes(blob),
                    "size_px": [pw, ph],
                    "bbox_in": bbox_in(s),
                    "transform": picture_crop_info(s),
                }
            )
        elif has_omml(s):
            eqs = shape_omml_texts(s)
            equations.append({"key": k, "name": s.name, "expressions": eqs})
            if s.has_text_frame and s.text.strip():
                slots[k] = s.text
        elif s.has_text_frame:
            slots[k] = s.text
    notes = ""
    if sl.has_notes_slide and sl.notes_slide.notes_text_frame:
        notes = sl.notes_slide.notes_text_frame.text
    return {
        "hash": snapshot(sl),
        "native": native_state(sl),
        "layout_name": sl.slide_layout.name,
        "slots": slots,
        "tables": tables,
        "pictures": pictures,
        "equations": equations,
        "notes": notes,
    }


def flatten_state_lines(state):
    if not state:
        return []
    lines = []
    for k in sorted(state["slots"]):
        txt = state["slots"][k].strip()
        if txt:
            for ln in txt.splitlines():
                lines.append(f"[{k}] {ln}")
    for k in sorted(state["tables"]):
        for r_idx, row in enumerate(state["tables"][k]):
            lines.append(f"[table:{k}:r{r_idx}] " + " | ".join(c.replace("\n", " ") for c in row))
    for eq in state.get("equations", []):
        for expr in eq.get("expressions", []):
            lines.append(f"[eq:{eq['key']}] {expr}")
    for pic in state["pictures"]:
        lines.append(f"[pic:{pic['key']}] sha256={pic['sha256'][:12]} px={pic['size_px']}")
    if state["notes"].strip():
        for ln in state["notes"].splitlines():
            lines.append(f"[notes] {ln}")
    return lines


def _match_tables(b_tables: dict, a_tables: dict):
    """Match tables across slides/templates: exact key first, then identical content, then order."""
    pairs = []
    used_b = set()
    used_a = set()
    # 1. Exact key match
    for k in sorted(set(b_tables) & set(a_tables)):
        pairs.append((k, k))
        used_b.add(k)
        used_a.add(k)
    rem_b = [k for k in sorted(b_tables) if k not in used_b]
    rem_a = [k for k in sorted(a_tables) if k not in used_a]
    # 2. Exact content match (handles adapt shape-key drift e.g. s3 -> s5)
    for bk in list(rem_b):
        for ak in list(rem_a):
            if b_tables[bk] == a_tables[ak]:
                pairs.append((bk, ak))
                rem_b.remove(bk)
                rem_a.remove(ak)
                break
    # 3. Same shape dimensions match
    for bk in list(rem_b):
        b_dim = (len(b_tables[bk]), len(b_tables[bk][0]) if b_tables[bk] else 0)
        for ak in list(rem_a):
            a_dim = (len(a_tables[ak]), len(a_tables[ak][0]) if a_tables[ak] else 0)
            if b_dim == a_dim:
                pairs.append((bk, ak))
                rem_b.remove(bk)
                rem_a.remove(ak)
                break
    for bk in rem_b:
        pairs.append((bk, None))
    for ak in rem_a:
        pairs.append((None, ak))
    return pairs


def diff_slide_states(before_state, after_state, page_num: int, reason: str, source_slide=None):
    b_hash = before_state["hash"] if before_state else None
    a_hash = after_state["hash"] if after_state else None
    b_slots = before_state["slots"] if before_state else {}
    a_slots = after_state["slots"] if after_state else {}
    slot_diffs = []
    for k in sorted(set(b_slots) | set(a_slots)):
        bv = b_slots.get(k)
        av = a_slots.get(k)
        if bv != av:
            slot_diffs.append({"slot": k, "before": bv, "after": av})

    b_tables = before_state["tables"] if before_state else {}
    a_tables = after_state["tables"] if after_state else {}
    table_diffs = []
    table_matches = []
    for bk, ak in _match_tables(b_tables, a_tables):
        bt = b_tables.get(bk, []) if bk else []
        at = a_tables.get(ak, []) if ak else []
        sem_eq = bt == at
        table_matches.append(
            {"before_key": bk, "after_key": ak, "semantic_equal": sem_eq}
        )
        if not sem_eq:
            max_r = max(len(bt), len(at))
            for r in range(max_r):
                brow = bt[r] if r < len(bt) else []
                arow = at[r] if r < len(at) else []
                max_c = max(len(brow), len(arow))
                for c in range(max_c):
                    bv = brow[c] if c < len(brow) else None
                    av = arow[c] if c < len(arow) else None
                    if bv != av:
                        table_diffs.append(
                            {
                                "shape": ak or bk,
                                "shape_before": bk,
                                "shape_after": ak,
                                "row": r,
                                "col": c,
                                "before": bv,
                                "after": av,
                            }
                        )

    b_pics = {p["sha256"]: p for p in (before_state["pictures"] if before_state else [])}
    a_pics = {p["sha256"]: p for p in (after_state["pictures"] if after_state else [])}
    pic_diffs = {
        "added": [p for h, p in a_pics.items() if h not in b_pics],
        "removed": [p for h, p in b_pics.items() if h not in a_pics],
        "preserved": [p for h, p in a_pics.items() if h in b_pics],
    }

    b_native = before_state.get("native", []) if before_state else []
    a_native = after_state.get("native", [])
    b_charts = [n for n in b_native if n.get("kind") == "chart"]
    a_charts = [n for n in a_native if n.get("kind") == "chart"]
    a_chart_sigs = {n.get("xlsx_sha256") or n.get("chart_sha256") for n in a_charts}
    lost_charts = [
        n["name"]
        for n in b_charts
        if (n.get("xlsx_sha256") or n.get("chart_sha256")) not in a_chart_sigs
    ]

    b_eqs = {
        e
        for item in (before_state.get("equations", []) if before_state else [])
        for e in item.get("expressions", [])
    }
    a_eqs = {
        e
        for item in after_state.get("equations", [])
        for e in item.get("expressions", [])
    }
    lost_equations = sorted(b_eqs - a_eqs)

    b_merges = sorted(
        tuple(m)
        for n in b_native
        if n.get("kind") == "table"
        for m in n.get("merges", [])
    )
    a_merges = sorted(
        tuple(m)
        for n in a_native
        if n.get("kind") == "table"
        for m in n.get("merges", [])
    )
    lost_merges = [list(m) for m in b_merges if m not in a_merges] if before_state else []

    b_notes = before_state["notes"] if before_state else ""
    a_notes = after_state["notes"] if after_state else ""
    udiff = list(
        difflib.unified_diff(
            flatten_state_lines(before_state),
            flatten_state_lines(after_state),
            fromfile=f"slide-{source_slide or page_num}-before",
            tofile=f"slide-{page_num}-after",
            lineterm="",
            n=1,
        )
    )
    entry = {
        "page": page_num,
        "before": b_hash,
        "after": a_hash,
        "changed": b_hash != a_hash,
        "reason": reason,
        "layout_before": before_state["layout_name"] if before_state else None,
        "layout_after": after_state["layout_name"] if after_state else None,
        "slot_diffs": slot_diffs,
        "table_matches": table_matches,
        "table_diffs": table_diffs,
        "native_before": b_native,
        "native_after": a_native,
        "native_integrity": {
            "charts_before": len(b_charts),
            "charts_after": len(a_charts),
            "lost_charts": lost_charts,
            "equations_before": sorted(b_eqs),
            "equations_after": sorted(a_eqs),
            "lost_equations": lost_equations,
            "lost_merges": lost_merges,
        },
        "picture_diffs": pic_diffs,
        "notes_changed": b_notes != a_notes,
        "notes_before": b_notes,
        "notes_after": a_notes,
        "text_unified_diff": udiff,
    }
    if source_slide is not None:
        entry["source_slide"] = source_slide
    return entry


def remove_slide(pr: Presentation, index: int):
    sld_id_lst = pr.slides._sldIdLst
    sld_id = sld_id_lst[index]
    r_id = sld_id.rId
    pr.part.drop_rel(r_id)
    sld_id_lst.remove(sld_id)


def replace_text(tf, text: str):
    check(isinstance(text, str) and text.strip(), "empty text")
    pars = list(tf.paragraphs)
    lines = text.split("\n")
    for i, line in enumerate(lines):
        p = pars[i] if i < len(pars) else tf.add_paragraph()
        check(
            not _xpath(p._p, "./a:fld|./a:r/a:rPr/a:hlinkClick"),
            "protected field/link",
        )
        check(
            not _xpath(p._p, ".//m:oMath|.//m:oMathPara|.//a14:m"),
            "protected OMML equation in paragraph",
        )
        r = p.runs[0] if p.runs else p.add_run()
        r.text = line
        for e in _xpath(p._p, "./a:r[position()>1]|./a:br"):
            p._p.remove(e)
    for p in pars[len(lines) :]:
        check(
            not _xpath(p._p, ".//m:oMath|.//m:oMathPara|.//a14:m"),
            "protected OMML equation in removed paragraph",
        )
        tf._txBody.remove(p._p)


def set_cell_rich_runs(cell, runs_spec: list):
    tf = cell.text_frame
    p = tf.paragraphs[0]
    p.text = ""
    for rspec in runs_spec:
        r = p.add_run()
        r.text = str(rspec.get("text", ""))
        if rspec.get("bold") is not None:
            r.font.bold = bool(rspec["bold"])
        if rspec.get("italic") is not None:
            r.font.italic = bool(rspec["italic"])
        if rspec.get("size_pt") is not None:
            r.font.size = Pt(float(rspec["size_pt"]))
        if rspec.get("color"):
            rgb = parse_hex_rgb(rspec["color"])
            if rgb:
                r.font.color.rgb = rgb_tuple_to_color(rgb)


def _extract_xlsx_text(path: Path, sheet_filter=None) -> str:
    """Extract cell text from an XLSX/XLSM workbook using stdlib zipfile + lxml."""
    ss_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(path, "r") as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sroot = etree.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot.findall(f"{{{ss_ns}}}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{ss_ns}}}t")))
        rels_map = {}
        if "xl/_rels/workbook.xml.rels" in z.namelist():
            rroot = etree.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            for rel in rroot.findall(f"{{{rel_ns}}}Relationship"):
                tgt = rel.get("Target", "").lstrip("/")
                if not tgt.startswith("xl/"):
                    tgt = "xl/" + tgt
                rels_map[rel.get("Id")] = tgt
        sheets = []
        if "xl/workbook.xml" in z.namelist():
            wbroot = etree.fromstring(z.read("xl/workbook.xml"))
            for sh in wbroot.findall(f".//{{{ss_ns}}}sheet"):
                name = sh.get("name", "")
                rid = sh.get(f"{{{r_ns}}}id")
                sp = rels_map.get(rid)
                if sp and sp in z.namelist():
                    sheets.append((name, sp))
        if sheet_filter:
            sheets = [(n, p) for n, p in sheets if n == str(sheet_filter)]
            check(sheets, f"sheet {sheet_filter!r} not found in {path}")
        parts = []
        for sname, sp in sheets:
            root = etree.fromstring(z.read(sp))
            rows_txt = []
            for row in root.findall(f".//{{{ss_ns}}}row"):
                vals = []
                for c in row.findall(f"{{{ss_ns}}}c"):
                    ctype = c.get("t", "")
                    if ctype == "s":
                        v = c.find(f"{{{ss_ns}}}v")
                        if v is not None and v.text and v.text.isdigit():
                            idx = int(v.text)
                            vals.append(shared[idx] if 0 <= idx < len(shared) else v.text)
                    elif ctype == "inlineStr":
                        vals.append("".join(t.text or "" for t in c.iter(f"{{{ss_ns}}}t")))
                    elif ctype == "b":
                        v = c.find(f"{{{ss_ns}}}v")
                        vals.append("TRUE" if (v is not None and v.text == "1") else "FALSE")
                    else:
                        v = c.find(f"{{{ss_ns}}}v")
                        if v is not None and v.text is not None:
                            vals.append(_fmt_chart_scalar(v.text))
                if vals:
                    rows_txt.append("\t".join(vals))
            parts.append(f"=== SHEET: {sname} ===\n" + "\n".join(rows_txt))
        return "\n".join(parts)


def _extract_docx_text(path: Path) -> str:
    """Extract paragraph, table, footnote, and header/footer text from a DOCX file."""
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    chunks = []
    with zipfile.ZipFile(path, "r") as z:
        names = [n for n in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml") if n in z.namelist()]
        names += sorted(n for n in z.namelist() if re.fullmatch(r"word/(?:header|footer)\d+\.xml", n))
        for nm in names:
            root = etree.fromstring(z.read(nm))
            for p in root.iter(f"{{{w_ns}}}p"):
                txt_parts = []
                for node in p.iter():
                    ln = etree.QName(node).localname
                    if ln == "t" and node.text:
                        txt_parts.append(node.text)
                    elif ln == "tab":
                        txt_parts.append("\t")
                    elif ln == "br":
                        txt_parts.append("\n")
                line = "".join(txt_parts).strip()
                if line:
                    chunks.append(line)
    return "\n".join(chunks)


def _extract_pptx_text(path: Path, slide_filter=None) -> str:
    pr = Presentation(str(path))
    slides = list(enumerate(pr.slides, 1))
    if slide_filter is not None:
        idx = int(slide_filter)
        check(1 <= idx <= len(slides), f"slide {idx} out of range (1..{len(slides)}) in {path}")
        slides = [slides[idx - 1]]
    parts = []
    for pn, sl in slides:
        nt = sl.notes_slide.notes_text_frame.text.strip() if (sl.has_notes_slide and sl.notes_slide.notes_text_frame) else ""
        parts.append(f"=== SLIDE {pn} ===\n{slide_visible_text(sl)}\n{nt}")
    return "\n".join(parts)


def normalize_quote_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    return "".join(s.split())


def normalize_pdf_dehyphen(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"(?<=[A-Za-z])[-‐‑\u00ad]\s*(?=[A-Za-z])", "", s)
    return "".join(s.split())


def verify_evidence(src: dict):
    check(isinstance(src, dict), "source entry must be an object")
    check("file" in src and str(src["file"]).strip(), "missing source file")
    path = Path(src["file"])
    if not path.exists():
        raise FileNotFoundError(f"missing source file: {path}")
    check(
        str(src.get("locator", "")).strip() and str(src.get("quote", "")).strip(),
        "missing source detail (locator/quote)",
    )
    src["sha256"] = sha_file(path)
    ext = path.suffix.lower()
    if ext == ".pdf":
        import fitz

        try:
            doc = fitz.open(path)
        except Exception as err:
            raise ValueError(f"unreadable PDF {path}: {err}") from err
        with doc:
            check(len(doc) > 0, f"corrupted or empty PDF (0 pages): {path}")
            check("page" in src and isinstance(src["page"], int), f"missing integer PDF page for {path}")
            check(
                1 <= src["page"] <= len(doc),
                f"bad PDF page {src['page']} (document has {len(doc)} pages): {path}",
            )
            data = doc[src["page"] - 1].get_text()
            check(
                data.strip(),
                f"PDF page {src['page']} has no extractable text (possibly scanned/image-only); "
                f"transcribe to UTF-8 text with page markers first: {path}",
            )
    elif ext in (".xlsx", ".xlsm"):
        data = _extract_xlsx_text(path, sheet_filter=src.get("sheet"))
    elif ext == ".docx":
        data = _extract_docx_text(path)
    elif ext == ".pptx":
        data = _extract_pptx_text(path, slide_filter=src.get("slide", src.get("page")))
    else:
        data = path.read_text(encoding="utf-8-sig")

    q_norm = normalize_quote_text(src["quote"])
    matched = q_norm in normalize_quote_text(data)
    if not matched and ext == ".pdf":
        matched = normalize_pdf_dehyphen(src["quote"]) in normalize_pdf_dehyphen(data)
    check(matched, f"source quote mismatch {src['locator']}")


def place_picture_in_box(sl, img_source, left, top, width, height):
    if isinstance(img_source, (bytes, bytearray)):
        stream = io.BytesIO(img_source)
        with Image.open(io.BytesIO(img_source)) as im:
            w, h = im.size
        scale = min(width / w, height / h)
        pw, ph = int(w * scale), int(h * scale)
        pic_shape = sl.shapes.add_picture(
            stream, left + (width - pw) // 2, top + (height - ph) // 2, pw, ph
        )
        return pic_shape, (w, h), sha_bytes(bytes(img_source))

    path = Path(img_source)
    if not path.exists():
        raise FileNotFoundError(f"missing picture file: {path}")
    blob = path.read_bytes()
    with Image.open(io.BytesIO(blob)) as im:
        w, h = im.size
    check(w > 0 and h > 0, f"invalid image dimensions: {path}")
    scale = min(width / w, height / h)
    pw, ph = int(w * scale), int(h * scale)
    x = left + (width - pw) // 2
    y = top + (height - ph) // 2
    pic_shape = sl.shapes.add_picture(str(path), x, y, pw, ph)
    return pic_shape, (w, h), sha_bytes(blob)


def map_rect_between_decks(shape, src_pr: Presentation, dst_pr: Presentation, dst_sl):
    sx, sy = src_pr.slide_width, src_pr.slide_height
    dx, dy = dst_pr.slide_width, dst_pr.slide_height
    left = int(round(((shape.left or 0) / sx) * dx))
    top = int(round(((shape.top or 0) / sy) * dy))
    width = int(round(((shape.width or 0) / sx) * dx))
    height = int(round(((shape.height or 0) / sy) * dy))
    safe_l, safe_t, safe_w, safe_h = safe_content_rect(dst_pr, dst_sl)
    # Preserve thin horizontal/vertical lines cleanly without forcing 0.8 in height!
    if shape.shape_type == MSO_SHAPE_TYPE.LINE or (width > 0 and height < int(0.08 * EMU_PER_INCH)) or (height > 0 and width < int(0.08 * EMU_PER_INCH)):
        left = max(safe_l, min(left, dst_pr.slide_width - safe_l))
        top = max(0, min(top, dst_pr.slide_height))
        width = max(0, min(width, dst_pr.slide_width - left))
        height = max(0, min(height, dst_pr.slide_height - top))
        return left, top, width, height
    left = max(safe_l, min(left, safe_l + safe_w - int(0.6 * EMU_PER_INCH)))
    top = max(safe_t, min(top, safe_t + safe_h - int(0.5 * EMU_PER_INCH)))
    width = min(width, safe_l + safe_w - left)
    height = min(height, safe_t + safe_h - top)
    return left, top, max(width, int(0.4 * EMU_PER_INCH)), max(height, int(0.4 * EMU_PER_INCH))


def _reassign_shape_ids(el, dst_sl):
    for cnv in _xpath(el, ".//p:cNvPr"):
        cnv.set("id", str(dst_sl.shapes._next_shape_id))


def _copy_part_recursive(old_part, pkg, cache: dict):
    """Copy an OPC part (and any internal child relationships) into pkg with conflict-free URI."""
    key = str(old_part.partname)
    if key in cache:
        return cache[key]
    old_uri = str(old_part.partname)
    if old_uri.lower().endswith(".xlsx"):
        new_part = EmbeddedXlsxPart.new(old_part.blob, pkg)
    else:
        m = re.match(r"^(.*?/)([A-Za-z_]+)(\d*)(\.[A-Za-z0-9]+)$", old_uri)
        if m:
            tmpl = f"{m.group(1)}{m.group(2)}%d{m.group(4)}"
        else:
            ext = Path(old_uri).suffix or ".xml"
            tmpl = f"/ppt/charts/part%d{ext}"
        new_uri = pkg.next_partname(tmpl)
        new_part = Part.load(new_uri, old_part.content_type, pkg, old_part.blob)
    cache[key] = new_part

    # Copy any nested internal relationships and rewrite r:id refs inside XML parts
    if old_part.rels:
        rid_map = {}
        for rel in old_part.rels.values():
            if rel.is_external:
                new_rid = new_part.relate_to(rel.target_ref, rel.reltype, is_external=True)
            else:
                child = _copy_part_recursive(rel.target_part, pkg, cache)
                new_rid = new_part.relate_to(child, rel.reltype)
            rid_map[rel.rId] = new_rid
        if old_part.content_type.endswith("xml"):
            try:
                root = etree.fromstring(new_part.blob)
                changed = False
                for node in root.iter():
                    for attr in (qn("r:id"), qn("r:embed"), qn("r:link")):
                        val = node.get(attr)
                        if val in rid_map:
                            node.set(attr, rid_map[val])
                            changed = True
                if changed:
                    new_part._blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
            except Exception:
                pass
    return new_part


def copy_chart_part_lossless(old_chart_part, dst_part):
    """Clone a ChartPart plus ALL internal parts (xlsx workbook, chartStyle, colors, etc.)."""
    pkg = dst_part.package
    for rel in old_chart_part.rels.values():
        check(
            not rel.is_external,
            f"chart has unsupported external relationship: {rel.target_ref}",
        )
    new_uri = pkg.next_partname(ChartPart.partname_template)
    new_chart = ChartPart.load(new_uri, old_chart_part.content_type, pkg, old_chart_part.blob)
    cache = {str(old_chart_part.partname): new_chart}
    rid_map = {}
    for rel in old_chart_part.rels.values():
        child = _copy_part_recursive(rel.target_part, pkg, cache)
        new_rid = new_chart.relate_to(child, rel.reltype)
        rid_map[rel.rId] = new_rid

    # Rewrite all r:id references inside chart XML (externalData, userShapes, clrMapOvr, etc.)
    for node in new_chart._element.iter():
        for attr in (qn("r:id"), qn("r:embed"), qn("r:link")):
            val = node.get(attr)
            if val in rid_map:
                node.set(attr, rid_map[val])
    return dst_part.relate_to(new_chart, RT.CHART)


def _relink_element_media(el, src_part, dst_part):
    """Relink embedded image blobs and chart parts inside a deep-copied shape or group XML."""
    for node in el.iter():
        for attr in (qn("r:embed"), qn("r:id")):
            val = node.get(attr)
            if not val or val not in src_part.rels:
                continue
            rel = src_part.rels[val]
            if rel.is_external:
                raise ValueError(f"unsupported external relationship inside shape: {rel.target_ref}")
            local = etree.QName(node).localname
            if local == "chart" and rel.reltype == RT.CHART:
                node.set(attr, copy_chart_part_lossless(rel.target_part, dst_part))
            elif local == "blip" and "image" in rel.reltype:
                _, new_rid = dst_part.get_or_add_image_part(io.BytesIO(rel.target_part.blob))
                node.set(attr, new_rid)
            elif attr == qn("r:id") and "hyperlink" in rel.reltype:
                # Preserve internal/external hyperlink target if simple
                node.set(attr, dst_part.relate_to(rel.target_part, rel.reltype))
            else:
                raise ValueError(f"unsupported internal shape relationship ({rel.reltype})")


def copy_frame(s, src_sl, dst_sl, rect):
    """Losslessly clone charts (all internal parts), tables (merges/styles), OMML equations,
    lines/connectors, auto-shapes, or groups into dst_sl."""
    reason = shape_unsupported_reason(s)
    if reason:
        raise ValueError(f"{shape_key(s)} ({s.name}): unsupported {reason}; use edit on original")
    el = deepcopy(s._element)
    if s.has_chart or _xpath(el, ".//@r:id|.//@r:embed|.//@r:link"):
        _relink_element_media(el, src_sl.part, dst_sl.part)
    for ph in _xpath(el, ".//p:ph"):
        ph.getparent().remove(ph)
    _reassign_shape_ids(el, dst_sl)
    dst_sl.shapes._spTree.insert_element_before(el, "p:extLst")
    shape = SlideShapeFactory(el, dst_sl.shapes)
    shape.left, shape.top, shape.width, shape.height = rect
    return shape


def copy_picture_lossless(src_pic, src_sl, dst_sl, rect):
    """Clone a <p:pic> element preserving crop (a:srcRect), flip, rotation, borders, and exact bytes."""
    check(not _xpath(src_pic._element, ".//a:blip/@r:link"), f"{src_pic.name}: externally linked image unsupported")
    blob = src_pic.image.blob
    with Image.open(io.BytesIO(blob)) as im:
        iw, ih = im.size
    cl = float(src_pic.crop_left or 0.0)
    cr = float(src_pic.crop_right or 0.0)
    ct = float(src_pic.crop_top or 0.0)
    cb = float(src_pic.crop_bottom or 0.0)
    eff_w = max(1.0, iw * max(0.05, 1.0 - cl - cr))
    eff_h = max(1.0, ih * max(0.05, 1.0 - ct - cb))

    left, top, width, height = rect
    scale = min(width / eff_w, height / eff_h)
    pw, ph = max(1, int(eff_w * scale)), max(1, int(eff_h * scale))
    px = left + (width - pw) // 2
    py = top + (height - ph) // 2

    el = deepcopy(src_pic._element)
    _relink_element_media(el, src_sl.part, dst_sl.part)
    for ph_el in _xpath(el, ".//p:ph"):
        ph_el.getparent().remove(ph_el)
    _reassign_shape_ids(el, dst_sl)
    dst_sl.shapes._spTree.insert_element_before(el, "p:extLst")
    new_shape = SlideShapeFactory(el, dst_sl.shapes)
    new_shape.left, new_shape.top, new_shape.width, new_shape.height = px, py, pw, ph
    return new_shape, (iw, ih), sha_bytes(blob)


def copy_table_to_slide(src_table_shape, src_sl, src_pr: Presentation, dst_pr: Presentation, dst_sl, custom_box=None):
    rect = (
        [int(v * EMU_PER_INCH) for v in custom_box]
        if custom_box
        else map_rect_between_decks(src_table_shape, src_pr, dst_pr, dst_sl)
    )
    check(len(rect) == 4 and min(rect[2:]) > 0, "invalid table box")
    new = copy_frame(src_table_shape, src_sl, dst_sl, rect)
    for seq, attr, size in [(new.table.columns, "width", rect[2]), (new.table.rows, "height", rect[3])]:
        old = [getattr(x, attr) or 1 for x in seq]
        total = sum(old) or 1
        for x, val in zip(seq, old):
            setattr(x, attr, max(1, round(val * size / total)))
    return new


def check_source(sl, number: int, issues: list):
    """Validate source slide objects: only fail on genuinely untransferable objects."""
    for s in sl.shapes:
        reason = shape_unsupported_reason(s)
        if reason:
            raise ValueError(
                f"source slide {number}, {shape_key(s)} ({s.name}): unsupported {reason}; use edit on original"
            )
    if _xpath(sl._element, "./p:timing|./p:transition"):
        issues.append(
            f"source slide {number}: transition/animation timing not migrated to target template"
        )


def _validate_box_in(pr: Presentation, box, label: str):
    check(
        isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box),
        f"{label} must be [left_in, top_in, width_in, height_in]",
    )
    l_in, t_in, w_in, h_in = box
    sw_in = pr.slide_width / EMU_PER_INCH
    sh_in = pr.slide_height / EMU_PER_INCH
    check(
        l_in >= -0.01 and t_in >= -0.01 and w_in > 0.2 and h_in > 0.2
        and l_in + w_in <= sw_in + 0.05 and t_in + h_in <= sh_in + 0.05,
        f"{label} {box} exceeds slide bounds ({sw_in:.2f}x{sh_in:.2f} in)",
    )
    return [int(v * EMU_PER_INCH) for v in box]


def insert_picture_spec(pr: Presentation, sl, slots: dict, pic: dict):
    check(isinstance(pic, dict), "picture must be an object")
    check("file" in pic and str(pic["file"]).strip(), "picture missing file")
    check(str(pic.get("caption", "")).strip(), "picture missing caption")

    if "slot" in pic and pic["slot"] is not None:
        k = pic["slot"]
        check(
            k in slots,
            f"picture slot '{k}' not found; available slots: {sorted(slots.keys())}",
        )
        s = slots[k]
        if (
            s.is_placeholder
            and s.placeholder_format.type == PP_PLACEHOLDER.PICTURE
            and s.shape_type == MSO_SHAPE_TYPE.PLACEHOLDER
        ) or is_pic(s) or (
            s.is_placeholder
            and s.placeholder_format.type in (PP_PLACEHOLDER.OBJECT, PP_PLACEHOLDER.BODY)
            and (not s.has_text_frame or not s.text.strip())
        ):
            left, top, width, height = s.left, s.top, s.width, s.height
            el = s._element
            _, (w, h), digest = place_picture_in_box(sl, pic["file"], left, top, width, height)
            el.getparent().remove(el)
        else:
            raise ValueError(
                f"slot '{k}' is not an empty picture/content placeholder or replaceable picture"
            )
    elif "box" in pic:
        left, top, width, height = _validate_box_in(pr, pic["box"], "picture box")
        _, (w, h), digest = place_picture_in_box(sl, pic["file"], left, top, width, height)
    else:
        raise ValueError("picture requires 'slot' or 'box'")

    pic["sha256"] = digest
    pic["size_px"] = [w, h]


def insert_table_spec(pr: Presentation, sl, tbl_spec: dict):
    """Create a declarative native editable PPTX table with optional merges, colors & rich runs."""
    check(isinstance(tbl_spec, dict), "table spec must be an object")
    rows = tbl_spec.get("rows")
    check(isinstance(rows, list) and rows and all(isinstance(r, list) and r for r in rows), "table rows must be non-empty 2D list")
    nrows = len(rows)
    ncols = len(rows[0])
    check(all(len(r) == ncols for r in rows), "all table rows must have equal column count")
    left, top, width, height = _validate_box_in(pr, tbl_spec.get("box"), "table box")
    shape = sl.shapes.add_table(nrows, ncols, left, top, width, height)
    tbl = shape.table

    weights = tbl_spec.get("col_widths")
    if isinstance(weights, list) and len(weights) == ncols and sum(weights) > 0:
        tw = sum(weights)
        for ci, wt in enumerate(weights):
            tbl.columns[ci].width = max(int(0.3 * EMU_PER_INCH), int(round(width * wt / tw)))

    header_fill = parse_hex_rgb(tbl_spec.get("header_fill", "#1F4E79"))
    header_fg = parse_hex_rgb(tbl_spec.get("header_text_color", "#FFFFFF"))
    row_alt = parse_hex_rgb(tbl_spec.get("row_alt_fill", "#F0F4F8"))
    body_fg = parse_hex_rgb(tbl_spec.get("body_text_color", "#1E293B"))
    font_pt = float(tbl_spec.get("font_pt", 13.0))

    for ri, row in enumerate(rows):
        for ci, val in enumerate(row):
            cell = tbl.cell(ri, ci)
            if isinstance(val, list):
                set_cell_rich_runs(cell, val)
            else:
                cell.text = "" if val is None else str(val)
                for p in cell.text_frame.paragraphs:
                    for r in p.runs:
                        r.font.size = Pt(font_pt)
                        r.font.bold = ri == 0 and bool(tbl_spec.get("bold_header", True))
                        if ri == 0 and header_fg:
                            r.font.color.rgb = rgb_tuple_to_color(header_fg)
                        elif body_fg:
                            r.font.color.rgb = rgb_tuple_to_color(body_fg)
            if ri == 0 and header_fill:
                cell.fill.solid()
                cell.fill.fore_color.rgb = rgb_tuple_to_color(header_fill)
            elif ri > 0 and ri % 2 == 0 and row_alt:
                cell.fill.solid()
                cell.fill.fore_color.rgb = rgb_tuple_to_color(row_alt)
            elif ri > 0:
                cell.fill.solid()
                cell.fill.fore_color.rgb = RGBColor(255, 255, 255)

    for mspec in tbl_spec.get("merges", []):
        check(isinstance(mspec, list) and len(mspec) == 4, "merge spec must be [r, c, span_h, span_w]")
        r0, c0, sh, sw = [int(x) for x in mspec]
        check(
            0 <= r0 < nrows and 0 <= c0 < ncols and sh >= 1 and sw >= 1
            and r0 + sh <= nrows and c0 + sw <= ncols,
            f"table merge out of bounds: {mspec}",
        )
        tbl.cell(r0, c0).merge(tbl.cell(r0 + sh - 1, c0 + sw - 1))

    return {"key": shape_key(shape), "rows": nrows, "cols": ncols, "merges": table_merge_origins(tbl)}


def insert_chart_spec(pr: Presentation, sl, ch_spec: dict):
    """Create a declarative native editable PPTX chart with embedded XLSX workbook."""
    check(isinstance(ch_spec, dict), "chart spec must be an object")
    ctype_name = str(ch_spec.get("type", "column")).lower()
    check(ctype_name in CHART_TYPE_MAP, f"unsupported chart type {ctype_name!r}; allowed: {sorted(CHART_TYPE_MAP)}")
    ctype = CHART_TYPE_MAP[ctype_name]
    left, top, width, height = _validate_box_in(pr, ch_spec.get("box"), "chart box")
    series = ch_spec.get("series")
    check(isinstance(series, list) and series, "chart requires non-empty 'series' list")

    if ctype == XL_CHART_TYPE.XY_SCATTER_LINES:
        data = XyChartData()
        for ser in series:
            sdata = data.add_series(str(ser.get("name", "Series")))
            for pt in ser.get("points", []):
                check(isinstance(pt, list) and len(pt) == 2, "scatter point must be [x, y]")
                sdata.add_data_point(float(pt[0]), float(pt[1]))
    else:
        cats = ch_spec.get("categories")
        check(isinstance(cats, list) and cats, "chart requires non-empty 'categories' list")
        data = CategoryChartData()
        data.categories = [str(c) for c in cats]
        for ser in series:
            vals = ser.get("values")
            check(isinstance(vals, list) and len(vals) == len(cats), f"series {ser.get('name')!r} length mismatch vs categories")
            data.add_series(str(ser.get("name", "Series")), [None if v is None else float(v) for v in vals])

    gf = sl.shapes.add_chart(ctype, left, top, width, height, data)
    ch = gf.chart
    if ch_spec.get("title"):
        ch.has_title = True
        ch.chart_title.text_frame.text = str(ch_spec["title"])
        for r in ch.chart_title.text_frame.paragraphs[0].runs:
            r.font.size = Pt(float(ch_spec.get("title_font_pt", 14.0)))
            r.font.bold = True
    ch.has_legend = bool(ch_spec.get("show_legend", len(series) > 1))
    if ch.has_legend:
        ch.legend.position = XL_LEGEND_POSITION.BOTTOM
        ch.legend.include_in_layout = False
        ch.legend.font.size = Pt(11)

    if ctype != XL_CHART_TYPE.PIE:
        try:
            va = ch.value_axis
            if "y_min" in ch_spec:
                va.minimum_scale = float(ch_spec["y_min"])
            elif ctype in (
                XL_CHART_TYPE.COLUMN_CLUSTERED,
                XL_CHART_TYPE.COLUMN_STACKED,
                XL_CHART_TYPE.BAR_CLUSTERED,
                XL_CHART_TYPE.BAR_STACKED,
            ):
                all_vals = [float(v) for ser in series for v in ser.get("values", []) if v is not None]
                if all_vals and min(all_vals) >= 0:
                    va.minimum_scale = 0.0
            if "y_max" in ch_spec:
                va.maximum_scale = float(ch_spec["y_max"])
            va.tick_labels.font.size = Pt(11)
            ch.category_axis.tick_labels.font.size = Pt(11)
        except Exception:
            pass

    if ch_spec.get("show_data_labels", True):
        try:
            plot = ch.plots[0]
            plot.has_data_labels = True
            dl = plot.data_labels
            dl.font.size = Pt(10)
            if ctype in (XL_CHART_TYPE.COLUMN_CLUSTERED, XL_CHART_TYPE.BAR_CLUSTERED):
                dl.position = XL_LABEL_POSITION.OUTSIDE_END
        except Exception:
            pass

    return {
        "key": shape_key(gf),
        "type": ctype_name,
        "title": ch_spec.get("title", ""),
        "series_count": len(series),
    }


def _iter_evidence_shapes(shapes):
    for s in shapes:
        yield s
        if etree.QName(s._element).localname == "grpSp" and hasattr(s, "shapes"):
            yield from _iter_evidence_shapes(s.shapes)


def _shape_text_with_superscripts(s) -> str:
    """Return text where superscript runs (a:rPr/@baseline > 0) after digits emit '^' for exact scientific-notation verification."""
    if not s.has_text_frame:
        return ""
    paras = []
    for p in s.text_frame.paragraphs:
        buf = []
        for r in p.runs:
            txt = r.text or ""
            rpr = r._r.find(qn("a:rPr"))
            bl = 0
            if rpr is not None and rpr.get("baseline"):
                try:
                    bl = int(rpr.get("baseline"))
                except ValueError:
                    bl = 0
            if bl > 0 and buf and buf[-1].rstrip().endswith("10") and re.fullmatch(r"[−+-]?\d+", txt.strip()):
                buf.append(f"^{txt.strip()}")
            else:
                buf.append(txt)
        paras.append("".join(buf))
    return "\n".join(paras)


def slide_visible_text(sl, preserve_superscripts: bool = False) -> str:
    parts = []
    for s in _iter_evidence_shapes(sl.shapes):
        if etree.QName(s._element).localname == "grpSp":
            continue
        if s.has_text_frame:
            parts.append(_shape_text_with_superscripts(s) if preserve_superscripts else s.text)
        if has_omml(s):
            parts.extend(shape_omml_texts(s))
        if s.has_table:
            parts.append("\n".join(c.text for c in s.table.iter_cells()))
        if s.has_chart:
            ct = chart_visible_text(s)
            if ct:
                parts.append(ct)
    return "\n".join(parts)


def strip_notes_citation_footer(notes: str) -> str:
    lines = notes.splitlines()
    if lines and " · " in lines[-1]:
        return "\n".join(lines[:-1])
    return notes


def estimate_speaking_seconds(text: str) -> float:
    clean = strip_notes_citation_footer(text or "")
    cjk_count = len(CJK_RE.findall(clean))
    non_cjk = CJK_RE.sub(" ", clean)
    word_count = len(WORD_RE.findall(non_cjk))
    return round((word_count / 140.0 + cjk_count / 240.0) * 60.0, 1)


def effective_font_pt(shape, default_pt: float = 18.0) -> float:
    sizes = []
    if shape.has_text_frame:
        for p in shape.text_frame.paragraphs:
            if p.font.size is not None:
                sizes.append(p.font.size.pt)
            for r in p.runs:
                if r.font.size is not None:
                    sizes.append(r.font.size.pt)
    if sizes:
        return min(sizes)
    if shape.is_placeholder:
        ptype = shape.placeholder_format.type
        if ptype in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
            return 32.0
        if ptype == PP_PLACEHOLDER.SUBTITLE:
            return 22.0
        if ptype in PROTECTED_PLACEHOLDER_TYPES:
            return 10.0
    return default_pt


def effective_fg_rgb(shape, theme_colors: dict, bg_rgb):
    """Best-effort effective foreground text color for WCAG contrast check."""
    default_fg = theme_colors.get("dk1", (0, 0, 0))
    if shape.has_text_frame:
        for p in shape.text_frame.paragraphs:
            if not p.text.strip():
                continue
            for r in p.runs:
                if r.text.strip():
                    rpr = r._r.find(qn("a:rPr"))
                    if rpr is not None:
                        sf = rpr.find(qn("a:solidFill"))
                        rgb = resolve_solid_rgb_from_el(sf, theme_colors)
                        if rgb:
                            return rgb
            ppr = p._p.find(qn("a:pPr"))
            if ppr is not None:
                dr = ppr.find(qn("a:defRPr"))
                if dr is not None:
                    sf = dr.find(qn("a:solidFill"))
                    rgb = resolve_solid_rgb_from_el(sf, theme_colors)
                    if rgb:
                        return rgb
    return default_fg


def estimate_text_overflow(shape):
    if not shape.has_text_frame or not shape.text.strip():
        return None
    w_pt = max((shape.width or 0) / EMU_PER_INCH * 72.0 - 14.0, 36.0)
    h_pt = max((shape.height or 0) / EMU_PER_INCH * 72.0 - 8.0, 14.0)
    f_pt = effective_font_pt(shape)
    total_lines = 0
    for p in shape.text_frame.paragraphs:
        txt = p.text
        if not txt:
            total_lines += 1
            continue
        cjk = len(CJK_RE.findall(txt))
        other = len(txt) - cjk
        line_w_pt = cjk * f_pt * 1.02 + other * f_pt * 0.54
        total_lines += max(1, math.ceil(line_w_pt / w_pt))
    est_h_pt = total_lines * f_pt * 1.28
    if est_h_pt > h_pt * 1.18:
        return {
            "slot": shape_key(shape),
            "name": shape.name,
            "est_lines": total_lines,
            "font_pt": round(f_pt, 1),
            "est_height_pt": round(est_h_pt, 1),
            "box_height_pt": round(h_pt, 1),
        }
    return None


def rect_overlap_ratio(a, b) -> float:
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    iy = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    min_area = min(aw * ah, bw * bh)
    return inter / min_area if min_area > 0 else 0.0


def notes_echo_ratio(visible_body: str, notes: str) -> float:
    v_norm = re.sub(r"\s+", " ", (visible_body or "").strip().lower())
    n_norm = re.sub(r"\s+", " ", strip_notes_citation_footer(notes or "").strip().lower())
    if not v_norm or not n_norm:
        return 0.0
    v_cjk = len(CJK_RE.findall(v_norm))
    v_words = len(WORD_RE.findall(v_norm))
    if v_cjk < 20 and v_words < 6:
        return 0.0
    return round(difflib.SequenceMatcher(None, v_norm, n_norm).ratio(), 3)


def audit_fonts(pr: Presentation, pdf_path=None):
    declared = collect_declared_fonts(pr)
    rendered_raw = []
    rendered_clean = []
    replacement_pages = []
    if pdf_path and Path(pdf_path).exists():
        import fitz

        with fitz.open(pdf_path) as doc:
            raw_set = set()
            for i, page in enumerate(doc, 1):
                for f in page.get_fonts():
                    if len(f) >= 4 and f[3]:
                        raw_set.add(f[3])
                if "\ufffd" in page.get_text():
                    replacement_pages.append(i)
            rendered_raw = sorted(raw_set)
            rendered_clean = sorted({SUBSET_PREFIX_RE.sub("", name) for name in rendered_raw})

    rendered_norm = {re.sub(r"[^a-z0-9]", "", f.lower()) for f in rendered_clean}
    substitutions = []
    missing_or_unmapped = []
    if rendered_clean:
        for df in declared:
            d_low = df.strip().lower()
            d_norm = re.sub(r"[^a-z0-9]", "", d_low)
            if any(d_norm and (d_norm in rn or rn in d_norm) for rn in rendered_norm):
                continue
            compat = METRIC_COMPATIBLE_SUBS.get(d_low, set())
            matched_compat = [c for c in compat if any(c in rn for rn in rendered_norm)]
            if matched_compat:
                substitutions.append(
                    {
                        "declared": df,
                        "rendered_candidates": rendered_clean,
                        "kind": "metric_compatible_substitution",
                    }
                )
            else:
                missing_or_unmapped.append(df)

    return {
        "declared_pptx_fonts": declared,
        "rendered_pdf_fonts_raw": rendered_raw,
        "rendered_pdf_fonts": rendered_clean,
        "substitutions": substitutions,
        "unmapped_declared_fonts": missing_or_unmapped,
        "replacement_char_pages": replacement_pages,
    }


def run_deck_checks(pr: Presentation, plan=None, pdf_path=None, case=None, master_before=None):
    sw_in = pr.slide_width / EMU_PER_INCH
    sh_in = pr.slide_height / EMU_PER_INCH
    master_after = master_hashes(pr)
    master_intact = True
    if master_before is not None:
        master_intact = [m["sha256"] for m in master_before] == [m["sha256"] for m in master_after]

    actual_slides = len(pr.slides)
    minutes = (plan or {}).get("minutes") or (case or {}).get("minutes") or (case or {}).get("duration_minutes")
    expected_count = (plan or {}).get("count") or (case or {}).get("slide_count") or (case or {}).get("count")
    min_slides = (case or {}).get("min_slides") or (plan or {}).get("min_slides")
    max_slides = (case or {}).get("max_slides") or (plan or {}).get("max_slides")
    pacing_warnings = []
    notes_echo_warnings = []
    slide_speaking = []

    out_of_bounds = []
    overlaps = []
    picture_distortions = []
    text_overflows = []
    dense_slides = []
    small_fonts = []
    contrast_warnings = []
    truncated_axis_warnings = []

    for page_idx, sl in enumerate(pr.slides, 1):
        nt = sl.notes_slide.notes_text_frame.text if (sl.has_notes_slide and sl.notes_slide.notes_text_frame) else ""
        sec = estimate_speaking_seconds(nt)
        slide_speaking.append({"page": page_idx, "est_seconds": sec, "has_notes": bool(nt.strip())})

        tc = extract_theme_colors(sl.slide_layout.slide_master)
        bg = effective_bg_rgb(sl, tc)

        content_boxes = []
        body_words = 0
        body_cjk = 0
        non_title_texts = []
        for s in sl.shapes:
            is_protected = s.is_placeholder and s.placeholder_format.type in PROTECTED_PLACEHOLDER_TYPES
            is_title = s.is_placeholder and s.placeholder_format.type in (
                PP_PLACEHOLDER.TITLE,
                PP_PLACEHOLDER.CENTER_TITLE,
            )
            has_visible_content = (
                s.has_table
                or s.has_chart
                or is_pic(s)
                or has_omml(s)
                or s.shape_type == MSO_SHAPE_TYPE.GROUP
                or (s.has_text_frame and bool(s.text.strip()))
            )
            if not has_visible_content:
                continue
            bx = bbox_in(s)
            l, t, w, h = bx
            if l < -0.05 or t < -0.05 or (l + w) > sw_in + 0.05 or (t + h) > sh_in + 0.05:
                out_of_bounds.append(
                    {"page": page_idx, "slot": shape_key(s), "name": s.name, "bbox_in": bx}
                )
            if not is_protected and not (w >= sw_in * 0.95 and h >= sh_in * 0.95):
                # Exclude hairline decorative rules from content overlap checks
                if w >= 0.08 and h >= 0.08:
                    content_boxes.append((shape_key(s), s.name, bx))

            if s.has_chart and chart_is_bar_or_column(s):
                try:
                    vmin = s.chart.value_axis.minimum_scale
                    vmax = s.chart.value_axis.maximum_scale
                    if vmin is not None and vmin > 0:
                        truncated_axis_warnings.append(
                            {
                                "page": page_idx,
                                "slot": shape_key(s),
                                "name": s.name,
                                "value_axis_min": vmin,
                                "value_axis_max": vmax,
                                "message": f"bar/column chart axis starts at {vmin} (non-zero baseline may exaggerate differences)",
                            }
                        )
                except Exception:
                    pass

            if is_pic(s):
                try:
                    with Image.open(io.BytesIO(s.image.blob)) as im:
                        iw, ih = im.size
                    cl = float(s.crop_left or 0.0)
                    cr = float(s.crop_right or 0.0)
                    ct = float(s.crop_top or 0.0)
                    cb = float(s.crop_bottom or 0.0)
                    eff_w = iw * max(0.05, 1.0 - cl - cr)
                    eff_h = ih * max(0.05, 1.0 - ct - cb)
                    if eff_w > 0 and eff_h > 0 and w > 0 and h > 0:
                        nat_ratio = eff_w / eff_h
                        box_ratio = w / h
                        rel_err = abs(box_ratio - nat_ratio) / nat_ratio
                        if rel_err > 0.03:
                            picture_distortions.append(
                                {
                                    "page": page_idx,
                                    "slot": shape_key(s),
                                    "natural_ratio": round(nat_ratio, 3),
                                    "rendered_ratio": round(box_ratio, 3),
                                    "rel_error": round(rel_err, 3),
                                }
                            )
                except Exception:
                    pass

            if s.has_text_frame and s.text.strip():
                ov = estimate_text_overflow(s)
                if ov:
                    ov["page"] = page_idx
                    text_overflows.append(ov)
                if not is_protected:
                    # Check WCAG contrast against shape fill (if solid) else slide background
                    shape_bg = bg
                    try:
                        sf_els = _xpath(s._element, "./p:spPr/a:solidFill")
                        if sf_els:
                            srgb = resolve_solid_rgb_from_el(sf_els[0], tc)
                            if srgb:
                                shape_bg = srgb
                    except Exception:
                        pass
                    fg = effective_fg_rgb(s, tc, shape_bg)
                    ratio = wcag_contrast_ratio(fg, shape_bg)
                    fpt = effective_font_pt(s)
                    threshold = 3.0 if fpt >= 18.0 else 4.5
                    if ratio < threshold:
                        contrast_warnings.append(
                            {
                                "page": page_idx,
                                "slot": shape_key(s),
                                "fg_rgb": f"#{fg[0]:02X}{fg[1]:02X}{fg[2]:02X}",
                                "bg_rgb": f"#{shape_bg[0]:02X}{shape_bg[1]:02X}{shape_bg[2]:02X}",
                                "contrast_ratio": ratio,
                                "min_required": threshold,
                            }
                        )
                    if not is_title:
                        non_title_texts.append(s.text)
                    cjk_n = len(CJK_RE.findall(s.text))
                    w_n = len(WORD_RE.findall(CJK_RE.sub(" ", s.text)))
                    body_cjk += cjk_n
                    body_words += w_n
                    for p in s.text_frame.paragraphs:
                        for r in p.runs:
                            if r.text.strip() and r.font.size is not None and r.font.size.pt < 11.0:
                                small_fonts.append(
                                    {
                                        "page": page_idx,
                                        "slot": shape_key(s),
                                        "font_pt": round(r.font.size.pt, 1),
                                    }
                                )
                                break
            if s.has_table:
                for cell in s.table.iter_cells():
                    for p in cell.text_frame.paragraphs:
                        for r in p.runs:
                            if r.text.strip() and r.font.size is not None and r.font.size.pt < 9.0:
                                small_fonts.append(
                                    {
                                        "page": page_idx,
                                        "slot": shape_key(s),
                                        "font_pt": round(r.font.size.pt, 1),
                                    }
                                )
                                break

        echo = notes_echo_ratio(" ".join(non_title_texts), nt)
        if echo >= 0.80:
            notes_echo_warnings.append(
                {"page": page_idx, "similarity": echo, "message": "speaker notes closely repeat visible slide text"}
            )

        for i in range(len(content_boxes)):
            for j in range(i + 1, len(content_boxes)):
                k1, n1, b1 = content_boxes[i]
                k2, n2, b2 = content_boxes[j]
                ratio = rect_overlap_ratio(b1, b2)
                if ratio > 0.05:
                    overlaps.append(
                        {
                            "page": page_idx,
                            "shapes": [k1, k2],
                            "names": [n1, n2],
                            "overlap_ratio": round(ratio, 3),
                        }
                    )
        if body_words > 140 or body_cjk > 260:
            dense_slides.append(
                {"page": page_idx, "words": body_words, "cjk_chars": body_cjk}
            )

    total_est_sec = round(sum(x["est_seconds"] for x in slide_speaking), 1)
    total_est_min = round(total_est_sec / 60.0, 2)
    sec_per_slide = round((minutes * 60.0) / actual_slides, 1) if (minutes and actual_slides) else None

    if expected_count is not None and actual_slides != expected_count:
        pacing_warnings.append(f"slide count {actual_slides} != expected {expected_count}")
    if min_slides is not None and actual_slides < min_slides:
        pacing_warnings.append(f"slide count {actual_slides} < min_slides {min_slides}")
    if max_slides is not None and actual_slides > max_slides:
        pacing_warnings.append(f"slide count {actual_slides} > max_slides {max_slides}")
    if sec_per_slide is not None:
        if sec_per_slide < 25:
            pacing_warnings.append(
                f"fast pacing: {sec_per_slide}s/slide ({actual_slides} slides in {minutes} min)"
            )
        elif sec_per_slide > 240:
            pacing_warnings.append(
                f"sparse pacing: {sec_per_slide}s/slide ({actual_slides} slides in {minutes} min)"
            )
    if minutes and minutes >= 3:
        if total_est_min < minutes * 0.35:
            pacing_warnings.append(
                f"notes may be short for {minutes} min talk (est {total_est_min} min)"
            )
        elif total_est_min > minutes * 1.35:
            pacing_warnings.append(
                f"notes may run overtime for {minutes} min talk (est {total_est_min} min)"
            )

    fonts_info = audit_fonts(pr, pdf_path=pdf_path)

    return {
        "master_intact": master_intact,
        "masters": master_after,
        "slide_dimensions_in": [round(sw_in, 3), round(sh_in, 3)],
        "pacing": {
            "minutes": minutes,
            "actual_slides": actual_slides,
            "expected_slides": expected_count,
            "seconds_per_slide": sec_per_slide,
            "est_speaking_seconds": total_est_sec,
            "est_speaking_minutes": total_est_min,
            "per_slide_speaking": slide_speaking,
            "warnings": pacing_warnings,
            "notes_echo_warnings": notes_echo_warnings,
        },
        "layout": {
            "out_of_bounds": out_of_bounds,
            "overlaps": overlaps,
            "picture_distortions": picture_distortions,
            "text_overflows": text_overflows,
            "dense_slides": dense_slides,
            "small_fonts": small_fonts,
            "contrast_warnings": contrast_warnings,
            "truncated_axis_warnings": truncated_axis_warnings,
        },
        "fonts": fonts_info,
    }


def _check_json_type(val, expected):
    if isinstance(expected, list):
        return any(_check_json_type(val, t) for t in expected)
    t = str(expected).lower()
    if t in ("string", "str"):
        return isinstance(val, str)
    if t in ("integer", "int"):
        return isinstance(val, int) and not isinstance(val, bool)
    if t in ("number", "float"):
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if t in ("boolean", "bool"):
        return isinstance(val, bool)
    if t in ("array", "list"):
        return isinstance(val, list)
    if t in ("object", "dict"):
        return isinstance(val, dict)
    if t == "null":
        return val is None
    return True


def _validate_schema_node(schema, value, path, missing, type_errors, checked):
    if not isinstance(schema, dict):
        return
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        matched_any = False
        for branch in schema["anyOf"]:
            bm, bt, bc = [], [], []
            _validate_schema_node(branch, value, path, bm, bt, bc)
            if not bm and not bt:
                matched_any = True
                break
        if not matched_any:
            type_errors.append(f"{path}: value did not satisfy anyOf schema")
        return
    if "type" in schema:
        if not _check_json_type(value, schema["type"]):
            type_errors.append(f"{path}: expected {schema['type']}, got {type(value).__name__}")
            return
    if "enum" in schema and value not in schema["enum"]:
        type_errors.append(f"{path}: value {value!r} not in enum {schema['enum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            type_errors.append(f"{path}: length {len(value)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            type_errors.append(f"{path}: length {len(value)} > maxLength {schema['maxLength']}")
        if "pattern" in schema:
            try:
                if not re.search(schema["pattern"], value):
                    type_errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
            except re.error:
                pass
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            type_errors.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            type_errors.append(f"{path}: {value} > maximum {schema['maximum']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            type_errors.append(f"{path}: items {len(value)} < minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            type_errors.append(f"{path}: items {len(value)} > maxItems {schema['maxItems']}")
        if "items" in schema and isinstance(schema["items"], dict):
            for idx, item in enumerate(value):
                _validate_schema_node(
                    schema["items"], item, f"{path}[{idx}]", missing, type_errors, checked
                )
    if isinstance(value, dict):
        req = schema.get("required", [])
        props = schema.get("properties", {})
        if isinstance(req, list):
            for k in req:
                if not isinstance(k, str):
                    continue
                fp = f"{path}.{k}" if path else k
                checked.append(fp)
                if k not in value or value[k] is None:
                    missing.append(fp)
        if isinstance(props, dict):
            for k, sub_schema in props.items():
                fp = f"{path}.{k}" if path else k
                if k in value:
                    if fp not in checked:
                        checked.append(fp)
                    if isinstance(sub_schema, dict):
                        _validate_schema_node(
                            sub_schema, value[k], fp, missing, type_errors, checked
                        )


def validate_output_contract(contract, result_obj: dict):
    missing = []
    type_errors = []
    checked = []

    if not contract:
        return {
            "valid": True,
            "missing_fields": [],
            "type_errors": [],
            "checked_fields": [],
            "schema_format": "empty",
        }

    if isinstance(contract, list):
        for k in contract:
            if isinstance(k, str):
                checked.append(k)
                if k not in result_obj or result_obj[k] is None:
                    missing.append(k)
        fmt = "field_list"
    elif isinstance(contract, dict) and isinstance(contract.get("fields"), list):
        for item in contract["fields"]:
            if isinstance(item, str):
                checked.append(item)
                if item not in result_obj or result_obj[item] is None:
                    missing.append(item)
            elif isinstance(item, dict) and "name" in item:
                name = item["name"]
                checked.append(name)
                req = item.get("required", True)
                if name not in result_obj or result_obj[name] is None:
                    if req is not False:
                        missing.append(name)
                else:
                    _validate_schema_node(item, result_obj[name], name, missing, type_errors, checked)
        fmt = "field_specs"
    elif isinstance(contract, dict) and ("properties" in contract or "required" in contract):
        _validate_schema_node(contract, result_obj, "", missing, type_errors, checked)
        if "required" not in contract and isinstance(contract.get("properties"), dict):
            for k in contract["properties"]:
                if k not in result_obj or result_obj[k] is None:
                    if k not in missing:
                        missing.append(k)
        fmt = "json_schema"
    elif isinstance(contract, dict):
        for k, spec in contract.items():
            if not isinstance(k, str):
                continue
            checked.append(k)
            if k not in result_obj or result_obj[k] is None:
                missing.append(k)
            elif isinstance(spec, str) and spec.lower() in (
                "string", "str", "integer", "int", "number", "float",
                "boolean", "bool", "array", "list", "object", "dict",
            ):
                if not _check_json_type(result_obj[k], spec):
                    type_errors.append(f"{k}: expected {spec}, got {type(result_obj[k]).__name__}")
            elif isinstance(spec, dict) and ("type" in spec or "properties" in spec or "required" in spec):
                _validate_schema_node(spec, result_obj[k], k, missing, type_errors, checked)
        fmt = "field_dict"
    else:
        fmt = "unknown"

    return {
        "valid": not missing and not type_errors,
        "missing_fields": missing,
        "type_errors": type_errors,
        "checked_fields": checked,
        "schema_format": fmt,
    }


def render_preview(out: Path, count: int, issues: list, skip_render: bool = False, dpi: int = 150):
    if skip_render:
        issues.append("Render skipped by --no-render")
        return {"status": "skipped", "reason": "skipped by --no-render", "pngs": [], "dpi": dpi}

    exe = shutil.which("soffice") or shutil.which("libreoffice")
    pdf = out / "deck.pdf"
    if not exe:
        issues.append("Office renderer unavailable")
        return {"status": "unavailable", "reason": "soffice/libreoffice not found", "pngs": [], "dpi": dpi}

    try:
        with tempfile.TemporaryDirectory() as tmp:
            log = subprocess.run(
                [
                    exe,
                    "-env:UserInstallation=" + Path(tmp).as_uri(),
                    "--headless",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(out),
                    str(out / "deck.pptx"),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            (out / "render.log").write_text(log.stdout + log.stderr, encoding="utf8")
            if log.returncode != 0 or not pdf.exists():
                msg = f"PDF export failed (rc={log.returncode})"
                issues.append(msg)
                return {"status": "failed", "reason": msg, "pngs": [], "dpi": dpi}
    except subprocess.TimeoutExpired:
        msg = "PDF export timed out"
        issues.append(msg)
        return {"status": "failed", "reason": msg, "pngs": [], "dpi": dpi}
    except Exception as err:
        msg = f"PDF export error: {err!r}"
        issues.append(msg)
        return {"status": "failed", "reason": msg, "pngs": [], "dpi": dpi}

    import fitz

    pngs = []
    with fitz.open(pdf) as doc:
        if len(doc) != count:
            msg = f"PDF count mismatch: pdf={len(doc)} vs pptx={count}"
            issues.append(msg)
            return {"status": "failed", "reason": msg, "pdf_pages": len(doc), "pngs": [], "dpi": dpi}
        fonts_raw = set()
        for i, page in enumerate(doc, 1):
            fonts_raw.update(f[3] for f in page.get_fonts() if len(f) >= 4 and f[3])
            png_path = out / f"page-{i}.png"
            page.get_pixmap(dpi=dpi).save(str(png_path))
            pngs.append(png_path.name)
            if "\ufffd" in page.get_text():
                issues.append(f"page {i}: replacement character")
    return {
        "status": "ok",
        "pdf": pdf.name,
        "pdf_sha256": sha_file(pdf),
        "pdf_pages": count,
        "dpi": dpi,
        "pngs": pngs,
        "fonts_raw": sorted(fonts_raw),
    }


def build_deck(
    plan: dict,
    out: Path,
    res: dict,
    case: dict = None,
    no_render: bool = False,
    strict_numbers: bool = False,
    dpi: int = 150,
):
    mode = plan.get("mode")
    check(mode in ("create", "edit", "adapt"), f"unsupported mode: {mode!r} (use create, edit, or adapt)")
    deck_ref = plan.get("deck") or plan.get("template")
    check(deck_ref, "missing deck/template path in plan")
    src = Path(deck_ref)
    if not src.exists():
        raise FileNotFoundError(f"missing deck/template file: {src}")

    pr = Presentation(str(src))
    m_before = master_hashes(pr)
    res.update(
        mode=mode,
        source=str(src),
        source_sha256=sha_file(src),
        pages=[],
        changes=[],
        audience=plan["audience"],
        minutes=plan["minutes"],
    )
    issues = res["uncertainty"]
    issues.extend(plan.get("uncertainty", []))
    strict_num = strict_numbers or bool(plan.get("strict_numbers", False))

    check(isinstance(plan.get("count"), int) and plan["count"] > 0, "positive integer count required")
    check(
        len(plan.get("pages", [])) == plan["count"],
        f"page count mismatch: pages={len(plan.get('pages', []))} vs count={plan['count']}",
    )

    before_states = [extract_slide_state(s) for s in pr.slides]
    source_pr = None
    source_states = []
    dropped_samples = []

    if mode == "create":
        if before_states:
            if plan.get("drop_sample_slides"):
                for idx, st in enumerate(before_states, 1):
                    dropped_samples.append(
                        {"sample_slide": idx, "layout": st["layout_name"], "hash": st["hash"]}
                    )
                for idx in range(len(pr.slides) - 1, -1, -1):
                    remove_slide(pr, idx)
                before_states = []
                res["dropped_sample_slides"] = dropped_samples
            else:
                raise ValueError(
                    f"template has {len(before_states)} existing sample slide(s); "
                    f"check template authorization and either use mode='edit' to adapt in place, "
                    f"or set 'drop_sample_slides': true with mode='create' to clear sample slides while preserving masters"
                )
    elif mode == "edit":
        check(
            len(before_states) == plan["count"],
            f"edit mode requires starting deck slide count ({len(before_states)}) == plan count ({plan['count']})",
        )
    elif mode == "adapt":
        src_deck_ref = plan.get("source_deck")
        check(src_deck_ref, "adapt mode requires 'source_deck' path")
        src_deck_path = Path(src_deck_ref)
        if not src_deck_path.exists():
            raise FileNotFoundError(f"missing source_deck file: {src_deck_path}")
        source_pr = Presentation(str(src_deck_path))
        source_states = [extract_slide_state(s) for s in source_pr.slides]
        res["source_deck"] = str(src_deck_path)
        res["source_deck_sha256"] = sha_file(src_deck_path)
        if before_states:
            check(
                plan.get("drop_sample_slides", True) is not False,
                f"target template has {len(before_states)} sample slide(s) and drop_sample_slides=false",
            )
            for idx, st in enumerate(before_states, 1):
                dropped_samples.append(
                    {"sample_slide": idx, "layout": st["layout_name"], "hash": st["hash"]}
                )
            for idx in range(len(pr.slides) - 1, -1, -1):
                remove_slide(pr, idx)
            res["dropped_sample_slides"] = dropped_samples

    per_page_source_slide = []
    unmatched_numbers_all = {}

    for i, row in enumerate(plan["pages"]):
        unknown = sorted(set(row.keys()) - ALLOWED_PAGE_KEYS)
        check(not unknown, f"page {i+1}: unknown plan keys {unknown}")

        for field in ("role", "claim", "sources"):
            check(row.get(field), f"page {i+1}: missing {field}")
        for ref in row["sources"]:
            verify_evidence(ref)

        src_slide_num = None
        src_sl_obj = None
        if mode == "edit":
            sl = pr.slides[i]
            src_slide_num = i + 1
        elif mode == "create":
            check("layout" in row, f"page {i+1}: create mode requires 'layout'")
            sl = pr.slides.add_slide(resolve_layout(pr, row["layout"]))
        else:
            check("layout" in row, f"page {i+1}: adapt mode requires target template 'layout'")
            sl = pr.slides.add_slide(resolve_layout(pr, row["layout"]))
            if "source_slide" in row:
                if row["source_slide"] is not None:
                    src_slide_num = int(row["source_slide"])
            elif i < len(source_pr.slides):
                src_slide_num = i + 1
            if src_slide_num is not None:
                check(
                    1 <= src_slide_num <= len(source_pr.slides),
                    f"page {i+1}: source_slide {src_slide_num} out of range (1..{len(source_pr.slides)})",
                )
                src_sl_obj = source_pr.slides[src_slide_num - 1]
        per_page_source_slide.append(src_slide_num)

        keep = bool(row.get("keep", False))
        if keep:
            check(
                mode == "edit"
                and not any(k in row for k in ("slots", "notes", "picture", "pictures", "cells", "tables", "charts")),
                f"page {i+1}: conflicting keep",
            )
            check(
                sl.has_notes_slide
                and sl.notes_slide.notes_text_frame
                and sl.notes_slide.notes_text_frame.text.strip(),
                f"page {i+1}: kept page lacks notes",
            )
        else:
            check(str(row.get("reason", "")).strip(), f"page {i+1}: missing reason")

            copied_table_map = {}
            preserved_pic_records = []
            preserved_native_records = []
            exclude_keys = set(row.get("exclude_source_shapes", []))
            native_boxes = row.get("native_boxes", {})
            if native_boxes:
                check(isinstance(native_boxes, dict), f"page {i+1}: native_boxes must be an object")

            if mode == "adapt" and src_sl_obj is not None:
                check_source(src_sl_obj, src_slide_num, issues)
                src_table_keys = {shape_key(s) for s in src_sl_obj.shapes if s.has_table}
                bad_native_table_keys = sorted(set(native_boxes.keys()) & src_table_keys)
                check(
                    not bad_native_table_keys,
                    f"page {i+1}: native_boxes cannot contain table key(s) {bad_native_table_keys}; "
                    f"use preserved_table_box or preserved_table_boxes instead",
                )

                # Copy charts, OMML equation shapes, lines/connectors, auto-shapes, and groups
                for obj in src_sl_obj.shapes:
                    ok = shape_key(obj)
                    if ok in exclude_keys:
                        continue
                    should_copy = False
                    kind = None
                    if obj.has_chart and row.get("preserve_charts", True):
                        should_copy = True
                        kind = "chart"
                    elif has_omml(obj) and row.get("preserve_equations", True) and not obj.is_placeholder:
                        should_copy = True
                        kind = "equation"
                    elif (
                        not obj.is_placeholder
                        and not obj.has_table
                        and not is_pic(obj)
                        and obj.shape_type in (
                            MSO_SHAPE_TYPE.AUTO_SHAPE,
                            MSO_SHAPE_TYPE.LINE,
                            MSO_SHAPE_TYPE.FREEFORM,
                            MSO_SHAPE_TYPE.GROUP,
                        )
                        and row.get("preserve_shapes", True)
                    ):
                        should_copy = True
                        kind = str(obj.shape_type)
                    elif (
                        row.get("preserve_text_boxes", False)
                        and obj.shape_type == MSO_SHAPE_TYPE.TEXT_BOX
                        and not obj.is_placeholder
                        and not has_omml(obj)
                    ):
                        should_copy = True
                        kind = "text_box"

                    if should_copy:
                        box = native_boxes.get(ok)
                        if box is not None:
                            rect = _validate_box_in(pr, box, f"native_boxes[{ok}]")
                        else:
                            rect = map_rect_between_decks(obj, source_pr, pr, sl)
                        new_obj = copy_frame(obj, src_sl_obj, sl, rect)
                        preserved_native_records.append(
                            {"source_key": ok, "new_key": shape_key(new_obj), "kind": kind, "name": obj.name}
                        )

                # Preserve native tables with merges, styles, and exact cell formatting
                if row.get("preserve_tables", True):
                    t_idx = 0
                    t_box = row.get("preserved_table_box")
                    t_boxes = row.get("preserved_table_boxes", {})
                    for src_s in src_sl_obj.shapes:
                        if src_s.has_table:
                            sk = shape_key(src_s)
                            if sk in exclude_keys:
                                continue
                            custom = t_boxes.get(sk) or (t_box if t_idx == 0 else None)
                            if custom is not None:
                                _validate_box_in(pr, custom, f"preserved_table_box({sk})")
                            new_tbl_shape = copy_table_to_slide(
                                src_s, src_sl_obj, source_pr, pr, sl, custom_box=custom
                            )
                            copied_table_map[sk] = new_tbl_shape
                            copied_table_map[f"t{t_idx}"] = new_tbl_shape
                            t_idx += 1

                # Preserve pictures losslessly (including crop, flip, rotation, placeholder p:pic)
                picture = row.get("picture", {}) if isinstance(row.get("picture"), dict) else {}
                replaced = picture.get("replace_source")
                originals = [s for s in src_sl_obj.shapes if is_pic(s) and shape_key(s) not in exclude_keys]
                if replaced is not None:
                    check(
                        row.get("preserve_pictures", True)
                        and replaced in {shape_key(s) for s in originals},
                        f"page {i+1}: unknown source picture {replaced}",
                    )
                if row.get("preserve_pictures", True):
                    pic_placeholders = [
                        s
                        for s in sl.shapes
                        if shape_key(s) != picture.get("slot")
                        and s.is_placeholder
                        and s.placeholder_format.type == PP_PLACEHOLDER.PICTURE
                        and s.shape_type == MSO_SHAPE_TYPE.PLACEHOLDER
                    ]
                    ph_i = 0
                    p_box = row.get("preserved_picture_box")
                    p_boxes = row.get("preserved_picture_boxes", {})
                    for p_idx, src_s in enumerate(s for s in originals if shape_key(s) != replaced):
                        sk = shape_key(src_s)
                        if sk in p_boxes:
                            rect = _validate_box_in(pr, p_boxes[sk], f"preserved_picture_boxes[{sk}]")
                        elif p_box is not None and p_idx == 0:
                            rect = _validate_box_in(pr, p_box, f"preserved_picture_box({sk})")
                        elif ph_i < len(pic_placeholders):
                            ph = pic_placeholders[ph_i]
                            ph_i += 1
                            rect = (ph.left, ph.top, ph.width, ph.height)
                            ph._element.getparent().remove(ph._element)
                        else:
                            rect = map_rect_between_decks(src_s, source_pr, pr, sl)
                        _, sz, digest = copy_picture_lossless(src_s, src_sl_obj, sl, rect)
                        preserved_pic_records.append(
                            {
                                "source_key": sk,
                                "sha256": digest,
                                "size_px": list(sz),
                                "transform": picture_crop_info(src_s),
                            }
                        )

                if row.get("inherit_text", False) and not row.get("slots"):
                    dst_slots_tmp = {shape_key(s): s for s in sl.shapes}
                    for src_s in src_sl_obj.shapes:
                        if src_s.has_text_frame and src_s.text.strip() and not has_omml(src_s):
                            sk = shape_key(src_s)
                            if sk in dst_slots_tmp and dst_slots_tmp[sk].has_text_frame:
                                ds = dst_slots_tmp[sk]
                                if not (ds.is_placeholder and ds.placeholder_format.type in PROTECTED_PLACEHOLDER_TYPES):
                                    replace_text(ds.text_frame, src_s.text)

            slots = {shape_key(s): s for s in sl.shapes}
            for k, v in row.get("slots", {}).items():
                check(
                    k in slots,
                    f"page {i+1}: slot '{k}' not found; available: {sorted(slots.keys())}",
                )
                s = slots[k]
                check(
                    s.has_text_frame
                    and (
                        not s.is_placeholder
                        or s.placeholder_format.type
                        not in (*PROTECTED_PLACEHOLDER_TYPES, PP_PLACEHOLDER.PICTURE)
                    ),
                    f"page {i+1}: protected slot {k}",
                )
                replace_text(s.text_frame, v)

            for cell_spec in row.get("cells", []):
                check(len(cell_spec) == 4, f"page {i+1}: cell spec must be [shape_key, row, col, text]")
                k, r_idx, c_idx, v = cell_spec
                check(min(r_idx, c_idx) >= 0, f"page {i+1}: negative table index")
                tbl_shape = copied_table_map.get(k) or slots.get(k)
                check(
                    tbl_shape is not None and tbl_shape.has_table,
                    f"page {i+1}: table '{k}' not found; available tables: "
                    f"{[sk for sk, sh in slots.items() if sh.has_table]}",
                )
                check(
                    r_idx < len(tbl_shape.table.rows) and c_idx < len(tbl_shape.table.columns),
                    f"page {i+1}: table cell ({r_idx},{c_idx}) out of bounds",
                )
                check(not tbl_shape.table.cell(r_idx, c_idx).is_spanned, "edit merged cells at their origin")
                if isinstance(v, list):
                    set_cell_rich_runs(tbl_shape.table.cell(r_idx, c_idx), v)
                else:
                    replace_text(tbl_shape.table.cell(r_idx, c_idx).text_frame, v)

            # Declarative native table creation
            created_tables = []
            for tbl_spec in row.get("tables", []):
                created_tables.append(insert_table_spec(pr, sl, tbl_spec))
            if created_tables:
                row["created_tables"] = created_tables

            # Declarative native chart creation
            created_charts = []
            for ch_spec in row.get("charts", []):
                created_charts.append(insert_chart_spec(pr, sl, ch_spec))
            if created_charts:
                row["created_charts"] = created_charts

            # Single or multiple picture insertion
            pic_list = []
            if "picture" in row:
                pic_list.append(row["picture"])
            if "pictures" in row:
                check(isinstance(row["pictures"], list), f"page {i+1}: pictures must be a list")
                pic_list.extend(row["pictures"])
            for pspec in pic_list:
                if mode == "adapt":
                    check(
                        pspec.get("slot") not in {shape_key(s) for s in sl.shapes if is_pic(s)},
                        "use picture.replace_source for explicit original picture replacement",
                    )
                insert_picture_spec(pr, sl, slots, pspec)
                vis_after_pic = slide_visible_text(sl)
                check(
                    pspec["caption"] in vis_after_pic,
                    f"page {i+1}: missing visible caption '{pspec['caption']}'",
                )

            if preserved_pic_records:
                row["preserved_pictures"] = preserved_pic_records
            if preserved_native_records:
                row["preserved_native"] = preserved_native_records

            refs = " | ".join(f"{s['file']} · {s['locator']}" for s in row["sources"])
            notes_val = row.get("notes")
            if (
                (not notes_val or not str(notes_val).strip())
                and mode == "adapt"
                and src_sl_obj is not None
                and row.get("inherit_notes", True)
            ):
                if src_sl_obj.has_notes_slide and src_sl_obj.notes_slide.notes_text_frame:
                    notes_val = strip_notes_citation_footer(src_sl_obj.notes_slide.notes_text_frame.text).strip()
            if mode == "edit" and "notes" not in row:
                check(
                    sl.has_notes_slide
                    and sl.notes_slide.notes_text_frame
                    and sl.notes_slide.notes_text_frame.text.strip(),
                    f"page {i+1}: no existing notes; supply notes",
                )
            else:
                check(notes_val and str(notes_val).strip(), f"page {i+1}: empty notes")
                sl.notes_slide.notes_text_frame.text = str(notes_val).strip() + "\n" + refs

        visible = slide_visible_text(sl)
        check(row["claim"] in visible, f"claim missing on page {i+1}")
        quoted = " ".join(s["quote"] for s in row["sources"])
        notes_for_num = (
            strip_notes_citation_footer(sl.notes_slide.notes_text_frame.text)
            if (sl.has_notes_slide and sl.notes_slide.notes_text_frame)
            else row.get("notes", "")
        )
        slide_nums = extract_numbers(slide_visible_text(sl, preserve_superscripts=True) + " " + notes_for_num)
        quote_nums = extract_numbers(quoted)
        derived_allowed = {str(x) for x in row.get("derived_numbers", [])}
        unmatched = sorted(slide_nums - quote_nums - derived_allowed)
        if unmatched:
            unmatched_numbers_all[str(i + 1)] = unmatched
            msg = f"page {i+1} verify numbers {unmatched}"
            if strict_num:
                raise ValueError(f"strict number check failed: {msg}")
            issues.append(msg)

        res["pages"].append(dict(page=i + 1, layout_name=sl.slide_layout.name, **row))

    dest = out / "deck.pptx"
    pr.save(str(dest))
    res["artifact"] = dest.name
    res["artifact_sha256"] = sha_file(dest)

    after_pr = Presentation(str(dest))
    check(len(after_pr.slides) == plan["count"], "reopen count mismatch")
    m_after = master_hashes(after_pr)
    check(
        [m["sha256"] for m in m_before] == [m["sha256"] for m in m_after],
        "slide master modified unexpectedly",
    )

    for i, sl in enumerate(after_pr.slides):
        after_st = extract_slide_state(sl)
        src_num = per_page_source_slide[i]
        if mode == "edit":
            before_st = before_states[i]
        elif mode == "adapt" and src_num is not None:
            before_st = source_states[src_num - 1]
        else:
            before_st = None
        row = plan["pages"][i]
        diff_entry = diff_slide_states(
            before_st,
            after_st,
            page_num=i + 1,
            reason=row.get("reason", "keep"),
            source_slide=src_num,
        )
        res["changes"].append(diff_entry)
        check(
            not row.get("keep") or diff_entry["before"] == diff_entry["after"],
            f"page {i+1}: unexpected edit on kept slide",
        )

    save_json(out / "diff.json", res["changes"])
    save_json(out / "evidence.json", res["pages"])
    issues.append(DEFAULT_REVIEW_REMINDER)

    render_info = render_preview(out, len(after_pr.slides), issues, skip_render=no_render, dpi=dpi)
    res["render"] = render_info

    pdf_path = (out / "deck.pdf") if (out / "deck.pdf").exists() else None
    checks = run_deck_checks(after_pr, plan=plan, pdf_path=pdf_path, case=case, master_before=m_before)
    checks["unmatched_numbers"] = unmatched_numbers_all
    checks["native_integrity"] = {
        "lost_charts": [
            {"page": d["page"], "items": d["native_integrity"]["lost_charts"]}
            for d in res["changes"]
            if d["native_integrity"]["lost_charts"]
        ],
        "lost_equations": [
            {"page": d["page"], "items": d["native_integrity"]["lost_equations"]}
            for d in res["changes"]
            if d["native_integrity"]["lost_equations"]
        ],
        "lost_merges": [
            {"page": d["page"], "items": d["native_integrity"]["lost_merges"]}
            for d in res["changes"]
            if d["native_integrity"]["lost_merges"]
        ],
    }
    save_json(out / "checks.json", checks)
    save_json(out / "fonts.json", checks["fonts"])

    for w in checks["pacing"]["warnings"]:
        issues.append(f"pacing: {w}")
    for ne in checks["pacing"]["notes_echo_warnings"]:
        issues.append(f"page {ne['page']}: speaker notes echo visible text ({ne['similarity']})")
    for oob in checks["layout"]["out_of_bounds"]:
        issues.append(f"page {oob['page']}: shape {oob['slot']} out of slide bounds {oob['bbox_in']}")
    for ov in checks["layout"]["overlaps"]:
        issues.append(
            f"page {ov['page']}: overlap between {ov['shapes'][0]} and {ov['shapes'][1]} ({ov['overlap_ratio']})"
        )
    for pd in checks["layout"]["picture_distortions"]:
        issues.append(
            f"page {pd['page']}: picture {pd['slot']} aspect distortion ({pd['rel_error']*100:.1f}%)"
        )
    for to in checks["layout"]["text_overflows"]:
        issues.append(
            f"page {to['page']}: potential text overflow in {to['slot']} (est {to['est_height_pt']}pt > {to['box_height_pt']}pt)"
        )
    for cw in checks["layout"]["contrast_warnings"]:
        issues.append(
            f"page {cw['page']}: low contrast {cw['slot']} ({cw['contrast_ratio']}:1 < {cw['min_required']}:1)"
        )
    for ta in checks["layout"]["truncated_axis_warnings"]:
        issues.append(f"page {ta['page']}: {ta['message']}")
    for ds in checks["layout"]["dense_slides"]:
        issues.append(
            f"page {ds['page']}: dense slide ({ds['words']} words, {ds['cjk_chars']} CJK chars)"
        )
    for uf in checks["fonts"]["unmapped_declared_fonts"]:
        issues.append(f"font check: declared font '{uf}' not found in rendered PDF fonts")

    res["checks_summary"] = {
        "master_intact": checks["master_intact"],
        "pacing_warnings": len(checks["pacing"]["warnings"]),
        "notes_echo_warnings": len(checks["pacing"]["notes_echo_warnings"]),
        "out_of_bounds": len(checks["layout"]["out_of_bounds"]),
        "overlaps": len(checks["layout"]["overlaps"]),
        "text_overflows": len(checks["layout"]["text_overflows"]),
        "picture_distortions": len(checks["layout"]["picture_distortions"]),
        "contrast_warnings": len(checks["layout"]["contrast_warnings"]),
        "truncated_axis_warnings": len(checks["layout"]["truncated_axis_warnings"]),
        "lost_charts": len(checks["native_integrity"]["lost_charts"]),
        "lost_equations": len(checks["native_integrity"]["lost_equations"]),
        "lost_merges": len(checks["native_integrity"]["lost_merges"]),
        "replacement_char_pages": checks["fonts"]["replacement_char_pages"],
        "unmatched_number_pages": sorted(unmatched_numbers_all.keys()),
    }


def cmd_inspect(args):
    p = Path(args.file)
    if not p.exists():
        raise FileNotFoundError(f"missing input file: {p}")
    ext = p.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        txt = _extract_xlsx_text(p)
        sheets = []
        for chunk in txt.split("=== SHEET: ")[1:]:
            title, _, body = chunk.partition(" ===\n")
            lines = body.splitlines()
            sheets.append({"name": title, "rows_count": len(lines), "preview": lines[:12]})
        info = {"kind": "xlsx", "file": str(p), "sha256": sha_file(p), "sheets": sheets}
    elif ext == ".docx":
        txt = _extract_docx_text(p)
        lines = txt.splitlines()
        info = {"kind": "docx", "file": str(p), "sha256": sha_file(p), "line_count": len(lines), "preview": lines[:30]}
    else:
        pr = Presentation(str(p))
        info = inspect_presentation(pr)
    if getattr(args, "out", None):
        save_json(Path(args.out), info)
    print(json.dumps(info, ensure_ascii=False, indent=2))


def cmd_build(args):
    plan_path = Path(args.file)
    out = Path(args.out).resolve()
    out.mkdir(exist_ok=True, parents=True)
    check(not any(out.iterdir()), "use empty output directory for each version")

    res = dict(status="partial", uncertainty=[])
    code = 0
    case = {}
    try:
        if not plan_path.exists():
            raise FileNotFoundError(f"missing plan file: {plan_path}")
        plan = read_json(plan_path)
        case_path = Path(args.case) if args.case else None
        if args.case and not case_path.is_file():
            raise FileNotFoundError(str(case_path))
        if case_path and case_path.exists():
            case = read_json(case_path)
        else:
            case = plan
        res.update(plan.get("contract_values", {}))
        res.update(case_id=case["case_id"], status="partial", uncertainty=[])
        check(case["case_id"] == plan["case_id"], "case_id mismatch")
        save_json(out / "plan.json", plan)
        case_digest_pre = sha_bytes(json.dumps(case, sort_keys=True).encode("utf8"))
        prev_cwd = Path.cwd()
        try:
            os.chdir(plan_path.resolve().parent)
            build_deck(
                plan,
                out,
                res,
                case=case,
                no_render=getattr(args, "no_render", False),
                strict_numbers=getattr(args, "strict_numbers", False),
                dpi=getattr(args, "dpi", 150),
            )
        finally:
            os.chdir(prev_cwd)
        res["case_digest"] = case_digest_pre
        res["build_files"] = {n: sha_file(out / n) for n in AUDIT_FILES if (out / n).is_file()}
        contract_check = validate_output_contract(case.get("output_contract", {}), res)
        res["contract_check"] = contract_check
        res["missing_fields"] = contract_check["missing_fields"]
    except Exception as err:
        code = 1
        res["status"] = (
            "partial"
            if (out / "deck.pptx").exists()
            else "missing_material"
            if isinstance(err, FileNotFoundError)
            else "failed"
        )
        res["error"] = {"type": type(err).__name__, "message": str(err)}
        res["uncertainty"].append(repr(err))
        if case.get("output_contract"):
            cc = validate_output_contract(case["output_contract"], res)
            res["contract_check"] = cc
            res["missing_fields"] = cc["missing_fields"]
        (out / "error.log").write_text(traceback.format_exc(), encoding="utf8")

    save_json(out / "result.json", res)
    print(res["status"], res["uncertainty"])
    raise SystemExit(code)


def verify_delivery(out: Path, res: dict, blockers: list):
    import fitz

    def require(value, message):
        if not value:
            blockers.append(message)

    def load(name):
        return read_json(out / name)

    digests = res.get("build_files", {})
    for name in AUDIT_FILES:
        path = out / name
        require(
            path.is_file() and not path.is_symlink() and digests.get(name) == sha_file(path),
            "missing or changed since build: " + name,
        )
    require(
        res.get("artifact") == "deck.pptx"
        and res.get("artifact_sha256") == digests.get("deck.pptx")
        and digests.get("deck.pptx") is not None,
        "invalid source deck binding",
    )
    if blockers:
        return
    report = load("checks.json")
    require(
        isinstance(report, dict)
        and report.get("master_intact") is True
        and isinstance(report.get("masters"), list)
        and report["masters"]
        and isinstance(report.get("pacing", {}).get("warnings"), list)
        and isinstance(report.get("fonts", {}).get("replacement_char_pages"), list)
        and all(
            isinstance(report.get("layout", {}).get(k), list)
            for k in ("overlaps", "out_of_bounds", "picture_distortions", "text_overflows", "dense_slides")
        )
        and report["fonts"] == load("fonts.json"),
        "incomplete checks.json",
    )
    count = len(Presentation(str(out / "deck.pptx")).slides)
    require(count == load("plan.json").get("count") and count > 0, "invalid page count")
    for filename, field in [("diff.json", "changes"), ("evidence.json", "pages")]:
        rows = load(filename)
        require(
            isinstance(rows, list)
            and len(rows) == count
            and rows == res.get(field)
            and all(x.get("page") == n for n, x in enumerate(rows, 1)),
            filename + " does not match result",
        )
    render = res.get("render", {})
    dpi = render.get("dpi", 150)
    require(
        render.get("status") == "ok"
        and render.get("pdf_sha256") == digests["deck.pdf"]
        and render.get("pdf_pages") == count
        and isinstance(dpi, int)
        and 72 <= dpi <= 400,
        "invalid PDF build record",
    )
    names = [f"page-{i}.png" for i in range(1, count + 1)]
    require(
        render.get("pngs") == names and set(names) == {p.name for p in out.glob("page-*.png")},
        "unexpected preview set",
    )
    with fitz.open(out / "deck.pdf") as doc:
        require(len(doc) == count and not doc.is_repaired, "invalid PDF")
        for page, name in zip(doc, names):
            pix = page.get_pixmap(dpi=dpi)
            with Image.open(out / name) as im:
                require(
                    im.format == "PNG"
                    and im.mode == "RGB"
                    and im.size == (pix.width, pix.height)
                    and im.tobytes() == pix.samples
                    and not (out / name).is_symlink(),
                    name + " is not the verified PDF page",
                )


def cmd_finalize(args):
    out = Path(args.out_dir).resolve()
    res_path = out / "result.json"
    check(res_path.exists(), f"missing {res_path}; run build first")
    res = read_json(res_path)
    try:
        plan = read_json(out / "plan.json")
    except Exception:
        plan = {}
    case_path = Path(args.case) if args.case else None
    case = read_json(case_path) if (case_path and case_path.exists()) else plan

    if args.values:
        vals = read_json(Path(args.values))
        check(isinstance(vals, dict), "--values file must be a JSON object")
        for key in (
            "case_id",
            "source_sha256",
            "source_deck_sha256",
            "artifact_sha256",
            "artifact",
            "build_files",
            "case_digest",
            "pages",
            "changes",
            "render",
            "checks_summary",
            "status",
            "finalize",
            "artifacts",
        ):
            if key in vals and vals[key] != res.get(key):
                raise ValueError(f"cannot override audit field {key}")
        res.update(vals)

    blockers = []
    artifacts = {}
    if res.get("case_digest") != sha_bytes(json.dumps(case, sort_keys=True).encode("utf8")):
        blockers.append("use the original build case")
    if args.case and not case_path.is_file():
        blockers.append("missing requested case file")

    def record_file(name: str):
        p = out / name
        if p.exists():
            artifacts[name] = {
                "exists": True,
                "bytes": p.stat().st_size,
                "sha256": sha_file(p),
            }
            return p
        artifacts[name] = {"exists": False}
        return None

    for fn in ("deck.pptx", "diff.json", "evidence.json", "checks.json", "fonts.json", "deck.pdf"):
        record_file(fn)

    actual_slides = len(res.get("pages", []))
    for idx in range(1, actual_slides + 1):
        record_file(f"page-{idx}.png")
    try:
        verify_delivery(out, res, blockers)
        if not blockers:
            for entry in read_json(out / "diff.json"):
                if entry.get("reason") == "keep" and entry["before"] != entry["after"]:
                    blockers.append(f"kept slide {entry['page']} changed")
            checks = read_json(out / "checks.json")
            if not args.acknowledge_warnings:
                for label, items in [("replacement characters", checks["fonts"]["replacement_char_pages"])] + [
                    (k, checks["layout"][k]) for k in ("overlaps", "out_of_bounds", "picture_distortions")
                ]:
                    if items:
                        blockers.append(f"{label} detected ({len(items)})")
                ni = checks.get("native_integrity", {})
                for k in ("lost_charts", "lost_equations", "lost_merges"):
                    if ni.get(k):
                        blockers.append(f"{k} detected ({len(ni[k])})")
    except Exception as exc:
        blockers.append(f"invalid delivery: {exc}")

    if case.get("case_id") and res.get("case_id") != case["case_id"]:
        blockers.append(f"case_id mismatch: {res.get('case_id')} != {case['case_id']}")

    requested_status = args.status or "ok"
    is_complete_req = requested_status.lower() in COMPLETE_STATUSES
    check(
        is_complete_req or requested_status in ("partial", "failed", "missing_material"),
        "invalid status",
    )

    reviewed_pages = []
    if args.reviewed_pages:
        for tok in args.reviewed_pages.split(","):
            tok = tok.strip()
            if tok:
                reviewed_pages.append(int(tok))
    if is_complete_req:
        if not (args.review_note and args.review_note.strip()):
            blockers.append("non-empty --review-note is required to mark status complete")
        if actual_slides:
            expected_set = set(range(1, actual_slides + 1))
            if set(reviewed_pages) != expected_set:
                blockers.append(
                    f"--reviewed-pages {sorted(set(reviewed_pages))} does not cover all pages 1..{actual_slides}"
                )

    res["artifacts"] = artifacts
    candidate = dict(res)
    candidate["status"] = requested_status
    contract_check = validate_output_contract(case.get("output_contract", {}), candidate)
    if not contract_check["valid"]:
        if contract_check["missing_fields"]:
            blockers.append(f"output_contract missing_fields: {contract_check['missing_fields']}")
        if contract_check["type_errors"]:
            blockers.append(f"output_contract type_errors: {contract_check['type_errors']}")

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    res["contract_check"] = contract_check
    res["missing_fields"] = contract_check["missing_fields"]

    exit_code = 0
    if is_complete_req and blockers:
        res["status"] = "partial"
        res["finalize"] = {
            "requested_status": requested_status,
            "promoted": False,
            "blockers": blockers,
            "checked_utc": now_utc,
        }
        for b in blockers:
            msg = f"finalize blocker: {b}"
            if msg not in res["uncertainty"]:
                res["uncertainty"].append(msg)
        exit_code = 2
    else:
        res["status"] = requested_status
        if is_complete_req:
            res["uncertainty"] = [
                u for u in res.get("uncertainty", [])
                if u != DEFAULT_REVIEW_REMINDER and not u.startswith("finalize blocker:")
            ]
        res["finalize"] = {
            "requested_status": requested_status,
            "promoted": is_complete_req,
            "blockers": [],
            "reviewed_pages": reviewed_pages or list(range(1, actual_slides + 1)),
            "review_note": (args.review_note or "").strip(),
            "acknowledge_warnings": bool(args.acknowledge_warnings),
            "finalized_utc": now_utc,
        }

    save_json(res_path, res)
    print(res["status"], res["finalize"])
    raise SystemExit(exit_code)


def cmd_diff(args):
    p1 = Path(args.before)
    p2 = Path(args.after)
    if not p1.exists():
        raise FileNotFoundError(f"missing before pptx: {p1}")
    if not p2.exists():
        raise FileNotFoundError(f"missing after pptx: {p2}")
    pr1 = Presentation(str(p1))
    pr2 = Presentation(str(p2))
    m1 = master_hashes(pr1)
    m2 = master_hashes(pr2)
    s1 = [extract_slide_state(s) for s in pr1.slides]
    s2 = [extract_slide_state(s) for s in pr2.slides]
    max_n = max(len(s1), len(s2))
    slides_diff = []
    for i in range(max_n):
        b = s1[i] if i < len(s1) else None
        a = s2[i] if i < len(s2) else None
        slides_diff.append(diff_slide_states(b, a, page_num=i + 1, reason="diff"))
    report = {
        "before_file": str(p1),
        "after_file": str(p2),
        "before_sha256": sha_file(p1),
        "after_sha256": sha_file(p2),
        "before_slide_count": len(s1),
        "after_slide_count": len(s2),
        "masters_identical": [m["sha256"] for m in m1] == [m["sha256"] for m in m2],
        "changed_pages": [d["page"] for d in slides_diff if d["changed"]],
        "unchanged_pages": [d["page"] for d in slides_diff if not d["changed"]],
        "slides": slides_diff,
    }
    if args.out:
        save_json(Path(args.out), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def cmd_check(args):
    p = Path(args.pptx)
    if not p.exists():
        raise FileNotFoundError(f"missing pptx: {p}")
    pr = Presentation(str(p))
    plan = read_json(Path(args.plan)) if args.plan and Path(args.plan).exists() else None
    case = read_json(Path(args.case)) if args.case and Path(args.case).exists() else None
    checks = run_deck_checks(pr, plan=plan, pdf_path=args.pdf, case=case)
    if args.out:
        save_json(Path(args.out), checks)
    print(json.dumps(checks, ensure_ascii=False, indent=2))


def cmd_rollback(args):
    src = Path(args.source_dir).resolve()
    dst = Path(args.target_dir).resolve()
    check(src.is_dir() and (src / "result.json").is_file(), f"invalid snapshot dir: {src}")
    res = read_json(src / "result.json")
    for name, digest in res.get("build_files", {}).items():
        fp = src / name
        check(fp.is_file() and sha_file(fp) == digest, f"snapshot integrity failed for {name}")
    dst.mkdir(parents=True, exist_ok=True)
    check(not any(dst.iterdir()), f"rollback target must be empty: {dst}")
    shutil.copytree(src, dst, dirs_exist_ok=True)
    out_info = {
        "status": "ok",
        "rolled_back_from": str(src),
        "target_dir": str(dst),
        "artifact_sha256": res.get("artifact_sha256"),
        "verified_files": sorted(res.get("build_files", {}).keys()),
    }
    save_json(dst / "rollback.json", out_info)
    print(json.dumps(out_info, ensure_ascii=False, indent=2))


def cmd_extract_pdf(args):
    import fitz

    pdf_path = Path(args.pdf)
    out = Path(args.out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if not pdf_path.exists():
        raise FileNotFoundError(f"missing PDF: {pdf_path}")

    try:
        doc = fitz.open(pdf_path)
    except Exception as err:
        manifest = {"status": "failed", "pdf": str(pdf_path), "error": repr(err)}
        save_json(out / "manifest.json", manifest)
        print("failed", repr(err))
        raise SystemExit(1)

    with doc:
        if len(doc) == 0:
            manifest = {
                "status": "failed",
                "pdf": str(pdf_path),
                "sha256": sha_file(pdf_path),
                "pages": 0,
                "error": "corrupted or empty PDF (0 pages)",
            }
            save_json(out / "manifest.json", manifest)
            print("failed corrupted or empty PDF (0 pages)")
            raise SystemExit(1)

        img_dir = out / "images"
        pages_dir = out / "pages"
        all_text_parts = []
        page_records = []
        extracted_images = []
        extracted_tables = []
        seen_xrefs = set()

        for page_num, page in enumerate(doc, 1):
            raw_txt = page.get_text()
            norm_txt = unicodedata.normalize("NFKC", raw_txt)
            all_text_parts.append(f"=== PAGE {page_num} ===\n{norm_txt.strip()}\n")
            imgs = page.get_images(full=True)
            pw_pt = float(page.rect.width) or 1.0
            ph_pt = float(page.rect.height) or 1.0

            captions = []
            try:
                blocks = page.get_text("blocks")
                for blk in blocks:
                    btxt = unicodedata.normalize("NFKC", blk[4]).strip()
                    first_ln = btxt.splitlines()[0].strip() if btxt else ""
                    if first_ln and CAPTION_RE.match(first_ln):
                        captions.append(
                            {
                                "text": first_ln[:240],
                                "bbox_norm": [
                                    round(blk[0] / pw_pt, 4),
                                    round(blk[1] / ph_pt, 4),
                                    round(blk[2] / pw_pt, 4),
                                    round(blk[3] / ph_pt, 4),
                                ],
                            }
                        )
            except Exception:
                captions = [
                    {"text": ln.strip()[:240], "bbox_norm": None}
                    for ln in norm_txt.splitlines()
                    if CAPTION_RE.match(ln.strip())
                ]

            # Extract structured tables with PyMuPDF find_tables (filtering 1x1 noise)
            page_table_count = 0
            if hasattr(page, "find_tables"):
                try:
                    tf = page.find_tables()
                    for ti, tbl in enumerate(tf.tables, 1):
                        rows = tbl.extract()
                        if not rows or len(rows) < 2 or len(rows[0]) < 2:
                            continue
                        clean_rows = [
                            ["" if c is None else unicodedata.normalize("NFKC", str(c)).replace("\n", " ").strip() for c in r]
                            for r in rows
                        ]
                        non_empty = sum(1 for r in clean_rows for c in r if c)
                        if non_empty < 4:
                            continue
                        bb = tbl.bbox
                        extracted_tables.append(
                            {
                                "page": page_num,
                                "table_index": ti,
                                "rows_count": len(clean_rows),
                                "cols_count": len(clean_rows[0]),
                                "bbox_norm": [
                                    round(bb[0] / pw_pt, 4),
                                    round(bb[1] / ph_pt, 4),
                                    round(bb[2] / pw_pt, 4),
                                    round(bb[3] / ph_pt, 4),
                                ],
                                "rows": clean_rows,
                            }
                        )
                        page_table_count += 1
                except Exception:
                    pass

            likely_scanned = len(norm_txt.strip()) < 20 and len(imgs) > 0
            page_records.append(
                {
                    "page": page_num,
                    "width_pt": round(pw_pt, 1),
                    "height_pt": round(ph_pt, 1),
                    "char_count": len(norm_txt.strip()),
                    "image_count": len(imgs),
                    "table_count": page_table_count,
                    "likely_scanned": likely_scanned,
                    "captions": captions,
                }
            )
            if args.render_pages:
                pages_dir.mkdir(exist_ok=True)
                page.get_pixmap(dpi=args.dpi).save(str(pages_dir / f"page-{page_num}.png"))

            for img_i, img_info in enumerate(imgs, 1):
                xref = img_info[0]
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                try:
                    base = doc.extract_image(xref)
                    ext = base.get("ext", "png")
                    blob = base["image"]
                    w, h = base.get("width", 0), base.get("height", 0)
                    if w < 32 or h < 32:
                        continue
                    img_dir.mkdir(exist_ok=True)
                    fname = f"p{page_num}_img{img_i}.{ext}"
                    fpath = img_dir / fname
                    fpath.write_bytes(blob)
                    rects = [
                        [round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)]
                        for r in page.get_image_rects(xref)
                    ]
                    extracted_images.append(
                        {
                            "file": f"images/{fname}",
                            "page": page_num,
                            "xref": xref,
                            "size_px": [w, h],
                            "sha256": sha_bytes(blob),
                            "rects_pt": rects,
                        }
                    )
                except Exception:
                    continue

        (out / "text.txt").write_text("\n".join(all_text_parts), encoding="utf8")
        save_json(out / "pages.json", page_records)
        save_json(out / "tables.json", extracted_tables)
        manifest = {
            "status": "ok",
            "pdf": str(pdf_path),
            "sha256": sha_file(pdf_path),
            "page_count": len(doc),
            "scanned_pages": [r["page"] for r in page_records if r["likely_scanned"]],
            "extracted_images": extracted_images,
            "extracted_tables_count": len(extracted_tables),
            "rendered_pages": bool(args.render_pages),
        }
        save_json(out / "manifest.json", manifest)
        print(json.dumps(manifest, ensure_ascii=False, indent=2))


def cmd_crop_pdf(args):
    import fitz

    pdf_path = Path(args.pdf)
    if not pdf_path.exists():
        raise FileNotFoundError(f"missing PDF: {pdf_path}")
    coords = [float(x.strip()) for x in args.box.split(",")]
    check(len(coords) == 4, "box must be x0,y0,x1,y1 (normalized 0..1 fractions of page width/height)")
    x0, y0, x1, y1 = coords
    check(
        0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0,
        "box fractions must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1",
    )

    out_png = Path(args.out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open(pdf_path) as doc:
        check(len(doc) > 0, f"corrupted or empty PDF: {pdf_path}")
        check(1 <= args.page <= len(doc), f"bad PDF page {args.page} (1..{len(doc)})")
        page = doc[args.page - 1]
        r = page.rect
        clip = fitz.Rect(r.width * x0, r.height * y0, r.width * x1, r.height * y1)
        pix = page.get_pixmap(clip=clip, dpi=args.dpi)
        pix.save(str(out_png))

    sidecar = {
        "source_pdf": str(pdf_path),
        "source_pdf_sha256": sha_file(pdf_path),
        "page": args.page,
        "box_norm": [x0, y0, x1, y1],
        "dpi": args.dpi,
        "output_png": str(out_png),
        "output_sha256": sha_file(out_png),
        "size_px": [pix.width, pix.height],
    }
    save_json(out_png.with_suffix(out_png.suffix + ".provenance.json"), sidecar)
    print(json.dumps(sidecar, ensure_ascii=False, indent=2))


SUBCOMMANDS = {"inspect", "build", "finalize", "diff", "check", "rollback", "extract-pdf", "crop-pdf"}


def build_parser():
    p = argparse.ArgumentParser(
        description="Evidence-bound academic PPTX build, edit, adapt, diff, audit, rollback, and finalize CLI."
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="Inspect masters, polarity, layouts, slots, tables, charts, formulas, pictures")
    p_ins.add_argument("file", type=Path)
    p_ins.add_argument("--out", type=Path)
    p_ins.set_defaults(func=cmd_inspect)

    p_bld = sub.add_parser("build", help="Generate (create), locally edit (edit), or cross-template adapt (adapt) a PPTX")
    p_bld.add_argument("file", type=Path)
    p_bld.add_argument("out", type=Path)
    p_bld.add_argument(
        "--case",
        type=Path,
        default=Path("/input/case.json") if Path("/input/case.json").exists() else None,
    )
    p_bld.add_argument("--no-render", action="store_true")
    p_bld.add_argument("--strict-numbers", action="store_true")
    p_bld.add_argument("--dpi", type=int, default=150)
    p_bld.set_defaults(func=cmd_build)

    p_fin = sub.add_parser("finalize", help="Verify real artifacts + dynamic output_contract and finalize result.json")
    p_fin.add_argument("out_dir", type=Path)
    p_fin.add_argument(
        "--case",
        type=Path,
        default=Path("/input/case.json") if Path("/input/case.json").exists() else None,
    )
    p_fin.add_argument("--values", type=Path, help="JSON file with additional output_contract field values")
    p_fin.add_argument("--status", type=str, default="ok")
    p_fin.add_argument("--review-note", type=str, default="")
    p_fin.add_argument("--reviewed-pages", type=str, default="", help="Comma-separated 1-based reviewed page numbers")
    p_fin.add_argument("--acknowledge-warnings", action="store_true")
    p_fin.set_defaults(func=cmd_finalize)

    p_dif = sub.add_parser("diff", help="Compute slide-by-slide semantic and native-object diff between two PPTX files")
    p_dif.add_argument("before", type=Path)
    p_dif.add_argument("after", type=Path)
    p_dif.add_argument("--out", type=Path)
    p_dif.set_defaults(func=cmd_diff)

    p_chk = sub.add_parser("check", help="Run layout, contrast, axis, notes-echo, pacing, master, and font checks")
    p_chk.add_argument("pptx", type=Path)
    p_chk.add_argument("--plan", type=Path)
    p_chk.add_argument("--case", type=Path)
    p_chk.add_argument("--pdf", type=Path)
    p_chk.add_argument("--out", type=Path)
    p_chk.set_defaults(func=cmd_check)

    p_rb = sub.add_parser("rollback", help="Verify and restore a previous build snapshot directory into an empty target")
    p_rb.add_argument("source_dir", type=Path)
    p_rb.add_argument("target_dir", type=Path)
    p_rb.set_defaults(func=cmd_rollback)

    p_pdf = sub.add_parser("extract-pdf", help="Extract page-indexed UTF-8 text, structured tables, caption bboxes, and images")
    p_pdf.add_argument("pdf", type=Path)
    p_pdf.add_argument("out_dir", type=Path)
    p_pdf.add_argument("--render-pages", action="store_true")
    p_pdf.add_argument("--dpi", type=int, default=150)
    p_pdf.set_defaults(func=cmd_extract_pdf)

    p_crp = sub.add_parser("crop-pdf", help="Crop a vector/raster figure region from a PDF page with SHA-256 provenance")
    p_crp.add_argument("pdf", type=Path)
    p_crp.add_argument("page", type=int)
    p_crp.add_argument("box", type=str, help="Normalized x0,y0,x1,y1 in 0..1")
    p_crp.add_argument("out_png", type=Path)
    p_crp.add_argument("--dpi", type=int, default=200)
    p_crp.set_defaults(func=cmd_crop_pdf)

    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in SUBCOMMANDS and not argv[0].startswith("-"):
        pos = [a for a in argv if not a.startswith("-")]
        if len(pos) == 1 and not any(a in ("--case", "--no-render", "--strict-numbers") for a in argv):
            argv = ["inspect"] + argv
        else:
            argv = ["build"] + argv
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
