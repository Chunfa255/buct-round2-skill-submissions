"""Evidence-bound academic PowerPoint generation, local editing, cross-template
adaptation, slide-by-slide diffing, layout/font/time auditing, PDF figure/text
extraction, and dynamic output_contract finalization.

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
from datetime import datetime, timezone
from pathlib import Path

from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER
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
NUM_RE = re.compile(r"(?<![\d.])[−+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[%‰]?")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[.'/-][A-Za-z0-9]+)*")
SUBSET_PREFIX_RE = re.compile(r"^[A-Z]{6}\+")
A_NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}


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
    if s.shape_type == MSO_SHAPE_TYPE.PICTURE:
        try:
            return sha_bytes(s.image.blob)
        except Exception:
            return None
    return None


def inspect_shapes(sl):
    out = {}
    for s in sl.shapes:
        k = shape_key(s)
        stype = str(s.placeholder_format.type) if s.is_placeholder else str(s.shape_type)
        if s.has_table:
            desc = f"table {len(s.table.rows)}x{len(s.table.columns)}"
        elif s.shape_type == MSO_SHAPE_TYPE.PICTURE:
            try:
                with Image.open(io.BytesIO(s.image.blob)) as im:
                    pw, ph = im.size
                h = sha_bytes(s.image.blob)[:12]
                desc = f"picture {pw}x{ph} sha256={h}"
            except Exception:
                desc = "picture"
        elif s.has_text_frame:
            desc = s.text
        else:
            desc = ""
        out[k] = [s.name, stype, desc, bbox_in(s)]
    return out


def extract_theme_fonts(master):
    fonts = {"major": [], "minor": []}
    try:
        for rel in master.part.rels.values():
            if "theme" in rel.reltype:
                root = etree.fromstring(rel.target_part.blob)
                for tag, key in (("majorFont", "major"), ("minorFont", "minor")):
                    vals = []
                    for sub in ("latin", "ea", "cs"):
                        for el in root.xpath(f".//a:{tag}/a:{sub}", namespaces=A_NS):
                            tf = el.get("typeface")
                            if tf and tf not in vals:
                                vals.append(tf)
                    fonts[key] = vals
    except Exception:
        pass
    return fonts


def master_hashes(pr: Presentation):
    hashes = []
    for idx, m in enumerate(pr.slide_masters):
        h = hashlib.sha256()
        h.update(etree.tostring(m._element, method="c14n"))
        for layout in m.slide_layouts:
            h.update(etree.tostring(layout._element, method="c14n"))
        hashes.append(
            {
                "index": idx,
                "name": m.name,
                "layouts_count": len(m.slide_layouts),
                "sha256": h.hexdigest(),
                "theme_fonts": extract_theme_fonts(m),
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


def inspect_presentation(pr: Presentation):
    slide_details = []
    for i, sl in enumerate(pr.slides, 1):
        notes_text = ""
        if sl.has_notes_slide and sl.notes_slide.notes_text_frame:
            notes_text = sl.notes_slide.notes_text_frame.text.strip()
        tables = []
        pictures = []
        for s in sl.shapes:
            if s.has_table:
                tables.append(
                    {
                        "key": shape_key(s),
                        "name": s.name,
                        "rows": len(s.table.rows),
                        "cols": len(s.table.columns),
                        "bbox_in": bbox_in(s),
                    }
                )
            elif s.shape_type == MSO_SHAPE_TYPE.PICTURE:
                pictures.append(
                    {
                        "key": shape_key(s),
                        "name": s.name,
                        "sha256": shape_picture_sha(s),
                        "bbox_in": bbox_in(s),
                    }
                )
        slide_details.append(
            {
                "page": i,
                "layout_name": sl.slide_layout.name,
                "shape_count": len(sl.shapes),
                "has_notes": bool(notes_text),
                "notes_preview": notes_text[:160],
                "tables": tables,
                "pictures": pictures,
            }
        )
    return {
        "meta": {
            "slide_width_in": round(pr.slide_width / EMU_PER_INCH, 3),
            "slide_height_in": round(pr.slide_height / EMU_PER_INCH, 3),
            "slide_count": len(pr.slides),
            "masters": master_hashes(pr),
            "declared_fonts": collect_declared_fonts(pr),
        },
        "layouts": [(l.name, inspect_shapes(l)) for l in all_layouts(pr)],
        "slides": [inspect_shapes(s) for s in pr.slides],
        "slide_details": slide_details,
    }


def snapshot(sl) -> str:
    h = hashlib.sha256()
    h.update(etree.tostring(sl._element, method="c14n"))
    if sl.has_notes_slide:
        h.update(etree.tostring(sl.notes_slide._element, method="c14n"))
    pic_hashes = sorted(
        f"{shape_key(s)}:{shape_picture_sha(s)}"
        for s in sl.shapes
        if s.shape_type == MSO_SHAPE_TYPE.PICTURE
    )
    if pic_hashes:
        h.update(("|".join(pic_hashes)).encode("utf8"))
    return h.hexdigest()


def extract_slide_state(sl):
    slots = {}
    tables = {}
    pictures = []
    for s in sl.shapes:
        k = shape_key(s)
        if s.has_table:
            tables[k] = [
                [cell.text for cell in row.cells] for row in s.table.rows
            ]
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
                }
            )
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
    for pic in state["pictures"]:
        lines.append(f"[pic:{pic['key']}] sha256={pic['sha256'][:12]} px={pic['size_px']}")
    if state["notes"].strip():
        for ln in state["notes"].splitlines():
            lines.append(f"[notes] {ln}")
    return lines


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
    for k in sorted(set(b_tables) | set(a_tables)):
        bt = b_tables.get(k, [])
        at = a_tables.get(k, [])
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
                        {"shape": k, "row": r, "col": c, "before": bv, "after": av}
                    )

    b_pics = {p["sha256"]: p for p in (before_state["pictures"] if before_state else [])}
    a_pics = {p["sha256"]: p for p in (after_state["pictures"] if after_state else [])}
    pic_diffs = {
        "added": [p for h, p in a_pics.items() if h not in b_pics],
        "removed": [p for h, p in b_pics.items() if h not in a_pics],
        "preserved": [p for h, p in a_pics.items() if h in b_pics],
    }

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
        "table_diffs": table_diffs,
        "native_before": before_state.get("native", []) if before_state else [],
        "native_after": after_state["native"],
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
            not p._p.xpath("./a:fld|./a:r/a:rPr/a:hlinkClick"),
            "protected field/link",
        )
        r = p.runs[0] if p.runs else p.add_run()
        r.text = line
        for e in p._p.xpath("./a:r[position()>1]|./a:br"):
            p._p.remove(e)
    for p in pars[len(lines) :]:
        tf._txBody.remove(p._p)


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
    if path.suffix.lower() == ".pdf":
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
    else:
        data = path.read_text(encoding="utf8")

    q_norm = normalize_quote_text(src["quote"])
    matched = q_norm in normalize_quote_text(data)
    if not matched and path.suffix.lower() == ".pdf":
        matched = normalize_pdf_dehyphen(src["quote"]) in normalize_pdf_dehyphen(data)
    check(matched, f"source quote mismatch {src['locator']}")


def place_picture_in_box(sl, img_source, left, top, width, height):
    if isinstance(img_source, (bytes, bytearray)):
        stream = io.BytesIO(img_source)
        with Image.open(io.BytesIO(img_source)) as im:
            w, h = im.size
        pic_shape = sl.shapes.add_picture(
            stream,
            left + (width - int(w * min(width / w, height / h))) // 2,
            top + (height - int(h * min(width / w, height / h))) // 2,
            int(w * min(width / w, height / h)),
            int(h * min(width / w, height / h)),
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


def safe_content_rect(pr: Presentation, sl):
    """Compute a safe bounding box inside the slide avoiding title and footer."""
    margin_x = int(0.5 * EMU_PER_INCH)
    top_y = int(1.65 * EMU_PER_INCH)
    bottom_y = pr.slide_height - int(0.8 * EMU_PER_INCH)
    for s in sl.shapes:
        if s.is_placeholder:
            ptype = s.placeholder_format.type
            if ptype in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
                top_y = max(top_y, int(s.top + s.height + 0.15 * EMU_PER_INCH))
            elif ptype in PROTECTED_PLACEHOLDER_TYPES:
                bottom_y = min(bottom_y, int(s.top - 0.12 * EMU_PER_INCH))
    width = max(int(2.0 * EMU_PER_INCH), pr.slide_width - 2 * margin_x)
    height = max(int(1.5 * EMU_PER_INCH), bottom_y - top_y)
    return margin_x, top_y, width, height


def map_rect_between_decks(shape, src_pr: Presentation, dst_pr: Presentation, dst_sl):
    sx, sy = src_pr.slide_width, src_pr.slide_height
    dx, dy = dst_pr.slide_width, dst_pr.slide_height
    left = int(round((shape.left / sx) * dx))
    top = int(round((shape.top / sy) * dy))
    width = int(round((shape.width / sx) * dx))
    height = int(round((shape.height / sy) * dy))
    safe_l, safe_t, safe_w, safe_h = safe_content_rect(dst_pr, dst_sl)
    left = max(safe_l, min(left, safe_l + safe_w - int(1.0 * EMU_PER_INCH)))
    top = max(safe_t, min(top, safe_t + safe_h - int(0.8 * EMU_PER_INCH)))
    width = min(width, safe_l + safe_w - left)
    height = min(height, safe_t + safe_h - top)
    return left, top, max(width, int(1.0 * EMU_PER_INCH)), max(height, int(0.8 * EMU_PER_INCH))


# Copy editable XML only when all referenced parts can be transferred safely.
from copy import deepcopy
from pptx.parts.chart import ChartPart
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.shapes.shapetree import SlideShapeFactory

def is_pic(s):
    return etree.QName(s._element).localname == 'pic'

def native_state(sl):
    records = []
    for s in sl.shapes:
        if s.has_table or s.has_chart or not (s.has_text_frame or is_pic(s)):
            item = dict(key=shape_key(s), name=s.name, xml_sha256=sha_bytes(s._element.xml.encode()))
            if s.has_table:
                item["merges"] = [[r, c, cell.span_height, cell.span_width]
                    for r, row in enumerate(s.table.rows) for c, cell in enumerate(row.cells)
                    if cell.is_merge_origin]
            if s.has_chart:
                part = s.chart.part
                item["chart_sha256"] = sha_bytes(part.blob)
                item["parts"] = [sha_bytes(rel.target_part.blob) for rel in part.rels.values()
                                 if not rel.is_external]
            records.append(item)
    return records

def check_source(sl, number):
    for s in sl.shapes:
        what = f"source slide {number}, {shape_key(s)} ({s.name})"
        if etree.QName(s._element).localname=="graphicFrame" and not (s.has_chart or s.has_table):
            raise ValueError(f"{what}: unsupported native object {s.shape_type}; use edit on original")
        if is_pic(s):
            check(s.shape_type in (MSO_SHAPE_TYPE.PICTURE, MSO_SHAPE_TYPE.PLACEHOLDER)
                  and not s._element.xpath('.//a:blip/@r:link'), f"{what}: unsupported linked media")
            check(not s._element.xpath('.//a:videoFile|.//a:audioFile'), f"{what}: unsupported media")
        elif not (s.has_table or s.has_chart or s.shape_type in (
                MSO_SHAPE_TYPE.TEXT_BOX, MSO_SHAPE_TYPE.PLACEHOLDER, MSO_SHAPE_TYPE.AUTO_SHAPE)):
            raise ValueError(f"{what}: unsupported native object {s.shape_type}; use edit on original")
    check(not sl._element.xpath('./p:timing|./p:transition'), f"slide {number}: unsupported timing or transitions")

def copy_frame(s, dst, rect):
    el = deepcopy(s._element)
    check(not el.xpath('.//@r:id|.//@r:embed|.//@r:link') or s.has_chart,
          f"{s.name}: unsupported internal table or shape relationship")
    if s.has_chart:
        refs = el.xpath('.//@r:id|.//@r:embed|.//@r:link')
        check(len(refs)==1, f"{s.name}: unsupported chart relationships")
        old = s.chart.part
        links = list(old.rels.values())
        check(len(links)==1 and not links[0].is_external and links[0].reltype==RT.PACKAGE
              and str(links[0].target_part.partname).lower().endswith('.xlsx')
              and not links[0].target_part.rels and old.chart_workbook.xlsx_part is not None,
              f"{s.name}: unsupported chart, need a single internal XLSX workbook")
        pkg = dst.part.package
        part = ChartPart.load(pkg.next_partname(ChartPart.partname_template),old.content_type,pkg,old.blob)
        ext = part._element.xpath('./c:externalData')[0]
        from pptx.parts.embeddedpackage import EmbeddedXlsxPart
        from pptx.oxml.ns import qn
        xlsx = EmbeddedXlsxPart.new(old.chart_workbook.xlsx_part.blob,pkg)
        ext.set(qn('r:id'),part.relate_to(xlsx,RT.PACKAGE))
        el.xpath('.//c:chart')[0].set(qn('r:id'),dst.part.relate_to(part,RT.CHART))
    for ph in el.xpath('.//p:ph'):
        ph.getparent().remove(ph)
    el.xpath('.//p:cNvPr')[0].set('id',str(dst.shapes._next_shape_id))
    dst.shapes._spTree.insert_element_before(el,'p:extLst')
    shape = SlideShapeFactory(el,dst.shapes)
    shape.left,shape.top,shape.width,shape.height = rect
    return shape

def copy_table_to_slide(src_table_shape, src_pr, dst_pr, dst_sl, custom_box=None):
    rect = ([int(v*EMU_PER_INCH) for v in custom_box] if custom_box else
            map_rect_between_decks(src_table_shape,src_pr,dst_pr,dst_sl))
    check(len(rect)==4 and min(rect[2:])>0, "invalid table box")
    new = copy_frame(src_table_shape,dst_sl,rect)
    for seq, attr, size in [(new.table.columns,'width',rect[2]),(new.table.rows,'height',rect[3])]:
        old = [getattr(x,attr) for x in seq]
        for x, val in zip(seq,old):
            setattr(x,attr,max(1,round(val*size/sum(old))))
    return new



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
        ):
            left, top, width, height = s.left, s.top, s.width, s.height
            el = s._element
            _, (w, h), digest = place_picture_in_box(sl, pic["file"], left, top, width, height)
            el.getparent().remove(el)
        elif s.shape_type == MSO_SHAPE_TYPE.PICTURE:
            left, top, width, height = s.left, s.top, s.width, s.height
            el = s._element
            _, (w, h), digest = place_picture_in_box(sl, pic["file"], left, top, width, height)
            el.getparent().remove(el)
        elif (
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
        box = pic["box"]
        check(
            isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box),
            "picture box must be [left_in, top_in, width_in, height_in]",
        )
        l_in, t_in, w_in, h_in = box
        sw_in = pr.slide_width / EMU_PER_INCH
        sh_in = pr.slide_height / EMU_PER_INCH
        check(
            l_in >= 0 and t_in >= 0 and w_in > 0.2 and h_in > 0.2
            and l_in + w_in <= sw_in + 0.02 and t_in + h_in <= sh_in + 0.02,
            f"picture box {box} exceeds slide bounds ({sw_in:.2f}x{sh_in:.2f} in)",
        )
        _, (w, h), digest = place_picture_in_box(
            sl,
            pic["file"],
            int(l_in * EMU_PER_INCH),
            int(t_in * EMU_PER_INCH),
            int(w_in * EMU_PER_INCH),
            int(h_in * EMU_PER_INCH),
        )
    else:
        raise ValueError("picture requires 'slot' or 'box'")

    pic["sha256"] = digest
    pic["size_px"] = [w, h]


def slide_visible_text(sl) -> str:
    parts = []
    for s in sl.shapes:
        if s.has_text_frame:
            parts.append(s.text)
        elif s.has_table:
            parts.append("\n".join(c.text for c in s.table.iter_cells()))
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
    # ~140 English wpm and ~240 CJK chars/min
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

    # Pacing / slide count / time budget
    actual_slides = len(pr.slides)
    minutes = (plan or {}).get("minutes") or (case or {}).get("minutes") or (case or {}).get("duration_minutes")
    expected_count = (plan or {}).get("count") or (case or {}).get("slide_count") or (case or {}).get("count")
    min_slides = (case or {}).get("min_slides") or (plan or {}).get("min_slides")
    max_slides = (case or {}).get("max_slides") or (plan or {}).get("max_slides")
    pacing_warnings = []
    slide_speaking = []
    for idx, sl in enumerate(pr.slides, 1):
        nt = sl.notes_slide.notes_text_frame.text if (sl.has_notes_slide and sl.notes_slide.notes_text_frame) else ""
        sec = estimate_speaking_seconds(nt)
        slide_speaking.append({"page": idx, "est_seconds": sec, "has_notes": bool(nt.strip())})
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

    # Layout / geometry / overflow / density / font size
    out_of_bounds = []
    overlaps = []
    picture_distortions = []
    text_overflows = []
    dense_slides = []
    small_fonts = []

    for page_idx, sl in enumerate(pr.slides, 1):
        content_boxes = []
        body_words = 0
        body_cjk = 0
        for s in sl.shapes:
            is_protected = s.is_placeholder and s.placeholder_format.type in PROTECTED_PLACEHOLDER_TYPES
            has_visible_content = (
                s.has_table
                or s.shape_type == MSO_SHAPE_TYPE.PICTURE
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
            if not is_protected:
                # Ignore full-slide background shapes
                if not (w >= sw_in * 0.95 and h >= sh_in * 0.95):
                    content_boxes.append((shape_key(s), s.name, bx))
            if s.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    with Image.open(io.BytesIO(s.image.blob)) as im:
                        iw, ih = im.size
                    if iw > 0 and ih > 0 and w > 0 and h > 0:
                        nat_ratio = iw / ih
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
        },
        "layout": {
            "out_of_bounds": out_of_bounds,
            "overlaps": overlaps,
            "picture_distortions": picture_distortions,
            "text_overflows": text_overflows,
            "dense_slides": dense_slides,
            "small_fonts": small_fonts,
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
    if "type" in schema:
        if not _check_json_type(value, schema["type"]):
            type_errors.append(
                f"{path}: expected {schema['type']}, got {type(value).__name__}"
            )
            return
    if "enum" in schema and value not in schema["enum"]:
        type_errors.append(f"{path}: value {value!r} not in enum {schema['enum']}")
    if isinstance(value, str) and "minLength" in schema and len(value) < schema["minLength"]:
        type_errors.append(f"{path}: length {len(value)} < minLength {schema['minLength']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            type_errors.append(f"{path}: items {len(value)} < minItems {schema['minItems']}")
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
        # If properties exist without an explicit required list, treat top-level properties as expected keys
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
                    type_errors.append(
                        f"{k}: expected {spec}, got {type(result_obj[k]).__name__}"
                    )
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
        return {"status": "skipped", "reason": "skipped by --no-render", "pngs": []}

    exe = shutil.which("soffice") or shutil.which("libreoffice")
    pdf = out / "deck.pdf"
    if not exe:
        issues.append("Office renderer unavailable")
        return {"status": "unavailable", "reason": "soffice/libreoffice not found", "pngs": []}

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
                return {"status": "failed", "reason": msg, "pngs": []}
    except subprocess.TimeoutExpired:
        msg = "PDF export timed out"
        issues.append(msg)
        return {"status": "failed", "reason": msg, "pngs": []}
    except Exception as err:
        msg = f"PDF export error: {err!r}"
        issues.append(msg)
        return {"status": "failed", "reason": msg, "pngs": []}

    import fitz

    pngs = []
    with fitz.open(pdf) as doc:
        if len(doc) != count:
            msg = f"PDF count mismatch: pdf={len(doc)} vs pptx={count}"
            issues.append(msg)
            return {
                "status": "failed",
                "reason": msg,
                "pdf_pages": len(doc),
                "pngs": [],
            }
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


def build_deck(plan: dict, out: Path, res: dict, case: dict = None, no_render: bool = False, strict_numbers: bool = False):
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
    check(len(plan.get("pages", [])) == plan["count"], f"page count mismatch: pages={len(plan.get('pages', []))} vs count={plan['count']}")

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
        else:  # adapt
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
                mode == "edit" and not any(k in row for k in ("slots", "notes", "picture", "cells")),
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

            # In adapt mode, optionally preserve original tables and original pictures from source_slide
            copied_table_map = {}
            preserved_pic_records = []
            if mode == "adapt" and src_sl_obj is not None:
                check_source(src_sl_obj,src_slide_num)
                for obj in src_sl_obj.shapes:
                    if obj.has_chart or obj.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE:
                        rect = map_rect_between_decks(obj,source_pr,pr,sl)
                        box = row.get('native_boxes',{}).get(shape_key(obj))
                        if box:
                            rect = [int(x*EMU_PER_INCH) for x in box]
                        copy_frame(obj,sl,rect)
                if row.get("preserve_tables", True):
                    t_idx = 0
                    t_box = row.get("preserved_table_box")
                    for src_s in src_sl_obj.shapes:
                        if src_s.has_table:
                            new_tbl_shape = copy_table_to_slide(
                                src_s, source_pr, pr, sl, custom_box=t_box if t_idx == 0 else None
                            )
                            copied_table_map[shape_key(src_s)] = new_tbl_shape
                            copied_table_map[f"t{t_idx}"] = new_tbl_shape

                            t_idx += 1
                picture = row.get("picture",{})
                replaced = picture.get("replace_source")
                originals = [s for s in src_sl_obj.shapes if is_pic(s)]
                if replaced is not None:
                    check(row.get("preserve_pictures",True) and replaced in {shape_key(s) for s in originals},
                          f"page {i+1}: unknown source picture {replaced}")
                if row.get("preserve_pictures", True):
                    pic_placeholders = [
                        s
                        for s in sl.shapes
                        if shape_key(s)!=picture.get("slot") and s.is_placeholder
                        and s.placeholder_format.type == PP_PLACEHOLDER.PICTURE
                        and s.shape_type == MSO_SHAPE_TYPE.PLACEHOLDER
                    ]
                    ph_i = 0
                    p_box = row.get("preserved_picture_box")
                    for p_idx, src_s in enumerate(s for s in originals if shape_key(s)!=replaced):
                        check(not any((src_s.crop_left,src_s.crop_right,src_s.crop_top,src_s.crop_bottom,src_s.rotation))
                              and not src_s._element.xpath('.//a:xfrm[@flipH="1" or @flipV="1"]'),
                              f"{src_s.name}: unsupported cropped, flipped or rotated picture; use edit")
                        blob = src_s.image.blob
                        if p_box is not None and p_idx == 0:
                            check(
                                isinstance(p_box, list) and len(p_box) == 4,
                                "preserved_picture_box must be [left_in, top_in, width_in, height_in]",
                            )
                            l, t, w, h = [int(v * EMU_PER_INCH) for v in p_box]
                            _, sz, digest = place_picture_in_box(sl, blob, l, t, w, h)
                        elif ph_i < len(pic_placeholders):
                            ph = pic_placeholders[ph_i]
                            ph_i += 1
                            l, t, w, h = ph.left, ph.top, ph.width, ph.height
                            el = ph._element
                            _, sz, digest = place_picture_in_box(sl, blob, l, t, w, h)
                            el.getparent().remove(el)
                        else:
                            l, t, w, h = map_rect_between_decks(src_s, source_pr, pr, sl)
                            _, sz, digest = place_picture_in_box(sl, blob, l, t, w, h)
                        preserved_pic_records.append(
                            {
                                "source_key": shape_key(src_s),
                                "sha256": digest,
                                "size_px": list(sz),
                            }
                        )
                if row.get("inherit_text", False) and not row.get("slots"):
                    # Carry over title & body from source_slide if slots omitted
                    dst_slots_tmp = {shape_key(s): s for s in sl.shapes}
                    for src_s in src_sl_obj.shapes:
                        if src_s.has_text_frame and src_s.text.strip():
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
                check(not tbl_shape.table.cell(r_idx,c_idx).is_spanned, "edit merged cells at their origin")
                replace_text(tbl_shape.table.cell(r_idx, c_idx).text_frame, v)

            if "picture" in row:
                if mode=="adapt":
                    check(row["picture"].get("slot") not in {shape_key(s) for s in sl.shapes if is_pic(s)},
                          "use picture.replace_source for explicit original picture replacement")
                insert_picture_spec(pr, sl, slots, row["picture"])
                vis_after_pic = slide_visible_text(sl)
                check(
                    row["picture"]["caption"] in vis_after_pic,
                    f"page {i+1}: missing visible caption '{row['picture']['caption']}'",
                )

            if preserved_pic_records:
                row["preserved_pictures"] = preserved_pic_records

            refs = " | ".join(f"{s['file']} · {s['locator']}" for s in row["sources"])
            notes_val = row.get("notes")
            if (not notes_val or not str(notes_val).strip()) and mode == "adapt" and src_sl_obj is not None and row.get("inherit_notes", True):
                if src_sl_obj.has_notes_slide and src_sl_obj.notes_slide.notes_text_frame:
                    notes_val = strip_notes_citation_footer(src_sl_obj.notes_slide.notes_text_frame.text).strip()
            if mode=="edit" and "notes" not in row:
                check(sl.has_notes_slide and sl.notes_slide.notes_text_frame and sl.notes_slide.notes_text_frame.text.strip(),
                      f"page {i+1}: no existing notes; supply notes")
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
        slide_nums = set(NUM_RE.findall(visible + " " + notes_for_num))
        quote_nums = set(NUM_RE.findall(quoted))
        unmatched = sorted(slide_nums - quote_nums)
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

    render_info = render_preview(out, len(after_pr.slides), issues, skip_render=no_render)
    res["render"] = render_info

    pdf_path = (out / "deck.pdf") if (out / "deck.pdf").exists() else None
    checks = run_deck_checks(after_pr, plan=plan, pdf_path=pdf_path, case=case, master_before=m_before)
    checks["unmatched_numbers"] = unmatched_numbers_all
    save_json(out / "checks.json", checks)
    save_json(out / "fonts.json", checks["fonts"])

    # Surface concrete warnings in uncertainty
    for w in checks["pacing"]["warnings"]:
        issues.append(f"pacing: {w}")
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
    for ds in checks["layout"]["dense_slides"]:
        issues.append(
            f"page {ds['page']}: dense slide ({ds['words']} words, {ds['cjk_chars']} CJK chars)"
        )
    for uf in checks["fonts"]["unmapped_declared_fonts"]:
        issues.append(f"font check: declared font '{uf}' not found in rendered PDF fonts")

    res["checks_summary"] = {
        "master_intact": checks["master_intact"],
        "pacing_warnings": len(checks["pacing"]["warnings"]),
        "out_of_bounds": len(checks["layout"]["out_of_bounds"]),
        "overlaps": len(checks["layout"]["overlaps"]),
        "text_overflows": len(checks["layout"]["text_overflows"]),
        "picture_distortions": len(checks["layout"]["picture_distortions"]),
        "replacement_char_pages": checks["fonts"]["replacement_char_pages"],
        "unmatched_number_pages": sorted(unmatched_numbers_all.keys()),
    }


def cmd_inspect(args):
    p = Path(args.file)
    if not p.exists():
        raise FileNotFoundError(f"missing pptx file: {p}")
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
        if args.case and not case_path.is_file(): raise FileNotFoundError(str(case_path))
        if case_path and case_path.exists():
            case = read_json(case_path)
        else:
            case = plan
        res.update(plan.get("contract_values", {}))
        res.update(case_id=case["case_id"], status="partial", uncertainty=[])
        check(case["case_id"] == plan["case_id"], "case_id mismatch")
        save_json(out / "plan.json", plan)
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
            )
        finally:
            os.chdir(prev_cwd)
        res["case_digest"] = sha_bytes(json.dumps(case,sort_keys=True).encode())
        res["build_files"] = {n:sha_file(out/n) for n in AUDIT_FILES if (out/n).is_file()}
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


AUDIT_FILES = ("plan.json","checks.json","fonts.json","diff.json","evidence.json","deck.pptx","deck.pdf")

def verify_delivery(out, res, blockers):
    import fitz
    def require(value, message):
        if not value: blockers.append(message)
    def load(name):
        return read_json(out/name)
    digests = res.get("build_files",{})
    for name in AUDIT_FILES:
        path = out/name
        require(path.is_file() and not path.is_symlink() and digests.get(name)==sha_file(path),
                "missing or changed since build: "+name)
    require(res.get("artifact")=="deck.pptx" and res.get("artifact_sha256")==digests.get("deck.pptx")!=None,
            "invalid source deck binding")
    if blockers: return
    report = load("checks.json")
    require(isinstance(report,dict) and report.get("master_intact") is True
            and isinstance(report.get("masters"),list) and report["masters"]
            and isinstance(report.get("pacing",{}).get("warnings"),list)
            and isinstance(report.get("fonts",{}).get("replacement_char_pages"),list)
            and all(isinstance(report.get("layout",{}).get(k),list) for k in
                ("overlaps","out_of_bounds","picture_distortions","text_overflows","dense_slides"))
            and report["fonts"]==load("fonts.json"), "incomplete checks.json")
    count = len(Presentation(str(out/"deck.pptx")).slides)
    require(count==load("plan.json").get("count") and count>0,"invalid page count")
    for filename, field in [("diff.json","changes"),("evidence.json","pages")]:
        rows = load(filename)
        require(isinstance(rows,list) and len(rows)==count and rows==res.get(field)
                and all(x.get("page")==n for n,x in enumerate(rows,1)), filename+" does not match result")
    render = res.get("render",{})
    require(render.get("status")=="ok" and render.get("pdf_sha256")==digests["deck.pdf"]
            and render.get("pdf_pages")==count and render.get("dpi")==150, "invalid PDF build record")
    names = [f"page-{i}.png" for i in range(1,count+1)]
    require(render.get("pngs")==names and set(names)=={p.name for p in out.glob("page-*.png")},
            "unexpected preview set")
    with fitz.open(out/"deck.pdf") as doc:
        require(len(doc)==count and not doc.is_repaired,"invalid PDF")
        for page,name in zip(doc,names):
            pix = page.get_pixmap(dpi=150)
            with Image.open(out/name) as im:
                require(im.format=="PNG" and im.mode=="RGB" and im.size==(pix.width,pix.height)
                        and im.tobytes()==pix.samples and not (out/name).is_symlink(),
                        name+" is not the verified PDF page")


def cmd_finalize(args):
    out = Path(args.out_dir).resolve()
    res_path = out / "result.json"
    check(res_path.exists(), f"missing {res_path}; run build first")
    res = read_json(res_path)
    try:
        plan = read_json(out/"plan.json")
    except Exception:
        plan = {}
    case_path = Path(args.case) if args.case else None
    case = read_json(case_path) if (case_path and case_path.exists()) else plan

    # Merge optional extra contract values while protecting core audit fields
    if args.values:
        vals = read_json(Path(args.values))
        check(isinstance(vals, dict), "--values file must be a JSON object")
        for key in ("case_id","source_sha256","source_deck_sha256","artifact_sha256","artifact",
                    "build_files","case_digest","pages","changes","render","checks_summary","status","finalize","artifacts"):
            if key in vals and vals[key]!=res.get(key):
                raise ValueError(f"cannot override audit field {key}")
        res.update(vals)
    blockers = []
    artifacts = {}
    if res.get("case_digest")!=sha_bytes(json.dumps(case,sort_keys=True).encode()):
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

    record_file("deck.pptx")
    record_file("diff.json")
    record_file("evidence.json")
    record_file("checks.json")
    record_file("fonts.json")
    pdf_p = record_file("deck.pdf")

    actual_slides = len(res.get("pages",[]))
    for idx in range(1,actual_slides+1):
        record_file(f"page-{idx}.png")
    try:
        verify_delivery(out,res,blockers)
        if not blockers:
            for entry in read_json(out/"diff.json"):
                if entry.get("reason")=="keep" and entry["before"]!=entry["after"]:
                    blockers.append(f"kept slide {entry['page']} changed")
            checks=read_json(out/"checks.json")
            if not args.acknowledge_warnings:
                for label,items in [("replacement characters",checks["fonts"]["replacement_char_pages"])] + [
                    (k,checks["layout"][k]) for k in ("overlaps","out_of_bounds","picture_distortions")]:
                    if items: blockers.append(f"{label} detected ({len(items)})")
    except Exception as exc:
        blockers.append(f"invalid delivery: {exc}")

    # Check case_id
    if case.get("case_id") and res.get("case_id") != case["case_id"]:
        blockers.append(f"case_id mismatch: {res.get('case_id')} != {case['case_id']}")

    requested_status = args.status or "ok"
    is_complete_req = requested_status.lower() in COMPLETE_STATUSES
    check(is_complete_req or requested_status in ("partial","failed","missing_material"), "invalid status")

    # Check review attestation for complete status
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
    # Temporarily test status in contract validation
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
        manifest = {
            "status": "failed",
            "pdf": str(pdf_path),
            "error": repr(err),
        }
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
        seen_xrefs = set()

        for page_num, page in enumerate(doc, 1):
            raw_txt = page.get_text()
            norm_txt = unicodedata.normalize("NFKC", raw_txt)
            all_text_parts.append(f"=== PAGE {page_num} ===\n{norm_txt.strip()}\n")
            imgs = page.get_images(full=True)
            captions = [
                ln.strip()
                for ln in norm_txt.splitlines()
                if re.match(r"^(Figure|Fig\.|Table|图|表)\s*\d+", ln.strip(), re.I)
            ]
            likely_scanned = len(norm_txt.strip()) < 20 and len(imgs) > 0
            page_records.append(
                {
                    "page": page_num,
                    "width_pt": round(page.rect.width, 1),
                    "height_pt": round(page.rect.height, 1),
                    "char_count": len(norm_txt.strip()),
                    "image_count": len(imgs),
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
        manifest = {
            "status": "ok",
            "pdf": str(pdf_path),
            "sha256": sha_file(pdf_path),
            "page_count": len(doc),
            "scanned_pages": [r["page"] for r in page_records if r["likely_scanned"]],
            "extracted_images": extracted_images,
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
    check(0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0, "box fractions must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")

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


SUBCOMMANDS = {"inspect", "build", "finalize", "diff", "check", "extract-pdf", "crop-pdf"}


def build_parser():
    p = argparse.ArgumentParser(
        description="Evidence-bound academic PPTX build, edit, adapt, diff, audit, and finalize CLI."
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="Inspect masters, layouts, slots, tables, pictures, and slides of a PPTX")
    p_ins.add_argument("file", type=Path)
    p_ins.add_argument("--out", type=Path)
    p_ins.set_defaults(func=cmd_inspect)

    p_bld = sub.add_parser("build", help="Generate (create), locally edit (edit), or cross-template adapt (adapt) a PPTX")
    p_bld.add_argument("file", type=Path)
    p_bld.add_argument("out", type=Path)
    p_bld.add_argument("--case", type=Path, default=Path("/input/case.json") if Path("/input/case.json").exists() else None)
    p_bld.add_argument("--no-render", action="store_true")
    p_bld.add_argument("--strict-numbers", action="store_true")
    p_bld.set_defaults(func=cmd_build)

    p_fin = sub.add_parser("finalize", help="Verify real artifacts + dynamic output_contract and finalize result.json")
    p_fin.add_argument("out_dir", type=Path)
    p_fin.add_argument("--case", type=Path, default=Path("/input/case.json") if Path("/input/case.json").exists() else None)
    p_fin.add_argument("--values", type=Path, help="JSON file with additional output_contract field values")
    p_fin.add_argument("--status", type=str, default="ok")
    p_fin.add_argument("--review-note", type=str, default="")
    p_fin.add_argument("--reviewed-pages", type=str, default="", help="Comma-separated 1-based reviewed page numbers")
    p_fin.add_argument("--acknowledge-warnings", action="store_true")
    p_fin.set_defaults(func=cmd_finalize)

    p_dif = sub.add_parser("diff", help="Compute slide-by-slide and master diff between two PPTX files")
    p_dif.add_argument("before", type=Path)
    p_dif.add_argument("after", type=Path)
    p_dif.add_argument("--out", type=Path)
    p_dif.set_defaults(func=cmd_diff)

    p_chk = sub.add_parser("check", help="Run layout, pacing, master, and font checks on a PPTX")
    p_chk.add_argument("pptx", type=Path)
    p_chk.add_argument("--plan", type=Path)
    p_chk.add_argument("--case", type=Path)
    p_chk.add_argument("--pdf", type=Path)
    p_chk.add_argument("--out", type=Path)
    p_chk.set_defaults(func=cmd_check)

    p_pdf = sub.add_parser("extract-pdf", help="Extract page-indexed UTF-8 text, captions, and embedded images from a PDF")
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
    # Backward-compatible positional dispatch:
    #   deck.py input.pptx                -> inspect input.pptx
    #   deck.py plan.json out_dir [...]   -> build plan.json out_dir [...]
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
