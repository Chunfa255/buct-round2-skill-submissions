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
import zipfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

from lxml import etree
from PIL import Image, ImageChops
from pptx import Presentation
from pptx.chart.data import BubbleChartData, CategoryChartData, XyChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE, MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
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
    "edit_charts",
    "text_boxes",
    "shapes",
    "remove_shapes",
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
    "created_text_boxes",
    "created_shapes",
    "edited_charts",
    "removed_shapes",
    "dropped_text_boxes",
    "sha256",
}

ALLOWED_TABLE_KEYS = {
    "box", "rows", "merges", "col_widths", "row_heights", "col_aligns",
    "font_pt", "font_name", "header_fill", "header_text_color",
    "row_alt_fill", "body_fill", "body_text_color", "bold_header",
    "border_style", "border_color", "header_border_color",
    "valign", "margin_lr_in", "margin_tb_in",
}
ALLOWED_CHART_KEYS = {
    "type", "box", "title", "title_font_pt", "categories", "series",
    "y_min", "y_max", "x_min", "x_max", "major_unit", "x_title", "y_title",
    "show_data_labels", "data_label_position", "show_legend", "legend_position",
    "colors", "number_format", "gap_width", "font_name", "font_pt",
    "show_gridlines",
}
ALLOWED_EDIT_CHART_KEYS = ALLOWED_CHART_KEYS | {"key", "points"} - {"box"}
ALLOWED_TEXTBOX_KEYS = {
    "box", "text", "runs", "paragraphs", "font_name", "font_pt", "color",
    "bold", "italic", "align", "valign", "fill", "border_color", "border_pt",
    "accent_bar_color", "accent_bar_width_in", "margin_in", "line_spacing",
    "space_after_pt", "shape", "bullet", "word_wrap",
}
ALLOWED_SHAPE_KEYS = {
    "kind", "box", "from", "to", "fill", "border_color", "border_pt",
    "text", "font_name", "font_pt", "color", "bold", "italic", "align", "valign",
}
ALLOWED_PICTURE_KEYS = {
    "file", "caption", "slot", "box", "replace_source", "caption_box",
    "auto_caption", "caption_font_pt", "caption_color", "caption_align",
    "caption_italic", "border_color", "border_pt", "sha256", "size_px",
}

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A14_NS = "http://schemas.microsoft.com/office/drawing/2010/main"
DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
ASVG_NS = "http://schemas.microsoft.com/office/drawing/2016/SVG/main"
NS_MAP = {
    "a": A_NS, "c": C_NS, "p": P_NS, "r": R_NS,
    "m": M_NS, "a14": A14_NS, "dgm": DGM_NS, "asvg": ASVG_NS,
}

ACADEMIC_PALETTE = [
    "#1F4E79", "#0D9488", "#D97706", "#DC2626", "#475569", "#6D28D9", "#2563EB",
]

