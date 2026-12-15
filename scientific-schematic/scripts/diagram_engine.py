"""Source-bound editable scientific relationship schematic engine.

Python 3.9+ standard library only. Generalizes the linear schematic core to
support compartments/groups, typed scientific relations (activation arrow,
inhibition T-bar, binding, catalysis, flow), legend/data-mapping consistency,
geometric readback verification (containment, non-overlap, endpoints, glyphs),
and source-preserving edits with SHA-256 change history.
"""

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path
import xml.etree.ElementTree as ET

NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", NS)

VALID_STATUS = ("supported", "uncertain")
VALID_NODE_KINDS = ("entity", "step", "process", "state", "data_node")
VALID_MARKERS = ("circle", "square", "triangle", "diamond")
LINE_STYLE_DASH = {"solid": "none", "dashed": "5 3", "dotted": "2 2"}
VALID_LINE_STYLES = tuple(LINE_STYLE_DASH.keys())
MARKER_SVG_TAG = {"circle": "circle", "square": "rect", "triangle": "polygon", "diamond": "polygon"}
MIN_PRINT_FONT_PX = 8.0  # 6.0 pt at 96 px/in minimum readable print font size
ARROW_RELATIONS = ("activate", "next", "flow", "transform")
INHIBIT_RELATIONS = ("inhibit", "repress", "block")
BIND_RELATIONS = ("bind", "interact")
CATALYZE_RELATIONS = ("catalyze", "modulate")
VALID_RELATIONS = ARROW_RELATIONS + INHIBIT_RELATIONS + BIND_RELATIONS + CATALYZE_RELATIONS

RELATION_GLYPH = {}
for _r in ARROW_RELATIONS:
    RELATION_GLYPH[_r] = "arrow"
for _r in INHIBIT_RELATIONS:
    RELATION_GLYPH[_r] = "tbar"
for _r in BIND_RELATIONS:
    RELATION_GLYPH[_r] = "bind"
for _r in CATALYZE_RELATIONS:
    RELATION_GLYPH[_r] = "catalyze"

DEFAULT_FONT = "PingFang SC, Hiragino Sans GB, Noto Sans CJK SC, Helvetica Neue, Arial, sans-serif"
UNCERTAIN_INK = "#984713"
DEFAULT_INK = "#154560"
DEFAULT_FILL = "#f6fafb"
GROUP_FILL = "#f2f6f9"
GROUP_STROKE = "#6b879a"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def plain(s):
    return isinstance(s, str) and s.isprintable() and s == s.strip() and bool(s)


def valid_id(s):
    return plain(s) and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", s))


def visual_text_width(text, font_size):
    """Estimate rendered text width in px for mixed CJK/ASCII strings."""
    if not text:
        return 0.0
    units = 0.0
    for ch in text:
        code = ord(ch)
        if (
            0x2E80 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0xFE30 <= code <= 0xFE4F
            or 0xFF00 <= code <= 0xFFEF
        ):
            units += 1.02
        elif ch in "MW@#%&":
            units += 0.78
        elif ch in "ilI1.,:;'|! ":
            units += 0.34
        else:
            units += 0.58
    return units * font_size


def extract_numbers(text):
    """Extract numeric tokens (integers/decimals) from a string for grounding checks."""
    return re.findall(r"(?<![A-Za-z0-9_])[-+]?\d+(?:\.\d+)?(?![A-Za-z0-9_])", text or "")


def grounding_check_node(node, fact):
    """Verify node text/value/unit are traceable to the cited fact quote."""
    quote = fact["quote"]
    if fact.get("verbatim"):
        check(node["label"] in quote, f"{node['id']}: label must appear verbatim in quote")
    else:
        # At least one explicit term or non-trivial label token must appear in quote.
        terms = fact.get("terms")
        if isinstance(terms, list) and terms:
            check(
                any(plain(t) and t in quote for t in terms),
                f"{node['id']}: none of fact.terms found in quote",
            )
        else:
            label = node["label"]
            tokens = [t for t in re.split(r"[\s/(),:·\-]+", label) if len(t) >= 2]
            if not tokens:
                tokens = [label]
            check(
                (label in quote) or any(t in quote for t in tokens),
                f"{node['id']}: label '{label}' is not grounded in source quote",
            )
    # Any numeric values or units displayed on the node must appear verbatim in quote.
    for field in ("label", "sublabel", "value"):
        val = node.get(field)
        if val is not None:
            sval = str(val)
            for num in extract_numbers(sval):
                check(
                    num in quote,
                    f"{node['id']}: numeric value '{num}' in {field} not found in source quote",
                )
    unit = node.get("unit")
    if unit is not None:
        check(plain(unit), f"{node['id']}: invalid unit")
        check(unit in quote, f"{node['id']}: unit '{unit}' not found in source quote")


def node_caption(node):
    prefix = "待确认 · " if node["status"] == "uncertain" else ""
    return prefix + node["label"]


def node_subcaption(node):
    parts = []
    if node.get("sublabel"):
        parts.append(node["sublabel"])
    if node.get("value") is not None:
        val_str = str(node["value"])
        if node.get("unit"):
            val_str = f"{val_str} {node['unit']}"
        parts.append(val_str)
    return " | ".join(parts)


def edge_caption(edge):
    base = edge.get("label")
    if not base:
        default_labels = {
            "activate": "激活",
            "inhibit": "抑制",
            "repress": "抑制",
            "block": "阻断",
            "bind": "结合",
            "interact": "互作",
            "catalyze": "催化",
            "modulate": "调控",
            "next": "下一步",
            "flow": "流向",
            "transform": "转化",
        }
        base = default_labels.get(edge["relation"], edge["relation"])
    prefix = "待确认 · " if edge["status"] == "uncertain" else ""
    return prefix + base


def validate(g):
    check(isinstance(g, dict), "graph must be a JSON object")
    check(plain(g.get("case_id")), "invalid case_id")
    facts = g.get("facts")
    nodes = g.get("nodes")
    edges = g.get("edges", [])
    groups = g.get("groups", [])
    categories = g.get("categories", {})
    legend = g.get("legend")
    data_table = g.get("data_table", [])

    check(isinstance(facts, dict) and facts, "facts must be a non-empty object")
    check(isinstance(nodes, list) and nodes, "nodes must be a non-empty list")
    check(isinstance(edges, list), "edges must be a list")
    check(isinstance(groups, list), "groups must be a list")
    check(isinstance(categories, dict), "categories must be an object")
    check(isinstance(data_table, list), "data_table must be a list")

    ids = set()

    def check_source(item_id, item, expected_kinds):
        ref = item.get("source")
        check(plain(ref) and ref in facts, f"{item_id}: missing or unknown source")
        f = facts[ref]
        check(isinstance(f, dict), f"{item_id}: malformed fact")
        check(plain(f.get("locator")) and plain(f.get("quote")), f"{item_id}: incomplete evidence")
        check(
            item.get("status") in VALID_STATUS and f.get("status") in VALID_STATUS,
            f"{item_id}: invalid status",
        )
        check(
            item["status"] == f["status"],
            f"{item_id}: status mismatch (cannot silently upgrade or downgrade certainty)",
        )
        check(f.get("kind") in expected_kinds, f"{item_id}: fact kind '{f.get('kind')}' mismatch")
        return f

    # Validate categories (including optional non-color marker & line_style)
    for cat_id, cat in categories.items():
        check(valid_id(cat_id), f"invalid category id {cat_id}")
        check(isinstance(cat, dict), f"category {cat_id} must be object")
        check(plain(cat.get("label")), f"category {cat_id}: missing label")
        check(plain(cat.get("fill")) and plain(cat.get("stroke")), f"category {cat_id}: missing fill/stroke")
        if cat.get("marker") is not None:
            check(cat["marker"] in VALID_MARKERS, f"category {cat_id}: unsupported marker '{cat['marker']}'")
        if cat.get("line_style") is not None:
            check(
                cat["line_style"] in VALID_LINE_STYLES,
                f"category {cat_id}: unsupported line_style '{cat['line_style']}'",
            )
        if cat.get("source"):
            check(cat["source"] in facts, f"category {cat_id}: unknown source {cat['source']}")

    # Validate optional layout physical width
    cfg = g.get("layout")
    if cfg is not None:
        check(isinstance(cfg, dict), "layout must be an object")
        if cfg.get("width_mm") is not None:
            wmm = float(cfg["width_mm"])
            check(30.0 <= wmm <= 500.0, f"layout.width_mm must be between 30 and 500 mm (got {wmm})")

    # Validate nodes
    node_map = {}
    used_categories = set()
    for n in nodes:
        check(isinstance(n, dict), "node must be object")
        nid = n.get("id")
        check(valid_id(nid) and nid not in ids, f"invalid or duplicate id {nid}")
        ids.add(nid)
        check(n.get("kind", "entity") in VALID_NODE_KINDS, f"{nid}: invalid node kind")
        check(plain(n.get("label")), f"{nid}: missing label")
        f = check_source(nid, n, ("entity", "step"))
        expected_ref_id = f.get("entity", f.get("step"))
        check(expected_ref_id == nid, f"{nid}: fact entity/step mismatch")
        grounding_check_node(n, f)
        cat = n.get("category")
        if cat is not None:
            check(cat in categories, f"{nid}: unknown category '{cat}'")
            used_categories.add(cat)
        node_map[nid] = n

    # Validate groups (containment hierarchy)
    group_map = {}
    for grp in groups:
        check(isinstance(grp, dict), "group must be object")
        gid = grp.get("id")
        check(valid_id(gid) and gid not in ids, f"invalid or duplicate id {gid}")
        ids.add(gid)
        check(plain(grp.get("label")), f"{gid}: missing group label")
        members = grp.get("members")
        check(isinstance(members, list) and members, f"{gid}: members must be non-empty list")
        for m in members:
            check(m in node_map, f"{gid}: unknown member node '{m}'")
        check(len(set(members)) == len(members), f"{gid}: duplicate member in group")
        f = check_source(gid, grp, ("group",))
        check(f.get("group") == gid, f"{gid}: fact group mismatch")
        group_map[gid] = grp

    # Check group membership consistency (either disjoint or strictly nested)
    grp_list = list(group_map.values())
    for idx, g1 in enumerate(grp_list):
        s1 = set(g1["members"])
        for g2 in grp_list[idx + 1 :]:
            s2 = set(g2["members"])
            inter = s1 & s2
            if inter:
                check(
                    s1.issubset(s2) or s2.issubset(s1),
                    f"groups {g1['id']} and {g2['id']} partially overlap; containment must be nested or disjoint",
                )

    # Validate edges
    edge_pairs = set()
    for e in edges:
        check(isinstance(e, dict), "edge must be object")
        eid = e.get("id")
        check(valid_id(eid) and eid not in ids, f"invalid or duplicate id {eid}")
        ids.add(eid)
        src, dst = e.get("from"), e.get("to")
        check(src in node_map and dst in node_map, f"{eid}: unknown endpoint node")
        check(src != dst, f"{eid}: self-loop not supported")
        rel = e.get("relation")
        check(rel in VALID_RELATIONS, f"{eid}: unsupported relation '{rel}'")
        f = check_source(eid, e, ("relation", "next"))
        check(
            (src, dst) == (f.get("from"), f.get("to")),
            f"{eid}: direction differs from evidence",
        )
        fact_rel = f.get("relation", f.get("kind"))
        check(
            rel == fact_rel,
            f"{eid}: relation '{rel}' differs from evidence '{fact_rel}'",
        )
        key = (src, dst, rel)
        check(key not in edge_pairs, f"{eid}: duplicate edge {key}")
        edge_pairs.add(key)

    # Validate data_table & legend consistency
    data_categories = {}
    for row in data_table:
        check(isinstance(row, dict), "data_table entry must be object")
        cat = row.get("category")
        check(cat in categories, f"data_table: unknown category '{cat}'")
        ref = row.get("source")
        check(plain(ref) and ref in facts, f"data_table({cat}): missing or unknown source")
        f = facts[ref]
        check(plain(f.get("locator")) and plain(f.get("quote")), f"data_table({cat}): incomplete evidence")
        val_str = str(row.get("value", ""))
        check(bool(val_str), f"data_table({cat}): missing value")
        for num in extract_numbers(val_str):
            check(num in f["quote"], f"data_table({cat}): numeric '{num}' not found in quote")
        if row.get("unit"):
            check(row["unit"] in f["quote"], f"data_table({cat}): unit '{row['unit']}' not found in quote")
        data_categories[cat] = row

    if legend is not None:
        check(isinstance(legend, dict), "legend must be object")
        items = legend.get("items", [])
        check(isinstance(items, list), "legend.items must be list")
        seen_cats = set()
        for item in items:
            cat = item.get("category")
            check(cat in categories, f"legend: unknown category '{cat}'")
            check(cat not in seen_cats, f"legend: duplicate category '{cat}'")
            seen_cats.add(cat)
            cdef = categories[cat]
            check(
                item.get("label") == cdef["label"]
                and item.get("fill") == cdef["fill"]
                and item.get("stroke") == cdef["stroke"],
                f"legend({cat}): label/color mismatch with categories definition",
            )
            if "marker" in item or cdef.get("marker") is not None:
                check(
                    item.get("marker") == cdef.get("marker"),
                    f"legend({cat}): marker '{item.get('marker')}' mismatch with category '{cdef.get('marker')}'",
                )
            if "line_style" in item or cdef.get("line_style") is not None:
                check(
                    item.get("line_style") == cdef.get("line_style"),
                    f"legend({cat}): line_style '{item.get('line_style')}' mismatch with category '{cdef.get('line_style')}'",
                )
            if cat in data_categories and "value" in item:
                check(
                    str(item["value"]) == str(data_categories[cat]["value"]),
                    f"legend({cat}): value mismatch with data_table",
                )
        expected_cats = used_categories | set(data_categories.keys())
        check(
            seen_cats == expected_cats,
            f"legend categories {sorted(seen_cats)} do not match diagram/data categories {sorted(expected_cats)}",
        )
    elif used_categories or data_categories:
        # Auto-legend will be derived directly from categories in exact 1-to-1 order.
        pass


