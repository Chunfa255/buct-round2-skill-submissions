"""Heterogeneous template/starting-deck adaptation, font auditing, and layout/geometry checks."""
import math
import re
from io import BytesIO
from lxml import etree

EMU_PER_PT = 12700.0

# Known metric-compatible substitutions commonly performed by LibreOffice on Linux/macOS
METRIC_EQUIVALENTS = {
    "calibri": {"calibri", "carlito"},
    "cambria": {"cambria", "caladea"},
    "arial": {"arial", "liberationsans", "arimo", "helvetica", "helveticaneue"},
    "timesnewroman": {"timesnewroman", "liberationserif", "tinos", "times"},
    "couriernew": {"couriernew", "liberationmono", "cousine", "courier"},
    "georgia": {"georgia", "gelasio"},
    "verdana": {"verdana", "dejavusans"},
    "symbol": {"symbol", "opensymbol"},
}

GENERIC_THEME_REFS = {"+mj-lt", "+mn-lt", "+mj-ea", "+mn-ea", "+mj-cs", "+mn-cs"}


def _norm_font(name):
    if not name:
        return ""
    s = name.strip()
    if "+" in s and len(s.split("+", 1)[0]) == 6 and s.split("+", 1)[0].isupper():
        s = s.split("+", 1)[1]
    s = re.sub(r"[-_\s]+(bold|italic|regular|oblique|medium|light|semibold|condensed|narrow|mt|psmt).*$", "", s, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s.lower())


def describe_shapes(slide):
    """Describe all shapes on a layout or slide (backward-compatible with original inventory schema)."""
    items = []
    for s in slide.shapes:
        entry = dict(
            idx=s.placeholder_format.idx if s.is_placeholder else None,
            id=s.shape_id,
            name=s.name,
            text=s.text[:140] if s.has_text_frame else None,
            rect_pt=[round((v or 0) / EMU_PER_PT, 1) for v in (s.left, s.top, s.width, s.height)],
            shape_type=int(s.shape_type) if s.shape_type is not None else None,
        )
        if s.has_table:
            tbl = s.table
            entry["table_shape"] = [len(tbl.rows), len(tbl.columns)]
        if s.shape_type == 13:
            entry["is_picture"] = True
        items.append(entry)
    return items


def _layout_sig(deck):
    sigs = []
    for m_idx, m in enumerate(deck.slide_masters):
        for l_idx, lay in enumerate(m.slide_layouts):
            idxs = tuple(sorted(
                s.placeholder_format.idx for s in lay.shapes if s.is_placeholder
            ))
            sigs.append((m_idx, l_idx, lay.name, idxs))
    return sigs


def check_deck_origin(template_deck, starting_deck):
    """Compare target template and starting deck to classify same-origin vs heterogeneous decks."""
    t_size = [round(template_deck.slide_width / EMU_PER_PT, 1), round(template_deck.slide_height / EMU_PER_PT, 1)]
    s_size = [round(starting_deck.slide_width / EMU_PER_PT, 1), round(starting_deck.slide_height / EMU_PER_PT, 1)]
    reasons = []
    if abs(t_size[0] - s_size[0]) > 1.0 or abs(t_size[1] - s_size[1]) > 1.0:
        reasons.append(f"slide dimensions differ: template {t_size} pt vs starting {s_size} pt")

    t_sigs = _layout_sig(template_deck)
    s_sigs = _layout_sig(starting_deck)
    t_map = {(name, idxs) for _, _, name, idxs in t_sigs}
    s_map = {(name, idxs) for _, _, name, idxs in s_sigs}
    if len(template_deck.slide_masters) != len(starting_deck.slide_masters):
        reasons.append(
            f"master count differs: template {len(template_deck.slide_masters)} vs starting {len(starting_deck.slide_masters)}"
        )
    if t_map != s_map:
        only_s = sorted(name for name, _ in (s_map - t_map))
        only_t = sorted(name for name, _ in (t_map - s_map))
        reasons.append(f"layout schemas differ (starting-only={only_s[:5]}, template-only={only_t[:5]})")

    # Build mapping hints for each starting slide -> closest target layout
    hints = []
    for s_num, slide in enumerate(starting_deck.slides, 1):
        src_name = slide.slide_layout.name
        src_content_slots = sum(
            1 for sh in slide.shapes
            if (sh.has_text_frame and sh.text.strip()) or sh.shape_type == 13 or sh.has_table
        )
        best = None
        best_score = -1
        for m_idx, l_idx, t_name, t_idxs in t_sigs:
            score = 0
            if t_name.lower() == src_name.lower():
                score += 10
            # Count content-capable placeholders (exclude standard date/footer/slide-num 10,11,12)
            body_idxs = [i for i in t_idxs if i not in (10, 11, 12)]
            if len(body_idxs) >= src_content_slots and src_content_slots > 0:
                score += 4
            score -= abs(len(body_idxs) - max(1, src_content_slots))
            if score > best_score:
                best_score = score
                best = dict(
                    starting_slide=s_num,
                    starting_layout=src_name,
                    suggested_master=m_idx,
                    suggested_layout=l_idx,
                    suggested_layout_name=t_name,
                    target_placeholder_idxs=list(t_idxs),
                )
        if best:
            hints.append(best)

    return dict(
        same_origin=len(reasons) == 0,
        reasons=reasons,
        template_slide_size_pt=t_size,
        starting_slide_size_pt=s_size,
        starting_slide_count=len(starting_deck.slides),
        layout_mapping_hints=hints,
    )