SUPERSCRIPT_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
SUPERSCRIPT_SEQ_RE = re.compile(r"(10)([⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+)")
SCI_POWER_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[×xX\*]\s*10\^\s*\(?([−+-]?\d+)\)?")
POW10_RE = re.compile(r"(?<![\d×xX\*A-Za-z])10\^\s*\(?([−+-]?\d+)\)?")

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[.'/-][A-Za-z0-9]+)*")
SUBSET_PREFIX_RE = re.compile(r"^[A-Z]{6}\+")
# Number extraction: handle unary minus only in true numeric contexts (NOT hyphenated words like at-most-20-ms).
# Covers quotes, CJK punctuation, dashes, caret, leading decimals (.66), thousands separators, scientific notation, and % / ‰.
NUM_TOKEN_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[{=<>≤≥:;,~≈±+*/×÷\"'“”‘’。、「」『』【】《》—–‐^|]))([−+-]?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?:([eE][+-]?\d+))?([%‰]?)"
    r"|(?:(?<=^)|(?<=[\s(\[{=<>≤≥:;,~≈±+*/×÷\"'“”‘’。、「」『』【】《》—–‐^|]))([−+-]?)\.(\d+)(?:([eE][+-]?\d+))?([%‰]?)"
    r"|(?<=[A-Za-z_-])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?:([eE][+-]?\d+))?([%‰]?)"
)
CAPTION_RE = re.compile(
    r"^(?:(Figure|Fig\.?|Table|Equation|Eq\.?|图|表|式)\s*\(?\d+(?:\.\d+)?[A-Za-z]?\)?)\s*(?:[:.：—–-]|$)",
    re.I,
)
PLACEHOLDER_TOKEN_RE = re.compile(
    r"(?:click to add (?:title|text|subtitle)|lorem ipsum|\{\{[^}]+\}\}|\[insert[^\]]*\]|<placeholder>|\b(?:TODO|TBD)\b)",
    re.I,
)
CHART_TYPE_MAP = {
    "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "column_clustered": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "column_stacked": XL_CHART_TYPE.COLUMN_STACKED,
    "column_stacked_100": XL_CHART_TYPE.COLUMN_STACKED_100,
    "bar": XL_CHART_TYPE.BAR_CLUSTERED,
    "bar_clustered": XL_CHART_TYPE.BAR_CLUSTERED,
    "bar_stacked": XL_CHART_TYPE.BAR_STACKED,
    "bar_stacked_100": XL_CHART_TYPE.BAR_STACKED_100,
    "line": XL_CHART_TYPE.LINE_MARKERS,
    "line_plain": XL_CHART_TYPE.LINE,
    "line_markers": XL_CHART_TYPE.LINE_MARKERS,
    "scatter": XL_CHART_TYPE.XY_SCATTER_LINES,
    "scatter_markers": XL_CHART_TYPE.XY_SCATTER,
    "scatter_straight": XL_CHART_TYPE.XY_SCATTER_LINES_NO_MARKERS,
    "xy": XL_CHART_TYPE.XY_SCATTER_LINES,
    "area": XL_CHART_TYPE.AREA,
    "area_stacked": XL_CHART_TYPE.AREA_STACKED,
    "pie": XL_CHART_TYPE.PIE,
    "doughnut": XL_CHART_TYPE.DOUGHNUT,
    "bubble": XL_CHART_TYPE.BUBBLE,
}
ALIGN_MAP = {
    "left": PP_ALIGN.LEFT,
    "center": PP_ALIGN.CENTER,
    "right": PP_ALIGN.RIGHT,
    "justify": PP_ALIGN.JUSTIFY,
}
VALIGN_MAP = {
    "top": MSO_ANCHOR.TOP,
    "middle": MSO_ANCHOR.MIDDLE,
    "bottom": MSO_ANCHOR.BOTTOM,
}
LEGEND_POS_MAP = {
    "bottom": XL_LEGEND_POSITION.BOTTOM,
    "top": XL_LEGEND_POSITION.TOP,
    "left": XL_LEGEND_POSITION.LEFT,
    "right": XL_LEGEND_POSITION.RIGHT,
    "corner": XL_LEGEND_POSITION.CORNER,
}
LABEL_POS_MAP = {
    "outside_end": XL_LABEL_POSITION.OUTSIDE_END,
    "inside_end": XL_LABEL_POSITION.INSIDE_END,
    "center": XL_LABEL_POSITION.CENTER,
    "above": XL_LABEL_POSITION.ABOVE,
    "below": XL_LABEL_POSITION.BELOW,
    "left": XL_LABEL_POSITION.LEFT,
    "right": XL_LABEL_POSITION.RIGHT,
    "best_fit": XL_LABEL_POSITION.BEST_FIT,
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


def _group_child_transform(grp_el):
    """Return (gl, gt, gw, gh, chol, chot, chow, choh) for a p:grpSp element."""
    xfrms = _xpath(grp_el, "./p:grpSpPr/a:xfrm")
    if not xfrms:
        return None
    xf = xfrms[0]
    off = xf.find(qn("a:off"))
    ext = xf.find(qn("a:ext"))
    choff = xf.find(qn("a:chOff"))
    chext = xf.find(qn("a:chExt"))
    if off is None or ext is None:
        return None
    gl, gt = int(off.get("x", 0)), int(off.get("y", 0))
    gw, gh = int(ext.get("cx", 0)), int(ext.get("cy", 0))
    chol = int(choff.get("x", gl)) if choff is not None else gl
    chot = int(choff.get("y", gt)) if choff is not None else gt
    chow = int(chext.get("cx", gw)) if chext is not None else gw
    choh = int(chext.get("cy", gh)) if chext is not None else gh
    return gl, gt, gw, gh, chol, chot, chow, choh


def iter_shapes_with_abs_box(shapes, _map_fn=None, _depth: int = 0):
    """Yield (shape, abs_bbox_in, in_group) recursing inside GROUP shapes."""
    for s in shapes:
        l = float(s.left or 0)
        t = float(s.top or 0)
        w = float(s.width or 0)
        h = float(s.height or 0)
        if _map_fn is not None:
            al, at, aw, ah = _map_fn(l, t, w, h)
        else:
            al, at, aw, ah = l, t, w, h
        bbox = [round(al / EMU_PER_INCH, 3), round(at / EMU_PER_INCH, 3), round(aw / EMU_PER_INCH, 3), round(ah / EMU_PER_INCH, 3)]
        yield s, bbox, (_depth > 0)
        if _shape_type_safe(s) == MSO_SHAPE_TYPE.GROUP and hasattr(s, "shapes"):
            gt = _group_child_transform(s._element)
            if gt is not None:
                gl, gt_y, gw, gh, chol, chot, chow, choh = gt
                sx = (gw / chow) if chow > 0 else 1.0
                sy = (gh / choh) if choh > 0 else 1.0
                parent_fn = _map_fn

                def child_map(cl, ct, cw, ch, _gl=gl, _gt=gt_y, _chol=chol, _chot=chot, _sx=sx, _sy=sy, _pf=parent_fn):
                    nl = _gl + (cl - _chol) * _sx
                    nt = _gt + (ct - _chot) * _sy
                    nw = cw * _sx
                    nh = ch * _sy
                    return _pf(nl, nt, nw, nh) if _pf is not None else (nl, nt, nw, nh)

                yield from iter_shapes_with_abs_box(s.shapes, child_map, _depth + 1)
            else:
                yield from iter_shapes_with_abs_box(s.shapes, _map_fn, _depth + 1)


def iter_shapes_recursive(shapes):
    for s, _, _ in iter_shapes_with_abs_box(shapes):
        yield s


def is_pic(s) -> bool:
    return etree.QName(s._element).localname == "pic"


def _shape_type_safe(s):
    try:
        return s.shape_type
    except NotImplementedError:
        return None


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
    if isinstance(val, float):
        if val.is_integer():
            return str(int(val))
        return f"{val:.10g}"
    txt = str(val).strip()
    if re.fullmatch(r"[+-]?\d+\.0+", txt):
        return re.sub(r"\.0+", "", txt)
    # Clean IEEE-754 Excel cache artifacts such as 79.599999999999994 -> 79.6
    if re.fullmatch(r"[+-]?\d+\.\d{12,}", txt):
        try:
            fv = float(txt)
            if math.isfinite(fv):
                short = f"{fv:.10g}"
                if abs(float(short) - fv) <= 1e-9 * max(1.0, abs(fv)):
                    return re.sub(r"\.0+$", "", short)
        except Exception:
            pass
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
        for s in iter_shapes_recursive(sl.shapes):
            if s.has_text_frame:
                for p in s.text_frame.paragraphs:
                    if p.font.name and not p.font.name.startswith("+"):
                        declared.add(p.font.name)
                    for r in p.runs:
                        if r.font.name and not r.font.name.startswith("+"):
                            declared.add(r.font.name)
            if s.has_table:
                for cell in s.table.iter_cells():
                    for p in cell.text_frame.paragraphs:
                        if p.font.name and not p.font.name.startswith("+"):
                            declared.add(p.font.name)
                        for r in p.runs:
                            if r.font.name and not r.font.name.startswith("+"):
                                declared.add(r.font.name)
            if s.has_chart:
                try:
                    for tag in ("latin", "ea"):
                        for el in _xpath(s.chart._chartSpace, f".//a:{tag}"):
                            tf_name = el.get("typeface")
                            if tf_name and not tf_name.startswith("+"):
                                declared.add(tf_name)
                except Exception:
                    pass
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
    if _xpath(el, ".//a:blip/@r:link"):
        return "externally linked picture"
    if local == "graphicFrame" and not (s.has_chart or s.has_table):
        return f"unsupported graphicFrame ({_shape_type_safe(s)})"
    if s.has_chart:
        for rel in s.chart.part.rels.values():
            if rel.is_external:
                return f"chart with external link ({rel.target_ref})"
    if _shape_type_safe(s) == MSO_SHAPE_TYPE.GROUP and hasattr(s, "shapes"):
        for ch in iter_shapes_recursive(s.shapes):
            if ch.has_chart:
                for rel in ch.chart.part.rels.values():
                    if rel.is_external:
                        return f"grouped chart with external link ({rel.target_ref})"
            if etree.QName(ch._element).localname == "graphicFrame" and not (ch.has_chart or ch.has_table):
                return f"unsupported grouped graphicFrame ({_shape_type_safe(ch)})"
    return None


def inspect_shapes(sl):
    out = {}
    for s in sl.shapes:
        k = shape_key(s)
        stype = str(s.placeholder_format.type) if s.is_placeholder else str(_shape_type_safe(s))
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
        for s, abs_bb, in_grp in iter_shapes_with_abs_box(sl.shapes):
            if s.has_table:
                tbl_info = {
                    "key": shape_key(s),
                    "name": s.name,
                    "rows": len(s.table.rows),
                    "cols": len(s.table.columns),
                    "merges": table_merge_origins(s.table),
                    "bbox_in": abs_bb,
                }
                if in_grp:
                    tbl_info["in_group"] = True
                tables.append(tbl_info)
            elif s.has_chart:
                cs = chart_summary(s)
                cs.update({"key": shape_key(s), "name": s.name, "bbox_in": abs_bb})
                if in_grp:
                    cs["in_group"] = True
                charts.append(cs)
            elif is_pic(s):
                pic_info = {
                    "key": shape_key(s),
                    "name": s.name,
                    "sha256": shape_picture_sha(s),
                    "bbox_in": abs_bb,
                    "transform": picture_crop_info(s),
                }
                if in_grp:
                    pic_info["in_group"] = True
                pictures.append(pic_info)
            if has_omml(s) and _shape_type_safe(s) != MSO_SHAPE_TYPE.GROUP:
                eq_info = {
                    "key": shape_key(s),
                    "name": s.name,
                    "expressions": shape_omml_texts(s),
                    "bbox_in": abs_bb,
                }
                if in_grp:
                    eq_info["in_group"] = True
                equations.append(eq_info)
            if not in_grp:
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


def _table_style_fingerprint(tbl):
    """Capture bold/italic/merge structural formatting fingerprint for semantic style diffing."""
    marks = []
    for ri, row in enumerate(tbl.rows):
        for ci, cell in enumerate(row.cells):
            has_b = any(bool(r.font.bold) for p in cell.text_frame.paragraphs for r in p.runs if r.text.strip())
            has_i = any(bool(r.font.italic) for p in cell.text_frame.paragraphs for r in p.runs if r.text.strip())
            if has_b or has_i:
                marks.append([ri, ci, has_b, has_i])
    return {"merges": table_merge_origins(tbl), "emphasis": marks}


def native_state(sl):
    records = []
    for s, _, in_grp in iter_shapes_with_abs_box(sl.shapes):
        if _shape_type_safe(s) == MSO_SHAPE_TYPE.GROUP:
            continue
        is_eq = has_omml(s)
        if s.has_table or s.has_chart or is_eq or (not in_grp and not (s.has_text_frame or is_pic(s))):
            item = {
                "key": shape_key(s),
                "name": s.name,
                "xml_sha256": sha_bytes(s._element.xml.encode("utf8")),
            }
            if in_grp:
                item["in_group"] = True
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
            elif is_eq:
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
    # Hash ALL embedded images and chart parts referenced anywhere on the slide (including inside GROUPs!)
    rel_hashes = []
    for rid, rel in sorted(sl.part.rels.items(), key=lambda kv: kv[0]):
        if rel.is_external:
            rel_hashes.append(f"ext:{rid}:{rel.target_ref}")
            continue
        rt_low = rel.reltype.lower()
        if "image" in rt_low or "svg" in rt_low:
            rel_hashes.append(f"img:{rid}:{sha_bytes(rel.target_part.blob)}")
        elif rel.reltype == RT.CHART:
            rel_hashes.append(f"chart:{rid}:{sha_bytes(rel.target_part.blob)}")
            for crel in sorted(rel.target_part.rels.values(), key=lambda r: r.rId):
                if crel.is_external:
                    rel_hashes.append(f"cext:{rid}:{crel.target_ref}")
                else:
                    rel_hashes.append(f"cpart:{rid}:{crel.rId}:{sha_bytes(crel.target_part.blob)}")
    if rel_hashes:
        h.update("|".join(rel_hashes).encode("utf8"))
    return h.hexdigest()


def extract_slide_state(sl):
    slots = {}
    tables = {}
    table_styles = {}
    pictures = []
    equations = []
    for s, abs_bb, in_grp in iter_shapes_with_abs_box(sl.shapes):
        if _shape_type_safe(s) == MSO_SHAPE_TYPE.GROUP:
            continue
        k = shape_key(s)
        sk = f"grp:{k}" if (in_grp and k in slots) else k
        if s.has_table:
            tables[sk] = [[cell.text for cell in row.cells] for row in s.table.rows]
            table_styles[sk] = _table_style_fingerprint(s.table)
        elif is_pic(s):
            blob = s.image.blob
            try:
                with Image.open(io.BytesIO(blob)) as im:
                    pw, ph = im.size
            except Exception:
                pw, ph = 0, 0
            pictures.append(
                {
                    "key": sk,
                    "name": s.name,
                    "sha256": sha_bytes(blob),
                    "size_px": [pw, ph],
                    "bbox_in": abs_bb,
                    "transform": picture_crop_info(s),
                    **({"in_group": True} if in_grp else {}),
                }
            )
        elif has_omml(s):
            eqs = shape_omml_texts(s)
            equations.append({"key": sk, "name": s.name, "expressions": eqs, **({"in_group": True} if in_grp else {})})
            if s.has_text_frame and s.text.strip():
                slots[sk] = s.text
        elif s.has_text_frame:
            if not in_grp or s.text.strip():
                slots[sk] = s.text
    notes = ""
    if sl.has_notes_slide and sl.notes_slide.notes_text_frame:
        notes = sl.notes_slide.notes_text_frame.text
    return {
        "hash": snapshot(sl),
        "native": native_state(sl),
        "layout_name": sl.slide_layout.name,
        "slots": slots,
        "tables": tables,
        "table_styles": table_styles,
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


def diff_slide_states(
    before_state,
    after_state,
    page_num: int,
    reason: str,
    source_slide=None,
    edited_charts=None,
    removed_shapes=None,
    dropped_text_boxes=None,
):
    edited_chart_keys = set(edited_charts or [])
    removed_keys = set(removed_shapes or [])
    b_hash = before_state["hash"] if before_state else None
    a_hash = after_state["hash"] if after_state else None
    b_slots = before_state["slots"] if before_state else {}
    a_slots = after_state["slots"] if after_state else {}
    slot_diffs = []
    for k in sorted(set(b_slots) | set(a_slots)):
        bv = b_slots.get(k)
        av = a_slots.get(k)
        # Skip noise from newly exposed empty layout placeholders
        if bv is None and av == "":
            continue
        if bv != av:
            slot_diffs.append({"slot": k, "before": bv, "after": av})

    b_tables = before_state["tables"] if before_state else {}
    a_tables = after_state["tables"] if after_state else {}
    b_tstyles = before_state.get("table_styles", {}) if before_state else {}
    a_tstyles = after_state.get("table_styles", {})
    table_diffs = []
    table_style_diffs = []
    table_matches = []
    lost_tables = []
    for bk, ak in _match_tables(b_tables, a_tables):
        if bk and ak is None and bk not in removed_keys:
            lost_tables.append(bk)
        bt = b_tables.get(bk, []) if bk else []
        at = a_tables.get(ak, []) if ak else []
        sem_eq = bt == at
        table_matches.append(
            {"before_key": bk, "after_key": ak, "semantic_equal": sem_eq}
        )
        if bk and ak and b_tstyles.get(bk) != a_tstyles.get(ak):
            table_style_diffs.append(
                {
                    "before_key": bk,
                    "after_key": ak,
                    "before": b_tstyles.get(bk),
                    "after": a_tstyles.get(ak),
                }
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
    a_chart_keys = {n.get("key") for n in a_charts}
    lost_charts = []
    for n in b_charts:
        sig = n.get("xlsx_sha256") or n.get("chart_sha256")
        nk = n.get("key")
        if nk in removed_keys:
            continue
        if sig in a_chart_sigs:
            continue
        if nk in edited_chart_keys and nk in a_chart_keys:
            continue
        lost_charts.append(n["name"])

    b_eqs_items = [n for n in b_native if n.get("kind") == "equation" and n.get("key") not in removed_keys]
    b_eqs = {e for item in b_eqs_items for e in item.get("expressions", [])}
    a_eqs = {
        e
        for item in after_state.get("equations", [])
        for e in item.get("expressions", [])
    }
    lost_equations = sorted(b_eqs - a_eqs)

    b_merges = sorted(
        tuple(m)
        for n in b_native
        if n.get("kind") == "table" and n.get("key") not in removed_keys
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
        "table_style_diffs": table_style_diffs,
        "native_before": b_native,
        "native_after": a_native,
        "native_integrity": {
            "charts_before": len(b_charts),
            "charts_after": len(a_charts),
            "lost_charts": lost_charts,
            "tables_before": len(b_tables),
            "tables_after": len(a_tables),
            "lost_tables": lost_tables,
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
    if edited_charts:
        entry["edited_charts"] = list(edited_charts)
    if removed_shapes:
        entry["removed_shapes"] = list(removed_shapes)
    if dropped_text_boxes:
        entry["dropped_text_boxes"] = list(dropped_text_boxes)
    return entry


def remove_slide(pr: Presentation, index: int):
    sld_id_lst = pr.slides._sldIdLst
    sld_id = sld_id_lst[index]
    r_id = sld_id.rId
    pr.part.drop_rel(r_id)
    sld_id_lst.remove(sld_id)


def _apply_run_dict(r, rspec: dict, defaults: dict = None):
    d = defaults or {}
    r.text = str(rspec.get("text", ""))
    fn = rspec.get("font_name", d.get("font_name"))
    if fn:
        r.font.name = str(fn)
    sz = rspec.get("size_pt", rspec.get("font_pt", d.get("font_pt")))
    if sz is not None:
        r.font.size = Pt(float(sz))
    b = rspec.get("bold", d.get("bold"))
    if b is not None:
        r.font.bold = bool(b)
    it = rspec.get("italic", d.get("italic"))
    if it is not None:
        r.font.italic = bool(it)
    ul = rspec.get("underline", d.get("underline"))
    if ul is not None:
        r.font.underline = bool(ul)
    col = rspec.get("color", d.get("color"))
    if col:
        rgb = parse_hex_rgb(col) if isinstance(col, str) else col
        if rgb:
            r.font.color.rgb = rgb_tuple_to_color(rgb)
    baseline = rspec.get("baseline")
    if baseline is not None:
        rpr = r._r.get_or_add_rPr()
        rpr.set("baseline", str(int(baseline)))


def _clone_paragraph_style_onto(src_p, dst_p):
    if src_p is None:
        return
    src_ppr = src_p._p.find(qn("a:pPr"))
    if src_ppr is not None:
        old_ppr = dst_p._p.find(qn("a:pPr"))
        if old_ppr is not None:
            dst_p._p.remove(old_ppr)
        dst_p._p.insert(0, deepcopy(src_ppr))


def _first_run_rpr(p):
    if p is None:
        return None
    for r in p.runs:
        rpr = r._r.find(qn("a:rPr"))
        if rpr is not None:
            return deepcopy(rpr)
    return None


def _is_protected_paragraph(p) -> bool:
    return bool(
        _xpath(
            p._p,
            "./a:fld|./a:r/a:rPr/a:hlinkClick|.//m:oMath|.//m:oMathPara|.//a14:m",
        )
    )


def _apply_rich_paragraphs(tf, content_spec, defaults: dict = None):
    """Populate a text frame from either plain string or list of paragraph/run specs."""
    d = defaults or {}
    pars = list(tf.paragraphs)
    if isinstance(content_spec, str):
        replace_text(tf, content_spec)
        return
    check(isinstance(content_spec, list) and content_spec, "rich text spec must be a non-empty list")
    # Support flat list of run dicts ([{text, bold, ...}]) as a single paragraph
    if all(isinstance(x, dict) and "runs" not in x and "paragraphs" not in x and "text" in x for x in content_spec):
        # Single paragraph of runs if none contain align/level/space_after_pt
        if not any(any(k in x for k in ("align", "level", "space_after_pt", "bullet")) for x in content_spec):
            para_items = [{"runs": content_spec}]
        else:
            para_items = content_spec
    else:
        para_items = content_spec

    for p in pars:
        check(not _is_protected_paragraph(p), "protected field/link/OMML equation in paragraph")

    for i, item in enumerate(para_items):
        p = pars[i] if i < len(pars) else tf.add_paragraph()
        if i >= len(pars) and pars:
            _clone_paragraph_style_onto(pars[-1], p)
        # Clear existing runs/breaks while keeping pPr
        for e in _xpath(p._p, "./a:r|./a:br"):
            p._p.remove(e)
        if isinstance(item, str):
            r = p.add_run()
            _apply_run_dict(r, {"text": item}, d)
        elif isinstance(item, list):
            for rs in item:
                check(isinstance(rs, dict), "run spec must be an object")
                r = p.add_run()
                _apply_run_dict(r, rs, d)
        elif isinstance(item, dict):
            if "runs" in item:
                for rs in item["runs"]:
                    check(isinstance(rs, dict), "run spec must be an object")
                    r = p.add_run()
                    _apply_run_dict(r, rs, d)
            else:
                r = p.add_run()
                _apply_run_dict(r, item, d)
            if item.get("align") in ALIGN_MAP:
                p.alignment = ALIGN_MAP[item["align"]]
            if item.get("level") is not None:
                p.level = int(item["level"])
            if item.get("space_after_pt") is not None:
                p.space_after = Pt(float(item["space_after_pt"]))
            if item.get("line_spacing") is not None:
                p.line_spacing = float(item["line_spacing"])
            if item.get("bullet") is True:
                ppr = p._p.get_or_add_pPr()
                for tag in ("a:buNone",):
                    old = ppr.find(qn(tag))
                    if old is not None:
                        ppr.remove(old)
                if ppr.find(qn("a:buChar")) is None and ppr.find(qn("a:buAutoNum")) is None:
                    bc = etree.SubElement(ppr, qn("a:buChar"))
                    bc.set("char", "•")
            elif item.get("bullet") is False:
                ppr = p._p.get_or_add_pPr()
                for tag in ("a:buChar", "a:buAutoNum"):
                    old = ppr.find(qn(tag))
                    if old is not None:
                        ppr.remove(old)
                if ppr.find(qn("a:buNone")) is None:
                    etree.SubElement(ppr, qn("a:buNone"))
        else:
            raise ValueError(f"invalid paragraph item: {item!r}")
    for p in pars[len(para_items) :]:
        tf._txBody.remove(p._p)


def replace_text(tf, text: str, fallback_rpr=None):
    check(isinstance(text, str) and text.strip(), "empty text")
    pars = list(tf.paragraphs)
    lines = text.split("\n")
    template_p = pars[-1] if pars else None
    template_rpr = _first_run_rpr(template_p) if template_p is not None else None
    if template_rpr is None and fallback_rpr is not None:
        template_rpr = deepcopy(fallback_rpr)

    # Check ALL affected AND trailing-removed paragraphs before mutating!
    for p in pars:
        check(
            not _xpath(p._p, "./a:fld|./a:r/a:rPr/a:hlinkClick"),
            "protected field/link",
        )
        check(
            not _xpath(p._p, ".//m:oMath|.//m:oMathPara|.//a14:m"),
            "protected OMML equation in paragraph",
        )

    for i, line in enumerate(lines):
        is_new = i >= len(pars)
        p = pars[i] if not is_new else tf.add_paragraph()
        if is_new and template_p is not None:
            _clone_paragraph_style_onto(template_p, p)
        r = p.runs[0] if p.runs else p.add_run()
        r.text = line
        if r._r.find(qn("a:rPr")) is None and template_rpr is not None:
            r._r.insert(0, deepcopy(template_rpr))
        for e in _xpath(p._p, "./a:r[position()>1]|./a:br"):
            p._p.remove(e)
    for p in pars[len(lines) :]:
        tf._txBody.remove(p._p)


def set_cell_rich_runs(cell, runs_spec: list, defaults: dict = None):
    tf = cell.text_frame
    p = tf.paragraphs[0]
    for e in _xpath(p._p, "./a:r|./a:br"):
        p._p.remove(e)
    for rspec in runs_spec:
        check(isinstance(rspec, dict), "cell run spec must be an object")
        r = p.add_run()
        _apply_run_dict(r, rspec, defaults)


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


def map_rect_between_decks(shape, src_pr: Presentation, dst_pr: Presentation, dst_sl, src_sl=None):
    sx, sy = src_pr.slide_width, src_pr.slide_height
    dx, dy = dst_pr.slide_width, dst_pr.slide_height
    left = int(round(((shape.left or 0) / sx) * dx))
    top = int(round(((shape.top or 0) / sy) * dy))
    width = int(round(((shape.width or 0) / sx) * dx))
    height = int(round(((shape.height or 0) / sy) * dy))
    safe_l, safe_t, safe_w, safe_h = safe_content_rect(dst_pr, dst_sl)
    # Preserve thin horizontal/vertical lines cleanly without forcing 0.8 in height!
    is_h_line = (shape.shape_type == MSO_SHAPE_TYPE.LINE or width > 0) and height < int(0.08 * EMU_PER_INCH)
    is_v_line = (shape.shape_type == MSO_SHAPE_TYPE.LINE or height > 0) and width < int(0.08 * EMU_PER_INCH)
    if is_h_line or is_v_line:
        left = max(safe_l, min(left, dst_pr.slide_width - safe_l))
        # If a horizontal divider sat below the source slide's title placeholder, keep it below target's title too.
        min_top = 0
        if is_h_line and src_sl is not None:
            src_title_bot = 0
            for sp in src_sl.shapes:
                if sp.is_placeholder and sp.placeholder_format.type in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
                    src_title_bot = max(src_title_bot, int((sp.top or 0) + (sp.height or 0)))
            if src_title_bot > 0 and (shape.top or 0) >= src_title_bot - int(0.15 * EMU_PER_INCH):
                min_top = max(0, safe_t - int(0.08 * EMU_PER_INCH))
        top = max(min_top, min(top, dst_pr.slide_height - int(0.1 * EMU_PER_INCH)))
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


def _relink_element_media(el, src_part, dst_part, issues=None):
    """Relink embedded image/SVG blobs, chart parts, and hyperlinks inside a deep-copied shape or group XML."""
    for node in el.iter():
        for attr in (qn("r:embed"), qn("r:id")):
            val = node.get(attr)
            if not val or val not in src_part.rels:
                continue
            rel = src_part.rels[val]
            local = etree.QName(node).localname
            if rel.is_external:
                if "hyperlink" in rel.reltype:
                    new_rid = dst_part.relate_to(rel.target_ref, rel.reltype, is_external=True)
                    node.set(attr, new_rid)
                    continue
                raise ValueError(f"unsupported external relationship inside shape: {rel.target_ref}")
            if local == "chart" and rel.reltype == RT.CHART:
                node.set(attr, copy_chart_part_lossless(rel.target_part, dst_part))
            elif local == "blip" and "image" in rel.reltype:
                _, new_rid = dst_part.get_or_add_image_part(io.BytesIO(rel.target_part.blob))
                node.set(attr, new_rid)
            elif local == "svgBlip" and ("svg" in rel.reltype or "image" in rel.reltype):
                pkg = dst_part.package
                svg_uri = pkg.next_partname("/ppt/media/image%d.svg")
                svg_part = Part.load(svg_uri, rel.target_part.content_type, pkg, rel.target_part.blob)
                node.set(attr, dst_part.relate_to(svg_part, rel.reltype))
            elif "hyperlink" in rel.reltype:
                # Internal cross-slide hyperlinks point to source deck parts; drop safely rather than corrupting dst package.
                del node.attrib[attr]
                if issues is not None:
                    issues.append(f"dropped internal slide hyperlink ({local}) during cross-template adapt")
            else:
                raise ValueError(f"unsupported internal shape relationship ({rel.reltype})")


def copy_frame(s, src_sl, dst_sl, rect, issues=None):
    """Losslessly clone charts (all internal parts), tables (merges/styles), OMML equations,
    lines/connectors, auto-shapes, or groups into dst_sl."""
    reason = shape_unsupported_reason(s)
    if reason:
        raise ValueError(f"{shape_key(s)} ({s.name}): unsupported {reason}; use edit on original")
    el = deepcopy(s._element)
    if s.has_chart or _xpath(el, ".//@r:id|.//@r:embed|.//@r:link"):
        _relink_element_media(el, src_sl.part, dst_sl.part, issues=issues)
    for ph in _xpath(el, ".//p:ph"):
        ph.getparent().remove(ph)
    # Ensure stripped placeholder <p:sp> has an explicit geometry so python-pptx/PowerPoint/LibreOffice recognize its shape_type cleanly
    if etree.QName(el).localname == "sp":
        sp_pr = el.find(qn("p:spPr"))
        if sp_pr is None:
            sp_pr = etree.SubElement(el, qn("p:spPr"))
        if sp_pr.find(qn("a:prstGeom")) is None and sp_pr.find(qn("a:custGeom")) is None:
            pg = etree.SubElement(sp_pr, qn("a:prstGeom"), prst="rect")
            etree.SubElement(pg, qn("a:avLst"))
    _reassign_shape_ids(el, dst_sl)
    dst_sl.shapes._spTree.insert_element_before(el, "p:extLst")
    shape = SlideShapeFactory(el, dst_sl.shapes)
    shape.left, shape.top, shape.width, shape.height = rect
    return shape


def copy_picture_lossless(src_pic, src_sl, dst_sl, rect, issues=None):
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
    _relink_element_media(el, src_sl.part, dst_sl.part, issues=issues)
    for ph_el in _xpath(el, ".//p:ph"):
        ph_el.getparent().remove(ph_el)
    _reassign_shape_ids(el, dst_sl)
    dst_sl.shapes._spTree.insert_element_before(el, "p:extLst")
    new_shape = SlideShapeFactory(el, dst_sl.shapes)
    new_shape.left, new_shape.top, new_shape.width, new_shape.height = px, py, pw, ph
    return new_shape, (iw, ih), sha_bytes(blob)


def copy_table_to_slide(src_table_shape, src_sl, src_pr: Presentation, dst_pr: Presentation, dst_sl, custom_box=None, issues=None):
    rect = (
        [int(v * EMU_PER_INCH) for v in custom_box]
        if custom_box
        else map_rect_between_decks(src_table_shape, src_pr, dst_pr, dst_sl, src_sl=src_sl)
    )
    check(len(rect) == 4 and min(rect[2:]) > 0, "invalid table box")
    new = copy_frame(src_table_shape, src_sl, dst_sl, rect, issues=issues)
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


def _validate_box_in(pr: Presentation, box, label: str, min_dim: float = 0.2):
    check(
        isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box),
        f"{label} must be [left_in, top_in, width_in, height_in]",
    )
    l_in, t_in, w_in, h_in = box
    sw_in = pr.slide_width / EMU_PER_INCH
    sh_in = pr.slide_height / EMU_PER_INCH
    check(
        l_in >= -0.01 and t_in >= -0.01 and w_in > min_dim and h_in > min_dim
        and l_in + w_in <= sw_in + 0.05 and t_in + h_in <= sh_in + 0.05,
        f"{label} {box} exceeds slide bounds ({sw_in:.2f}x{sh_in:.2f} in)",
    )
    return [int(v * EMU_PER_INCH) for v in box]


def _validate_subkeys(spec: dict, allowed: set, label: str):
    unk = sorted(set(spec.keys()) - allowed)
    check(not unk, f"{label}: unknown key(s) {unk}; allowed: {sorted(allowed)}")


def _slide_theme_defaults(sl):
    master = sl.slide_layout.slide_master
    tc = extract_theme_colors(master)
    tf = extract_theme_fonts(master)
    bg = effective_bg_rgb(sl, tc)
    pol = bg_polarity(bg)
    minor_font = (tf.get("minor") or [None])[0]
    major_font = (tf.get("major") or [None])[0]
    return tc, pol, minor_font, major_font, bg


def _set_xml_cell_border(tc_pr, side_tag: str, width_pt: float, hex_color: str):
    old = tc_pr.find(qn(f"a:{side_tag}"))
    if old is not None:
        tc_pr.remove(old)
    ln = etree.SubElement(tc_pr, qn(f"a:{side_tag}"))
    if width_pt <= 0 or not hex_color:
        ln.set("w", "0")
        etree.SubElement(ln, qn("a:noFill"))
        return
    rgb = parse_hex_rgb(hex_color)
    if not rgb:
        ln.set("w", "0")
        etree.SubElement(ln, qn("a:noFill"))
        return
    ln.set("w", str(int(round(width_pt * 12700))))
    ln.set("cap", "flat")
    ln.set("cmpd", "sng")
    ln.set("algn", "ctr")
    sf = etree.SubElement(ln, qn("a:solidFill"))
    etree.SubElement(sf, qn("a:srgbClr"), val=f"{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}")


def _add_caption_box(sl, box_emu, caption_text: str, pic_spec: dict, pol: str, minor_font):
    left, top, width, height = box_emu
    tb = sl.shapes.add_textbox(left, top, width, height)
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = int(0.02 * EMU_PER_INCH)
    tf.margin_right = int(0.02 * EMU_PER_INCH)
    tf.margin_top = int(0.02 * EMU_PER_INCH)
    tf.margin_bottom = int(0.01 * EMU_PER_INCH)
    p = tf.paragraphs[0]
    align_k = str(pic_spec.get("caption_align", "center")).lower()
    p.alignment = ALIGN_MAP.get(align_k, PP_ALIGN.CENTER)
    r = p.add_run()
    r.text = str(caption_text)
    r.font.size = Pt(float(pic_spec.get("caption_font_pt", 10.5)))
    r.font.italic = bool(pic_spec.get("caption_italic", True))
    if minor_font:
        r.font.name = minor_font
    default_col = "#CBD5E1" if pol == "dark" else "#475569"
    rgb = parse_hex_rgb(pic_spec.get("caption_color", default_col)) or parse_hex_rgb(default_col)
    if rgb:
        r.font.color.rgb = rgb_tuple_to_color(rgb)


def _clear_shape_shadow(sp):
    """Disable default PowerPoint theme drop-shadow (effectRef idx=2) for flat crisp academic styling."""
    el = sp._element
    sp_pr = el.find(qn("p:spPr"))
    if sp_pr is not None and sp_pr.find(qn("a:effectLst")) is None:
        etree.SubElement(sp_pr, qn("a:effectLst"))
    style = el.find(qn("p:style"))
    if style is not None:
        eref = style.find(qn("a:effectRef"))
        if eref is not None:
            eref.set("idx", "0")


def _apply_shape_border(shape, border_color, border_pt):
    if not border_color:
        return
    rgb = parse_hex_rgb(border_color)
    if rgb:
        shape.line.color.rgb = rgb_tuple_to_color(rgb)
        shape.line.width = Pt(float(border_pt or 1.0))


def insert_picture_spec(pr: Presentation, sl, slots: dict, pic: dict, fallback_box_emu=None):
    check(isinstance(pic, dict), "picture must be an object")
    _validate_subkeys(pic, ALLOWED_PICTURE_KEYS, "picture")
    check("file" in pic and str(pic["file"]).strip(), "picture missing file")
    check(str(pic.get("caption", "")).strip(), "picture missing caption")
    _, pol, minor_font, _, _ = _slide_theme_defaults(sl)

    pic_shape = None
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
            parent = el.getparent()
            idx_in_tree = list(parent).index(el)
            pic_shape, (w, h), digest = place_picture_in_box(sl, pic["file"], left, top, width, height)
            # Preserve original z-order inside spTree
            parent.remove(pic_shape._element)
            parent.insert(idx_in_tree, pic_shape._element)
            parent.remove(el)
        else:
            raise ValueError(
                f"slot '{k}' is not an empty picture/content placeholder or replaceable picture"
            )
    elif "box" in pic:
        left, top, width, height = _validate_box_in(pr, pic["box"], "picture box")
        pic_shape, (w, h), digest = place_picture_in_box(sl, pic["file"], left, top, width, height)
    elif fallback_box_emu is not None:
        left, top, width, height = fallback_box_emu
        pic_shape, (w, h), digest = place_picture_in_box(sl, pic["file"], left, top, width, height)
    else:
        raise ValueError("picture requires 'slot' or 'box'")

    if pic.get("border_color"):
        _apply_shape_border(pic_shape, pic.get("border_color"), pic.get("border_pt", 0.75))

    if pic.get("caption_box"):
        cbox = _validate_box_in(pr, pic["caption_box"], "picture caption_box")
        _add_caption_box(sl, cbox, pic["caption"], pic, pol, minor_font)
    elif pic.get("auto_caption"):
        cap_top = int(pic_shape.top + pic_shape.height + 0.06 * EMU_PER_INCH)
        cap_h = int(0.42 * EMU_PER_INCH)
        if cap_top + cap_h <= pr.slide_height - int(0.08 * EMU_PER_INCH):
            _add_caption_box(sl, (pic_shape.left, cap_top, pic_shape.width, cap_h), pic["caption"], pic, pol, minor_font)

    pic["sha256"] = digest
    pic["size_px"] = [w, h]


def insert_table_spec(pr: Presentation, sl, tbl_spec: dict):
    """Create a declarative native editable PPTX table with academic borders, alignment,
    template-aware defaults, optional merges, colors & rich runs.
    """
    check(isinstance(tbl_spec, dict), "table spec must be an object")
    _validate_subkeys(tbl_spec, ALLOWED_TABLE_KEYS, "table")
    rows = tbl_spec.get("rows")
    check(isinstance(rows, list) and rows and all(isinstance(r, list) and r for r in rows), "table rows must be non-empty 2D list")
    nrows = len(rows)
    ncols = len(rows[0])
    check(all(len(r) == ncols for r in rows), "all table rows must have equal column count")
    left, top, width, height = _validate_box_in(pr, tbl_spec.get("box"), "table box")
    tc, pol, minor_font, _, _ = _slide_theme_defaults(sl)

    shape = sl.shapes.add_table(nrows, ncols, left, top, width, height)
    tbl = shape.table
    # Neutralize PowerPoint default tableStyleId banding/white-grid override so explicit fills/borders render identically in LibreOffice & PowerPoint
    tbl_pr = tbl._tbl.find(qn("a:tblPr"))
    if tbl_pr is not None:
        tbl_pr.set("firstRow", "0")
        tbl_pr.set("bandRow", "0")
        tbl_pr.set("firstCol", "0")
        tbl_pr.set("bandCol", "0")
        ts_id = tbl_pr.find(qn("a:tableStyleId"))
        if ts_id is not None:
            tbl_pr.remove(ts_id)

    weights = tbl_spec.get("col_widths")
    if isinstance(weights, list) and len(weights) == ncols and sum(weights) > 0:
        tw = sum(weights)
        for ci, wt in enumerate(weights):
            tbl.columns[ci].width = max(int(0.3 * EMU_PER_INCH), int(round(width * wt / tw)))

    rweights = tbl_spec.get("row_heights")
    if isinstance(rweights, list) and len(rweights) == nrows and sum(rweights) > 0:
        rh_sum = sum(rweights)
        for ri, rw in enumerate(rweights):
            tbl.rows[ri].height = max(int(0.22 * EMU_PER_INCH), int(round(height * rw / rh_sum)))

    if "header_fill" in tbl_spec:
        header_fill_hex = tbl_spec["header_fill"]
    elif tc.get("accent1") and pol == "dark" and wcag_contrast_ratio((255, 255, 255), tc["accent1"]) >= 4.5:
        header_fill_hex = f"#{tc['accent1'][0]:02X}{tc['accent1'][1]:02X}{tc['accent1'][2]:02X}"
    else:
        header_fill_hex = "#1E3A5F" if pol == "dark" else "#1F4E79"
    header_fill = parse_hex_rgb(header_fill_hex)
    header_fg_hex = tbl_spec.get("header_text_color", "#FFFFFF")
    header_fg = parse_hex_rgb(header_fg_hex)
    row_alt_hex = tbl_spec.get("row_alt_fill", "#1E293B" if pol == "dark" else "#F1F5F9")
    row_alt = parse_hex_rgb(row_alt_hex)
    body_fill_hex = tbl_spec.get("body_fill", "#0F172A" if pol == "dark" else "#FFFFFF")
    body_fill = parse_hex_rgb(body_fill_hex)
    body_fg_hex = tbl_spec.get("body_text_color", "#F1F5F9" if pol == "dark" else "#1E293B")
    body_fg = parse_hex_rgb(body_fg_hex)
    font_pt = float(tbl_spec.get("font_pt", 12.5))
    font_name = tbl_spec.get("font_name", minor_font)
    border_style = str(tbl_spec.get("border_style", "academic")).lower()
    check(border_style in ("academic", "grid", "none"), f"unsupported border_style {border_style!r}")
    border_hex = tbl_spec.get("border_color", "#334155" if pol == "dark" else "#CBD5E1")
    hdr_border_hex = tbl_spec.get("header_border_color", header_fill_hex if pol != "dark" else "#64748B")
    valign = VALIGN_MAP.get(str(tbl_spec.get("valign", "middle")).lower(), MSO_ANCHOR.MIDDLE)
    mlr = int(float(tbl_spec.get("margin_lr_in", 0.09)) * EMU_PER_INCH)
    mtb = int(float(tbl_spec.get("margin_tb_in", 0.05)) * EMU_PER_INCH)
    col_aligns = tbl_spec.get("col_aligns") if isinstance(tbl_spec.get("col_aligns"), list) else []

    for ri, row in enumerate(rows):
        for ci, val in enumerate(row):
            cell = tbl.cell(ri, ci)
            cell.vertical_anchor = valign
            cell.margin_left = mlr
            cell.margin_right = mlr
            cell.margin_top = mtb
            cell.margin_bottom = mtb
            defaults = {
                "font_name": font_name,
                "font_pt": font_pt,
                "color": header_fg_hex if ri == 0 else body_fg_hex,
                "bold": ri == 0 and bool(tbl_spec.get("bold_header", True)),
            }
            if isinstance(val, list):
                set_cell_rich_runs(cell, val, defaults=defaults)
            else:
                cell.text = "" if val is None else str(val)
                for p in cell.text_frame.paragraphs:
                    for r in p.runs:
                        if font_name:
                            r.font.name = font_name
                        r.font.size = Pt(font_pt)
                        r.font.bold = ri == 0 and bool(tbl_spec.get("bold_header", True))
                        if ri == 0 and header_fg:
                            r.font.color.rgb = rgb_tuple_to_color(header_fg)
                        elif body_fg:
                            r.font.color.rgb = rgb_tuple_to_color(body_fg)
            if ci < len(col_aligns) and str(col_aligns[ci]).lower() in ALIGN_MAP:
                for p in cell.text_frame.paragraphs:
                    p.alignment = ALIGN_MAP[str(col_aligns[ci]).lower()]
            if ri == 0 and header_fill:
                cell.fill.solid()
                cell.fill.fore_color.rgb = rgb_tuple_to_color(header_fill)
            elif ri > 0 and ri % 2 == 0 and row_alt:
                cell.fill.solid()
                cell.fill.fore_color.rgb = rgb_tuple_to_color(row_alt)
            elif ri > 0 and body_fill:
                cell.fill.solid()
                cell.fill.fore_color.rgb = rgb_tuple_to_color(body_fill)

            tc_pr = cell._tc.get_or_add_tcPr()
            if border_style == "none":
                for st in ("lnL", "lnR", "lnT", "lnB"):
                    _set_xml_cell_border(tc_pr, st, 0, None)
            elif border_style == "grid":
                for st in ("lnL", "lnR", "lnT", "lnB"):
                    _set_xml_cell_border(tc_pr, st, 0.75, border_hex)
            else:
                # Academic booktabs style: crisp horizontal rules, clean vertical breathing room
                _set_xml_cell_border(tc_pr, "lnL", 0, None)
                _set_xml_cell_border(tc_pr, "lnR", 0, None)
                _set_xml_cell_border(tc_pr, "lnT", 1.25 if ri == 0 else 0, hdr_border_hex)
                if ri == 0:
                    _set_xml_cell_border(tc_pr, "lnB", 1.25, hdr_border_hex)
                elif ri == nrows - 1:
                    _set_xml_cell_border(tc_pr, "lnB", 1.25, hdr_border_hex)
                else:
                    _set_xml_cell_border(tc_pr, "lnB", 0.5, border_hex)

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


def _build_chart_data(ctype, spec: dict):
    series = spec.get("series")
    check(isinstance(series, list) and series, "chart requires non-empty 'series' list")
    if ctype == XL_CHART_TYPE.BUBBLE:
        data = BubbleChartData()
        for ser in series:
            sdata = data.add_series(str(ser.get("name", "Series")))
            for pt in ser.get("points", []):
                check(isinstance(pt, list) and len(pt) == 3, "bubble point must be [x, y, size]")
                sdata.add_data_point(float(pt[0]), float(pt[1]), float(pt[2]))
        return data, series
    if ctype in (
        XL_CHART_TYPE.XY_SCATTER_LINES,
        XL_CHART_TYPE.XY_SCATTER,
        XL_CHART_TYPE.XY_SCATTER_LINES_NO_MARKERS,
    ):
        data = XyChartData()
        for ser in series:
            sdata = data.add_series(str(ser.get("name", "Series")))
            for pt in ser.get("points", []):
                check(isinstance(pt, list) and len(pt) == 2, "scatter point must be [x, y]")
                sdata.add_data_point(float(pt[0]), float(pt[1]))
        return data, series
    cats = spec.get("categories")
    check(isinstance(cats, list) and cats, "chart requires non-empty 'categories' list")
    data = CategoryChartData()
    data.categories = [str(c) for c in cats]
    for ser in series:
        vals = ser.get("values")
        check(isinstance(vals, list) and len(vals) == len(cats), f"series {ser.get('name')!r} length mismatch vs categories")
        data.add_series(str(ser.get("name", "Series")), [None if v is None else float(v) for v in vals])
    return data, series


def _style_chart_axes_and_series(ch, ctype, ch_spec: dict, sl, series_count: int, series_spec=None):
    _, pol, minor_font, _, _ = _slide_theme_defaults(sl)
    fg_hex = "#E2E8F0" if pol == "dark" else "#1E293B"
    muted_hex = "#94A3B8" if pol == "dark" else "#475569"
    grid_hex = "#334155" if pol == "dark" else "#E2E8F0"
    fg_rgb = rgb_tuple_to_color(parse_hex_rgb(fg_hex))
    muted_rgb = rgb_tuple_to_color(parse_hex_rgb(muted_hex))
    grid_rgb = rgb_tuple_to_color(parse_hex_rgb(grid_hex))
    font_name = ch_spec.get("font_name", minor_font)
    base_pt = float(ch_spec.get("font_pt", 11.0))

    if "title" in ch_spec:
        if ch_spec["title"]:
            ch.has_title = True
            ch.chart_title.text_frame.text = str(ch_spec["title"])
            for r in ch.chart_title.text_frame.paragraphs[0].runs:
                r.font.size = Pt(float(ch_spec.get("title_font_pt", 13.5)))
                r.font.bold = True
                r.font.color.rgb = fg_rgb
                if font_name:
                    r.font.name = font_name
        else:
            ch.has_title = False

    if "show_legend" in ch_spec or series_count > 1:
        ch.has_legend = bool(ch_spec.get("show_legend", series_count > 1))
        if ch.has_legend:
            lpos = LEGEND_POS_MAP.get(str(ch_spec.get("legend_position", "bottom")).lower(), XL_LEGEND_POSITION.BOTTOM)
            ch.legend.position = lpos
            ch.legend.include_in_layout = False
            ch.legend.font.size = Pt(base_pt)
            ch.legend.font.color.rgb = muted_rgb
            if font_name:
                ch.legend.font.name = font_name

    # Remove ugly outer chart-space border rectangle
    cs_sppr = ch._chartSpace.find(qn("c:spPr"))
    if cs_sppr is None:
        cs_sppr = etree.SubElement(ch._chartSpace, qn("c:spPr"))
    ln_el = cs_sppr.find(qn("a:ln"))
    if ln_el is None:
        ln_el = etree.SubElement(cs_sppr, qn("a:ln"))
    for child in list(ln_el):
        ln_el.remove(child)
    etree.SubElement(ln_el, qn("a:noFill"))

    # Academic palette application
    palette = ch_spec.get("colors") if isinstance(ch_spec.get("colors"), list) else ACADEMIC_PALETTE
    if ctype not in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT):
        for si, ser in enumerate(ch.series):
            hex_c = palette[si % len(palette)] if palette else None
            rgb_c = parse_hex_rgb(hex_c)
            if rgb_c:
                col_obj = rgb_tuple_to_color(rgb_c)
                if ctype in (
                    XL_CHART_TYPE.LINE,
                    XL_CHART_TYPE.LINE_MARKERS,
                    XL_CHART_TYPE.XY_SCATTER_LINES,
                    XL_CHART_TYPE.XY_SCATTER_LINES_NO_MARKERS,
                ):
                    ser.format.line.color.rgb = col_obj
                    ser.format.line.width = Pt(2.25)
                    if ctype in (XL_CHART_TYPE.LINE_MARKERS, XL_CHART_TYPE.XY_SCATTER_LINES):
                        ser.marker.format.fill.solid()
                        ser.marker.format.fill.fore_color.rgb = col_obj
                        ser.marker.format.line.color.rgb = RGBColor(255, 255, 255)
                elif ctype == XL_CHART_TYPE.XY_SCATTER:
                    ser.format.line.fill.background()
                    ser.marker.format.fill.solid()
                    ser.marker.format.fill.fore_color.rgb = col_obj
                    ser.marker.size = 8
                else:
                    ser.format.fill.solid()
                    ser.format.fill.fore_color.rgb = col_obj
    else:
        for si, ser in enumerate(ch.series):
            for pi, pt in enumerate(ser.points):
                rgb_c = parse_hex_rgb(palette[pi % len(palette)])
                if rgb_c:
                    pt.format.fill.solid()
                    pt.format.fill.fore_color.rgb = rgb_tuple_to_color(rgb_c)

    if ctype not in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT):
        try:
            va = ch.value_axis
            if "y_min" in ch_spec:
                va.minimum_scale = float(ch_spec["y_min"])
            elif series_spec is not None and ctype in (
                XL_CHART_TYPE.COLUMN_CLUSTERED,
                XL_CHART_TYPE.COLUMN_STACKED,
                XL_CHART_TYPE.BAR_CLUSTERED,
                XL_CHART_TYPE.BAR_STACKED,
            ):
                all_vals = [float(v) for s_item in series_spec for v in s_item.get("values", []) if v is not None]
                if all_vals and min(all_vals) >= 0:
                    va.minimum_scale = 0.0
            if "y_max" in ch_spec:
                va.maximum_scale = float(ch_spec["y_max"])
            if "major_unit" in ch_spec:
                va.major_unit = float(ch_spec["major_unit"])
            va.tick_labels.font.size = Pt(base_pt)
            va.tick_labels.font.color.rgb = muted_rgb
            if font_name:
                va.tick_labels.font.name = font_name
            if ch_spec.get("number_format"):
                va.tick_labels.number_format = str(ch_spec["number_format"])
            va.has_major_gridlines = bool(ch_spec.get("show_gridlines", True))
            if va.has_major_gridlines:
                va.major_gridlines.format.line.color.rgb = grid_rgb
                va.major_gridlines.format.line.width = Pt(0.75)
            va.format.line.color.rgb = grid_rgb
            if "y_title" in ch_spec:
                va.has_title = bool(ch_spec["y_title"])
                if ch_spec["y_title"]:
                    va.axis_title.text_frame.text = str(ch_spec["y_title"])
                    for r in va.axis_title.text_frame.paragraphs[0].runs:
                        r.font.size = Pt(base_pt)
                        r.font.bold = True
                        r.font.color.rgb = fg_rgb
                        if font_name:
                            r.font.name = font_name
        except Exception:
            pass
        try:
            ca = ch.category_axis
            if "x_min" in ch_spec and hasattr(ca, "minimum_scale"):
                ca.minimum_scale = float(ch_spec["x_min"])
            if "x_max" in ch_spec and hasattr(ca, "maximum_scale"):
                ca.maximum_scale = float(ch_spec["x_max"])
            ca.tick_labels.font.size = Pt(base_pt)
            ca.tick_labels.font.color.rgb = muted_rgb
            if font_name:
                ca.tick_labels.font.name = font_name
            ca.format.line.color.rgb = muted_rgb
            if "x_title" in ch_spec:
                ca.has_title = bool(ch_spec["x_title"])
                if ch_spec["x_title"]:
                    ca.axis_title.text_frame.text = str(ch_spec["x_title"])
                    for r in ca.axis_title.text_frame.paragraphs[0].runs:
                        r.font.size = Pt(base_pt)
                        r.font.bold = True
                        r.font.color.rgb = fg_rgb
                        if font_name:
                            r.font.name = font_name
        except Exception:
            pass

    if "gap_width" in ch_spec and ctype in (
        XL_CHART_TYPE.COLUMN_CLUSTERED, XL_CHART_TYPE.COLUMN_STACKED,
        XL_CHART_TYPE.BAR_CLUSTERED, XL_CHART_TYPE.BAR_STACKED,
    ):
        try:
            ch.plots[0].gap_width = int(ch_spec["gap_width"])
        except Exception:
            pass

    if ch_spec.get("show_data_labels", True if series_spec is not None else False):
        try:
            plot = ch.plots[0]
            plot.has_data_labels = True
            dl = plot.data_labels
            dl.font.size = Pt(max(9.5, base_pt - 1.0))
            dl.font.color.rgb = fg_rgb
            if font_name:
                dl.font.name = font_name
            if ch_spec.get("number_format"):
                dl.number_format = str(ch_spec["number_format"])
            explicit_pos = ch_spec.get("data_label_position")
            if explicit_pos and str(explicit_pos).lower() in LABEL_POS_MAP:
                dl.position = LABEL_POS_MAP[str(explicit_pos).lower()]
            elif ctype in (XL_CHART_TYPE.COLUMN_CLUSTERED, XL_CHART_TYPE.BAR_CLUSTERED):
                dl.position = XL_LABEL_POSITION.OUTSIDE_END
            elif ctype in (XL_CHART_TYPE.LINE, XL_CHART_TYPE.LINE_MARKERS):
                dl.position = XL_LABEL_POSITION.ABOVE
            elif ctype == XL_CHART_TYPE.PIE:
                dl.position = XL_LABEL_POSITION.BEST_FIT
        except Exception:
            pass
    elif "show_data_labels" in ch_spec and not ch_spec["show_data_labels"]:
        try:
            ch.plots[0].has_data_labels = False
        except Exception:
            pass


def insert_chart_spec(pr: Presentation, sl, ch_spec: dict):
    """Create a declarative native editable PPTX chart with embedded XLSX workbook and academic styling."""
    check(isinstance(ch_spec, dict), "chart spec must be an object")
    _validate_subkeys(ch_spec, ALLOWED_CHART_KEYS, "chart")
    ctype_name = str(ch_spec.get("type", "column")).lower()
    check(ctype_name in CHART_TYPE_MAP, f"unsupported chart type {ctype_name!r}; allowed: {sorted(CHART_TYPE_MAP)}")
    ctype = CHART_TYPE_MAP[ctype_name]
    left, top, width, height = _validate_box_in(pr, ch_spec.get("box"), "chart box")
    data, series = _build_chart_data(ctype, ch_spec)

    gf = sl.shapes.add_chart(ctype, left, top, width, height, data)
    _style_chart_axes_and_series(gf.chart, ctype, ch_spec, sl, len(series), series_spec=series)
    return {
        "key": shape_key(gf),
        "type": ctype_name,
        "title": ch_spec.get("title", ""),
        "series_count": len(series),
    }


def edit_chart_spec(sl, slots: dict, ec_spec: dict):
    """Edit an existing native chart in place (title, axis bounds/titles, colors, or data + XLSX workbook)."""
    check(isinstance(ec_spec, dict), "edit_charts item must be an object")
    _validate_subkeys(ec_spec, ALLOWED_EDIT_CHART_KEYS, "edit_charts")
    k = ec_spec.get("key")
    check(k and k in slots and slots[k].has_chart, f"edit_charts: chart '{k}' not found; available charts: {[sk for sk, sh in slots.items() if sh.has_chart]}")
    gf = slots[k]
    ch = gf.chart
    ctype = ch.chart_type
    data_updated = False
    if "series" in ec_spec or "categories" in ec_spec:
        # Build matching ChartData and call replace_data so XML caches AND embedded XLSX stay synchronized!
        data, series = _build_chart_data(ctype, ec_spec)
        ch.replace_data(data)
        data_updated = True
        series_count = len(series)
    else:
        series_count = len(list(ch.series))

    _style_chart_axes_and_series(ch, ctype, ec_spec, sl, series_count, series_spec=None)
    return {"key": k, "name": gf.name, "data_updated": data_updated}


def insert_textbox_spec(pr: Presentation, sl, tb_spec: dict):
    """Create a declarative styled textbox / callout card / rich bullet block."""
    check(isinstance(tb_spec, dict), "text_boxes item must be an object")
    _validate_subkeys(tb_spec, ALLOWED_TEXTBOX_KEYS, "text_boxes")
    left, top, width, height = _validate_box_in(pr, tb_spec.get("box"), "text_box box")
    _, pol, minor_font, _, _ = _slide_theme_defaults(sl)
    shape_kind = str(tb_spec.get("shape", "rect")).lower()
    has_box_chrome = bool(tb_spec.get("fill") or tb_spec.get("border_color") or tb_spec.get("accent_bar_color") or shape_kind == "round_rect")
    if has_box_chrome:
        mso = MSO_SHAPE.ROUNDED_RECTANGLE if shape_kind == "round_rect" else MSO_SHAPE.RECTANGLE
        sp = sl.shapes.add_shape(mso, left, top, width, height)
        if tb_spec.get("fill"):
            frgb = parse_hex_rgb(tb_spec["fill"])
            if frgb:
                sp.fill.solid()
                sp.fill.fore_color.rgb = rgb_tuple_to_color(frgb)
        else:
            sp.fill.background()
        if tb_spec.get("border_color"):
            _apply_shape_border(sp, tb_spec["border_color"], tb_spec.get("border_pt", 0.75))
        else:
            sp.line.fill.background()
        _clear_shape_shadow(sp)
    else:
        sp = sl.shapes.add_textbox(left, top, width, height)

    if tb_spec.get("accent_bar_color"):
        aw_in = float(tb_spec.get("accent_bar_width_in", 0.065))
        bar = sl.shapes.add_shape(MSO_SHAPE.RECTANGLE, left, top, int(aw_in * EMU_PER_INCH), height)
        brgb = parse_hex_rgb(tb_spec["accent_bar_color"])
        if brgb:
            bar.fill.solid()
            bar.fill.fore_color.rgb = rgb_tuple_to_color(brgb)
        bar.line.fill.background()
        _clear_shape_shadow(bar)

    tf = sp.text_frame
    tf.word_wrap = bool(tb_spec.get("word_wrap", True))
    pad_l = float(tb_spec.get("margin_in", 0.12 if has_box_chrome else 0.04))
    if tb_spec.get("accent_bar_color"):
        pad_l += float(tb_spec.get("accent_bar_width_in", 0.08)) + 0.04
    pad = float(tb_spec.get("margin_in", 0.08 if has_box_chrome else 0.02))
    tf.margin_left = int(pad_l * EMU_PER_INCH)
    tf.margin_right = int(pad * EMU_PER_INCH)
    tf.margin_top = int(pad * EMU_PER_INCH)
    tf.margin_bottom = int(pad * EMU_PER_INCH)
    if tb_spec.get("valign"):
        tf.vertical_anchor = VALIGN_MAP.get(str(tb_spec["valign"]).lower(), MSO_ANCHOR.TOP)

    default_fg = "#F1F5F9" if pol == "dark" else "#1E293B"
    defaults = {
        "font_name": tb_spec.get("font_name", minor_font),
        "font_pt": float(tb_spec.get("font_pt", 14.0)),
        "color": tb_spec.get("color", default_fg),
        "bold": tb_spec.get("bold"),
        "italic": tb_spec.get("italic"),
    }
    if "paragraphs" in tb_spec:
        _apply_rich_paragraphs(tf, tb_spec["paragraphs"], defaults)
    elif "runs" in tb_spec:
        _apply_rich_paragraphs(tf, [{"runs": tb_spec["runs"]}], defaults)
    elif "text" in tb_spec:
        if isinstance(tb_spec["text"], list):
            _apply_rich_paragraphs(tf, tb_spec["text"], defaults)
        else:
            lines = str(tb_spec["text"]).split("\n")
            para_objs = [{"text": ln} for ln in lines]
            _apply_rich_paragraphs(tf, para_objs, defaults)
    else:
        raise ValueError("text_boxes item requires 'text', 'runs', or 'paragraphs'")

    for p in tf.paragraphs:
        if tb_spec.get("align") and str(tb_spec["align"]).lower() in ALIGN_MAP:
            p.alignment = ALIGN_MAP[str(tb_spec["align"]).lower()]
        elif has_box_chrome and p.alignment is None:
            p.alignment = PP_ALIGN.LEFT
        if tb_spec.get("line_spacing") is not None:
            p.line_spacing = float(tb_spec["line_spacing"])
        if tb_spec.get("space_after_pt") is not None:
            p.space_after = Pt(float(tb_spec["space_after_pt"]))
        if tb_spec.get("bullet") is True:
            ppr = p._p.get_or_add_pPr()
            if ppr.find(qn("a:buChar")) is None and ppr.find(qn("a:buAutoNum")) is None:
                bc = etree.SubElement(ppr, qn("a:buChar"))
                bc.set("char", "•")
    return {"key": shape_key(sp), "kind": "text_box"}


def insert_shape_spec(pr: Presentation, sl, sp_spec: dict):
    """Create declarative lines/dividers, rectangles, rounded rects, ovals, or arrows."""
    check(isinstance(sp_spec, dict), "shapes item must be an object")
    _validate_subkeys(sp_spec, ALLOWED_SHAPE_KEYS, "shapes")
    kind = str(sp_spec.get("kind", "rect")).lower()
    _, pol, minor_font, _, _ = _slide_theme_defaults(sl)
    if kind == "line":
        if "from" in sp_spec and "to" in sp_spec:
            p1, p2 = sp_spec["from"], sp_spec["to"]
            check(len(p1) == 2 and len(p2) == 2, "line from/to must be [x_in, y_in]")
            x1, y1 = int(p1[0] * EMU_PER_INCH), int(p1[1] * EMU_PER_INCH)
            x2, y2 = int(p2[0] * EMU_PER_INCH), int(p2[1] * EMU_PER_INCH)
        else:
            bx = sp_spec.get("box")
            check(isinstance(bx, list) and len(bx) == 4, "line requires 'from'/'to' or 'box'")
            x1, y1 = int(bx[0] * EMU_PER_INCH), int(bx[1] * EMU_PER_INCH)
            x2, y2 = int((bx[0] + bx[2]) * EMU_PER_INCH), int((bx[1] + bx[3]) * EMU_PER_INCH)
        sp = sl.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, x1, y1, x2, y2)
        col_hex = sp_spec.get("border_color") or sp_spec.get("fill") or ("#475569" if pol == "dark" else "#CBD5E1")
        _apply_shape_border(sp, col_hex, sp_spec.get("border_pt", 1.25))
        _clear_shape_shadow(sp)
        return {"key": shape_key(sp), "kind": "line"}

    shape_map = {
        "rect": MSO_SHAPE.RECTANGLE,
        "round_rect": MSO_SHAPE.ROUNDED_RECTANGLE,
        "oval": MSO_SHAPE.OVAL,
        "arrow": MSO_SHAPE.RIGHT_ARROW,
        "right_arrow": MSO_SHAPE.RIGHT_ARROW,
    }
    check(kind in shape_map, f"unsupported shape kind {kind!r}; allowed: line, {sorted(shape_map)}")
    left, top, width, height = _validate_box_in(pr, sp_spec.get("box"), f"shape({kind}) box", min_dim=0.02)
    sp = sl.shapes.add_shape(shape_map[kind], left, top, width, height)
    if sp_spec.get("fill"):
        frgb = parse_hex_rgb(sp_spec["fill"])
        if frgb:
            sp.fill.solid()
            sp.fill.fore_color.rgb = rgb_tuple_to_color(frgb)
    else:
        sp.fill.background()
    if sp_spec.get("border_color"):
        _apply_shape_border(sp, sp_spec["border_color"], sp_spec.get("border_pt", 1.0))
    else:
        sp.line.fill.background()
    _clear_shape_shadow(sp)
    if sp_spec.get("text"):
        tf = sp.text_frame
        tf.word_wrap = True
        tf.vertical_anchor = VALIGN_MAP.get(str(sp_spec.get("valign", "middle")).lower(), MSO_ANCHOR.MIDDLE)
        defaults = {
            "font_name": sp_spec.get("font_name", minor_font),
            "font_pt": float(sp_spec.get("font_pt", 12.0)),
            "color": sp_spec.get("color", "#FFFFFF" if sp_spec.get("fill") else ("#F1F5F9" if pol == "dark" else "#1E293B")),
            "bold": sp_spec.get("bold"),
            "italic": sp_spec.get("italic"),
        }
        _apply_rich_paragraphs(tf, sp_spec["text"] if isinstance(sp_spec["text"], list) else [{"text": str(sp_spec["text"])}], defaults)
        if sp_spec.get("align") and str(sp_spec["align"]).lower() in ALIGN_MAP:
            for p in tf.paragraphs:
                p.alignment = ALIGN_MAP[str(sp_spec["align"]).lower()]
    return {"key": shape_key(sp), "kind": kind}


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
    for s in iter_shapes_recursive(sl.shapes):
        if _shape_type_safe(s) == MSO_SHAPE_TYPE.GROUP:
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


def _run_fg_rgb(r, p, shape, theme_colors: dict):
    rpr = r._r.find(qn("a:rPr"))
    if rpr is not None:
        sf = rpr.find(qn("a:solidFill"))
        if sf is not None:
            rgb = resolve_solid_rgb_from_el(sf, theme_colors)
            if rgb:
                return rgb
    ppr = p._p.find(qn("a:pPr"))
    if ppr is not None:
        dr = ppr.find(qn("a:defRPr"))
        if dr is not None:
            sf = dr.find(qn("a:solidFill"))
            if sf is not None:
                rgb = resolve_solid_rgb_from_el(sf, theme_colors)
                if rgb:
                    return rgb
    fref = _xpath(shape._element, "./p:style/a:fontRef")
    if fref:
        rgb = resolve_solid_rgb_from_el(fref[0], theme_colors)
        if rgb:
            return rgb
    return theme_colors.get("dk1", (0, 0, 0))


def effective_fg_rgb(shape, theme_colors: dict, bg_rgb):
    """Return the lowest-contrast foreground RGB across all non-empty runs for WCAG audit."""
    worst_fg = None
    worst_ratio = 99.0
    if shape.has_text_frame:
        for p in shape.text_frame.paragraphs:
            if not p.text.strip():
                continue
            for r in p.runs:
                if r.text.strip():
                    fg = _run_fg_rgb(r, p, shape, theme_colors)
                    rt = wcag_contrast_ratio(fg, bg_rgb)
                    if rt < worst_ratio:
                        worst_ratio = rt
                        worst_fg = fg
    return worst_fg if worst_fg is not None else theme_colors.get("dk1", (0, 0, 0))


def _resolve_shape_fill_rgb(shape, theme_colors: dict):
    sf_els = _xpath(shape._element, "./p:spPr/a:solidFill")
    if sf_els:
        return resolve_solid_rgb_from_el(sf_els[0], theme_colors)
    # Only treat p:style/a:fillRef as solid fill when shape has NO explicit noFill
    if _xpath(shape._element, "./p:spPr/a:noFill"):
        return None
    fref = _xpath(shape._element, "./p:style/a:fillRef")
    if fref and fref[0].get("idx", "0") != "0":
        return resolve_solid_rgb_from_el(fref[0], theme_colors)
    return None


def _effective_bg_behind_box(target_box, prior_filled_rects, slide_bg):
    """Walk solid-fill shapes drawn earlier in z-order to find an enclosing card background."""
    tl, tt, tw, th = target_box
    cx, cy = tl + tw / 2.0, tt + th / 2.0
    for (fl, ft, fw, fh), frgb in reversed(prior_filled_rects):
        if fl - 0.05 <= cx <= fl + fw + 0.05 and ft - 0.05 <= cy <= ft + fh + 0.05:
            if fw >= tw * 0.65 and fh >= th * 0.5:
                return frgb
    return slide_bg


def _divider_collides_with_box(line_box, obj_box, est_text_h_in=None) -> bool:
    ll, lt, lw, lh = line_box
    ol, ot, ow, oh = obj_box
    eff_oh = min(oh, est_text_h_in) if est_text_h_in is not None else oh
    if lh < 0.08 and lw >= 0.6:
        # Horizontal divider line
        x_ov = min(ll + lw, ol + ow) - max(ll, ol)
        if x_ov > min(lw, ow) * 0.25:
            if ot + 0.04 <= lt <= ot + eff_oh + 0.02:
                return True
    elif lw < 0.08 and lh >= 0.6:
        # Vertical divider line
        y_ov = min(lt + lh, ot + eff_oh) - max(lt, ot)
        if y_ov > min(lh, eff_oh) * 0.25:
            if ol + 0.04 <= ll <= ol + ow - 0.04:
                return True
    return False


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
    seq_ratio = difflib.SequenceMatcher(None, v_norm, n_norm).ratio()
    # Also detect verbatim bullet/line copy-paste even when extra transition sentences are appended
    lines = [re.sub(r"\s+", " ", ln.strip().lower()).rstrip("。.!?;；") for ln in (visible_body or "").splitlines()]
    substantive = [ln for ln in lines if len(ln) >= 18 or len(CJK_RE.findall(ln)) >= 10]
    contain_ratio = 0.0
    if len(substantive) >= 2:
        hit = sum(1 for ln in substantive if ln in n_norm)
        contain_ratio = hit / len(substantive)
    elif substantive and substantive[0] in n_norm and len(substantive[0]) >= 35:
        contain_ratio = 0.9
    return round(max(seq_ratio, contain_ratio), 3)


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
            if any(d_norm and (d_norm == rn or (len(d_norm) >= 4 and (d_norm in rn or rn in d_norm))) for rn in rendered_norm):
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
    low_res_pictures = []
    text_overflows = []
    dense_slides = []
    small_fonts = []
    contrast_warnings = []
    truncated_axis_warnings = []
    placeholder_warnings = []

    for page_idx, sl in enumerate(pr.slides, 1):
        nt = sl.notes_slide.notes_text_frame.text if (sl.has_notes_slide and sl.notes_slide.notes_text_frame) else ""
        sec = estimate_speaking_seconds(nt)
        slide_speaking.append({"page": page_idx, "est_seconds": sec, "has_notes": bool(nt.strip())})

        tc = extract_theme_colors(sl.slide_layout.slide_master)
        bg = effective_bg_rgb(sl, tc)

        content_boxes = []
        divider_lines = []
        prior_filled_rects = []
        body_words = 0
        body_cjk = 0
        non_title_texts = []
        for s, bx, in_grp in iter_shapes_with_abs_box(sl.shapes):
            if _shape_type_safe(s) == MSO_SHAPE_TYPE.GROUP:
                continue
            is_protected = (not in_grp) and s.is_placeholder and s.placeholder_format.type in PROTECTED_PLACEHOLDER_TYPES
            is_title = (not in_grp) and s.is_placeholder and s.placeholder_format.type in (
                PP_PLACEHOLDER.TITLE,
                PP_PLACEHOLDER.CENTER_TITLE,
            )
            l, t, w, h = bx

            # Track solid-fill shapes behind subsequent transparent textboxes (z-order card contrast accuracy!)
            own_fill = None
            if not s.has_table and not s.has_chart and not is_pic(s):
                own_fill = _resolve_shape_fill_rgb(s, tc)
                if own_fill is not None and w >= 0.3 and h >= 0.2:
                    prior_filled_rects.append((bx, own_fill))

            # Track hairline divider lines separately so title/content collisions are caught
            is_hairline = (
                _shape_type_safe(s) == MSO_SHAPE_TYPE.LINE
                or (w >= 0.6 and h < 0.08)
                or (h >= 0.6 and w < 0.08)
            )
            if is_hairline and not s.has_table and not s.has_chart and not is_pic(s):
                divider_lines.append((shape_key(s), s.name, bx))
                continue

            has_visible_content = (
                s.has_table
                or s.has_chart
                or is_pic(s)
                or has_omml(s)
                or (s.has_text_frame and bool(s.text.strip()))
            )
            if not has_visible_content:
                continue
            if l < -0.05 or t < -0.05 or (l + w) > sw_in + 0.05 or (t + h) > sh_in + 0.05:
                out_of_bounds.append(
                    {"page": page_idx, "slot": shape_key(s), "name": s.name, "bbox_in": bx, **({"in_group": True} if in_grp else {})}
                )

            est_text_h_in = None
            if s.has_text_frame and s.text.strip():
                w_pt = max(w * 72.0 - 14.0, 36.0)
                f_pt_est = effective_font_pt(s)
                tot_ln = 0
                for p in s.text_frame.paragraphs:
                    ptxt = p.text
                    if not ptxt:
                        tot_ln += 1
                        continue
                    cjk_p = len(CJK_RE.findall(ptxt))
                    tot_ln += max(1, math.ceil((cjk_p * f_pt_est * 1.02 + (len(ptxt) - cjk_p) * f_pt_est * 0.54) / w_pt))
                est_text_h_in = (tot_ln * f_pt_est * 1.28) / 72.0

            if not in_grp and not is_protected and not (w >= sw_in * 0.95 and h >= sh_in * 0.95):
                if w >= 0.08 and h >= 0.08:
                    content_boxes.append((shape_key(s), s.name, bx, est_text_h_in))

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
                        eff_dpi = min(eff_w / w, eff_h / h)
                        if eff_dpi < 96.0:
                            low_res_pictures.append(
                                {
                                    "page": page_idx,
                                    "slot": shape_key(s),
                                    "effective_dpi": round(eff_dpi, 1),
                                    "source_px": [int(eff_w), int(eff_h)],
                                    "rendered_in": [round(w, 2), round(h, 2)],
                                }
                            )
                except Exception:
                    pass

            if s.has_text_frame and s.text.strip():
                if PLACEHOLDER_TOKEN_RE.search(s.text):
                    placeholder_warnings.append(
                        {"page": page_idx, "slot": shape_key(s), "snippet": s.text.strip()[:80]}
                    )
                ov = estimate_text_overflow(s)
                if ov:
                    ov["page"] = page_idx
                    text_overflows.append(ov)
                if not is_protected:
                    shape_bg = own_fill if own_fill is not None else _effective_bg_behind_box(bx, prior_filled_rects, bg)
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
                            if r.text.strip() and r.font.size is not None and r.font.size.pt < 10.0:
                                small_fonts.append(
                                    {
                                        "page": page_idx,
                                        "slot": shape_key(s),
                                        "font_pt": round(r.font.size.pt, 1),
                                    }
                                )
                                break
            if s.has_table:
                tbl_key = shape_key(s)
                for ri, row in enumerate(s.table.rows):
                    for ci, cell in enumerate(row.cells):
                        if cell.is_spanned:
                            continue
                        ctext = cell.text.strip()
                        if not ctext:
                            continue
                        if PLACEHOLDER_TOKEN_RE.search(ctext):
                            placeholder_warnings.append(
                                {"page": page_idx, "slot": f"{tbl_key}[{ri},{ci}]", "snippet": ctext[:80]}
                            )
                        cell_bg = bg
                        try:
                            csf = _xpath(cell._tc, "./a:tcPr/a:solidFill")
                            if csf:
                                crgb = resolve_solid_rgb_from_el(csf[0], tc)
                                if crgb:
                                    cell_bg = crgb
                        except Exception:
                            pass
                        cell_fg_worst = None
                        cell_ratio_worst = 99.0
                        cell_min_pt = 99.0
                        for p in cell.text_frame.paragraphs:
                            for r in p.runs:
                                if not r.text.strip():
                                    continue
                                if r.font.size is not None:
                                    cell_min_pt = min(cell_min_pt, r.font.size.pt)
                                rpr = r._r.find(qn("a:rPr"))
                                r_fg = resolve_solid_rgb_from_el(rpr.find(qn("a:solidFill")) if rpr is not None else None, tc)
                                if r_fg is None:
                                    r_fg = tc.get("dk1", (0, 0, 0))
                                cr = wcag_contrast_ratio(r_fg, cell_bg)
                                if cr < cell_ratio_worst:
                                    cell_ratio_worst = cr
                                    cell_fg_worst = r_fg
                        if cell_min_pt < 9.0:
                            small_fonts.append(
                                {"page": page_idx, "slot": f"{tbl_key}[{ri},{ci}]", "font_pt": round(cell_min_pt, 1)}
                            )
                        req_ratio = 3.0 if (cell_min_pt < 99.0 and cell_min_pt >= 18.0) else 4.5
                        if cell_fg_worst is not None and cell_ratio_worst < req_ratio:
                            contrast_warnings.append(
                                {
                                    "page": page_idx,
                                    "slot": f"{tbl_key}[{ri},{ci}]",
                                    "fg_rgb": f"#{cell_fg_worst[0]:02X}{cell_fg_worst[1]:02X}{cell_fg_worst[2]:02X}",
                                    "bg_rgb": f"#{cell_bg[0]:02X}{cell_bg[1]:02X}{cell_bg[2]:02X}",
                                    "contrast_ratio": cell_ratio_worst,
                                    "min_required": req_ratio,
                                }
                            )

        echo = notes_echo_ratio("\n".join(non_title_texts), nt)
        if echo >= 0.72:
            notes_echo_warnings.append(
                {"page": page_idx, "similarity": echo, "message": "speaker notes closely repeat visible slide text"}
            )

        for i in range(len(content_boxes)):
            for j in range(i + 1, len(content_boxes)):
                k1, n1, b1, _ = content_boxes[i]
                k2, n2, b2, _ = content_boxes[j]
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
        # Check hairline divider lines colliding directly across text/title/table/chart/pic
        for lk, ln, lb in divider_lines:
            for ck, cn, cb, est_h in content_boxes:
                if _divider_collides_with_box(lb, cb, est_h):
                    overlaps.append(
                        {
                            "page": page_idx,
                            "shapes": [lk, ck],
                            "names": [ln, cn],
                            "overlap_ratio": 1.0,
                            "kind": "divider_collision",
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
            "low_res_pictures": low_res_pictures,
            "text_overflows": text_overflows,
            "dense_slides": dense_slides,
            "small_fonts": small_fonts,
            "contrast_warnings": contrast_warnings,
            "truncated_axis_warnings": truncated_axis_warnings,
            "placeholder_warnings": placeholder_warnings,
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
    if "const" in schema and value != schema["const"]:
        type_errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")
        return
    if "allOf" in schema and isinstance(schema["allOf"], list):
        for branch in schema["allOf"]:
            _validate_schema_node(branch, value, path, missing, type_errors, checked)
    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        matches = 0
        for branch in schema["oneOf"]:
            bm, bt, bc = [], [], []
            _validate_schema_node(branch, value, path, bm, bt, bc)
            if not bm and not bt:
                matches += 1
        if matches != 1:
            type_errors.append(f"{path}: value matched {matches} branches of oneOf (expected 1)")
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
                if k not in value:
                    missing.append(fp)
                elif value[k] is None:
                    sub_s = props.get(k) if isinstance(props, dict) else None
                    allows_null = False
                    if isinstance(sub_s, dict):
                        st = sub_s.get("type")
                        if st == "null" or (isinstance(st, list) and "null" in st):
                            allows_null = True
                        elif any(isinstance(b, dict) and b.get("type") == "null" for b in sub_s.get("anyOf", []) + sub_s.get("oneOf", [])):
                            allows_null = True
                    if not allows_null:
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
            if schema.get("additionalProperties") is False:
                extras = sorted(set(value.keys()) - set(props.keys()))
                if extras:
                    type_errors.append(f"{path or '$'}: unexpected additionalProperties {extras}")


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
        render_env = dict(os.environ)
        render_env.setdefault("LC_ALL", "en_US.UTF-8")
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
                env=render_env,
            )
            (out / "render.log").write_text(log.stdout + log.stderr, encoding="utf8")
            if log.returncode != 0 or not pdf.exists():
                tail = (log.stderr or log.stdout or "").strip()[-400:]
                msg = f"PDF export failed (rc={log.returncode})"
                issues.append(msg)
                return {"status": "failed", "reason": msg, "stderr_tail": tail, "pngs": [], "dpi": dpi}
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
    orig_slides = list(pr.slides)
    orig_sld_ids = list(pr.slides._sldIdLst)
    source_pr = None
    source_states = []
    dropped_samples = []
    deleted_slides = []
    added_slides = []
    edit_page_targets = []  # list of (slide_obj, src_num_or_None)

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
        pages_spec = plan["pages"]
        has_explicit_src = any("source_slide" in r for r in pages_spec)
        if not has_explicit_src:
            check(
                len(before_states) == plan["count"],
                f"edit mode requires starting deck slide count ({len(before_states)}) == plan count ({plan['count']}), "
                f"or explicit 'source_slide' (1-based or null to add) on pages to add/delete/reorder",
            )
            edit_page_targets = [(orig_slides[i], i + 1) for i in range(plan["count"])]
        else:
            seen_src = set()
            final_sld_ids = []
            for idx, r in enumerate(pages_spec):
                if "source_slide" in r and r["source_slide"] is None:
                    check("layout" in r, f"page {idx+1}: adding a new slide in edit mode requires 'layout'")
                    new_sl = pr.slides.add_slide(resolve_layout(pr, r["layout"]))
                    new_sid_el = pr.slides._sldIdLst[-1]
                    final_sld_ids.append(new_sid_el)
                    edit_page_targets.append((new_sl, None))
                    added_slides.append(idx + 1)
                else:
                    src_n = int(r["source_slide"]) if "source_slide" in r else (idx + 1)
                    check(
                        1 <= src_n <= len(orig_slides),
                        f"page {idx+1}: source_slide {src_n} out of range (1..{len(orig_slides)})",
                    )
                    check(src_n not in seen_src, f"page {idx+1}: duplicate source_slide {src_n} in edit mode")
                    seen_src.add(src_n)
                    final_sld_ids.append(orig_sld_ids[src_n - 1])
                    edit_page_targets.append((orig_slides[src_n - 1], src_n))
            # Reorder <p:sldIdLst> without touching untouched slide XML parts
            sld_id_lst = pr.slides._sldIdLst
            for el in list(sld_id_lst):
                sld_id_lst.remove(el)
            for el in final_sld_ids:
                sld_id_lst.append(el)
            for old_idx in range(1, len(orig_slides) + 1):
                if old_idx not in seen_src:
                    deleted_slides.append(old_idx)
                    pr.part.drop_rel(orig_sld_ids[old_idx - 1].rId)
            if deleted_slides:
                res["deleted_slides"] = deleted_slides
            if added_slides:
                res["added_slides"] = added_slides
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
    per_page_edited_charts = []
    per_page_removed_shapes = []
    per_page_dropped_tbs = []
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
            sl, src_slide_num = edit_page_targets[i]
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

        edited_chart_keys = []
        removed_shape_keys = []
        dropped_tb_records = []

        keep = bool(row.get("keep", False))
        if keep:
            check(
                mode == "edit"
                and src_slide_num is not None
                and not any(
                    k in row
                    for k in ("slots", "notes", "picture", "pictures", "cells", "tables", "charts", "edit_charts", "text_boxes", "shapes", "remove_shapes")
                ),
                f"page {i+1}: conflicting keep",
            )
            if not (sl.has_notes_slide and sl.notes_slide.notes_text_frame and sl.notes_slide.notes_text_frame.text.strip()):
                issues.append(f"page {i+1}: kept slide originally had no speaker notes")
        else:
            check(str(row.get("reason", "")).strip(), f"page {i+1}: missing reason")

            copied_table_map = {}
            preserved_pic_records = []
            preserved_native_records = []
            replace_box_fallback = {}
            exclude_keys = set(row.get("exclude_source_shapes", []))
            native_boxes = row.get("native_boxes", {})
            if native_boxes:
                check(isinstance(native_boxes, dict), f"page {i+1}: native_boxes must be an object")

            if mode == "adapt" and src_sl_obj is not None:
                check_source(src_sl_obj, src_slide_num, issues)
                all_src_keys = {shape_key(s) for s in src_sl_obj.shapes}
                src_table_keys = {shape_key(s) for s in src_sl_obj.shapes if s.has_table}
                src_pic_keys = {shape_key(s) for s in src_sl_obj.shapes if is_pic(s)}
                bad_native_table_keys = sorted(set(native_boxes.keys()) & src_table_keys)
                check(
                    not bad_native_table_keys,
                    f"page {i+1}: native_boxes cannot contain table key(s) {bad_native_table_keys}; "
                    f"use preserved_table_box or preserved_table_boxes instead",
                )
                bad_native_unk = sorted(set(native_boxes.keys()) - all_src_keys)
                check(not bad_native_unk, f"page {i+1}: unknown source key(s) in native_boxes: {bad_native_unk}; available: {sorted(all_src_keys)}")
                bad_excl = sorted(exclude_keys - all_src_keys)
                check(not bad_excl, f"page {i+1}: unknown source key(s) in exclude_source_shapes: {bad_excl}; available: {sorted(all_src_keys)}")
                t_boxes_chk = row.get("preserved_table_boxes", {}) or {}
                if t_boxes_chk:
                    check(isinstance(t_boxes_chk, dict), f"page {i+1}: preserved_table_boxes must be an object")
                    bad_tb_keys = sorted(set(t_boxes_chk.keys()) - src_table_keys)
                    check(not bad_tb_keys, f"page {i+1}: unknown table key(s) in preserved_table_boxes: {bad_tb_keys}; tables: {sorted(src_table_keys)}")
                p_boxes_chk = row.get("preserved_picture_boxes", {}) or {}
                if p_boxes_chk:
                    check(isinstance(p_boxes_chk, dict), f"page {i+1}: preserved_picture_boxes must be an object")
                    bad_pb_keys = sorted(set(p_boxes_chk.keys()) - src_pic_keys)
                    check(not bad_pb_keys, f"page {i+1}: unknown picture key(s) in preserved_picture_boxes: {bad_pb_keys}; pictures: {sorted(src_pic_keys)}")

                # Warn on dark/light polarity mismatch when migrating text/tables/shapes
                src_tc = extract_theme_colors(src_sl_obj.slide_layout.slide_master)
                dst_tc = extract_theme_colors(sl.slide_layout.slide_master)
                src_pol = bg_polarity(effective_bg_rgb(src_sl_obj, src_tc))
                dst_pol = bg_polarity(effective_bg_rgb(sl, dst_tc))
                if src_pol != dst_pol:
                    issues.append(
                        f"page {i+1}: polarity change during adapt ({src_pol} -> {dst_pol}); review migrated table/shape/text contrast"
                    )

                # Copy charts, OMML equation shapes (including placeholder-hosted!), lines/connectors, auto-shapes, and groups
                for obj in src_sl_obj.shapes:
                    ok = shape_key(obj)
                    if ok in exclude_keys:
                        continue
                    should_copy = False
                    kind = None
                    if obj.has_chart and row.get("preserve_charts", True):
                        should_copy = True
                        kind = "chart"
                    elif has_omml(obj) and row.get("preserve_equations", True):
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
                    elif (
                        obj.shape_type == MSO_SHAPE_TYPE.TEXT_BOX
                        and not obj.is_placeholder
                        and not has_omml(obj)
                        and obj.has_text_frame
                        and obj.text.strip()
                        and not row.get("preserve_text_boxes", False)
                    ):
                        dropped_tb_records.append({"source_key": ok, "text": obj.text.strip()[:80]})

                    if should_copy:
                        box = native_boxes.get(ok)
                        if box is not None:
                            rect = _validate_box_in(pr, box, f"native_boxes[{ok}]")
                        else:
                            rect = map_rect_between_decks(obj, source_pr, pr, sl, src_sl=src_sl_obj)
                        new_obj = copy_frame(obj, src_sl_obj, sl, rect, issues=issues)
                        preserved_native_records.append(
                            {"source_key": ok, "new_key": shape_key(new_obj), "kind": kind, "name": obj.name}
                        )
                if dropped_tb_records:
                    row["dropped_text_boxes"] = dropped_tb_records
                    issues.append(
                        f"page {i+1}: {len(dropped_tb_records)} non-placeholder source textbox(es) not migrated "
                        f"({[d['source_key'] for d in dropped_tb_records]}); set preserve_text_boxes=true if they are diagram labels"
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
                                src_s, src_sl_obj, source_pr, pr, sl, custom_box=custom, issues=issues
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
                    for orig_pic in originals:
                        if shape_key(orig_pic) == replaced:
                            replace_box_fallback[replaced] = map_rect_between_decks(orig_pic, source_pr, pr, sl, src_sl=src_sl_obj)
                            break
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
                            rect = map_rect_between_decks(src_s, source_pr, pr, sl, src_sl=src_sl_obj)
                        _, sz, digest = copy_picture_lossless(src_s, src_sl_obj, sl, rect, issues=issues)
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

            # Explicit shape removal in edit mode (e.g. removing outdated chart/picture/box)
            if row.get("remove_shapes"):
                check(mode == "edit", f"page {i+1}: remove_shapes is supported in edit mode (use exclude_source_shapes in adapt mode)")
                rm_map = {shape_key(s): s for s in sl.shapes}
                for rk in row["remove_shapes"]:
                    check(rk in rm_map, f"page {i+1}: remove_shapes key '{rk}' not found; available: {sorted(rm_map.keys())}")
                    el_rm = rm_map[rk]._element
                    el_rm.getparent().remove(el_rm)
                    removed_shape_keys.append(rk)
                row["removed_shapes"] = removed_shape_keys

            slots = {shape_key(s): s for s in sl.shapes}
            _, sl_pol, sl_minor_font, _, _ = _slide_theme_defaults(sl)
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
                if isinstance(v, list):
                    _apply_rich_paragraphs(
                        s.text_frame,
                        v,
                        {"font_name": sl_minor_font, "color": "#F1F5F9" if sl_pol == "dark" else "#1E293B"},
                    )
                else:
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
                target_cell = tbl_shape.table.cell(r_idx, c_idx)
                check(not target_cell.is_spanned, "edit merged cells at their origin")
                # Inherit fallback rPr from cell or sibling cell so empty cells don't jump to 18pt black
                fb_rpr = None
                for p0 in target_cell.text_frame.paragraphs:
                    fb_rpr = _first_run_rpr(p0)
                    if fb_rpr is not None:
                        break
                if fb_rpr is None:
                    for c_sib in tbl_shape.table.rows[r_idx].cells:
                        if c_sib is not target_cell:
                            for p0 in c_sib.text_frame.paragraphs:
                                fb_rpr = _first_run_rpr(p0)
                                if fb_rpr is not None:
                                    break
                        if fb_rpr is not None:
                            break
                if isinstance(v, list):
                    set_cell_rich_runs(target_cell, v, defaults={"font_name": sl_minor_font})
                else:
                    replace_text(target_cell.text_frame, v, fallback_rpr=fb_rpr)

            # In-place native chart editing (title, axis bounds/titles, colors, or data + XLSX sync)
            edited_chart_records = []
            for ec_spec in row.get("edit_charts", []):
                ec_res = edit_chart_spec(sl, slots, ec_spec)
                edited_chart_records.append(ec_res)
                if ec_res.get("data_updated"):
                    edited_chart_keys.append(ec_res["key"])
            if edited_chart_records:
                row["edited_charts"] = edited_chart_records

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

            # Declarative shapes (divider lines, cards, arrows, pills)
            created_shapes = []
            for sp_spec in row.get("shapes", []):
                created_shapes.append(insert_shape_spec(pr, sl, sp_spec))
            if created_shapes:
                row["created_shapes"] = created_shapes

            # Declarative text boxes (captions, callouts, rich bullets)
            created_tbs = []
            for tb_spec in row.get("text_boxes", []):
                created_tbs.append(insert_textbox_spec(pr, sl, tb_spec))
            if created_tbs:
                row["created_text_boxes"] = created_tbs

            # Single or multiple picture insertion
            pic_list = []
            if "picture" in row:
                pic_list.append(row["picture"])
            if "pictures" in row:
                check(isinstance(row["pictures"], list), f"page {i+1}: pictures must be a list")
                pic_list.extend(row["pictures"])
            for pspec in pic_list:
                fb_box = None
                if mode == "adapt":
                    check(
                        pspec.get("slot") not in {shape_key(s) for s in sl.shapes if is_pic(s)},
                        "use picture.replace_source for explicit original picture replacement",
                    )
                    if pspec.get("replace_source") in replace_box_fallback:
                        fb_box = replace_box_fallback[pspec["replace_source"]]
                elif mode == "edit" and pspec.get("replace_source") and not pspec.get("slot"):
                    rep_k = pspec["replace_source"]
                    check(
                        rep_k in slots and is_pic(slots[rep_k]),
                        f"page {i+1}: picture.replace_source '{rep_k}' not found as a picture on slide",
                    )
                    pspec_copy = dict(pspec)
                    pspec_copy["slot"] = rep_k
                    insert_picture_spec(pr, sl, slots, pspec_copy, fallback_box_emu=fb_box)
                    pspec["sha256"] = pspec_copy["sha256"]
                    pspec["size_px"] = pspec_copy["size_px"]
                    pspec_copy = None
                else:
                    pspec_copy = pspec
                if pspec_copy is not None:
                    insert_picture_spec(pr, sl, slots, pspec, fallback_box_emu=fb_box)
                vis_after_pic = slide_visible_text(sl)
                check(
                    " ".join(pspec["caption"].split()) in " ".join(vis_after_pic.split()),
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
            if mode == "edit" and src_slide_num is not None and "notes" not in row:
                check(
                    sl.has_notes_slide
                    and sl.notes_slide.notes_text_frame
                    and sl.notes_slide.notes_text_frame.text.strip(),
                    f"page {i+1}: no existing notes; supply notes",
                )
            else:
                check(notes_val and str(notes_val).strip(), f"page {i+1}: empty notes")
                sl.notes_slide.notes_text_frame.text = str(notes_val).strip() + "\n" + refs

        per_page_edited_charts.append(edited_chart_keys)
        per_page_removed_shapes.append(removed_shape_keys)
        per_page_dropped_tbs.append(dropped_tb_records)

        visible = slide_visible_text(sl)
        claim_norm = " ".join(unicodedata.normalize("NFKC", row["claim"]).replace("\u2212", "-").split())
        vis_norm = " ".join(unicodedata.normalize("NFKC", visible).replace("\u2212", "-").split())
        check(
            claim_norm in vis_norm,
            f"claim missing on page {i+1}",
        )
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
        if mode == "edit" and src_num is not None:
            before_st = before_states[src_num - 1]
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
            edited_charts=per_page_edited_charts[i],
            removed_shapes=per_page_removed_shapes[i],
            dropped_text_boxes=per_page_dropped_tbs[i],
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
        "lost_tables": [
            {"page": d["page"], "items": d["native_integrity"]["lost_tables"]}
            for d in res["changes"]
            if d["native_integrity"]["lost_tables"]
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
        "dropped_text_boxes": [
            {"page": d["page"], "items": d["dropped_text_boxes"]}
            for d in res["changes"]
            if d.get("dropped_text_boxes")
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
            + (" [divider]" if ov.get("kind") == "divider_collision" else "")
        )
    for pd in checks["layout"]["picture_distortions"]:
        issues.append(
            f"page {pd['page']}: picture {pd['slot']} aspect distortion ({pd['rel_error']*100:.1f}%)"
        )
    for lr in checks["layout"]["low_res_pictures"]:
        issues.append(
            f"page {lr['page']}: low-resolution picture {lr['slot']} ({lr['effective_dpi']} DPI)"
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
    for phw in checks["layout"]["placeholder_warnings"]:
        issues.append(f"page {phw['page']}: draft/placeholder token in {phw['slot']}: {phw['snippet']}")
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
        "low_res_pictures": len(checks["layout"]["low_res_pictures"]),
        "small_fonts": len(checks["layout"]["small_fonts"]),
        "dense_slides": len(checks["layout"]["dense_slides"]),
        "contrast_warnings": len(checks["layout"]["contrast_warnings"]),
        "truncated_axis_warnings": len(checks["layout"]["truncated_axis_warnings"]),
        "placeholder_warnings": len(checks["layout"]["placeholder_warnings"]),
        "unmapped_declared_fonts": len(checks["fonts"]["unmapped_declared_fonts"]),
        "lost_charts": len(checks["native_integrity"]["lost_charts"]),
        "lost_tables": len(checks["native_integrity"]["lost_tables"]),
        "lost_equations": len(checks["native_integrity"]["lost_equations"]),
        "lost_merges": len(checks["native_integrity"]["lost_merges"]),
        "dropped_text_boxes": len(checks["native_integrity"]["dropped_text_boxes"]),
        "deleted_slides": deleted_slides,
        "added_slides": added_slides,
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
        res.update(case_id=case["case_id"], status="partial", uncertainty=[], source_root=str(plan_path.resolve().parent))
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


def verify_source_materials(out: Path, res: dict, blockers: list, source_root=None, case_path=None):
    """Re-read and strictly re-verify actual input decks, pictures, and evidence quotes/SHAs.

    Distinguishes 3 honest states:
      - 'reverified': all inputs resolved, exact SHA-256 match, and every evidence quote re-validated
      - 'mismatch': any resolved input changed/failed quote check, or disappeared under a reachable root (blocker!)
      - 'build_time_snapshot_only': original source root/files unreachable after relocation (cannot claim ok!)
    """
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mismatches = []
    missing_unreachable = []
    checked_items = []
    evidence_pages = read_json(out / "evidence.json") if (out / "evidence.json").is_file() else res.get("pages", [])

    if source_root:
        explicit_root = Path(source_root).resolve()
        if not explicit_root.is_dir():
            msg = f"--source-root not found or not a directory: {explicit_root}"
            mismatches.append(msg)
            blockers.append(msg)
            return {
                "status": "mismatch",
                "reverified": False,
                "root_origin": "explicit",
                "roots": [str(explicit_root)],
                "checked_count": 0,
                "mismatches": mismatches,
                "missing_sources": [],
                "checked_utc": now_utc,
            }
        roots = [explicit_root]
        root_origin = "explicit"
    elif res.get("source_root"):
        explicit_root = None
        roots = [Path(res["source_root"])]
        root_origin = "build_source_root"
    else:
        explicit_root = None
        roots = [out.parent]
        if case_path is not None and case_path.is_file():
            cp_parent = case_path.resolve().parent
            if cp_parent not in roots:
                roots.append(cp_parent)
        root_origin = "legacy_parent_fallback"

    def resolve_path(file_str: str):
        p = Path(file_str)
        if p.is_absolute():
            if p.exists():
                return p, True, True
            if explicit_root is not None:
                cand = explicit_root / p.name
                if cand.exists():
                    return cand, True, True
                return cand, False, True
            return p, False, p.parent.is_dir()
        for rt in roots:
            cand = rt / p
            if cand.exists():
                return cand, True, True
        return roots[0] / p, False, any(rt.is_dir() for rt in roots)

    def check_sha_item(label: str, file_str: str, expected_sha: str):
        if not file_str:
            return None
        resolved, exists, root_reachable = resolve_path(file_str)
        if not exists:
            if root_reachable and root_origin != "legacy_parent_fallback":
                msg = f"source missing since build ({label}): {file_str}"
                mismatches.append(msg)
            else:
                msg = f"source unreachable for re-verification ({label}): {file_str}"
                missing_unreachable.append(msg)
            return None
        actual_sha = sha_file(resolved)
        if not expected_sha:
            msg = f"missing recorded sha256 for source ({label}): {file_str}"
            mismatches.append(msg)
            return resolved
        if actual_sha != expected_sha:
            msg = f"source file changed since build ({label}): {file_str} (sha256 {expected_sha[:12]} -> {actual_sha[:12]})"
            mismatches.append(msg)
            return resolved
        checked_items.append({"label": label, "file": str(resolved), "sha256": actual_sha})
        return resolved

    # 1. Starting / template deck and adapt source_deck
    if res.get("source"):
        check_sha_item("deck", res["source"], res.get("source_sha256"))
    if res.get("source_deck"):
        check_sha_item("source_deck", res["source_deck"], res.get("source_deck_sha256"))

    # 2. Every evidence source entry (SHA-256 + live quote re-read) and picture asset
    for pg in evidence_pages:
        pnum = pg.get("page", "?")
        for s_idx, src in enumerate(pg.get("sources", []), 1):
            f_str = src.get("file", "")
            loc = src.get("locator", f"source {s_idx}")
            label = f"page {pnum} source {loc}"
            resolved = check_sha_item(label, f_str, src.get("sha256"))
            if resolved is not None:
                probe = dict(src)
                probe["file"] = str(resolved)
                try:
                    verify_evidence(probe)
                except Exception as exc:
                    msg = f"source quote re-verification failed ({label}): {exc}"
                    mismatches.append(msg)
        pic_list = []
        if isinstance(pg.get("picture"), dict):
            pic_list.append(pg["picture"])
        for pitem in pg.get("pictures", []) or []:
            if isinstance(pitem, dict):
                pic_list.append(pitem)
        for p_idx, pic in enumerate(pic_list, 1):
            if pic.get("file"):
                check_sha_item(f"page {pnum} picture {p_idx}", pic["file"], pic.get("sha256"))

    if mismatches:
        sv_status = "mismatch"
        reverified = False
        for m in mismatches:
            if m not in blockers:
                blockers.append(m)
    elif missing_unreachable:
        sv_status = "build_time_snapshot_only"
        reverified = False
        hint = (
            f"build-time snapshot only: {len(missing_unreachable)} input source(s) unreachable for re-verification; "
            f"pass --source-root <dir> if materials were relocated or finalize with --status partial"
        )
        if hint not in blockers:
            blockers.append(hint)
    else:
        sv_status = "reverified"
        reverified = True

    return {
        "status": sv_status,
        "reverified": reverified,
        "root_origin": root_origin,
        "roots": [str(r) for r in roots],
        "checked_count": len(checked_items),
        "mismatches": mismatches,
        "missing_sources": missing_unreachable,
        "checked_utc": now_utc,
    }


def verify_delivery(out: Path, res: dict, blockers: list, source_root=None, case_path=None):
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
            "source_root",
            "source_verification",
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
                print(f"error: cannot override audit field {key}", file=sys.stderr)
                raise SystemExit(1)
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
        verify_delivery(out, res, blockers, source_root=getattr(args, "source_root", None), case_path=case_path)
        sv = verify_source_materials(out, res, blockers, source_root=getattr(args, "source_root", None), case_path=case_path)
        res["source_verification"] = sv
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
                for k in ("lost_charts", "lost_tables", "lost_equations", "lost_merges"):
                    if ni.get(k):
                        blockers.append(f"{k} detected ({len(ni[k])})")
                if checks.get("unmatched_numbers"):
                    blockers.append(
                        f"unmatched_numbers detected on page(s) {sorted(checks['unmatched_numbers'].keys())}; "
                        f"verify calculations in derived_numbers or pass --acknowledge-warnings"
                    )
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
    sv_status = (res.get("source_verification") or {}).get("status")
    if is_complete_req and blockers:
        res["status"] = "partial"
        res["finalize"] = {
            "requested_status": requested_status,
            "promoted": False,
            "source_verification_status": sv_status,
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
        elif sv_status == "build_time_snapshot_only":
            note_msg = "source_verification: build_time_snapshot_only (original inputs unreachable; not reverified)"
            if note_msg not in res["uncertainty"]:
                res["uncertainty"].append(note_msg)
        res["finalize"] = {
            "requested_status": requested_status,
            "promoted": is_complete_req,
            "source_verification_status": sv_status,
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


def _extract_booktabs_tables_from_page(page, page_num: int, captions: list, figure_boxes_pt: list):
    """Extract horizontal-rule academic (booktabs-style) tables cleanly using PDF vector rules + word x-gaps."""
    pw_pt = float(page.rect.width) or 1.0
    ph_pt = float(page.rect.height) or 1.0
    h_rules = []
    try:
        for dr in page.get_drawings():
            r = dr.get("rect")
            if r is None:
                continue
            w = r.x1 - r.x0
            h = r.y1 - r.y0
            if w >= 45.0 and h <= 3.0:
                h_rules.append((float(r.x0), float((r.y0 + r.y1) / 2.0), float(r.x1)))
    except Exception:
        return []
    if len(h_rules) < 2:
        return []
    # Deduplicate overlapping rules at same y
    h_rules.sort(key=lambda x: (round(x[1], 1), x[0]))
    merged_rules = []
    for x0, y, x1 in h_rules:
        if merged_rules and abs(merged_rules[-1][1] - y) <= 1.8:
            px0, py, px1 = merged_rules[-1]
            if not (x1 < px0 - 6 or x0 > px1 + 6):
                merged_rules[-1] = (min(px0, x0), (py + y) / 2.0, max(px1, x1))
                continue
        merged_rules.append((x0, y, x1))

    # Group horizontally aligned rules (same table column span), breaking on any Table/Figure caption between rules
    tbl_caps_pt = [
        (c["bbox_norm"][0] * pw_pt, c["bbox_norm"][1] * ph_pt, c["bbox_norm"][2] * pw_pt, c["bbox_norm"][3] * ph_pt, c["text"])
        for c in captions
        if re.match(r"^(Table|Figure|Fig\.?|表|图)\b", c["text"], re.I) and c.get("bbox_norm")
    ]
    clusters = []
    used = [False] * len(merged_rules)
    for idx, r0 in enumerate(merged_rules):
        if used[idx]:
            continue
        used[idx] = True
        cl = [r0]
        for j in range(idx + 1, len(merged_rules)):
            if used[j]:
                continue
            x0, y, x1 = merged_rules[j]
            ref_x0 = min(c[0] for c in cl)
            ref_x1 = max(c[2] for c in cl)
            ov = min(x1, ref_x1) - max(x0, ref_x0)
            min_w = max(1.0, min(x1 - x0, ref_x1 - ref_x0))
            last_y = cl[-1][1]
            # Stop clustering if a Table/Figure caption sits between last_y and y in this column span
            sep_by_cap = any(
                min(cx1, max(ref_x1, x1)) - max(cx0, min(ref_x0, x0)) > min_w * 0.3
                and last_y + 2.0 <= (cy0 + cy1) / 2.0 <= y - 2.0
                for cx0, cy0, cx1, cy1, _ in tbl_caps_pt
            )
            if not sep_by_cap and ov / min_w >= 0.55 and (y - last_y) <= 140.0 and (y - cl[0][1]) <= 460.0:
                cl.append((x0, y, x1))
                used[j] = True
        if len(cl) >= 2:
            clusters.append(cl)

    words = page.get_text("words")
    tbl_caps = [c for c in captions if re.match(r"^(Table|表)\b", c["text"], re.I) and c.get("bbox_norm")]
    out = []
    for cl in clusters:
        tx0 = min(c[0] for c in cl)
        tx1 = max(c[2] for c in cl)
        ty0 = cl[0][1]
        ty1 = cl[-1][1]
        if (ty1 - ty0) < 18.0 or (tx1 - tx0) < 60.0:
            continue
        skip_fig = False
        for fx0, fy0, fx1, fy1 in figure_boxes_pt:
            ix = max(0.0, min(tx1, fx1) - max(tx0, fx0))
            iy = max(0.0, min(ty1, fy1) - max(ty0, fy0))
            if (ix * iy) / max(1.0, (tx1 - tx0) * (ty1 - ty0)) > 0.35:
                skip_fig = True
                break
        if skip_fig:
            continue
        matched_cap = None
        best_dist = 999.0
        for tc in tbl_caps:
            cx0, cy0, cx1, cy1 = tc["bbox_norm"][0] * pw_pt, tc["bbox_norm"][1] * ph_pt, tc["bbox_norm"][2] * pw_pt, tc["bbox_norm"][3] * ph_pt
            x_ov = min(tx1, cx1) - max(tx0, cx0)
            if x_ov > min(tx1 - tx0, cx1 - cx0) * 0.35:
                dist = None
                if 0 <= cy0 - ty1 <= 65.0:
                    dist = cy0 - ty1
                elif 0 <= ty0 - cy1 <= 65.0:
                    dist = ty0 - cy1
                if dist is not None and dist < best_dist:
                    best_dist = dist
                    matched_cap = tc["text"]
        if matched_cap is None and len(cl) < 3:
            continue

        tw = [w for w in words if (tx0 - 4.0) <= ((w[0] + w[2]) / 2.0) <= (tx1 + 4.0) and (ty0 - 1.5) <= ((w[1] + w[3]) / 2.0) <= (ty1 + 1.5)]
        if len(tw) < 6:
            continue
        tw.sort(key=lambda w: ((w[1] + w[3]) / 2.0, w[0]))
        row_groups = []
        for w in tw:
            yc = (w[1] + w[3]) / 2.0
            if row_groups and abs(row_groups[-1]["y"] - yc) <= 3.5:
                row_groups[-1]["words"].append(w)
                n_w = len(row_groups[-1]["words"])
                row_groups[-1]["y"] = (row_groups[-1]["y"] * (n_w - 1) + yc) / n_w
            else:
                row_groups.append({"y": yc, "words": [w]})
        if len(row_groups) < 2:
            continue
        if matched_cap is None:
            avg_words = sum(len(rg["words"]) for rg in row_groups) / len(row_groups)
            if avg_words > 14:
                continue

        # Compute column gutters using body rows when possible (skipping spanning top header rows / group banners)
        def _find_splits(rows_subset, min_gap=2.5):
            bins = max(20, int(math.ceil(tx1 - tx0)))
            occ = [0] * bins
            for rg in rows_subset:
                for w in rg["words"]:
                    bx0 = max(0, min(bins - 1, int(math.floor(w[0] - tx0))))
                    bx1 = max(bx0 + 1, min(bins, int(math.ceil(w[2] - tx0))))
                    for bi in range(bx0, bx1):
                        occ[bi] += 1
            sp = []
            in_g = False
            gs = 0
            for bi in range(bins):
                if occ[bi] == 0:
                    if not in_g:
                        in_g = True
                        gs = bi
                elif in_g:
                    if bi - gs >= min_gap and gs > 2 and bi < bins - 2:
                        sp.append(tx0 + (gs + bi) / 2.0)
                    in_g = False
            return sp

        splits = _find_splits(row_groups, min_gap=3.0)
        if len(row_groups) >= 4:
            # Body rows often have pure vertical column gutters even under spanning multi-column headers
            body_candidates = [rg for rg in row_groups[1:] if len(rg["words"]) >= 2]
            if len(body_candidates) >= 2:
                # Prefer rows whose last word is numeric (typical data rows, avoiding text sub-banners like "Fine-tuning approach")
                num_rows = [rg for rg in body_candidates if any(re.search(r"\d", w[4]) for w in rg["words"][1:])]
                b_splits = _find_splits(num_rows if len(num_rows) >= 2 else body_candidates, min_gap=2.0)
                if len(b_splits) > len(splits):
                    splits = b_splits
        if not splits:
            continue
        col_bounds = [tx0 - 4.0] + splits + [tx1 + 4.0]
        clean_rows = []
        for rg in row_groups:
            cells = [[] for _ in range(len(col_bounds) - 1)]
            for w in sorted(rg["words"], key=lambda x: x[0]):
                xc = (w[0] + w[2]) / 2.0
                ci = len(cells) - 1
                for idx_c in range(len(col_bounds) - 1):
                    if col_bounds[idx_c] <= xc < col_bounds[idx_c + 1]:
                        ci = idx_c
                        break
                cells[ci].append(unicodedata.normalize("NFKC", w[4]))
            clean_rows.append([" ".join(cs).strip() for cs in cells])
        clean_rows = [r for r in clean_rows if any(r)]
        if len(clean_rows) < 2 or len(clean_rows[0]) < 2:
            continue
        total_cells = len(clean_rows) * len(clean_rows[0])
        non_empty = sum(1 for r in clean_rows for c in r if c)
        if non_empty < 4 or (non_empty / max(1, total_cells)) < 0.35 or len(clean_rows[0]) > 16:
            continue
        out.append(
            {
                "page": page_num,
                "table_index": len(out) + 1,
                "rows_count": len(clean_rows),
                "cols_count": len(clean_rows[0]),
                "bbox_norm": [
                    round(tx0 / pw_pt, 4),
                    round(ty0 / ph_pt, 4),
                    round(tx1 / pw_pt, 4),
                    round(ty1 / ph_pt, 4),
                ],
                "caption": matched_cap,
                "extraction_method": "booktabs_rules",
                "rows": clean_rows,
            }
        )
    return out


def _suggest_figure_crops(page, captions: list, blocks: list):
    """Estimate clean figure crop boxes above Figure captions using images + drawings, stopping above caption text."""
    pw_pt = float(page.rect.width) or 1.0
    ph_pt = float(page.rect.height) or 1.0
    fig_boxes_pt = []
    visual_rects = []
    for img_info in page.get_images(full=True):
        try:
            for r in page.get_image_rects(img_info[0]):
                if r.width > 12 and r.height > 12:
                    visual_rects.append((r.x0, r.y0, r.x1, r.y1))
        except Exception:
            pass
    try:
        for dr in page.get_drawings():
            r = dr.get("rect")
            if r is not None and (r.x1 - r.x0) > 6 and (r.y1 - r.y0) > 6:
                visual_rects.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1)))
    except Exception:
        pass

    for cap in captions:
        if not re.match(r"^(Figure|Fig\.?|图)\b", cap["text"], re.I) or not cap.get("bbox_norm"):
            continue
        cx0 = cap["bbox_norm"][0] * pw_pt
        cy0 = cap["bbox_norm"][1] * ph_pt
        cx1 = cap["bbox_norm"][2] * pw_pt
        band_x0 = 0.06 * pw_pt if (cx1 - cx0) > 0.35 * pw_pt else max(0.04 * pw_pt, cx0 - 0.14 * pw_pt)
        band_x1 = 0.94 * pw_pt if (cx1 - cx0) > 0.35 * pw_pt else min(0.96 * pw_pt, cx1 + 0.14 * pw_pt)
        upper_y = 0.04 * ph_pt
        for blk in blocks:
            bx0, by0, bx1, by1, btxt = blk[0], blk[1], blk[2], blk[3], blk[4]
            if by1 >= cy0 - 8.0 or by1 < 0.05 * ph_pt:
                continue
            ov_x = min(bx1, band_x1) - max(bx0, band_x0)
            b_clean = " ".join(btxt.split())
            if ov_x > 0.25 * pw_pt and len(b_clean) > 80 and (bx1 - bx0) > 0.30 * pw_pt:
                upper_y = max(upper_y, by1 + 4.0)
        cand = [
            vr for vr in visual_rects
            if vr[3] <= cy0 + 2.0 and vr[1] >= upper_y - 4.0
            and min(vr[2], band_x1) - max(vr[0], band_x0) > 10.0
        ]
        if cand:
            fx0 = max(0.02 * pw_pt, min(v[0] for v in cand) - 6.0)
            fy0 = max(0.02 * ph_pt, min(v[1] for v in cand) - 6.0)
            fx1 = min(0.98 * pw_pt, max(v[2] for v in cand) + 6.0)
            fy1 = min(cy0 - 3.0, max(v[3] for v in cand) + 4.0)
            if fy1 - fy0 >= 30.0 and fx1 - fx0 >= 50.0:
                cap["suggested_crop_box_norm"] = [
                    round(fx0 / pw_pt, 4),
                    round(fy0 / ph_pt, 4),
                    round(fx1 / pw_pt, 4),
                    round(fy1 / ph_pt, 4),
                ]
                fig_boxes_pt.append((fx0, fy0, fx1, fy1))
    return fig_boxes_pt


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
            blocks = []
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

            fig_boxes_pt = _suggest_figure_crops(page, captions, blocks)
            page_tables = _extract_booktabs_tables_from_page(page, page_num, captions, fig_boxes_pt)

            if hasattr(page, "find_tables"):
                try:
                    tf = page.find_tables()
                    for tbl in tf.tables:
                        rows = tbl.extract()
                        if not rows or len(rows) < 2 or len(rows[0]) < 2:
                            continue
                        bb = tbl.bbox
                        inside_fig = False
                        for fx0, fy0, fx1, fy1 in fig_boxes_pt:
                            ix = max(0.0, min(bb[2], fx1) - max(bb[0], fx0))
                            iy = max(0.0, min(bb[3], fy1) - max(bb[1], fy0))
                            if (ix * iy) / max(1.0, (bb[2] - bb[0]) * (bb[3] - bb[1])) > 0.35:
                                inside_fig = True
                                break
                        if inside_fig:
                            continue
                        overlaps_bt = False
                        for bt in page_tables:
                            bx0, by0, bx1, by1 = bt["bbox_norm"][0] * pw_pt, bt["bbox_norm"][1] * ph_pt, bt["bbox_norm"][2] * pw_pt, bt["bbox_norm"][3] * ph_pt
                            ix = max(0.0, min(bb[2], bx1) - max(bb[0], bx0))
                            iy = max(0.0, min(bb[3], by1) - max(bb[1], by0))
                            if (ix * iy) / max(1.0, min((bb[2] - bb[0]) * (bb[3] - bb[1]), (bx1 - bx0) * (by1 - by0))) > 0.4:
                                overlaps_bt = True
                                break
                        if overlaps_bt:
                            continue
                        clean_rows = [
                            ["" if c is None else unicodedata.normalize("NFKC", str(c)).replace("\n", " ").strip() for c in r]
                            for r in rows
                        ]
                        non_empty = sum(1 for r in clean_rows for c in r if c)
                        tot_cells = len(clean_rows) * len(clean_rows[0])
                        if non_empty < 4 or (non_empty / max(1, tot_cells)) < 0.35:
                            continue
                        page_tables.append(
                            {
                                "page": page_num,
                                "table_index": len(page_tables) + 1,
                                "rows_count": len(clean_rows),
                                "cols_count": len(clean_rows[0]),
                                "bbox_norm": [
                                    round(bb[0] / pw_pt, 4),
                                    round(bb[1] / ph_pt, 4),
                                    round(bb[2] / pw_pt, 4),
                                    round(bb[3] / ph_pt, 4),
                                ],
                                "extraction_method": "grid_lines",
                                "rows": clean_rows,
                            }
                        )
                except Exception:
                    pass
            extracted_tables.extend(page_tables)
            page_table_count = len(page_tables)

            max_img_cov = 0.0
            for img_info in imgs:
                try:
                    for r in page.get_image_rects(img_info[0]):
                        max_img_cov = max(max_img_cov, (r.width * r.height) / max(1.0, pw_pt * ph_pt))
                except Exception:
                    pass
            likely_scanned = (len(norm_txt.strip()) < 20 and len(imgs) > 0) or (
                max_img_cov > 0.45 and len(norm_txt.strip()) < 120
            )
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
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        trimmed = False
        if getattr(args, "auto_trim", False):
            bg_im = Image.new("RGB", img.size, img.getpixel((0, 0)))
            diff = ImageChops.difference(img, bg_im).convert("L").point(lambda p: 255 if p > 12 else 0)
            bb = diff.getbbox()
            if bb:
                pad = 8
                crop_box = (max(0, bb[0] - pad), max(0, bb[1] - pad), min(img.width, bb[2] + pad), min(img.height, bb[3] + pad))
                if crop_box != (0, 0, img.width, img.height):
                    img = img.crop(crop_box)
                    trimmed = True
        img.save(str(out_png))

    sidecar = {
        "source_pdf": str(pdf_path),
        "source_pdf_sha256": sha_file(pdf_path),
        "page": args.page,
        "box_norm": [x0, y0, x1, y1],
        "dpi": args.dpi,
        "auto_trim": trimmed,
        "output_png": str(out_png),
        "output_sha256": sha_file(out_png),
        "size_px": [img.width, img.height],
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
    p_fin.add_argument("--source-root", type=Path, help="Explicit root directory to re-verify relocated input materials")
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
    p_crp.add_argument("--auto-trim", action="store_true", help="Trim uniform outer whitespace margins with small padding")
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