def cat_has_non_color(cdef):
    return bool(cdef and (cdef.get("marker") is not None or cdef.get("line_style") is not None))


def add_category_marker(parent, elem_id, marker_type, cx, cy, size, fill, stroke):
    """Draw a non-color category marker shape using exact SVG geometric primitives."""
    half = size / 2.0
    if marker_type == "circle":
        return ET.SubElement(
            parent,
            "circle",
            id=elem_id,
            cx=f"{cx:.1f}",
            cy=f"{cy:.1f}",
            r=f"{half:.1f}",
            fill=fill,
            stroke=stroke,
            **{"stroke-width": "1.6", "data-marker": "circle"},
        )
    if marker_type == "square":
        return ET.SubElement(
            parent,
            "rect",
            id=elem_id,
            x=f"{cx - half:.1f}",
            y=f"{cy - half:.1f}",
            width=f"{size:.1f}",
            height=f"{size:.1f}",
            fill=fill,
            stroke=stroke,
            **{"stroke-width": "1.6", "data-marker": "square"},
        )
    if marker_type == "triangle":
        pts = f"{cx:.1f},{cy - half:.1f} {cx - half:.1f},{cy + half:.1f} {cx + half:.1f},{cy + half:.1f}"
        return ET.SubElement(
            parent,
            "polygon",
            id=elem_id,
            points=pts,
            fill=fill,
            stroke=stroke,
            **{"stroke-width": "1.5", "data-marker": "triangle"},
        )
    pts = f"{cx:.1f},{cy - half:.1f} {cx + half:.1f},{cy:.1f} {cx:.1f},{cy + half:.1f} {cx - half:.1f},{cy:.1f}"
    return ET.SubElement(
        parent,
        "polygon",
        id=elem_id,
        points=pts,
        fill=fill,
        stroke=stroke,
        **{"stroke-width": "1.5", "data-marker": "diamond"},
    )


def pack_legend_rows(entries, max_row_w):
    """Wrap [(entry, item_w), ...] into rows not exceeding max_row_w."""
    rows = []
    cur = []
    cur_w = 0.0
    for item, w in entries:
        if cur and (cur_w + w > max_row_w):
            rows.append(cur)
            cur = [(item, w)]
            cur_w = w
        else:
            cur.append((item, w))
            cur_w += w
    if cur:
        rows.append(cur)
    return rows