def _find_source_shape(slide, key):
    k = str(key)
    if k.startswith("#"):
        sid = int(k[1:])
        return next(s for s in slide.shapes if s.shape_id == sid)
    idx = int(k)
    return slide.placeholders[idx]


def apply_carry_over(target_slide, source_slide, carry_over, target_deck, source_deck, slide_num, slot_fn, fill_fn, result):
    """Copy explicitly mapped text, pictures, tables, and notes from a heterogeneous starting slide."""
    if not carry_over:
        return set()
    used_source_ids = set()
    sx = target_deck.slide_width / float(source_deck.slide_width or 1)
    sy = target_deck.slide_height / float(source_deck.slide_height or 1)

    # 1. Text mapping: {"src_slot_or_#id": "dst_slot"}
    for src_key, dst_key in (carry_over.get("text_map") or {}).items():
        src_shape = _find_source_shape(source_slide, src_key)
        used_source_ids.add(src_shape.shape_id)
        if src_shape.has_text_frame and src_shape.text.strip():
            dst_shape = slot_fn(dst_key)
            result["changes"].append(dict(
                slide=slide_num,
                adapt_text_from=str(src_key),
                slot=str(dst_key),
                before=getattr(dst_shape, "text", ""),
                after=src_shape.text,
            ))
            fill_fn(dst_shape, src_shape.text, result["uncertainty"], slide_num)

    # 2. Pictures preservation
    pic_cfg = carry_over.get("preserve_pictures", False)
    pic_specs = []
    if pic_cfg is True:
        pic_specs = [{"src_id": s.shape_id} for s in source_slide.shapes if s.shape_type == 13]
    elif isinstance(pic_cfg, list):
        for entry in pic_cfg:
            if isinstance(entry, int):
                pic_specs.append({"src_id": entry})
            elif isinstance(entry, str) and entry.startswith("#"):
                pic_specs.append({"src_id": int(entry[1:])})
            elif isinstance(entry, dict):
                pic_specs.append(entry)

    for spec in pic_specs:
        src_id = int(str(spec["src_id"]).lstrip("#"))
        src_pic = next(s for s in source_slide.shapes if s.shape_id == src_id and s.shape_type == 13)
        used_source_ids.add(src_pic.shape_id)
        blob = src_pic.image.blob
        if "slot" in spec:
            s = slot_fn(spec["slot"])
            scale = min(s.width / float(src_pic.width or 1), s.height / float(src_pic.height or 1))
            w, h = int(src_pic.width * scale), int(src_pic.height * scale)
            left, top = int(s.left + (s.width - w) / 2), int(s.top + (s.height - h) / 2)
        else:
            left = int(src_pic.left * sx)
            top = int(src_pic.top * sy)
            scale = min(sx, sy)
            w = max(1, int(src_pic.width * scale))
            h = max(1, int(src_pic.height * scale))
        pic = target_slide.shapes.add_picture(BytesIO(blob), left, top, w, h)
        pic.name = f"carried:{src_pic.name}"
        result["changes"].append(dict(slide=slide_num, carried_picture=src_id, name=src_pic.name))

    # 3. Native editable tables preservation
    tbl_cfg = carry_over.get("preserve_tables", False)
    tbl_specs = []
    if tbl_cfg is True:
        tbl_specs = [{"src_id": s.shape_id} for s in source_slide.shapes if s.has_table]
    elif isinstance(tbl_cfg, list):
        for entry in tbl_cfg:
            if isinstance(entry, int):
                tbl_specs.append({"src_id": entry})
            elif isinstance(entry, str) and entry.startswith("#"):
                tbl_specs.append({"src_id": int(entry[1:])})
            elif isinstance(entry, dict):
                tbl_specs.append(entry)

    for spec in tbl_specs:
        src_id = int(str(spec["src_id"]).lstrip("#"))
        src_shape = next(s for s in source_slide.shapes if s.shape_id == src_id and s.has_table)
        used_source_ids.add(src_shape.shape_id)
        src_tbl = src_shape.table
        rows, cols = len(src_tbl.rows), len(src_tbl.columns)
        if "slot" in spec:
            s = slot_fn(spec["slot"])
            left, top, width, height = s.left, s.top, s.width, s.height
        elif "rect_pt" in spec:
            left, top, width, height = [int(v * EMU_PER_PT) for v in spec["rect_pt"]]
        else:
            left = int(src_shape.left * sx)
            top = int(src_shape.top * sy)
            width = max(int(EMU_PER_PT), int(src_shape.width * sx))
            height = max(int(EMU_PER_PT), int(src_shape.height * sy))
        new_tbl_shape = target_slide.shapes.add_table(rows, cols, left, top, width, height)
        new_tbl_shape.name = f"carried:{src_shape.name}"
        dst_tbl = new_tbl_shape.table
        for r in range(rows):
            for c in range(cols):
                dst_tbl.cell(r, c).text = src_tbl.cell(r, c).text
        result["changes"].append(dict(slide=slide_num, carried_table=src_id, rows=rows, cols=cols))

    # 4. Honest reporting of unmapped substantive shapes on source slide
    for sh in source_slide.shapes:
        if sh.shape_id in used_source_ids:
            continue
        is_footer_ph = sh.is_placeholder and sh.placeholder_format.idx in (10, 11, 12)
        if is_footer_ph:
            continue
        has_content = (
            sh.shape_type in (3, 6, 13)  # chart, group, picture
            or sh.has_table
            or (sh.has_text_frame and sh.text.strip())
        )
        if has_content:
            kind = "table" if sh.has_table else ("picture" if sh.shape_type == 13 else f"shape_type_{int(sh.shape_type)}")
            result["uncertainty"].append(
                f"{slide_num}: adapt unmapped source shape #{sh.shape_id} ({sh.name}, {kind}) not carried over"
            )

    return used_source_ids


def extract_requested_fonts(deck):
    """Extract requested font families from PPTX theme XML and slide runs."""
    theme_latin_fonts = set()
    theme_other_fonts = set()
    explicit_fonts = set()
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}

    # Read theme parts attached to slide masters
    for master in deck.slide_masters:
        for rel in master.part.rels.values():
            if "theme" in (rel.reltype or "").lower():
                try:
                    root = etree.fromstring(rel.target_part.blob)
                    for el in root.findall(".//a:fontScheme//a:latin", ns):
                        tf = (el.get("typeface") or "").strip()
                        if tf and tf.lower() not in GENERIC_THEME_REFS:
                            theme_latin_fonts.add(tf)
                    for tag in ("a:ea", "a:cs"):
                        for el in root.findall(f".//a:fontScheme//{tag}", ns):
                            tf = (el.get("typeface") or "").strip()
                            if tf and tf.lower() not in GENERIC_THEME_REFS:
                                theme_other_fonts.add(tf)
                except Exception:
                    pass

    # Read explicit fonts on slides (runs + paragraph defRPr)
    for slide in deck.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    if p.font.name and p.font.name.lower() not in GENERIC_THEME_REFS:
                        explicit_fonts.add(p.font.name)
                    for r in p.runs:
                        if r.font.name and r.font.name.lower() not in GENERIC_THEME_REFS:
                            explicit_fonts.add(r.font.name)
            if shape.has_table:
                for row in shape.table.rows:
                    for cell in row.cells:
                        for p in cell.text_frame.paragraphs:
                            for r in p.runs:
                                if r.font.name and r.font.name.lower() not in GENERIC_THEME_REFS:
                                    explicit_fonts.add(r.font.name)

    return dict(
        theme_fonts=sorted(theme_latin_fonts | theme_other_fonts),
        theme_latin_fonts=sorted(theme_latin_fonts),
        explicit_fonts=sorted(explicit_fonts),
    )