def compute_layout(g):
    """Compute collision-free bounding boxes for nodes, groups, title, and legend."""
    nodes = g["nodes"]
    edges = g.get("edges", [])
    groups = g.get("groups", [])
    categories = g.get("categories", {})
    data_table = {r["category"]: r for r in g.get("data_table", [])}
    cfg = g.get("layout", {})

    width_mm = float(cfg["width_mm"]) if cfg.get("width_mm") is not None else None
    target_vb_w = round(width_mm * 96.0 / 25.4, 2) if width_mm is not None else None
    compact = bool(target_vb_w is not None and target_vb_w < 520.0)

    font_size = float(cfg.get("font_size", 10.0 if compact else 15.0))
    sub_font_size = float(cfg.get("sub_font_size", 8.5 if compact else 12.0))
    title_font_size = float(cfg.get("title_font_size", 11.5 if compact else 18.0))
    subtitle_font_size = float(cfg.get("subtitle_font_size", 8.5 if compact else 12.0))
    legend_font_size = float(cfg.get("legend_font_size", 8.5 if compact else 12.0))
    group_font_size = float(cfg.get("group_font_size", 9.5 if compact else 13.0))
    edge_font_size = float(cfg.get("edge_font_size", 8.5 if compact else 12.0))
    if width_mm is not None:
        check(
            font_size >= MIN_PRINT_FONT_PX and sub_font_size >= MIN_PRINT_FONT_PX,
            f"font_size/sub_font_size cannot be below {MIN_PRINT_FONT_PX}px (6.0 pt) in physical-width mode",
        )

    col_gap = int(cfg.get("col_gap", 12 if compact else 56))
    row_gap = int(cfg.get("row_gap", (28 if edges else 16) if compact else 86))
    margin_x = int(cfg.get("margin_x", 10 if compact else 48))
    margin_y = int(cfg.get("margin_y", 12 if compact else 36))
    node_pad_x = 20 if compact else 44
    node_min_w = 84 if compact else 160
    node_h_sub = 38 if compact else 62
    node_h_plain = 28 if compact else 48
    cat_badge_pad = 24 if compact else 30

    # Determine row/col for each node.
    node_ids = [n["id"] for n in nodes]
    explicit_grid = all("row" in n and "col" in n for n in nodes)
    if explicit_grid:
        ranks = {n["id"]: int(n["row"]) for n in nodes}
        cols = {n["id"]: int(n["col"]) for n in nodes}
    else:
        adj = {nid: [] for nid in node_ids}
        indeg = {nid: 0 for nid in node_ids}
        for e in edges:
            adj[e["from"]].append(e["to"])
            indeg[e["to"]] += 1
        ranks = {nid: 0 for nid in node_ids}
        queue = [nid for nid in node_ids if indeg[nid] == 0]
        while queue:
            u = queue.pop(0)
            for v in adj[u]:
                ranks[v] = max(ranks[v], ranks[u] + 1)
                indeg[v] -= 1
                if indeg[v] == 0:
                    queue.append(v)
        group_order = {}
        for gidx, grp in enumerate(groups):
            for m in grp["members"]:
                group_order.setdefault(m, gidx)
        rows = {}
        for idx, nid in enumerate(node_ids):
            rows.setdefault(ranks[nid], []).append((group_order.get(nid, 999), idx, nid))
        cols = {}
        for r, items in rows.items():
            items.sort()
            for c, (_, _, nid) in enumerate(items):
                cols[nid] = c

    # Compute required width/height per node so text & optional category glyph never overflow.
    node_dims = {}
    node_badge_w = {}
    for n in nodes:
        cap = node_caption(n)
        sub = node_subcaption(n)
        cdef = categories.get(n.get("category"))
        badge_w = cat_badge_pad if cat_has_non_color(cdef) else 0
        node_badge_w[n["id"]] = badge_w
        w_cap = visual_text_width(cap, font_size) * 1.06
        w_sub = visual_text_width(sub, sub_font_size) if sub else 0.0
        min_w = max(node_min_w, int(math.ceil(max(w_cap, w_sub))) + node_pad_x + badge_w)
        w = max(min_w, int(n.get("width", 0)))
        h = max(node_h_sub if sub else node_h_plain, int(n.get("height", 0)))
        node_dims[n["id"]] = (w, h)

    unique_rows = sorted(set(ranks.values()))
    unique_cols = sorted(set(cols.values()))
    col_widths = {
        c: max(node_dims[n["id"]][0] for n in nodes if cols[n["id"]] == c)
        for c in unique_cols
    }
    row_heights = {
        r: max(node_dims[n["id"]][1] for n in nodes if ranks[n["id"]] == r)
        for r in unique_rows
    }

    node_groups = {nid: set() for nid in node_ids}
    for grp in groups:
        for m in grp["members"]:
            node_groups[m].add(grp["id"])

    title_h = 0
    if g.get("title"):
        title_h += 22 if compact else 34
    if g.get("subtitle"):
        title_h += 15 if compact else 22
    if title_h:
        title_h += 10 if compact else 18

    top_group_pad = (26 if compact else 38) if groups else 0
    side_group_pad = (14 if compact else 24) if groups else 0

    row_y = {}
    cur_y = margin_y + title_h + top_group_pad
    for idx, r in enumerate(unique_rows):
        if idx > 0:
            prev_r = unique_rows[idx - 1]
            prev_grps = set().union(*(node_groups[n["id"]] for n in nodes if ranks[n["id"]] == prev_r))
            cur_grps = set().union(*(node_groups[n["id"]] for n in nodes if ranks[n["id"]] == r))
            extra = (28 if compact else 44) if (cur_grps - prev_grps) else 0
            cur_y += extra
        row_y[r] = cur_y
        cur_y += row_heights[r] + row_gap
    grid_bottom = cur_y - row_gap + ((20 if compact else 32) if groups else (8 if compact else 12))

    # Horizontal node placement: standard grid, or row-aware placement inside explicit width_mm.
    boxes = {}
    usable_w = (target_vb_w - 2 * margin_x - 2 * side_group_pad) if target_vb_w is not None else None
    full_grid_w = sum(col_widths.values()) + col_gap * max(0, len(unique_cols) - 1)

    if target_vb_w is not None and full_grid_w > usable_w:
        # Row-aware placement: keep multi-node rows column-aligned while centering wide single-node rows.
        row_nodes_map = {
            r: sorted([n for n in nodes if ranks[n["id"]] == r], key=lambda x: cols[x["id"]])
            for r in unique_rows
        }
        multi_nodes = [n for r, rn in row_nodes_map.items() if len(rn) > 1 for n in rn]
        multi_cols = sorted({cols[n["id"]] for n in multi_nodes})
        multi_col_w = {
            c: max(node_dims[n["id"]][0] for n in multi_nodes if cols[n["id"]] == c)
            for c in multi_cols
        }
        multi_total_w = sum(multi_col_w.values()) + col_gap * max(0, len(multi_cols) - 1)
        check(
            multi_total_w <= usable_w + 0.5,
            f"multi-column row width {multi_total_w}px exceeds target width_mm={width_mm} usable {usable_w:.1f}px",
        )
        m_col_x = {}
        cx_cur = margin_x + side_group_pad + (usable_w - multi_total_w) / 2.0
        for c in multi_cols:
            m_col_x[c] = round(cx_cur, 1)
            cx_cur += multi_col_w[c] + col_gap
        for r, rn in row_nodes_map.items():
            if len(rn) == 1:
                n = rn[0]
                w, h = node_dims[n["id"]]
                check(
                    w <= usable_w + 0.5,
                    f"node '{n['id']}' width {w}px exceeds target width_mm={width_mm} usable {usable_w:.1f}px without crushing text",
                )
                x = round(margin_x + side_group_pad + (usable_w - w) / 2.0, 1)
                y = row_y[r] + (row_heights[r] - h) // 2
                boxes[n["id"]] = (x, y, w, h)
            else:
                for n in rn:
                    nid = n["id"]
                    w, h = node_dims[nid]
                    c = cols[nid]
                    x = round(m_col_x[c] + (multi_col_w[c] - w) / 2.0, 1)
                    y = row_y[r] + (row_heights[r] - h) // 2
                    boxes[nid] = (x, y, w, h)
        grid_right = target_vb_w - margin_x
    else:
        col_x = {}
        cur_x = margin_x + side_group_pad
        for c in unique_cols:
            col_x[c] = cur_x
            cur_x += col_widths[c] + col_gap
        grid_right = cur_x - col_gap + side_group_pad
        for n in nodes:
            nid = n["id"]
            w, h = node_dims[nid]
            c, r = cols[nid], ranks[nid]
            x = col_x[c] + (col_widths[c] - w) // 2
            y = row_y[r] + (row_heights[r] - h) // 2
            boxes[nid] = (x, y, w, h)

    # Compute group boxes enclosing member nodes.
    group_boxes = {}
    sorted_groups = sorted(groups, key=lambda item: len(item["members"]))
    for grp in sorted_groups:
        gid = grp["id"]
        mset = set(grp["members"])
        pad_x, pad_top, pad_bot = (12, 24, 12) if compact else (20, 34, 18)
        xs, ys, x2s, y2s = [], [], [], []
        for m in mset:
            bx, by, bw, bh = boxes[m]
            xs.append(bx)
            ys.append(by)
            x2s.append(bx + bw)
            y2s.append(by + bh)
        for other_id, ob in group_boxes.items():
            other_members = set(next(x["members"] for x in groups if x["id"] == other_id))
            if other_members.issubset(mset):
                xs.append(ob[0])
                ys.append(ob[1])
                x2s.append(ob[0] + ob[2])
                y2s.append(ob[1] + ob[3])
        gx = min(xs) - pad_x
        gy = min(ys) - pad_top
        gw = (max(x2s) + pad_x) - gx
        gh = (max(y2s) + pad_bot) - gy
        header_text = ("待确认 · " if grp["status"] == "uncertain" else "") + grp["label"]
        header_w = int(math.ceil(visual_text_width(header_text, group_font_size) * 1.06)) + (24 if compact else 36)
        if gw < header_w:
            gw = header_w
        group_boxes[gid] = (gx, gy, gw, gh)

    # Reserve left/right margin for outer feedback corridors.
    left_back_edges = [
        e for e in edges if ranks[e["to"]] < ranks[e["from"]] and cols[e["from"]] == unique_cols[0] and cols[e["to"]] == unique_cols[0]
    ]
    right_back_edges = [
        e for e in edges if ranks[e["to"]] < ranks[e["from"]] and e not in left_back_edges
    ]
    left_routing_pad = 0
    if left_back_edges:
        max_fb_lbl = max(visual_text_width(edge_caption(e), edge_font_size) for e in left_back_edges)
        left_routing_pad = int(math.ceil(max_fb_lbl)) + (36 if compact else 64)
    right_routing_pad = 0
    if right_back_edges:
        max_fb_lbl = max(visual_text_width(edge_caption(e), edge_font_size) for e in right_back_edges)
        right_routing_pad = int(math.ceil(max_fb_lbl)) + (36 if compact else 64)

    if left_routing_pad > 0:
        boxes = {k: (x + left_routing_pad, y, w, h) for k, (x, y, w, h) in boxes.items()}
        group_boxes = {k: (x + left_routing_pad, y, w, h) for k, (x, y, w, h) in group_boxes.items()}
        grid_right += left_routing_pad

    # Legend items
    legend_spec = g.get("legend")
    legend_items = []
    if legend_spec is not None:
        legend_items = legend_spec.get("items", [])
    elif categories:
        used = {n.get("category") for n in nodes if n.get("category")} | set(data_table.keys())
        for cid, cdef in categories.items():
            if cid in used:
                item = {
                    "category": cid,
                    "label": cdef["label"],
                    "fill": cdef["fill"],
                    "stroke": cdef["stroke"],
                }
                if cdef.get("marker") is not None:
                    item["marker"] = cdef["marker"]
                if cdef.get("line_style") is not None:
                    item["line_style"] = cdef["line_style"]
                if cid in data_table:
                    item["value"] = data_table[cid]["value"]
                    if data_table[cid].get("unit"):
                        item["unit"] = data_table[cid]["unit"]
                legend_items.append(item)

    used_glyphs = []
    for e in edges:
        gl = RELATION_GLYPH[e["relation"]]
        if gl not in used_glyphs:
            used_glyphs.append(gl)
    has_uncertain = any(x["status"] == "uncertain" for x in nodes + edges + groups)
    show_legend = bool(legend_items or used_glyphs or has_uncertain)

    glyph_descs = {
        "arrow": "激活 / 流向 (Activate/Flow)",
        "tbar": "抑制 / 阻断 (Inhibit)",
        "catalyze": "催化 / 调控 (Catalyze)",
        "bind": "结合 / 互作 (Bind)",
    }

    def cat_entry_width(it):
        cdef = categories[it["category"]]
        sw_w = (30 if compact else 36) if cat_has_non_color(cdef) else (18 if compact else 22)
        tval = it["label"] + (
            f" ({it['value']}{' ' + it['unit'] if it.get('unit') else ''})" if "value" in it else ""
        )
        return sw_w + int(math.ceil(visual_text_width(tval, legend_font_size))) + (16 if compact else 26)

    def rel_entries_list():
        out = []
        for gl in used_glyphs:
            w = (26 if compact else 32) + int(math.ceil(visual_text_width(glyph_descs[gl], legend_font_size))) + (14 if compact else 20)
            out.append((("rel", gl), w))
        if has_uncertain:
            w = (24 if compact else 30) + int(math.ceil(visual_text_width("待确认 (Uncertain)", legend_font_size))) + (14 if compact else 24)
            out.append((("uncertain", None), w))
        return out

    cat_entries = [(it, cat_entry_width(it)) for it in legend_items]
    rel_entries = rel_entries_list()

    title_min_w = 0
    if g.get("title"):
        title_min_w = max(title_min_w, int(math.ceil(visual_text_width(g["title"], title_font_size) * 1.06)) + (16 if compact else 40))
    if g.get("subtitle"):
        title_min_w = max(title_min_w, int(math.ceil(visual_text_width(g["subtitle"], subtitle_font_size))) + (16 if compact else 40))

    right_edge_lbl_pad = 0
    max_col = unique_cols[-1]
    for e in edges:
        if ranks[e["to"]] > ranks[e["from"]] and cols[e["from"]] == max_col and cols[e["to"]] == max_col:
            bx, _, bw, _ = boxes[e["to"]]
            lbl_right = bx + bw / 2.0 + 14 + visual_text_width(edge_caption(e), edge_font_size)
            over = int(math.ceil(lbl_right - grid_right))
            if over > right_edge_lbl_pad:
                right_edge_lbl_pad = over

    if target_vb_w is not None:
        check(
            title_min_w <= target_vb_w,
            f"title/subtitle width {title_min_w}px exceeds target width_mm={width_mm} ({target_vb_w}px)",
        )
        canvas_w = target_vb_w
        # Center content horizontally if narrower than target_vb_w
        all_min_x = min([b[0] for b in boxes.values()] + ([gb[0] for gb in group_boxes.values()] if group_boxes else [1e9]))
        all_max_x = max([b[0] + b[2] for b in boxes.values()] + ([gb[0] + gb[2] for gb in group_boxes.values()] if group_boxes else [0]))
        actual_span = all_max_x - all_min_x
        check(
            actual_span + 2 * margin_x <= canvas_w + 1.0,
            f"diagram content width {actual_span + 2 * margin_x:.1f}px exceeds target width_mm={width_mm} ({canvas_w}px)",
        )
        shift_x = round((canvas_w - actual_span) / 2.0 - all_min_x, 1)
        if abs(shift_x) > 0.5:
            boxes = {k: (round(x + shift_x, 1), y, w, h) for k, (x, y, w, h) in boxes.items()}
            group_boxes = {k: (round(x + shift_x, 1), y, w, h) for k, (x, y, w, h) in group_boxes.items()}
    else:
        legend_min_w = 0
        if show_legend:
            ltitle = (g.get("legend") or {}).get("title", "图例 / Legend")
            legend_min_w = max(legend_min_w, int(math.ceil(visual_text_width(ltitle, legend_font_size) * 1.06)) + 44)
        if cat_entries:
            legend_min_w = max(legend_min_w, sum(w for _, w in cat_entries) + 48)
        if rel_entries:
            legend_min_w = max(legend_min_w, sum(w for _, w in rel_entries) + 48)
        content_w = grid_right + margin_x + max(right_routing_pad, right_edge_lbl_pad)
        canvas_w = max(
            int(cfg.get("canvas_width", 0)),
            content_w,
            legend_min_w + 2 * margin_x,
            title_min_w + 2 * margin_x,
            680,
        )
        extra_center = max(0, (canvas_w - content_w) // 2)
        if extra_center > 0:
            boxes = {k: (x + extra_center, y, w, h) for k, (x, y, w, h) in boxes.items()}
            group_boxes = {k: (x + extra_center, y, w, h) for k, (x, y, w, h) in group_boxes.items()}

    # Pack legend rows inside actual legend box width (multi-row wrapping for compact physical widths!)
    legend_y = grid_bottom + (14 if compact else 24)
    leg_inner_pad = 10 if compact else 16
    leg_w = round(canvas_w - 2 * margin_x, 2)
    leg_usable_w = leg_w - 2 * leg_inner_pad + (8 if compact else 16)
    cat_rows = pack_legend_rows(cat_entries, leg_usable_w) if cat_entries else []
    rel_rows = pack_legend_rows(rel_entries, leg_usable_w) if rel_entries else []
    leg_row_h = 20 if compact else 28
    leg_header_h = 24 if compact else 34
    total_leg_rows = len(cat_rows) + len(rel_rows)
    legend_h = (leg_header_h + total_leg_rows * leg_row_h + (8 if compact else 14)) if show_legend else 0
    canvas_h = round((legend_y + legend_h + margin_y) if show_legend else (grid_bottom + margin_y), 2)

    return {
        "canvas_w": canvas_w,
        "canvas_h": canvas_h,
        "width_mm": width_mm,
        "height_mm": round(canvas_h * 25.4 / 96.0, 2) if width_mm is not None else None,
        "compact": compact,
        "boxes": boxes,
        "node_badge_w": node_badge_w,
        "group_boxes": group_boxes,
        "ranks": ranks,
        "cols": cols,
        "unique_cols": unique_cols,
        "legend_items": legend_items,
        "cat_rows": cat_rows,
        "rel_rows": rel_rows,
        "leg_row_h": leg_row_h,
        "leg_header_h": leg_header_h,
        "leg_inner_pad": leg_inner_pad,
        "used_glyphs": used_glyphs,
        "has_uncertain": has_uncertain,
        "legend_box": (margin_x, legend_y, leg_w, legend_h) if show_legend else None,
        "font_size": font_size,
        "sub_font_size": sub_font_size,
        "title_font_size": title_font_size,
        "subtitle_font_size": subtitle_font_size,
        "legend_font_size": legend_font_size,
        "group_font_size": group_font_size,
        "edge_font_size": edge_font_size,
        "font_family": cfg.get("font_family", DEFAULT_FONT),
        "title_h": title_h,
        "margin_x": margin_x,
        "margin_y": margin_y,
    }


def compute_edge_routes(g, lay):
    """Route all edges with multi-port anchor separation and clean outer feedback corridors."""
    edges = g.get("edges", [])
    boxes = lay["boxes"]
    group_boxes = lay["group_boxes"]
    ranks = lay["ranks"]
    cols = lay["cols"]
    min_col = lay["unique_cols"][0]

    # Collect downward incoming edges per target node to spread anchor ports evenly.
    incoming_down = {}
    for e in edges:
        if ranks[e["to"]] > ranks[e["from"]]:
            incoming_down.setdefault(e["to"], []).append(e)
    port_x = {}
    for dst_id, elist in incoming_down.items():
        dx, dy, dw, dh = boxes[dst_id]
        elist_sorted = sorted(elist, key=lambda item: boxes[item["from"]][0] + boxes[item["from"]][2] / 2.0)
        k = len(elist_sorted)
        for idx, e in enumerate(elist_sorted):
            if k == 1:
                port_x[e["id"]] = round(dx + dw / 2.0)
            else:
                frac = 0.28 + 0.44 * (idx / (k - 1))
                port_x[e["id"]] = round(dx + dw * frac)

    # Outer bounds across all boxes & groups for feedback corridors.
    all_left = min([b[0] for b in boxes.values()] + [gb[0] for gb in group_boxes.values()])
    all_right = max([b[0] + b[2] for b in boxes.values()] + [gb[0] + gb[2] for gb in group_boxes.values()])

    routes = {}
    left_fb_idx = 0
    right_fb_idx = 0
    for e in edges:
        eid = e["id"]
        sx, sy, sw, sh = boxes[e["from"]]
        dx, dy, dw, dh = boxes[e["to"]]
        scx, scy = sx + sw / 2.0, sy + sh / 2.0
        dcx, dcy = dx + dw / 2.0, dy + dh / 2.0
        s_rank, d_rank = ranks[e["from"]], ranks[e["to"]]

        if d_rank > s_rank:
            target_x = port_x[eid]
            # If source is directly above target port, keep straight vertical shaft.
            if sx + 14 <= target_x <= sx + sw - 14:
                p0 = (target_x, sy + sh)
                p1 = (target_x, dy)
                pts = [p0, p1]
                lx = p0[0] + 10
                ly = (p0[1] + p1[1]) // 2 + 4
                anchor = "start"
            else:
                p0 = (round(scx), sy + sh)
                p1 = (target_x, dy)
                mid_y = round(p0[1] + (p1[1] - p0[1]) * 0.56)
                pts = [p0, (p0[0], mid_y), (p1[0], mid_y), p1]
                # Place label cleanly on the source side of the horizontal jog.
                lx = round(p0[0] + (p1[0] - p0[0]) * 0.35)
                ly = mid_y - 8
                anchor = "middle"
        elif d_rank == s_rank:
            if dcx > scx:
                p0 = (sx + sw, round(scy))
                p1 = (dx, round(dcy))
            else:
                p0 = (sx, round(scy))
                p1 = (dx + dw, round(dcy))
            pts = [p0, p1]
            lx = round((p0[0] + p1[0]) / 2.0)
            ly = round((p0[1] + p1[1]) / 2.0) - 10
            anchor = "middle"
        else:
            # Upward feedback edge: use clean outer corridor so it never crosses interior edges!
            if cols[e["from"]] == min_col and cols[e["to"]] == min_col:
                corridor_x = round(all_left - 24 - left_fb_idx * 22)
                left_fb_idx += 1
                p0 = (sx, round(scy))
                p1 = (dx, round(dcy))
                pts = [p0, (corridor_x, p0[1]), (corridor_x, p1[1]), p1]
                lx = corridor_x - 10
                ly = round((p0[1] + p1[1]) / 2.0) + 4
                anchor = "end"
            else:
                corridor_x = round(all_right + 24 + right_fb_idx * 22)
                right_fb_idx += 1
                p0 = (sx + sw, round(scy))
                p1 = (dx + dw, round(dcy))
                pts = [p0, (corridor_x, p0[1]), (corridor_x, p1[1]), p1]
                lx = corridor_x + 10
                ly = round((p0[1] + p1[1]) / 2.0) + 4
                anchor = "start"
        routes[eid] = (pts, (lx, ly, anchor))
    return routes


def unit_dir(p_prev, p_end):
    vx = p_end[0] - p_prev[0]
    vy = p_end[1] - p_prev[1]
    dist = math.hypot(vx, vy)
    check(dist > 0, "zero-length edge segment")
    return vx / dist, vy / dist


def render(g):
    validate(g)
    lay = compute_layout(g)
    cw, ch = lay["canvas_w"], lay["canvas_h"]
    width_mm, height_mm = lay["width_mm"], lay["height_mm"]
    compact = lay["compact"]
    boxes = lay["boxes"]
    node_badge_w = lay["node_badge_w"]
    group_boxes = lay["group_boxes"]
    font_family = lay["font_family"]
    font_size = lay["font_size"]
    sub_font_size = lay["sub_font_size"]
    title_font_size = lay["title_font_size"]
    subtitle_font_size = lay["subtitle_font_size"]
    legend_font_size = lay["legend_font_size"]
    group_font_size = lay["group_font_size"]
    edge_font_size = lay["edge_font_size"]
    categories = g.get("categories", {})

    svg_attrs = {
        "viewBox": f"0 0 {cw} {ch}",
        "width": f"{width_mm:g}mm" if width_mm is not None else str(cw),
        "height": f"{height_mm:.2f}mm" if height_mm is not None else str(ch),
        "data-case-id": g["case_id"],
        "data-schema": "editable_relationship_schematic_v1",
    }
    if width_mm is not None:
        svg_attrs["data-width-mm"] = f"{width_mm:g}"
    root = ET.Element(f"{{{NS}}}svg", **svg_attrs)

    # Layer 1: background
    bg_layer = ET.SubElement(root, "g", id="layer-background")
    ET.SubElement(
        bg_layer, "rect", id="canvas.bg", x="0", y="0", width=str(cw), height=str(ch), fill="#ffffff"
    )

    # Layer 2: title
    title_layer = ET.SubElement(root, "g", id="layer-title")
    if g.get("title"):
        t_el = ET.SubElement(
            title_layer,
            "text",
            id="figure.title",
            x=str(round(cw / 2.0, 1)),
            y=str(lay["margin_y"] + (13 if compact else 20)),
            fill="#102a3c",
            **{
                "font-size": f"{title_font_size:g}",
                "font-weight": "bold",
                "font-family": font_family,
                "text-anchor": "middle",
            },
        )
        t_el.text = g["title"]
    if g.get("subtitle"):
        s_el = ET.SubElement(
            title_layer,
            "text",
            id="figure.subtitle",
            x=str(round(cw / 2.0, 1)),
            y=str(lay["margin_y"] + (28 if compact else 42)),
            fill="#476072",
            **{
                "font-size": f"{subtitle_font_size:g}",
                "font-family": font_family,
                "text-anchor": "middle",
            },
        )
        s_el.text = g["subtitle"]

    # Precompute edge routes so group headers can avoid crossing vertical shafts.
    edge_routes = compute_edge_routes(g, lay)

    # Layer 3: groups (outer first so nested inner groups render on top)
    grp_layer = ET.SubElement(root, "g", id="layer-groups")
    for grp in sorted(g.get("groups", []), key=lambda x: -len(x["members"])):
        gid = grp["id"]
        gx, gy, gw, gh = group_boxes[gid]
        unsure = grp["status"] == "uncertain"
        stroke = UNCERTAIN_INK if unsure else grp.get("stroke", GROUP_STROKE)
        fill = grp.get("fill", GROUP_FILL)
        gg = ET.SubElement(
            grp_layer,
            "g",
            id=gid,
            **{
                "data-kind": "group",
                "data-source": grp["source"],
                "data-status": grp["status"],
                "data-members": ",".join(grp["members"]),
            },
        )
        ET.SubElement(
            gg,
            "rect",
            id=f"{gid}.frame",
            x=str(gx),
            y=str(gy),
            width=str(gw),
            height=str(gh),
            rx="12",
            fill=fill,
            stroke=stroke,
            **{
                "stroke-width": "1.5",
                "stroke-dasharray": "6 4" if unsure else "none",
            },
        )
        g_text = ("待确认 · " if unsure else "") + grp["label"]
        g_text_w = visual_text_width(g_text, 13)
        # Check if any vertical edge segment enters through the top-left label region.
        crosses_left_header = False
        for pts_e, _ in edge_routes.values():
            for (x1, y1), (x2, y2) in zip(pts_e, pts_e[1:]):
                if abs(x1 - x2) <= 2 and min(y1, y2) <= gy + 26 and max(y1, y2) >= gy - 4:
                    if gx + 8 <= x1 <= gx + 18 + g_text_w:
                        crosses_left_header = True
        if crosses_left_header:
            g_lbl_x, g_anchor = gx + gw - 14, "end"
        else:
            g_lbl_x, g_anchor = gx + 14, "start"
        glab = ET.SubElement(
            gg,
            "text",
            id=f"{gid}.label",
            x=str(g_lbl_x),
            y=str(gy + 21),
            fill=stroke,
            **{
                "font-size": "13",
                "font-weight": "bold",
                "font-family": font_family,
                "text-anchor": g_anchor,
            },
        )
        glab.text = g_text

    # Layer 4: edges
    edge_layer = ET.SubElement(root, "g", id="layer-edges")
    for e in g.get("edges", []):
        eid = e["id"]
        rel = e["relation"]
        glyph = RELATION_GLYPH[rel]
        unsure = e["status"] == "uncertain"
        if unsure:
            ink = UNCERTAIN_INK
        elif glyph == "tbar":
            ink = "#a62b2b"
        elif glyph == "catalyze":
            ink = "#2a6f4e"
        elif glyph == "bind":
            ink = "#55438a"
        else:
            ink = DEFAULT_INK

        pts, (lx, ly, anchor) = edge_routes[eid]
        ux, uy = unit_dir(pts[-2], pts[-1])
        px, py = -uy, ux  # perpendicular unit vector

        # Trim shaft slightly before terminator glyph so stroke does not poke past tip.
        end_x, end_y = pts[-1]
        if glyph == "arrow":
            trim = 10.0
        elif glyph == "tbar":
            trim = 2.0
        elif glyph == "catalyze":
            trim = 10.0
        else:
            trim = 10.0
        shaft_end = (round(end_x - ux * trim, 1), round(end_y - uy * trim, 1))
        shaft_pts = pts[:-1] + [shaft_end]
        pts_str = " ".join(f"{x},{y}" for x, y in shaft_pts)

        eg = ET.SubElement(
            edge_layer,
            "g",
            id=eid,
            **{
                "data-kind": "relation",
                "data-relation": rel,
                "data-glyph": glyph,
                "data-from": e["from"],
                "data-to": e["to"],
                "data-source": e["source"],
                "data-status": e["status"],
            },
        )
        ET.SubElement(
            eg,
            "polyline",
            id=f"{eid}.shaft",
            points=pts_str,
            fill="none",
            stroke=ink,
            **{
                "stroke-width": "2",
                "stroke-dasharray": "6 4" if unsure else "none",
            },
        )

        if glyph == "arrow":
            bx, by = end_x - ux * 11.0, end_y - uy * 11.0
            p_left = (round(bx + px * 5.5, 1), round(by + py * 5.5, 1))
            p_right = (round(bx - px * 5.5, 1), round(by - py * 5.5, 1))
            tip_pts = f"{p_left[0]},{p_left[1]} {p_right[0]},{p_right[1]} {end_x},{end_y}"
            ET.SubElement(
                eg,
                "polygon",
                id=f"{eid}.tip",
                points=tip_pts,
                fill=ink,
                **{"data-glyph": "arrow"},
            )
        elif glyph == "tbar":
            bar_x, bar_y = end_x - ux * 2.0, end_y - uy * 2.0
            x1, y1 = round(bar_x + px * 8.0, 1), round(bar_y + py * 8.0, 1)
            x2, y2 = round(bar_x - px * 8.0, 1), round(bar_y - py * 8.0, 1)
            ET.SubElement(
                eg,
                "line",
                id=f"{eid}.tbar",
                x1=str(x1),
                y1=str(y1),
                x2=str(x2),
                y2=str(y2),
                stroke=ink,
                **{"stroke-width": "2.6", "data-glyph": "tbar"},
            )
        elif glyph == "catalyze":
            cx, cy = round(end_x - ux * 5.0, 1), round(end_y - uy * 5.0, 1)
            ET.SubElement(
                eg,
                "circle",
                id=f"{eid}.marker",
                cx=str(cx),
                cy=str(cy),
                r="5",
                fill="#ffffff",
                stroke=ink,
                **{"stroke-width": "2", "data-glyph": "catalyze"},
            )
        else:  # bind diamond
            mx, my = end_x - ux * 6.0, end_y - uy * 6.0
            p_top = (end_x, end_y)
            p_l = (round(mx + px * 5.0, 1), round(my + py * 5.0, 1))
            p_b = (round(end_x - ux * 12.0, 1), round(end_y - uy * 12.0, 1))
            p_r = (round(mx - px * 5.0, 1), round(my - py * 5.0, 1))
            d_pts = f"{p_top[0]},{p_top[1]} {p_l[0]},{p_l[1]} {p_b[0]},{p_b[1]} {p_r[0]},{p_r[1]}"
            ET.SubElement(
                eg,
                "polygon",
                id=f"{eid}.diamond",
                points=d_pts,
                fill="#ffffff",
                stroke=ink,
                **{"stroke-width": "1.8", "data-glyph": "bind"},
            )

        el = ET.SubElement(
            eg,
            "text",
            id=f"{eid}.label",
            x=str(lx),
            y=str(ly),
            fill=ink,
            **{
                "font-size": f"{edge_font_size:g}",
                "font-family": font_family,
                "text-anchor": anchor,
            },
        )
        el.text = edge_caption(e)

    # Layer 5: nodes
    node_layer = ET.SubElement(root, "g", id="layer-nodes")
    for n in g["nodes"]:
        nid = n["id"]
        bx, by, bw, bh = boxes[nid]
        unsure = n["status"] == "uncertain"
        cat = n.get("category")
        cdef = categories.get(cat) if cat else None
        if cdef:
            fill = cdef["fill"]
            stroke = UNCERTAIN_INK if unsure else cdef["stroke"]
        else:
            fill = DEFAULT_FILL
            stroke = UNCERTAIN_INK if unsure else DEFAULT_INK
        cat_marker = cdef.get("marker") if cdef else None
        cat_line_style = cdef.get("line_style") if cdef else None
        has_nc = cat_has_non_color(cdef)

        attrs = {
            "data-kind": n.get("kind", "entity"),
            "data-source": n["source"],
            "data-status": n["status"],
        }
        if cat:
            attrs["data-category"] = cat
        if cat_marker is not None:
            attrs["data-marker"] = cat_marker
        if cat_line_style is not None:
            attrs["data-line-style"] = cat_line_style

        # Confidence (uncertain) always wins on box outer border; otherwise category line_style applies!
        if unsure:
            box_dash = "6 4"
        elif cat_line_style is not None:
            box_dash = LINE_STYLE_DASH[cat_line_style]
        else:
            box_dash = "none"

        ng = ET.SubElement(node_layer, "g", id=nid, **attrs)
        ET.SubElement(
            ng,
            "rect",
            id=f"{nid}.box",
            x=str(bx),
            y=str(by),
            width=str(bw),
            height=str(bh),
            rx="6" if compact else "8",
            fill=fill,
            stroke=stroke,
            **{
                "stroke-width": "1.5" if compact else "2",
                "stroke-dasharray": box_dash,
            },
        )

        # Render explicit non-color category glyph (independent of relations & confidence!)
        badge_w = node_badge_w[nid]
        if has_nc:
            g_attrs = {"data-kind": "category_glyph"}
            if cat_marker is not None:
                g_attrs["data-marker"] = cat_marker
            if cat_line_style is not None:
                g_attrs["data-line-style"] = cat_line_style
            cg = ET.SubElement(ng, "g", id=f"{nid}.cat_glyph", **g_attrs)
            glyph_ink = cdef["stroke"]
            gx1 = bx + (6 if compact else 9)
            gx2 = bx + badge_w - (2 if compact else 4)
            gy_mid = by + bh / 2.0
            line_dash = LINE_STYLE_DASH[cat_line_style] if cat_line_style is not None else "none"
            ET.SubElement(
                cg,
                "line",
                id=f"{nid}.cat_line",
                x1=f"{gx1:.1f}",
                y1=f"{gy_mid:.1f}",
                x2=f"{gx2:.1f}",
                y2=f"{gy_mid:.1f}",
                stroke=glyph_ink,
                **{
                    "stroke-width": "1.8" if compact else "2",
                    "stroke-dasharray": line_dash,
                    "data-line-style": cat_line_style or "solid",
                },
            )
            if cat_marker is not None:
                add_category_marker(
                    cg,
                    f"{nid}.cat_marker",
                    cat_marker,
                    (gx1 + gx2) / 2.0,
                    gy_mid,
                    7.0 if compact else 8.4,
                    "#ffffff",
                    glyph_ink,
                )

        sub = node_subcaption(n)
        text_cx = round(bx + badge_w + (bw - badge_w) / 2.0, 1)
        if compact:
            cy_main = round(by + (bh / 2.0 - 3.0 if sub else bh / 2.0 + 3.5), 1)
            cy_sub = round(by + bh / 2.0 + 10.5, 1)
        else:
            cy_main = round(by + (bh / 2.0 - 4.0 if sub else bh / 2.0 + 5.0), 1)
            cy_sub = round(by + bh / 2.0 + 15.0, 1)
        t_main = ET.SubElement(
            ng,
            "text",
            id=f"{nid}.label",
            x=str(text_cx),
            y=str(cy_main),
            fill=stroke,
            **{
                "font-size": f"{font_size:g}",
                "font-weight": "bold",
                "font-family": font_family,
                "text-anchor": "middle",
            },
        )
        t_main.text = node_caption(n)
        if sub:
            t_sub = ET.SubElement(
                ng,
                "text",
                id=f"{nid}.sublabel",
                x=str(text_cx),
                y=str(cy_sub),
                fill="#334e5e",
                **{
                    "font-size": f"{sub_font_size:g}",
                    "font-family": font_family,
                    "text-anchor": "middle",
                },
            )
            t_sub.text = sub

    # Layer 6: legend (multi-row wrapped to respect explicit physical width!)
    leg_layer = ET.SubElement(root, "g", id="layer-legend")
    if lay["legend_box"]:
        lx, ly, lw, lh = lay["legend_box"]
        pad_in = lay["leg_inner_pad"]
        row_h = lay["leg_row_h"]
        ET.SubElement(
            leg_layer,
            "rect",
            id="legend.frame",
            x=str(lx),
            y=str(ly),
            width=str(lw),
            height=str(lh),
            rx="6" if compact else "8",
            fill="#fafcfd",
            stroke="#c5d4df",
            **{"stroke-width": "1.0" if compact else "1.2"},
        )
        ltitle = (g.get("legend") or {}).get("title", "图例 / Legend")
        lt = ET.SubElement(
            leg_layer,
            "text",
            id="legend.title",
            x=str(lx + pad_in),
            y=str(ly + (15 if compact else 21)),
            fill="#102a3c",
            **{
                "font-size": f"{legend_font_size:g}",
                "font-weight": "bold",
                "font-family": font_family,
                "text-anchor": "start",
            },
        )
        lt.text = ltitle

        cur_y = ly + lay["leg_header_h"] + (8 if compact else 10)
        for cat_row in lay["cat_rows"]:
            cur_x = lx + pad_in
            for it, item_w in cat_row:
                cid = it["category"]
                cdef = categories[cid]
                c_marker = cdef.get("marker")
                c_lstyle = cdef.get("line_style")
                has_nc = cat_has_non_color(cdef)
                lg_attrs = {"data-kind": "legend_category", "data-category": cid}
                if c_marker is not None:
                    lg_attrs["data-marker"] = c_marker
                if c_lstyle is not None:
                    lg_attrs["data-line-style"] = c_lstyle
                lg = ET.SubElement(leg_layer, "g", id=f"legend.cat.{cid}", **lg_attrs)

                sw_h = 11 if compact else 14
                sw_y = round(cur_y - (8.5 if compact else 11), 1)
                if has_nc:
                    sw_w = 24 if compact else 30
                    line_dash = LINE_STYLE_DASH[c_lstyle] if c_lstyle is not None else "none"
                    ET.SubElement(
                        lg,
                        "rect",
                        id=f"legend.cat.{cid}.swatch",
                        x=str(round(cur_x, 1)),
                        y=str(sw_y),
                        width=str(sw_w),
                        height=str(sw_h),
                        rx="3",
                        fill=it["fill"],
                        stroke=it["stroke"],
                        **{"stroke-width": "1.1", "stroke-dasharray": line_dash},
                    )
                    ly_mid = sw_y + sw_h / 2.0
                    ET.SubElement(
                        lg,
                        "line",
                        id=f"legend.cat.{cid}.line",
                        x1=f"{cur_x + 2:.1f}",
                        y1=f"{ly_mid:.1f}",
                        x2=f"{cur_x + sw_w - 2:.1f}",
                        y2=f"{ly_mid:.1f}",
                        stroke=it["stroke"],
                        **{
                            "stroke-width": "1.8" if compact else "2",
                            "stroke-dasharray": line_dash,
                            "data-line-style": c_lstyle or "solid",
                        },
                    )
                    if c_marker is not None:
                        add_category_marker(
                            lg,
                            f"legend.cat.{cid}.marker",
                            c_marker,
                            cur_x + sw_w / 2.0,
                            ly_mid,
                            6.4 if compact else 7.6,
                            "#ffffff",
                            it["stroke"],
                        )
                    lbl_offset = sw_w + 5
                else:
                    sw_w = 12 if compact else 16
                    ET.SubElement(
                        lg,
                        "rect",
                        id=f"legend.cat.{cid}.swatch",
                        x=str(round(cur_x, 1)),
                        y=str(sw_y),
                        width=str(sw_w),
                        height=str(sw_h),
                        rx="2.5" if compact else "3",
                        fill=it["fill"],
                        stroke=it["stroke"],
                        **{"stroke-width": "1.3" if compact else "1.6"},
                    )
                    lbl_offset = sw_w + 5

                text_val = it["label"]
                if "value" in it:
                    unit_s = f" {it['unit']}" if it.get("unit") else ""
                    text_val = f"{text_val} ({it['value']}{unit_s})"
                t_cat = ET.SubElement(
                    lg,
                    "text",
                    id=f"legend.cat.{cid}.label",
                    x=str(round(cur_x + lbl_offset, 1)),
                    y=str(cur_y),
                    fill="#1f3747",
                    **{"font-size": f"{legend_font_size:g}", "font-family": font_family, "text-anchor": "start"},
                )
                t_cat.text = text_val
                cur_x += item_w
            cur_y += row_h

        glyph_meta = {
            "arrow": (DEFAULT_INK, "激活 / 流向 (Activate/Flow)"),
            "tbar": ("#a62b2b", "抑制 / 阻断 (Inhibit)"),
            "catalyze": ("#2a6f4e", "催化 / 调控 (Catalyze)"),
            "bind": ("#55438a", "结合 / 互作 (Bind)"),
        }
        for rel_row in lay["rel_rows"]:
            cur_x = lx + pad_in
            for (kind_tag, gl), item_w in rel_row:
                if kind_tag == "rel":
                    ink, desc = glyph_meta[gl]
                    rg = ET.SubElement(
                        leg_layer,
                        "g",
                        id=f"legend.rel.{gl}",
                        **{"data-kind": "legend_relation", "data-glyph": gl},
                    )
                    ET.SubElement(
                        rg,
                        "line",
                        x1=str(round(cur_x, 1)),
                        y1=str(cur_y - 3),
                        x2=str(round(cur_x + (18 if compact else 22), 1)),
                        y2=str(cur_y - 3),
                        stroke=ink,
                        **{"stroke-width": "1.6" if compact else "2"},
                    )
                    if gl == "arrow":
                        ax = cur_x + (18 if compact else 22)
                        ET.SubElement(
                            rg,
                            "polygon",
                            points=f"{ax-5},{cur_y-6.5} {ax-5},{cur_y+0.5} {ax+3},{cur_y-3}",
                            fill=ink,
                        )
                    elif gl == "tbar":
                        ax = cur_x + (19 if compact else 23)
                        ET.SubElement(
                            rg,
                            "line",
                            x1=str(ax),
                            y1=str(cur_y - 8),
                            x2=str(ax),
                            y2=str(cur_y + 2),
                            stroke=ink,
                            **{"stroke-width": "2.2"},
                        )
                    elif gl == "catalyze":
                        ax = cur_x + (19 if compact else 23)
                        ET.SubElement(
                            rg,
                            "circle",
                            cx=str(ax),
                            cy=str(cur_y - 3),
                            r="3.5" if compact else "4",
                            fill="#ffffff",
                            stroke=ink,
                            **{"stroke-width": "1.6"},
                        )
                    else:
                        ax = cur_x + (18 if compact else 22)
                        ET.SubElement(
                            rg,
                            "polygon",
                            points=f"{ax+4},{cur_y-3} {ax},{cur_y-6.5} {ax-4},{cur_y-3} {ax},{cur_y+0.5}",
                            fill="#ffffff",
                            stroke=ink,
                            **{"stroke-width": "1.5"},
                        )
                    t_rel = ET.SubElement(
                        rg,
                        "text",
                        x=str(round(cur_x + (26 if compact else 32), 1)),
                        y=str(cur_y),
                        fill="#1f3747",
                        **{"font-size": f"{legend_font_size:g}", "font-family": font_family, "text-anchor": "start"},
                    )
                    t_rel.text = desc
                else:
                    ug = ET.SubElement(
                        leg_layer,
                        "g",
                        id="legend.status.uncertain",
                        **{"data-kind": "legend_status"},
                    )
                    ET.SubElement(
                        ug,
                        "line",
                        x1=str(round(cur_x, 1)),
                        y1=str(cur_y - 3),
                        x2=str(round(cur_x + (18 if compact else 24), 1)),
                        y2=str(cur_y - 3),
                        stroke=UNCERTAIN_INK,
                        **{"stroke-width": "1.8", "stroke-dasharray": "6 4"},
                    )
                    t_u = ET.SubElement(
                        ug,
                        "text",
                        x=str(round(cur_x + (23 if compact else 30), 1)),
                        y=str(cur_y),
                        fill=UNCERTAIN_INK,
                        **{"font-size": f"{legend_font_size:g}", "font-family": font_family, "text-anchor": "start"},
                    )
                    t_u.text = "待确认 (Uncertain)"
                cur_x += item_w
            cur_y += row_h

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def parse_points(pts_str):
    out = []
    for tok in pts_str.strip().split():
        xs, ys = tok.split(",")
        out.append((float(xs), float(ys)))
    return out


def point_near_rect_border(pt, rect, tol=4.0):
    px, py = pt
    rx, ry, rw, rh = rect
    on_h = (rx - tol <= px <= rx + rw + tol) and (abs(py - ry) <= tol or abs(py - (ry + rh)) <= tol)
    on_v = (ry - tol <= py <= ry + rh + tol) and (abs(px - rx) <= tol or abs(px - (rx + rw)) <= tol)
    return on_h or on_v


def audit(g, svg_bytes):
    """Read back an SVG and verify inventory, metadata, glyphs, containment, and geometry."""
    validate(g)
    root = ET.fromstring(svg_bytes)

    def tag(name):
        return f"{{{NS}}}{name}"

    check(root.tag == tag("svg"), "root element is not <svg>")
    vb_parts = [float(x) for x in (root.get("viewBox") or "").split()]
    check(len(vb_parts) == 4 and vb_parts[2] > 0 and vb_parts[3] > 0, "invalid SVG viewBox")
    vb_w, vb_h = vb_parts[2], vb_parts[3]

    # Check explicit physical width_mm if requested in layout
    req_width_mm = (g.get("layout") or {}).get("width_mm")
    physical_check = None
    if req_width_mm is not None:
        req_mm = float(req_width_mm)
        w_attr = (root.get("width") or "").strip()
        check(w_attr.endswith("mm"), f"expected physical SVG width in mm (got '{w_attr}')")
        actual_mm = float(w_attr[:-2])
        check(abs(actual_mm - req_mm) <= 0.1, f"SVG width {actual_mm}mm != requested {req_mm}mm")
        expected_vb_w = round(req_mm * 96.0 / 25.4, 2)
        check(
            abs(vb_w - expected_vb_w) <= 0.5,
            f"SVG viewBox width {vb_w} != 1:1 physical CSS px {expected_vb_w} for {req_mm}mm",
        )
        physical_check = {"width_mm": actual_mm, "viewBox_width_px": vb_w, "viewBox_height_px": vb_h}

    layers = {child.get("id"): child for child in root if child.tag == tag("g")}
    for req_layer in ("layer-background", "layer-groups", "layer-edges", "layer-nodes", "layer-legend"):
        check(req_layer in layers, f"missing required SVG layer '{req_layer}'")

    # 1. Readback nodes & check text fit + zero overlap + non-color category glyphs + canvas bounds
    node_groups = {c.get("id"): c for c in layers["layer-nodes"] if c.tag == tag("g")}
    expected_nodes = {n["id"]: n for n in g["nodes"]}
    check(node_groups.keys() == expected_nodes.keys(), "SVG node inventory mismatch")

    node_rects = {}
    elements = {}
    text_fit_warnings = []
    categories = g.get("categories", {})

    for nid, n in expected_nodes.items():
        ng = node_groups[nid]
        check(
            ng.get("data-source") == n["source"]
            and ng.get("data-status") == n["status"]
            and ng.get("data-kind") == n.get("kind", "entity"),
            f"{nid}: node metadata mismatch",
        )
        children = {c.get("id"): c for c in ng}
        check(f"{nid}.box" in children and f"{nid}.label" in children, f"{nid}: missing box or label")
        box = children[f"{nid}.box"]
        check(box.tag == tag("rect"), f"{nid}.box is not <rect>")

        cdef = categories.get(n.get("category")) if n.get("category") else None
        cat_marker = cdef.get("marker") if cdef else None
        cat_lstyle = cdef.get("line_style") if cdef else None
        if n["status"] == "uncertain":
            expected_dash = "6 4"
        elif cat_lstyle is not None:
            expected_dash = LINE_STYLE_DASH[cat_lstyle]
        else:
            expected_dash = "none"
        check(box.get("stroke-dasharray") == expected_dash, f"{nid}: box dash style mismatch (expected {expected_dash})")
        if cdef:
            check(box.get("fill") == cdef["fill"], f"{nid}: category fill mismatch")

        # Verify independent non-color category glyph when category specifies marker or line_style
        nc_verified = None
        if cat_has_non_color(cdef):
            check(f"{nid}.cat_glyph" in children, f"{nid}: missing non-color category glyph group")
            cg = children[f"{nid}.cat_glyph"]
            cg_kids = {c.get("id"): c for c in cg}
            check(f"{nid}.cat_line" in cg_kids, f"{nid}: missing category line sample")
            c_line = cg_kids[f"{nid}.cat_line"]
            exp_cat_dash = LINE_STYLE_DASH[cat_lstyle] if cat_lstyle is not None else "none"
            check(
                c_line.tag == tag("line") and c_line.get("stroke-dasharray") == exp_cat_dash,
                f"{nid}: category line style mismatch (expected {exp_cat_dash})",
            )
            if cat_marker is not None:
                check(f"{nid}.cat_marker" in cg_kids, f"{nid}: missing category marker '{cat_marker}'")
                c_mk = cg_kids[f"{nid}.cat_marker"]
                check(
                    c_mk.tag == tag(MARKER_SVG_TAG[cat_marker]) and c_mk.get("data-marker") == cat_marker,
                    f"{nid}: category marker shape mismatch (expected {cat_marker})",
                )
            nc_verified = {"marker": cat_marker, "line_style": cat_lstyle, "line_dasharray": exp_cat_dash}

        bx = float(box.get("x"))
        by = float(box.get("y"))
        bw = float(box.get("width"))
        bh = float(box.get("height"))
        check(bw > 0 and bh > 0, f"{nid}: invalid box size")
        check(bx >= 0 and by >= 0 and (bx + bw) <= vb_w + 0.5 and (by + bh) <= vb_h + 0.5,
              f"{nid}: node box extends outside SVG viewBox bounds")
        node_rects[nid] = (bx, by, bw, bh)

        lbl = children[f"{nid}.label"]
        check(lbl.tag == tag("text") and lbl.text == node_caption(n), f"{nid}: label text mismatch")
        lbl_fs = float(lbl.get("font-size", "15"))
        if req_width_mm is not None:
            check(lbl_fs >= MIN_PRINT_FONT_PX, f"{nid}: label font-size {lbl_fs}px below print minimum")
        avail_w = bw - (26 if cat_has_non_color(cdef) else 8)
        est_w = visual_text_width(lbl.text, lbl_fs)
        check(est_w <= avail_w, f"{nid}: label text overflows box ({est_w:.1f} > {avail_w:.1f})")

        expected_sub = node_subcaption(n)
        if expected_sub:
            check(f"{nid}.sublabel" in children, f"{nid}: missing sublabel")
            sub_el = children[f"{nid}.sublabel"]
            check(sub_el.tag == tag("text") and sub_el.text == expected_sub, f"{nid}: sublabel mismatch")
            sub_fs = float(sub_el.get("font-size", "12"))
            if req_width_mm is not None:
                check(sub_fs >= MIN_PRINT_FONT_PX, f"{nid}: sublabel font-size {sub_fs}px below print minimum")
            est_sw = visual_text_width(sub_el.text, sub_fs)
            check(est_sw <= avail_w, f"{nid}: sublabel overflows box ({est_sw:.1f} > {avail_w:.1f})")

        elements[nid] = {
            "kind": "node",
            "source": n["source"],
            "status": n["status"],
            "fact": g["facts"][n["source"]],
            "objects": [c.get("id") for c in ng],
            "text": lbl.text,
            "bbox": [bx, by, bw, bh],
        }
        if nc_verified:
            elements[nid]["non_color_encoding"] = nc_verified

    # Check node-node non-overlap
    nids = list(node_rects.keys())
    for idx, a in enumerate(nids):
        ax, ay, aw, ah = node_rects[a]
        for b in nids[idx + 1 :]:
            bx, by, bw, bh = node_rects[b]
            overlap_x = ax < bx + bw and ax + aw > bx
            overlap_y = ay < by + bh and ay + ah > by
            check(not (overlap_x and overlap_y), f"node overlap detected between {a} and {b}")

    # 2. Readback groups & verify geometric containment
    svg_groups = {c.get("id"): c for c in layers["layer-groups"] if c.tag == tag("g")}
    expected_groups = {grp["id"]: grp for grp in g.get("groups", [])}
    check(svg_groups.keys() == expected_groups.keys(), "SVG group inventory mismatch")
    group_containment = {}

    for gid, grp in expected_groups.items():
        gg = svg_groups[gid]
        check(
            gg.get("data-source") == grp["source"] and gg.get("data-status") == grp["status"],
            f"{gid}: group metadata mismatch",
        )
        children = {c.get("id"): c for c in gg}
        check(f"{gid}.frame" in children and f"{gid}.label" in children, f"{gid}: missing frame or label")
        frame = children[f"{gid}.frame"]
        gx, gy, gw, gh = (float(frame.get(k)) for k in ("x", "y", "width", "height"))
        for mid in grp["members"]:
            mx, my, mw, mh = node_rects[mid]
            check(
                gx <= mx and gy <= my and (mx + mw) <= (gx + gw) and (my + mh) <= (gy + gh),
                f"{gid}: member node '{mid}' falls outside group container bounds",
            )
        group_containment[gid] = {"members_verified": list(grp["members"]), "bbox": [gx, gy, gw, gh]}
        elements[gid] = {
            "kind": "group",
            "source": grp["source"],
            "status": grp["status"],
            "fact": g["facts"][grp["source"]],
            "objects": [c.get("id") for c in gg],
            "text": children[f"{gid}.label"].text,
        }

    # 3. Readback edges, endpoints & relation glyphs
    svg_edges = {c.get("id"): c for c in layers["layer-edges"] if c.tag == tag("g")}
    expected_edges = {e["id"]: e for e in g.get("edges", [])}
    check(svg_edges.keys() == expected_edges.keys(), "SVG edge inventory mismatch")

    for eid, e in expected_edges.items():
        eg = svg_edges[eid]
        expected_glyph = RELATION_GLYPH[e["relation"]]
        check(
            eg.get("data-source") == e["source"]
            and eg.get("data-status") == e["status"]
            and eg.get("data-relation") == e["relation"],
            f"{eid}: edge metadata mismatch",
        )
        children = {c.get("id"): c for c in eg}
        check(f"{eid}.shaft" in children and f"{eid}.label" in children, f"{eid}: missing shaft or label")
        shaft = children[f"{eid}.shaft"]
        check(shaft.tag == tag("polyline"), f"{eid}.shaft is not <polyline>")
        expected_dash = "6 4" if e["status"] == "uncertain" else "none"
        check(shaft.get("stroke-dasharray") == expected_dash, f"{eid}: certainty style mismatch")
        pts = parse_points(shaft.get("points"))
        check(len(pts) >= 2, f"{eid}: invalid shaft points")

        # Verify terminator glyph matches declared relation type!
        if expected_glyph == "arrow":
            check(
                f"{eid}.tip" in children and children[f"{eid}.tip"].tag == tag("polygon"),
                f"{eid}: relation glyph mismatch: expected pointed arrow polygon for '{e['relation']}'",
            )
            tip_pts = parse_points(children[f"{eid}.tip"].get("points"))
            check(len(tip_pts) == 3, f"{eid}: invalid arrow polygon")
            end_pt = tip_pts[2]
        elif expected_glyph == "tbar":
            check(
                f"{eid}.tbar" in children and children[f"{eid}.tbar"].tag == tag("line"),
                f"{eid}: relation glyph mismatch: expected blunt T-bar line for '{e['relation']}'",
            )
            check(
                f"{eid}.tip" not in children,
                f"{eid}: inhibition edge contains forbidden arrow polygon",
            )
            tbar = children[f"{eid}.tbar"]
            end_pt = (
                (float(tbar.get("x1")) + float(tbar.get("x2"))) / 2.0,
                (float(tbar.get("y1")) + float(tbar.get("y2"))) / 2.0,
            )
        elif expected_glyph == "catalyze":
            check(
                f"{eid}.marker" in children and children[f"{eid}.marker"].tag == tag("circle"),
                f"{eid}: relation glyph mismatch: expected circle marker for '{e['relation']}'",
            )
            m = children[f"{eid}.marker"]
            end_pt = (float(m.get("cx")), float(m.get("cy")))
        else:
            check(
                f"{eid}.diamond" in children and children[f"{eid}.diamond"].tag == tag("polygon"),
                f"{eid}: relation glyph mismatch: expected diamond polygon for '{e['relation']}'",
            )
            dpts = parse_points(children[f"{eid}.diamond"].get("points"))
            end_pt = dpts[0]

        start_pt = pts[0]
        starts = [nid for nid, rect in node_rects.items() if point_near_rect_border(start_pt, rect, tol=4.5)]
        ends = [nid for nid, rect in node_rects.items() if point_near_rect_border(end_pt, rect, tol=7.5)]
        check(
            e["from"] in starts and e["to"] in ends,
            f"{eid}: endpoint geometry mismatch (expected {e['from']}->{e['to']}, read starts={starts}, ends={ends})",
        )
        lbl = children[f"{eid}.label"]
        check(lbl.tag == tag("text") and lbl.text == edge_caption(e), f"{eid}: edge label mismatch")

        elements[eid] = {
            "kind": "relation",
            "relation": e["relation"],
            "glyph_verified": expected_glyph,
            "source": e["source"],
            "status": e["status"],
            "fact": g["facts"][e["source"]],
            "objects": [c.get("id") for c in eg],
            "text": lbl.text,
            "read_from": e["from"],
            "read_to": e["to"],
        }

    # 4. Readback legend categories, swatches & non-color markers/line_styles
    leg_cats = {}
    for c in layers["layer-legend"]:
        if c.tag == tag("g") and c.get("data-kind") == "legend_category":
            cid = c.get("data-category")
            sub_ch = {sc.get("id"): sc for sc in c}
            swatch = sub_ch.get(f"legend.cat.{cid}.swatch")
            label_el = sub_ch.get(f"legend.cat.{cid}.label")
            check(swatch is not None and label_el is not None, f"legend({cid}): incomplete item")
            entry = {
                "fill": swatch.get("fill"),
                "stroke": swatch.get("stroke"),
                "text": label_el.text,
            }
            line_el = sub_ch.get(f"legend.cat.{cid}.line")
            mk_el = sub_ch.get(f"legend.cat.{cid}.marker")
            if line_el is not None:
                entry["line_style"] = line_el.get("data-line-style")
                entry["line_dasharray"] = line_el.get("stroke-dasharray")
            if mk_el is not None:
                entry["marker"] = mk_el.get("data-marker")
                entry["marker_tag"] = mk_el.tag.split("}")[-1]
            leg_cats[cid] = entry
    used_cats = {n.get("category") for n in g["nodes"] if n.get("category")} | {
        r["category"] for r in g.get("data_table", [])
    }
    check(
        set(leg_cats.keys()) == used_cats,
        f"SVG legend categories {sorted(leg_cats.keys())} != expected {sorted(used_cats)}",
    )
    for cid in used_cats:
        cdef = categories[cid]
        check(
            leg_cats[cid]["fill"] == cdef["fill"] and leg_cats[cid]["stroke"] == cdef["stroke"],
            f"SVG legend({cid}): color swatch mismatch",
        )
        check(cdef["label"] in leg_cats[cid]["text"], f"SVG legend({cid}): label text mismatch")
        if cat_has_non_color(cdef):
            exp_dash = LINE_STYLE_DASH[cdef["line_style"]] if cdef.get("line_style") else "none"
            check(
                leg_cats[cid].get("line_dasharray") == exp_dash,
                f"SVG legend({cid}): non-color line style mismatch (expected {exp_dash})",
            )
            if cdef.get("marker") is not None:
                check(
                    leg_cats[cid].get("marker") == cdef["marker"]
                    and leg_cats[cid].get("marker_tag") == MARKER_SVG_TAG[cdef["marker"]],
                    f"SVG legend({cid}): non-color marker mismatch (expected {cdef['marker']})",
                )

    uncertain = [
        item["id"]
        for item in g["nodes"] + g.get("edges", []) + g.get("groups", [])
        if item["status"] == "uncertain"
    ]
    return {
        "case_id": g["case_id"],
        "status": "svg_checked",
        "schema": "editable_relationship_schematic_v1",
        "svg_sha256": hashlib.sha256(svg_bytes).hexdigest(),
        "uncertain": uncertain,
        "geometry_checks": {
            "node_count": len(node_rects),
            "edge_count": len(expected_edges),
            "group_count": len(expected_groups),
            "node_overlaps": 0,
            "text_overflows": 0,
            "group_containment": group_containment,
            "physical_width": physical_check,
            "warnings": text_fit_warnings,
        },
        "legend_check": {
            "categories_verified": sorted(leg_cats.keys()),
            "items": leg_cats,
        },
        "elements": elements,
    }


def apply_edit(g, raw_bytes, args):
    parent_sha = hashlib.sha256(raw_bytes).hexdigest()
    changes_made = []
    reason = args.reason or "source-preserving edit"

    if args.label:
        nid, new_label = args.label
        node = next((n for n in g["nodes"] if n["id"] == nid), None)
        check(node is not None, f"unknown node '{nid}'")
        before = node["label"]
        node["label"] = new_label
        changes_made.append(
            {
                "target": nid,
                "field": "label",
                "before": before,
                "after": new_label,
                "reason": reason,
                "parent_sha256": parent_sha,
            }
        )
    if args.sublabel:
        nid, new_sub = args.sublabel
        node = next((n for n in g["nodes"] if n["id"] == nid), None)
        check(node is not None, f"unknown node '{nid}'")
        before = node.get("sublabel")
        node["sublabel"] = new_sub
        changes_made.append(
            {
                "target": nid,
                "field": "sublabel",
                "before": before,
                "after": new_sub,
                "reason": reason,
                "parent_sha256": parent_sha,
            }
        )
    if args.value:
        nid, new_val = args.value
        node = next((n for n in g["nodes"] if n["id"] == nid), None)
        check(node is not None, f"unknown node '{nid}'")
        before = node.get("value")
        node["value"] = new_val
        changes_made.append(
            {
                "target": nid,
                "field": "value",
                "before": before,
                "after": new_val,
                "reason": reason,
                "parent_sha256": parent_sha,
            }
        )
    if args.data_value:
        cat_id, new_val = args.data_value
        row = next((r for r in g.get("data_table", []) if r["category"] == cat_id), None)
        check(row is not None, f"unknown data_table category '{cat_id}'")
        before = row.get("value")
        row["value"] = new_val
        if g.get("legend") and isinstance(g["legend"].get("items"), list):
            for item in g["legend"]["items"]:
                if item.get("category") == cat_id and "value" in item:
                    item["value"] = new_val
        changes_made.append(
            {
                "target": f"data_table.{cat_id}",
                "field": "value",
                "before": before,
                "after": new_val,
                "reason": reason,
                "parent_sha256": parent_sha,
            }
        )

    check(changes_made, "edit mode requires at least one of --label, --sublabel, --value, --data-value")
    validate(g)
    g.setdefault("changes", []).extend(changes_made)
    return changes_made


def main():
    parser = argparse.ArgumentParser(description="Source-bound editable relationship schematic engine.")
    parser.add_argument("mode", choices=["draw", "verify", "edit"])
    parser.add_argument("graph", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--label", nargs=2, metavar=("NODE_ID", "TEXT"))
    parser.add_argument("--sublabel", nargs=2, metavar=("NODE_ID", "TEXT"))
    parser.add_argument("--value", nargs=2, metavar=("NODE_ID", "VALUE"))
    parser.add_argument("--data-value", nargs=2, metavar=("CATEGORY_ID", "VALUE"))
    parser.add_argument("--reason", default="", help="Reason recorded in change log")
    parser.add_argument("--width-mm", type=float, default=None, help="Explicit physical SVG width in mm (e.g. 85)")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting target file")
    args = parser.parse_args()

    raw = args.graph.read_bytes()
    g = json.loads(raw)
    if args.width_mm is not None:
        check(args.mode in ("draw", "verify"), "--width-mm is only valid with mode=draw or mode=verify")
        g.setdefault("layout", {})["width_mm"] = args.width_mm
    validate(g)

    has_edit_flags = any([args.label, args.sublabel, args.value, args.data_value])
    check(has_edit_flags == (args.mode == "edit"), "edit flags are only valid with mode=edit")

    if args.mode == "edit":
        changes = apply_edit(g, raw, args)
        mode_str = "w" if args.overwrite else "x"
        with args.target.open(mode_str, encoding="utf-8") as stream:
            json.dump(g, stream, ensure_ascii=False, indent=2)
        print(json.dumps({"status": "edited", "changes": changes}, ensure_ascii=False, indent=2))
        return

    if args.mode == "draw":
        svg_bytes = render(g)
        audit(g, svg_bytes)
        mode_str = "wb" if args.overwrite else "xb"
        with args.target.open(mode_str) as stream:
            stream.write(svg_bytes)

    result = audit(g, args.target.read_bytes())
    result["graph_sha256"] = hashlib.sha256(raw).hexdigest()
    result["changes"] = g.get("changes", [])
    print(json.dumps(result, ensure_ascii=False, indent=2))


def error_hint(exc):
    msg = str(exc)
    if isinstance(exc, FileExistsError):
        return "Target already exists; choose a new output filename or pass --overwrite."
    if isinstance(exc, FileNotFoundError):
        return "Check that the input file exists and the output parent directory has been created (e.g. mkdir -p work)."
    if isinstance(exc, json.JSONDecodeError):
        return "Fix JSON syntax in the input graph file (trailing commas or unescaped quotes are invalid)."
    if "not found in source quote" in msg:
        return "Every numeric value/unit displayed in the diagram must appear verbatim in facts[source].quote."
    if "status mismatch" in msg:
        return "Element status must match facts[source].status; never upgrade 'uncertain' to 'supported'."
    if "legend" in msg.lower():
        return "Keep categories, data_table, and legend.items synchronized (same keys, labels, colors, and values)."
    if "relation glyph mismatch" in msg:
        return "Ensure SVG terminator matches relation: 'inhibit' uses blunt T-bar (<line>), 'activate'/'flow' uses arrow (<polygon>)."
    if "missing or unknown source" in msg:
        return "Bind every node, group, edge, and data_table row to an existing key in facts with locator and quote."
    return None


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, ET.ParseError) as exc:
        payload = {"status": "error", "error": str(exc)}
        hint = error_hint(exc)
        if hint:
            payload["hint"] = hint
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