def audit_fonts(requested_info, render_records):
    """Compare requested PPTX fonts against actually rendered PDF fonts and detect substitutions."""
    raw_rendered = sorted({f for rec in render_records for f in (rec.get("fonts") or [])})
    norm_rendered = {_norm_font(f) for f in raw_rendered if _norm_font(f)}

    metric_substituted = []
    unexpected_missing = []

    if not raw_rendered:
        return dict(
            requested_theme_fonts=requested_info["theme_fonts"],
            requested_explicit_fonts=requested_info["explicit_fonts"],
            rendered_fonts=[],
            metric_compatible_substitutions=[],
            unexpected_missing_fonts=[],
            status="not_inspected",
        ), []

    checked = set()
    for scope, font_list in (
        ("explicit", requested_info["explicit_fonts"]),
        ("theme_latin", requested_info.get("theme_latin_fonts", requested_info["theme_fonts"])),
    ):
        for req in font_list:
            n_req = _norm_font(req)
            if not n_req or (scope, n_req) in checked:
                continue
            checked.add((scope, n_req))
            if n_req in norm_rendered:
                continue
            equivs = METRIC_EQUIVALENTS.get(n_req, set())
            matched_equiv = sorted(e for e in equivs if e in norm_rendered)
            if matched_equiv:
                metric_substituted.append(dict(scope=scope, requested=req, rendered_match=matched_equiv))
            else:
                unexpected_missing.append(dict(scope=scope, requested=req))

    warnings = []
    for item in unexpected_missing:
        warnings.append(
            f"font substitution risk: requested {item['scope']} font '{item['requested']}' absent in rendered PDF ({raw_rendered})"
        )

    audit = dict(
        requested_theme_fonts=requested_info["theme_fonts"],
        requested_explicit_fonts=requested_info["explicit_fonts"],
        rendered_fonts=raw_rendered,
        metric_compatible_substitutions=metric_substituted,
        unexpected_missing_fonts=unexpected_missing,
        status="warning" if unexpected_missing else ("metric_substituted" if metric_substituted else "exact"),
    )
    return audit, warnings


def _estimate_font_pt(shape):
    sizes = []
    if shape.has_text_frame:
        for p in shape.text_frame.paragraphs:
            if p.font.size:
                sizes.append(p.font.size.pt)
            for r in p.runs:
                if r.font.size:
                    sizes.append(r.font.size.pt)
    if sizes:
        return max(sizes)
    if shape.is_placeholder and shape.placeholder_format.idx == 0:
        return 32.0
    return 18.0


def check_text_overflow(shape, value, warnings, page):
    """Estimate both character-area density and wrapped vertical line overflow for a text box."""
    if not (shape.width and shape.height):
        return
    w_pt = shape.width / EMU_PER_PT
    h_pt = shape.height / EMU_PER_PT
    area = w_pt * h_pt
    font_pt = _estimate_font_pt(shape)

    # 1. Original area-density check (preserved and calibrated with font size)
    eff_chars = sum(1.0 if ord(c) > 255 else 0.54 for c in value)
    if eff_chars * (font_pt ** 2) * 1.2 > area:
        warnings.append(f"{page}: density risk in {shape.name}")

    # 2. Wrapped line-height overflow check (catches many short lines or tall font in short box)
    usable_w = max(font_pt, w_pt - 14.0)
    usable_h = max(font_pt, h_pt - 8.0)
    total_wrapped = 0
    for line in value.splitlines() or [""]:
        line_w = sum(font_pt * (1.0 if ord(c) > 255 else 0.56) for c in line)
        total_wrapped += max(1, int(math.ceil(line_w / usable_w)))
    est_h = total_wrapped * (font_pt * 1.25)
    if est_h > usable_h * 1.15:
        msg = f"{page}: vertical overflow risk in {shape.name} (est {round(est_h, 1)}pt > box {round(usable_h, 1)}pt)"
        if msg not in warnings:
            warnings.append(msg)


def _rect_intersection_area(a, b):
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return float((x1 - x0) * (y1 - y0))


def check_slide_geometry(slide, deck, warnings, page):
    """Check canvas out-of-bounds and substantive shape overlaps on a slide."""
    content_boxes = []
    for s in slide.shapes:
        is_substantive = (
            (s.has_text_frame and bool(s.text.strip()))
            or s.shape_type in (6, 13)
            or s.has_table
        )
        if not is_substantive:
            continue
        if s.left < 0 or s.top < 0 or s.left + s.width > deck.slide_width + 100 or s.top + s.height > deck.slide_height + 100:
            warnings.append(f"{page}: outside canvas {s.name}")
        is_footer_ph = s.is_placeholder and s.placeholder_format.idx in (10, 11, 12)
        if not is_footer_ph and s.width > 0 and s.height > 0:
            content_boxes.append((
                s.name,
                (s.left, s.top, s.left + s.width, s.top + s.height),
                float(s.width * s.height),
            ))

    for i in range(len(content_boxes)):
        name_a, box_a, area_a = content_boxes[i]
        for j in range(i + 1, len(content_boxes)):
            name_b, box_b, area_b = content_boxes[j]
            inter = _rect_intersection_area(box_a, box_b)
            min_area = min(area_a, area_b)
            if min_area > 0 and (inter / min_area) > 0.15:
                warnings.append(f"{page}: overlap risk between {name_a} and {name_b}")
