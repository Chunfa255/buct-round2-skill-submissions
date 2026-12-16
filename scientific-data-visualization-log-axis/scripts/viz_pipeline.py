#!/usr/bin/env python3
"""
Verifiable Scientific Data Visualization Pipeline v2 (Pure Python 3.9+ stdlib).

Closed-loop capabilities:
  1. `inspect`: Read-only audit of CSV or SQLite sources (schema, types, missing/ND/NaN/Inf,
     duplicates, cardinality, unit hints).
  2. `render`: Read-only ingestion -> explicit-contract auditing (deduplication, SI unit
     normalization, non-negative bounds, non-detect handling, numerator/denominator validation)
     -> rule-based chart selection & layout (including denominator-weighted pooled proportions
     with true n, and compact journal horizontal long-label layouts with non-color encoding)
     -> deterministic element-traceable SVG -> real PNG (300+ dpi with pHYs) & vector PDF
     export via installed converters (PATH or ~/.local/sci-deps/env/bin) -> audit_table.csv,
     repro_plot.py, caption.md, evidence_map.json, audit_log.json, and output_contract result.json.
  3. `verify`: Independent read-back verifier that re-reads raw CSV/SQLite, independently
     re-applies explicit contracts (unit conversion, exclusions, denominator-weighted rates),
     reconstructs axis transforms directly from rendered SVG ticks, validates every plotted
     element, layout bounds, exported PNG/PDF headers & physical dimensions, and non-fabrication.

Zero third-party Python dependencies required.
"""

import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zlib
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape


MM_TO_PT = 72.0 / 25.4
MISSING_TOKENS = {"", "na", "n/a", "null", "none", "nil", "-", "--", "missing", ".", "nd", "n.d.", "bdl", "blq", "<lod", "<loq"}
NON_DETECT_TOKENS = {"nd", "n.d.", "bdl", "blq", "<lod", "<loq"}
NAN_TOKENS = {"nan", "+nan", "-nan"}
INF_TOKENS = {"inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}
FORBIDDEN_SQL_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|replace|vacuum|reindex|begin|commit|rollback)\b",
    re.IGNORECASE,
)

# Exact two-tailed 95% Student-t critical values (alpha = 0.05) for df = 1..30 and anchors up to 120.
T_CRIT_95 = {
    1: 12.706205, 2: 4.302653, 3: 3.182446, 4: 2.776445, 5: 2.570582,
    6: 2.446912, 7: 2.364624, 8: 2.306004, 9: 2.262157, 10: 2.228139,
    11: 2.200985, 12: 2.178813, 13: 2.160369, 14: 2.144787, 15: 2.131450,
    16: 2.119905, 17: 2.109816, 18: 2.100922, 19: 2.093024, 20: 2.085963,
    21: 2.079614, 22: 2.073873, 23: 2.068658, 24: 2.063899, 25: 2.059539,
    26: 2.055529, 27: 2.051831, 28: 2.048407, 29: 2.045230, 30: 2.042272,
    40: 2.021075, 60: 2.000298, 80: 1.990063, 100: 1.983972, 120: 1.979930,
}


def t_critical_95(df: int) -> float:
    if df <= 0:
        return float("nan")
    if df in T_CRIT_95:
        return T_CRIT_95[df]
    if df > 120:
        return 1.959964
    keys = sorted(T_CRIT_95.keys())
    for i in range(len(keys) - 1):
        if keys[i] < df < keys[i + 1]:
            k0, k1 = keys[i], keys[i + 1]
            v0, v1 = T_CRIT_95[k0], T_CRIT_95[k1]
            w = (1.0 / df - 1.0 / k0) / (1.0 / k1 - 1.0 / k0)
            return v0 + w * (v1 - v0)
    return 1.959964


def load_rules() -> Dict[str, Any]:
    rules_path = Path(__file__).resolve().parent / "chart_rules.json"
    with open(rules_path, "r", encoding="utf-8") as f:
        return json.load(f)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Unit Canonicalization & Explicit SI Conversion
# ---------------------------------------------------------------------------

def canonicalize_unit_token(unit: Optional[str]) -> str:
    if unit is None:
        return ""
    s = str(unit).strip()
    if not s:
        return ""
    # Normalize lowercase micro symbols ONLY (µ U+00B5 and μ U+03BC -> u); preserve SI prefix case (M vs m, k vs K, P vs p).
    s = s.replace("\u00b5", "u").replace("\u03bc", "u")
    # Normalize Unicode minus and superscript -1 in inverse-unit exponents
    s = s.replace("\u2212", "-").replace("⁻¹", "^-1")
    # Normalize exact lowercase medical microgram token 'mcg' without altering case of other tokens
    s = re.sub(r"\bmcg(?=$|[/\s·⋅*])", "ug", s)
    # Normalize middle-dot / asterisk / whitespace inverse-liter notation: e.g. 'mg L^-1', 'umol·L-1', 'ug ml^-1' -> 'mg/L', 'umol/L', 'ug/mL'
    s = re.sub(r"[\s·⋅*]+((?:k|h|da|d|c|m|u|n|p|f|M|G)?[lL])\s*\^?-1(?=$|\s)", r"/\1", s)
    s = re.sub(r"\s+", "", s)
    # In SI, liter uniquely permits both 'l' and 'L'; normalize trailing liter 'l' -> 'L' while strictly keeping prefix case untouched.
    if re.fullmatch(r"(?:k|h|da|d|c|m|u|n|p|f|M|G)?l", s):
        s = s[:-1] + "L"
    s = re.sub(
        r"/(k|h|da|d|c|m|u|n|p|f|M|G)?l$",
        lambda m: "/" + (m.group(1) or "") + "L",
        s,
    )
    return s


def lookup_unit_conversion(
    raw_unit: str,
    target_unit: str,
    rules: Dict[str, Any],
) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    """
    Return (factor, dimension_name, error_reason).
    Multiplies raw_value * factor => target_unit value.
    """
    cu_raw = canonicalize_unit_token(raw_unit)
    cu_tgt = canonicalize_unit_token(target_unit)
    if not cu_raw:
        return None, None, "Empty/missing unit"
    if cu_raw == cu_tgt:
        return 1.0, "identity", None

    conv_table = rules.get("unit_conversions", {})
    for dim_name, dim_spec in conv_table.items():
        factors = dim_spec.get("factors_to_base", {})
        if cu_raw in factors and cu_tgt in factors:
            factor = float(factors[cu_raw]) / float(factors[cu_tgt])
            return factor, dim_name, None
    return None, None, f"No verified dimensional conversion from '{raw_unit}' to '{target_unit}'"


# ---------------------------------------------------------------------------
# Parsing, Classification & Nice Numbers
# ---------------------------------------------------------------------------

def parse_date_value(raw: Any) -> Optional[Tuple[float, str]]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    fmts = [
        ("%Y-%m-%d", "%Y-%m-%d"),
        ("%Y/%m/%d", "%Y-%m-%d"),
        ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"),
        ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"),
        ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M"),
        ("%Y-%m", "%Y-%m"),
    ]
    epoch = dt.datetime(1970, 1, 1)
    for fmt, out_fmt in fmts:
        try:
            d = dt.datetime.strptime(s, fmt)
            days = (d - epoch).total_seconds() / 86400.0
            return days, d.strftime(out_fmt)
        except ValueError:
            continue
    return None


def classify_numeric(raw: Any) -> Tuple[str, Optional[float]]:
    if raw is None:
        return "missing", None
    if isinstance(raw, bool):
        return "invalid", None
    if isinstance(raw, (int, float)):
        v = float(raw)
        if math.isnan(v):
            return "nan", None
        if math.isinf(v):
            return "inf", None
        return "ok", v
    s = str(raw).strip()
    low = s.lower()
    if low in MISSING_TOKENS:
        return "missing", None
    if low in NAN_TOKENS:
        return "nan", None
    if low in INF_TOKENS:
        return "inf", None
    try:
        v = float(s.replace("−", "-"))
    except ValueError:
        return "invalid", None
    if math.isnan(v):
        return "nan", None
    if math.isinf(v):
        return "inf", None
    return "ok", v


def classify_categorical(raw: Any) -> Tuple[str, Optional[str]]:
    if raw is None:
        return "missing", None
    s = str(raw).strip()
    low = s.lower()
    if low in MISSING_TOKENS:
        return "missing", None
    if low in NAN_TOKENS:
        return "nan", None
    return "ok", s


def extract_unit_from_colname(col_name: str) -> Optional[str]:
    m = re.search(r"[\(\[（]([^()\[\]（）]{1,24})[\)\]）]\s*$", col_name.strip())
    if m:
        unit = m.group(1).strip()
        if unit and not unit.lower().startswith("n="):
            return unit
    return None


def compress_row_ids(row_ids: Sequence[int]) -> str:
    if not row_ids:
        return ""
    uniq = sorted(set(int(r) for r in row_ids))
    if len(uniq) <= 24:
        return ",".join(str(r) for r in uniq)
    ranges = []
    start = prev = uniq[0]
    for r in uniq[1:]:
        if r == prev + 1:
            prev = r
        else:
            ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = r
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ",".join(ranges)


def quantile_linear(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return float("nan")
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def nice_number(val: float, round_val: bool) -> float:
    if val <= 0:
        return 1.0
    exp = math.floor(math.log10(val))
    frac = val / (10.0 ** exp)
    if round_val:
        if frac < 1.5:
            nf = 1.0
        elif frac < 3.0:
            nf = 2.0
        elif frac < 7.0:
            nf = 5.0
        else:
            nf = 10.0
    else:
        if frac <= 1.0:
            nf = 1.0
        elif frac <= 2.0:
            nf = 2.0
        elif frac <= 5.0:
            nf = 5.0
        else:
            nf = 10.0
    return nf * (10.0 ** exp)


def format_tick_num(v: float) -> str:
    if abs(v) < 1e-12:
        return "0"
    av = abs(v)
    if av >= 1e5 or av < 1e-3:
        return f"{v:.3g}"
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.6g}"


def format_count_num(v: float) -> str:
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.4g}"


def generate_ticks(
    vmin: float,
    vmax: float,
    target_ticks: int = 5,
    include_zero: bool = False,
    log10: bool = False,
    is_date: bool = False,
) -> Tuple[float, float, List[Tuple[float, str]]]:
    if log10:
        lo_exp = math.floor(math.log10(vmin))
        hi_exp = math.ceil(math.log10(vmax))
        if lo_exp == hi_exp:
            lo_exp -= 1
            hi_exp += 1
        ticks = []
        for e in range(lo_exp, hi_exp + 1):
            val = 10.0 ** e
            lbl = format_tick_num(val) if (-3 <= e <= 4) else f"1e{e}"
            ticks.append((val, lbl))
        return 10.0 ** lo_exp, 10.0 ** hi_exp, ticks

    lo, hi = float(vmin), float(vmax)
    if include_zero:
        lo = min(lo, 0.0)
        hi = max(hi, 0.0)
    if math.isclose(lo, hi, rel_tol=1e-12, abs_tol=1e-12):
        pad = 1.0 if abs(lo) < 1e-9 else abs(lo) * 0.2
        lo -= pad
        hi += pad
        if include_zero and vmin >= 0:
            lo = 0.0
    rng = nice_number(hi - lo, round_val=False)
    step = nice_number(rng / max(2, target_ticks - 1), round_val=True)
    if is_date and step < 1.0:
        step = 1.0
    graph_min = math.floor(lo / step) * step
    graph_max = math.ceil(hi / step) * step
    if include_zero and vmin >= 0 and graph_min > 0:
        graph_min = 0.0
    if graph_max <= graph_min:
        graph_max = graph_min + step

    n_steps = int(round((graph_max - graph_min) / step))
    if n_steps > 10:
        step *= 2.0
        graph_min = math.floor(lo / step) * step
        graph_max = math.ceil(hi / step) * step
        n_steps = int(round((graph_max - graph_min) / step))

    ticks: List[Tuple[float, str]] = []
    epoch = dt.datetime(1970, 1, 1)
    for i in range(n_steps + 1):
        val = graph_min + i * step
        if abs(val) < step * 1e-9:
            val = 0.0
        if is_date:
            d = epoch + dt.timedelta(days=val)
            lbl = d.strftime("%Y-%m-%d")
        else:
            lbl = format_tick_num(val)
        ticks.append((val, lbl))
    return graph_min, graph_max, ticks


# ---------------------------------------------------------------------------
# Text Width Estimation & Smart Wrapping (CJK + Latin + Accents)
# ---------------------------------------------------------------------------

def est_text_width_pt(text: str, font_pt: float) -> float:
    w = 0.0
    for ch in text:
        code = ord(ch)
        if code > 0x2E7F:  # CJK / full-width punctuation
            w += 1.02
        elif ch in "MW@#%&":
            w += 0.78
        elif ch.isupper():
            w += 0.64
        elif ch in "ilI1.,;:!|'\" ":
            w += 0.34
        else:
            w += 0.54
    return w * font_pt


def wrap_label_lines(text: str, max_width_pt: float, font_pt: float, max_lines: int = 2) -> List[str]:
    s = text.strip()
    if max_lines <= 1 or est_text_width_pt(s, font_pt) <= max_width_pt:
        return [s]

    # Candidate break positions: spaces, pipes (|, ｜), slashes, dashes
    best_split = None
    best_max_w = float("inf")
    n = len(s)
    for i in range(1, n):
        ch = s[i]
        prev = s[i - 1]
        is_break = (
            ch == " "
            or prev in {"｜", "|", "/", "-", "—", ":", "："}
            or (ord(prev) > 0x2E7F and ord(ch) > 0x2E7F and abs(i - n / 2.0) <= max(3, n * 0.25))
        )
        if not is_break:
            continue
        left = s[:i].strip()
        right = s[i:].strip()
        if not left or not right:
            continue
        mw = max(est_text_width_pt(left, font_pt), est_text_width_pt(right, font_pt))
        if mw < best_max_w:
            best_max_w = mw
            best_split = (left, right)

    if best_split is None:
        mid = n // 2
        best_split = (s[:mid].strip(), s[mid:].strip())
    return [best_split[0], best_split[1]]


# ---------------------------------------------------------------------------
# Read-only Data Loaders (CSV & SQLite)
# ---------------------------------------------------------------------------

def load_source_readonly(
    source_path: Path,
    source_type: str = "auto",
    table: Optional[str] = None,
    query: Optional[str] = None,
) -> Dict[str, Any]:
    source_path = source_path.resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"Source file not found: {source_path}")

    ext = source_path.suffix.lower()
    if source_type == "auto":
        source_type = "sqlite" if ext in {".sqlite", ".sqlite3", ".db", ".s3db"} else "csv"

    sha = file_sha256(source_path)

    if source_type == "csv":
        encoding_used = "utf-8-sig"
        warnings = []
        try:
            with open(source_path, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = list(reader.fieldnames or [])
                rows = [{"_source_row_id": idx, "data": dict(rec)} for idx, rec in enumerate(reader, start=2)]
        except UnicodeDecodeError:
            encoding_used = "latin-1"
            warnings.append("utf-8 decode failed; fell back to latin-1 read-only")
            with open(source_path, "r", encoding="latin-1", newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = list(reader.fieldnames or [])
                rows = [{"_source_row_id": idx, "data": dict(rec)} for idx, rec in enumerate(reader, start=2)]

        return {
            "source_type": "csv",
            "source_path": str(source_path),
            "source_sha256": sha,
            "encoding": encoding_used,
            "table": None,
            "query": None,
            "row_id_kind": "csv_line_number_1based",
            "columns": fieldnames,
            "rows": rows,
            "loader_warnings": warnings,
            "schema_details": {"columns": fieldnames},
        }

    elif source_type == "sqlite":
        uri = f"file:{source_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            conn.execute("PRAGMA query_only = ON;")
            cur = conn.cursor()
            tables_meta = cur.execute(
                "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            available_tables = [t[0] for t in tables_meta]
            if not available_tables:
                raise ValueError("SQLite database contains no user tables or views.")

            warnings = []
            schema_details: Dict[str, Any] = {"tables": {}}
            for tname, ttype in tables_meta:
                cols_info = cur.execute(f'PRAGMA table_info("{tname}")').fetchall()
                schema_details["tables"][tname] = {
                    "type": ttype,
                    "columns": [{"name": c[1], "type": c[2], "notnull": bool(c[3]), "pk": bool(c[5])} for c in cols_info],
                }

            used_query = None
            used_table = table
            row_id_kind = "sqlite_rowid"

            if query:
                q_strip = query.strip()
                if not re.match(r"^(select|with)\b", q_strip, re.IGNORECASE):
                    raise ValueError("Only read-only SELECT/WITH SQL queries are permitted.")
                if FORBIDDEN_SQL_RE.search(q_strip):
                    raise ValueError("SQL query contains forbidden non-read-only keyword.")
                used_query = q_strip
                cur.execute(used_query)
                col_names = [d[0] for d in cur.description or []]
                raw_rows = cur.fetchall()
                low_cols = [c.lower() for c in col_names]
                rows = []
                if "_source_rowid" in col_names:
                    rid_idx = col_names.index("_source_rowid")
                    out_cols = [c for c in col_names if c != "_source_rowid"]
                    for r in raw_rows:
                        rows.append({
                            "_source_row_id": int(r[rid_idx]),
                            "data": {c: r[i] for i, c in enumerate(col_names) if i != rid_idx},
                        })
                elif "rowid" in low_cols:
                    rid_idx = low_cols.index("rowid")
                    out_cols = col_names
                    for r in raw_rows:
                        rows.append({
                            "_source_row_id": int(r[rid_idx]),
                            "data": {c: r[i] for i, c in enumerate(col_names)},
                        })
                elif "source_row_id" in low_cols:
                    rid_idx = low_cols.index("source_row_id")
                    out_cols = col_names
                    for r in raw_rows:
                        rows.append({
                            "_source_row_id": int(r[rid_idx]),
                            "data": {c: r[i] for i, c in enumerate(col_names)},
                        })
                else:
                    row_id_kind = "sql_query_result_row_1based"
                    out_cols = col_names
                    for idx, r in enumerate(raw_rows, start=1):
                        rows.append({
                            "_source_row_id": idx,
                            "data": {c: r[i] for i, c in enumerate(col_names)},
                        })
            else:
                if not used_table:
                    if len(available_tables) == 1:
                        used_table = available_tables[0]
                    else:
                        raise ValueError(
                            f"Multiple tables found in SQLite database ({available_tables}); specify --table or --query."
                        )
                if used_table not in available_tables:
                    raise ValueError(f"Table '{used_table}' not found in SQLite database. Available: {available_tables}")

                try:
                    used_query = f'SELECT rowid AS _source_rowid, * FROM "{used_table}"'
                    cur.execute(used_query)
                    col_names = [d[0] for d in cur.description or []]
                    raw_rows = cur.fetchall()
                    out_cols = [c for c in col_names if c != "_source_rowid"]
                    rows = [
                        {"_source_row_id": int(r[0]), "data": {col_names[i]: r[i] for i in range(1, len(col_names))}}
                        for r in raw_rows
                    ]
                except sqlite3.OperationalError:
                    row_id_kind = "sql_table_scan_row_1based"
                    used_query = f'SELECT * FROM "{used_table}"'
                    cur.execute(used_query)
                    out_cols = [d[0] for d in cur.description or []]
                    raw_rows = cur.fetchall()
                    rows = [
                        {"_source_row_id": idx, "data": {out_cols[i]: r[i] for i in range(len(out_cols))}}
                        for idx, r in enumerate(raw_rows, start=1)
                    ]

            return {
                "source_type": "sqlite",
                "source_path": str(source_path),
                "source_sha256": sha,
                "encoding": "sqlite3",
                "table": used_table,
                "query": used_query,
                "row_id_kind": row_id_kind,
                "columns": out_cols,
                "rows": rows,
                "loader_warnings": warnings,
                "schema_details": schema_details,
            }
        finally:
            conn.close()
    else:
        raise ValueError(f"Unsupported source type: {source_type}")


# ---------------------------------------------------------------------------
# Inspection / Profiling
# ---------------------------------------------------------------------------

def profile_dataset(loaded: Dict[str, Any]) -> Dict[str, Any]:
    rows = loaded["rows"]
    cols = loaded["columns"]
    total_rows = len(rows)

    seen_tuples: Dict[Tuple[Any, ...], List[int]] = defaultdict(list)
    for r in rows:
        key = tuple("" if r["data"].get(c) is None else str(r["data"].get(c)).strip() for c in cols)
        seen_tuples[key].append(r["_source_row_id"])
    dup_groups = [ids for ids in seen_tuples.values() if len(ids) > 1]
    dup_extra_rows = sum(len(ids) - 1 for ids in dup_groups)

    col_profiles = {}
    for c in cols:
        n_missing = n_nan = n_inf = n_num = n_date = n_str = 0
        num_vals = []
        cat_vals = Counter()
        for r in rows:
            raw = r["data"].get(c)
            status, v = classify_numeric(raw)
            if status == "missing":
                n_missing += 1
            elif status == "nan":
                n_nan += 1
            elif status == "inf":
                n_inf += 1
            elif status == "ok":
                n_num += 1
                num_vals.append(v)
            else:
                if parse_date_value(raw) is not None:
                    n_date += 1
                else:
                    n_str += 1
                cat_vals[str(raw).strip()] += 1

        non_null = n_num + n_date + n_str
        if non_null == 0:
            inferred = "empty"
        elif n_num >= 0.85 * non_null and n_num > 0:
            inferred = "numeric"
        elif n_date >= 0.85 * non_null and n_date > 0:
            inferred = "datetime"
        else:
            inferred = "categorical"

        prof: Dict[str, Any] = {
            "inferred_type": inferred,
            "unit_hint": extract_unit_from_colname(c),
            "missing_count": n_missing,
            "nan_count": n_nan,
            "inf_count": n_inf,
            "numeric_count": n_num,
            "datetime_count": n_date,
            "string_count": n_str,
        }
        if inferred == "numeric" and num_vals:
            prof["min"] = min(num_vals)
            prof["max"] = max(num_vals)
            prof["mean"] = statistics.mean(num_vals)
            prof["unique_count"] = len(set(num_vals))
        elif inferred == "categorical":
            prof["unique_count"] = len(cat_vals)
            prof["top_values"] = cat_vals.most_common(10)
        col_profiles[c] = prof

    return {
        "source_type": loaded["source_type"],
        "source_path": loaded["source_path"],
        "source_sha256": loaded["source_sha256"],
        "table": loaded["table"],
        "query": loaded["query"],
        "row_id_kind": loaded["row_id_kind"],
        "total_rows": total_rows,
        "columns": cols,
        "exact_duplicate_groups": dup_groups,
        "exact_duplicate_extra_rows": dup_extra_rows,
        "column_profiles": col_profiles,
        "schema_details": loaded["schema_details"],
    }


# ---------------------------------------------------------------------------
# Case Metadata & Output Contract Helper
# ---------------------------------------------------------------------------

def load_case_json(case_json_path: Optional[Path]) -> Dict[str, Any]:
    if not case_json_path:
        return {}
    p = case_json_path.resolve()
    if not p.exists():
        raise FileNotFoundError(f"case.json not found: {p}")
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def resolve_unit(
    cli_unit: Optional[str],
    col_name: Optional[str],
    case_meta: Dict[str, Any],
) -> Tuple[Optional[str], str]:
    if cli_unit is not None and cli_unit.strip() != "":
        return cli_unit.strip(), "cli_explicit"
    if col_name:
        for key in ("field_units", "units"):
            u_map = case_meta.get(key)
            if isinstance(u_map, dict) and col_name in u_map and str(u_map[col_name]).strip():
                return str(u_map[col_name]).strip(), f"case_json.{key}"
        dd = case_meta.get("data_dictionary")
        if isinstance(dd, dict) and col_name in dd:
            entry = dd[col_name]
            if isinstance(entry, dict) and entry.get("unit"):
                return str(entry["unit"]).strip(), "case_json.data_dictionary"
        elif isinstance(dd, list):
            for entry in dd:
                if isinstance(entry, dict) and entry.get("name") == col_name and entry.get("unit"):
                    return str(entry["unit"]).strip(), "case_json.data_dictionary"
        inferred = extract_unit_from_colname(col_name)
        if inferred:
            return inferred, "column_header_parenthetical"
    return None, "missing"


def extract_contract_fields(case_meta: Dict[str, Any]) -> List[str]:
    oc = case_meta.get("output_contract")
    if not oc:
        return []
    if isinstance(oc, list):
        return [str(x) for x in oc]
    if isinstance(oc, dict):
        if "required_fields" in oc and isinstance(oc["required_fields"], list):
            return [str(x) for x in oc["required_fields"]]
        if "fields" in oc and isinstance(oc["fields"], list):
            out = []
            for f in oc["fields"]:
                if isinstance(f, str):
                    out.append(f)
                elif isinstance(f, dict) and "name" in f:
                    out.append(str(f["name"]))
            return out
        if "fields" in oc and isinstance(oc["fields"], dict):
            return [str(k) for k in oc["fields"].keys()]
        if "properties" in oc and isinstance(oc["properties"], dict):
            return [str(k) for k in oc["properties"].keys()]
        return [str(k) for k in oc.keys()]
    return []


# ---------------------------------------------------------------------------
# SVG Helpers & Export Backends (PATH + ~/.local/sci-deps/env/bin)
# ---------------------------------------------------------------------------

def deterministic_jitter(row_id: int, idx: int, total: int, half_span: float) -> float:
    if total <= 1 or half_span <= 0:
        return 0.0
    digest = hashlib.sha256(f"{row_id}:{idx}:{total}".encode("ascii")).digest()
    u = int.from_bytes(digest[:4], "big") / float(2**32 - 1)
    return (u * 2.0 - 1.0) * half_span


def svg_marker_element(
    marker: str,
    cx: float,
    cy: float,
    r: float,
    fill: str,
    stroke: str,
    stroke_w: float,
    attrs: Dict[str, str],
) -> str:
    attr_str = " ".join(f'{k}="{xml_escape(str(v))}"' for k, v in attrs.items())
    if marker == "circle":
        return f'<circle cx="{cx:.3f}" cy="{cy:.3f}" r="{r:.3f}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_w:.2f}" {attr_str}/>'
    if marker == "square":
        s = r * 1.7
        x = cx - s / 2.0
        y = cy - s / 2.0
        return f'<rect x="{x:.3f}" y="{y:.3f}" width="{s:.3f}" height="{s:.3f}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_w:.2f}" {attr_str}/>'
    if marker == "triangle":
        pts = f"{cx:.3f},{cy - r * 1.20:.3f} {cx - r * 1.05:.3f},{cy + r * 0.60:.3f} {cx + r * 1.05:.3f},{cy + r * 0.60:.3f}"
        return f'<polygon points="{pts}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_w:.2f}" {attr_str}/>'
    if marker == "triangle_down":
        pts = f"{cx:.3f},{cy + r * 1.20:.3f} {cx - r * 1.05:.3f},{cy - r * 0.60:.3f} {cx + r * 1.05:.3f},{cy - r * 0.60:.3f}"
        return f'<polygon points="{pts}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_w:.2f}" {attr_str}/>'
    if marker == "diamond":
        d = r * 1.3
        pts = f"{cx:.3f},{cy - d:.3f} {cx + d:.3f},{cy:.3f} {cx:.3f},{cy + d:.3f} {cx - d:.3f},{cy:.3f}"
        return f'<polygon points="{pts}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_w:.2f}" {attr_str}/>'
    if marker == "plus":
        d = r * 1.15
        path = f"M{cx - d:.3f},{cy:.3f} L{cx + d:.3f},{cy:.3f} M{cx:.3f},{cy - d:.3f} L{cx:.3f},{cy + d:.3f}"
        return f'<path d="{path}" fill="none" stroke="{stroke if fill == "#FFFFFF" else fill}" stroke-width="{max(stroke_w * 1.6, 1.3):.2f}" {attr_str}/>'
    if marker == "cross":
        d = r * 0.95
        path = f"M{cx - d:.3f},{cy - d:.3f} L{cx + d:.3f},{cy + d:.3f} M{cx - d:.3f},{cy + d:.3f} L{cx + d:.3f},{cy - d:.3f}"
        return f'<path d="{path}" fill="none" stroke="{stroke if fill == "#FFFFFF" else fill}" stroke-width="{max(stroke_w * 1.6, 1.3):.2f}" {attr_str}/>'
    return f'<circle cx="{cx:.3f}" cy="{cy:.3f}" r="{r:.3f}" fill="{fill}" stroke="{stroke}" stroke-width="{stroke_w:.2f}" {attr_str}/>'


def svg_hatch_defs(palette: List[Dict[str, Any]]) -> str:
    defs = []
    for idx, p in enumerate(palette):
        hid = f"hatch-{idx}"
        col = p["hex"]
        hkind = p.get("hatch", "none")
        if hkind == "none":
            defs.append(
                f'  <pattern id="{hid}" width="6" height="6" patternUnits="userSpaceOnUse">'
                f'<rect width="6" height="6" fill="{col}" fill-opacity="0.82"/>'
                f"</pattern>"
            )
        elif hkind == "diag-right":
            defs.append(
                f'  <pattern id="{hid}" width="6" height="6" patternUnits="userSpaceOnUse">'
                f'<rect width="6" height="6" fill="{col}" fill-opacity="0.72"/>'
                f'<path d="M-1,1 l2,-2 M0,6 l6,-6 M5,7 l2,-2" stroke="#FFFFFF" stroke-width="0.85" stroke-opacity="0.75"/>'
                f"</pattern>"
            )
        elif hkind == "diag-left":
            defs.append(
                f'  <pattern id="{hid}" width="6" height="6" patternUnits="userSpaceOnUse">'
                f'<rect width="6" height="6" fill="{col}" fill-opacity="0.72"/>'
                f'<path d="M-1,5 l2,2 M0,0 l6,6 M5,-1 l2,2" stroke="#FFFFFF" stroke-width="0.85" stroke-opacity="0.75"/>'
                f"</pattern>"
            )
        elif hkind == "cross":
            defs.append(
                f'  <pattern id="{hid}" width="6" height="6" patternUnits="userSpaceOnUse">'
                f'<rect width="6" height="6" fill="{col}" fill-opacity="0.72"/>'
                f'<path d="M0,3 l6,0 M3,0 l0,6" stroke="#FFFFFF" stroke-width="0.75" stroke-opacity="0.7"/>'
                f"</pattern>"
            )
        elif hkind == "horiz":
            defs.append(
                f'  <pattern id="{hid}" width="6" height="4" patternUnits="userSpaceOnUse">'
                f'<rect width="6" height="4" fill="{col}" fill-opacity="0.72"/>'
                f'<path d="M0,2 l6,0" stroke="#FFFFFF" stroke-width="0.8" stroke-opacity="0.75"/>'
                f"</pattern>"
            )
        elif hkind == "vert":
            defs.append(
                f'  <pattern id="{hid}" width="4" height="6" patternUnits="userSpaceOnUse">'
                f'<rect width="4" height="6" fill="{col}" fill-opacity="0.72"/>'
                f'<path d="M2,0 l0,6" stroke="#FFFFFF" stroke-width="0.8" stroke-opacity="0.75"/>'
                f"</pattern>"
            )
        elif hkind == "dots":
            defs.append(
                f'  <pattern id="{hid}" width="5" height="5" patternUnits="userSpaceOnUse">'
                f'<rect width="5" height="5" fill="{col}" fill-opacity="0.75"/>'
                f'<circle cx="2.5" cy="2.5" r="0.9" fill="#FFFFFF" fill-opacity="0.8"/>'
                f"</pattern>"
            )
        else:
            defs.append(
                f'  <pattern id="{hid}" width="4" height="4" patternUnits="userSpaceOnUse">'
                f'<rect width="4" height="4" fill="{col}" fill-opacity="0.75"/>'
                f'<path d="M0,4 l4,-4" stroke="#FFFFFF" stroke-width="0.7" stroke-opacity="0.75"/>'
                f"</pattern>"
            )
    return "<defs>\n" + "\n".join(defs) + "\n</defs>"


def compute_group_stats(vals: Sequence[float], error_bar: str) -> Dict[str, Any]:
    n = len(vals)
    svals = sorted(vals)
    mean_v = statistics.mean(vals)
    median_v = statistics.median(svals)
    q1 = quantile_linear(svals, 0.25)
    q3 = quantile_linear(svals, 0.75)
    iqr = q3 - q1
    sd_v = statistics.stdev(vals) if n >= 2 else None
    se_v = (sd_v / math.sqrt(n)) if (sd_v is not None and n >= 2) else None
    ci95_half = (t_critical_95(n - 1) * se_v) if (se_v is not None and n >= 2) else None

    err_low = None
    err_high = None
    err_center = mean_v
    if error_bar == "sd" and sd_v is not None:
        err_low, err_high = mean_v - sd_v, mean_v + sd_v
    elif error_bar == "se" and se_v is not None:
        err_low, err_high = mean_v - se_v, mean_v + se_v
    elif error_bar == "ci95" and ci95_half is not None:
        err_low, err_high = mean_v - ci95_half, mean_v + ci95_half
    elif error_bar == "iqr" and n >= 1:
        err_center = median_v
        err_low, err_high = q1, q3

    low_fence = q1 - 1.5 * iqr
    high_fence = q3 + 1.5 * iqr
    inliers = [v for v in svals if low_fence <= v <= high_fence]
    whisker_low = min(inliers) if inliers else svals[0]
    whisker_high = max(inliers) if inliers else svals[-1]

    return {
        "n": n,
        "min": svals[0],
        "max": svals[-1],
        "mean": mean_v,
        "median": median_v,
        "q1": q1,
        "q3": q3,
        "iqr": iqr,
        "sd": sd_v,
        "se": se_v,
        "ci95_half": ci95_half,
        "whisker_low": whisker_low,
        "whisker_high": whisker_high,
        "err_center": err_center,
        "err_low": err_low,
        "err_high": err_high,
    }


def find_cli_tool(name: str) -> Optional[str]:
    """Search standard PATH plus user-level scientific library directories (e.g. ~/.local/sci-deps/env/bin)."""
    found = shutil.which(name)
    if found:
        return found
    extra_dirs = []
    if os.environ.get("SCI_DEPS_BIN"):
        extra_dirs.append(Path(os.environ["SCI_DEPS_BIN"]))
    home = Path.home()
    extra_dirs.extend([
        home / ".local" / "sci-deps" / "env" / "bin",
        home / ".local" / "bin",
    ])
    for d in extra_dirs:
        cand = d / name
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return str(cand)
    return None


def inject_png_phys_dpi(png_path: Path, dpi: int) -> None:
    """Losslessly inject a standard PNG pHYs chunk with exact DPI metadata if absent."""
    raw = png_path.read_bytes()
    if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return
    if b"pHYs" in raw[:4096]:
        return
    # IHDR ends at byte 8 + 4(len) + 4(type) + 13(data) + 4(crc) = 33
    if raw[12:16] != b"IHDR":
        return
    ppm = int(round(dpi / 0.0254))
    chunk_type = b"pHYs"
    chunk_data = struct.pack(">IIB", ppm, ppm, 1)  # 1 = meters
    crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
    phys_chunk = struct.pack(">I", len(chunk_data)) + chunk_type + chunk_data + struct.pack(">I", crc)
    png_path.write_bytes(raw[:33] + phys_chunk + raw[33:])


def inspect_png_header(png_path: Path) -> Dict[str, Any]:
    raw = png_path.read_bytes()
    if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return {"valid_png": False}
    w, h = struct.unpack(">II", raw[16:24])
    dpi_x = dpi_y = None
    idx = raw.find(b"pHYs")
    if idx != -1 and idx + 13 <= len(raw):
        px_x, px_y, unit = struct.unpack(">IIB", raw[idx + 4 : idx + 13])
        if unit == 1 and px_x > 0 and px_y > 0:
            dpi_x = round(px_x * 0.0254, 2)
            dpi_y = round(px_y * 0.0254, 2)
    info: Dict[str, Any] = {"valid_png": True, "width_px": w, "height_px": h, "dpi_x": dpi_x, "dpi_y": dpi_y}
    if dpi_x and dpi_y:
        info["width_mm"] = round(w / dpi_x * 25.4, 2)
        info["height_mm"] = round(h / dpi_y * 25.4, 2)
    return info


def inspect_pdf_header(pdf_path: Path) -> Dict[str, Any]:
    raw = pdf_path.read_bytes()
    valid = raw.startswith(b"%PDF-")
    info: Dict[str, Any] = {"valid_pdf": valid}
    if not valid:
        return info
    pdfinfo = find_cli_tool("pdfinfo")
    if pdfinfo:
        proc = subprocess.run([pdfinfo, str(pdf_path)], capture_output=True, text=True)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.startswith("Pages:"):
                    info["pages"] = int(line.split(":", 1)[1].strip())
                elif line.startswith("Page size:"):
                    m = re.search(r"([0-9.]+)\s*x\s*([0-9.]+)\s*pts", line)
                    if m:
                        wpt, hpt = float(m.group(1)), float(m.group(2))
                        info["width_pt"] = round(wpt, 3)
                        info["height_pt"] = round(hpt, 3)
                        info["width_mm"] = round(wpt / MM_TO_PT, 2)
                        info["height_mm"] = round(hpt / MM_TO_PT, 2)
                elif line.startswith("PDF version:"):
                    info["pdf_version"] = line.split(":", 1)[1].strip()
    return info


def detect_export_backends() -> Dict[str, Any]:
    backends: Dict[str, Any] = {"svg": {"available": True, "backend": "pure_python_stdlib"}}
    cairo_ok = False
    try:
        import cairosvg  # type: ignore  # noqa: F401
        cairo_ok = True
    except Exception:
        cairo_ok = False
    rsvg = find_cli_tool("rsvg-convert")
    inkscape = find_cli_tool("inkscape")

    for fmt in ("png", "pdf"):
        if rsvg:
            backends[fmt] = {"available": True, "backend": f"rsvg-convert ({rsvg})", "executable": rsvg}
        elif cairo_ok:
            backends[fmt] = {"available": True, "backend": "cairosvg", "executable": None}
        elif inkscape:
            backends[fmt] = {"available": True, "backend": f"inkscape ({inkscape})", "executable": inkscape}
        else:
            backends[fmt] = {
                "available": False,
                "backend": None,
                "checked": ["rsvg-convert (PATH + ~/.local/sci-deps/env/bin)", "cairosvg", "inkscape"],
            }
    return backends


def export_additional_format(svg_path: Path, out_path: Path, fmt: str, dpi: int, backends: Dict[str, Any]) -> Dict[str, Any]:
    info = backends.get(fmt, {"available": False})
    if not info.get("available"):
        return {
            "format": fmt,
            "exported": False,
            "path": None,
            "backend": None,
            "reason": (
                f"No real SVG-to-{fmt.upper()} export backend installed "
                f"(checked: {', '.join(info.get('checked', ['rsvg-convert', 'cairosvg', 'inkscape']))})."
            ),
        }
    backend_name = info["backend"]
    exe = info.get("executable")
    try:
        if backend_name.startswith("rsvg-convert") and exe:
            if fmt == "png":
                cmd = [exe, "-f", "png", "-d", str(dpi), "-p", str(dpi), "-b", "white", "-o", str(out_path), str(svg_path)]
                subprocess.run(cmd, check=True, capture_output=True)
                inject_png_phys_dpi(out_path, dpi)
            elif fmt == "pdf":
                cmd = [exe, "-f", "pdf", "-o", str(out_path), str(svg_path)]
                subprocess.run(cmd, check=True, capture_output=True)
        elif backend_name == "cairosvg":
            import cairosvg  # type: ignore
            if fmt == "png":
                cairosvg.svg2png(url=str(svg_path), write_to=str(out_path), dpi=dpi)
                inject_png_phys_dpi(out_path, dpi)
            elif fmt == "pdf":
                cairosvg.svg2pdf(url=str(svg_path), write_to=str(out_path))
        elif backend_name.startswith("inkscape") and exe:
            cmd = [exe, str(svg_path), f"--export-type={fmt}", f"--export-dpi={dpi}", f"--export-filename={out_path}"]
            subprocess.run(cmd, check=True, capture_output=True)

        ok = out_path.exists() and out_path.stat().st_size > 0
        res: Dict[str, Any] = {
            "format": fmt,
            "exported": ok,
            "path": str(out_path) if ok else None,
            "backend": backend_name,
            "dpi": dpi if fmt == "png" else None,
            "bytes": out_path.stat().st_size if ok else 0,
        }
        if ok and fmt == "png":
            res["inspection"] = inspect_png_header(out_path)
            res["exported"] = bool(res["inspection"].get("valid_png"))
        elif ok and fmt == "pdf":
            res["inspection"] = inspect_pdf_header(out_path)
            res["exported"] = bool(res["inspection"].get("valid_pdf"))
            res["vector_pdf"] = backend_name.startswith("rsvg-convert") or backend_name == "cairosvg" or backend_name.startswith("inkscape")
        return res
    except Exception as exc:
        return {
            "format": fmt,
            "exported": False,
            "path": None,
            "backend": backend_name,
            "reason": f"Export command failed: {exc}",
        }


# ---------------------------------------------------------------------------
# Main Render Pipeline
# ---------------------------------------------------------------------------

def replace_log_axis_claim(text: str, axis: str, replacement: str) -> str:
    """Match explicit scale labels, keeping quantities such as 'log10 copies' intact."""
    log = r"(?:log10|logarithmic)"
    named = rf"{axis}[- ]axis"
    pattern = (rf"\b{log}\s+(?:{named}|axis|scale)\b|\b{named}\s*[:=]\s*{log}\b"
               rf"|\b{named}\s*\(\s*{log}\s*\)|\[{log}\]|\({log}\)|^{log}$")
    return re.sub(pattern, replacement, text, flags=re.IGNORECASE)


def render_pipeline(args: argparse.Namespace) -> Dict[str, Any]:
    rules = load_rules()
    thresholds = rules["thresholds"]
    palette = rules["palette_okabe_ito"]
    preset_name = args.preset if args.preset in rules["journal_presets"] else "one_half_column"
    preset = rules["journal_presets"][preset_name]

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    case_meta = load_case_json(Path(args.case_json)) if args.case_json else {}
    case_id = args.case_id or case_meta.get("case_id") or Path(args.source).stem

    loaded = load_source_readonly(
        Path(args.source),
        source_type=args.source_type,
        table=args.table,
        query=args.query,
    )
    profile = profile_dataset(loaded)

    anomalies: List[Dict[str, Any]] = []
    uncertainty: List[str] = []
    change_records: List[Dict[str, Any]] = []

    for w in loaded["loader_warnings"]:
        anomalies.append({"code": "loader_warning", "severity": "warning", "message": w})

    cols = loaded["columns"]
    x_col = args.x
    group_col = args.group
    num_col = args.numerator
    den_col = args.denominator
    proportion_mode = bool(num_col and den_col)
    rate_scale = float(args.rate_scale)

    if (num_col and not den_col) or (den_col and not num_col):
        raise ValueError("Both --numerator and --denominator must be provided together for proportion/rate mode.")

    if proportion_mode:
        if num_col not in cols:
            raise ValueError(f"Column --numerator '{num_col}' not found in source columns: {cols}")
        if den_col not in cols:
            raise ValueError(f"Column --denominator '{den_col}' not found in source columns: {cols}")
        y_col = args.y or f"{num_col}_per_{den_col}"
    else:
        if not args.y:
            raise ValueError("--y is required unless --numerator and --denominator are both specified.")
        y_col = args.y
        if y_col not in cols:
            raise ValueError(f"Column --y '{y_col}' not found in source columns: {cols}")

    if x_col and x_col not in cols:
        raise ValueError(f"Column --x '{x_col}' not found in source columns: {cols}")
    if group_col and group_col not in cols:
        raise ValueError(f"Column --group '{group_col}' not found in source columns: {cols}")

    # Resolve explicit contract settings (CLI overrides case.json; never guessed!)
    deduplicate_policy = args.deduplicate
    if deduplicate_policy == "auto":
        cp = str(case_meta.get("duplicate_policy", "")).strip().lower()
        deduplicate_policy = cp if cp in {"exact", "keep"} else "keep"

    explicit_canonical_unit = (
        args.canonical_unit.strip()
        if (args.canonical_unit and args.canonical_unit.strip())
        else (
            str(case_meta["canonical_unit"]).strip()
            if case_meta.get("canonical_unit") and str(case_meta["canonical_unit"]).strip()
            else (
                str(case_meta["target_unit"]).strip()
                if case_meta.get("target_unit") and str(case_meta["target_unit"]).strip()
                else None
            )
        )
    )
    unit_col = args.unit_col
    if unit_col is None and not proportion_mode:
        cm_ucol = case_meta.get("unit_col") or case_meta.get("unit_column")
        if isinstance(cm_ucol, str) and cm_ucol.strip() in cols:
            unit_col = cm_ucol.strip()
        else:
            for cand in ("unit", "units", "raw_unit"):
                if cand in cols and cand not in {y_col, x_col, group_col}:
                    unit_col = cand
                    break
    if unit_col and unit_col not in cols:
        raise ValueError(f"Column --unit-col '{unit_col}' not found in source columns: {cols}")

    allowed_units_raw: Optional[List[str]] = None
    if args.allowed_units:
        allowed_units_raw = [u.strip() for u in args.allowed_units.split(",") if u.strip()]
    elif isinstance(case_meta.get("allowed_units"), list):
        allowed_units_raw = [str(u).strip() for u in case_meta["allowed_units"] if str(u).strip()]
    allowed_units_canon = {canonicalize_unit_token(u) for u in allowed_units_raw} if allowed_units_raw else None

    if args.allow_negative == "auto":
        if isinstance(case_meta.get("allow_negative"), bool):
            allow_negative = bool(case_meta["allow_negative"])
            allow_negative_src = "case_json.allow_negative"
        else:
            allow_negative = True
            allow_negative_src = "default_allow"
    else:
        allow_negative = args.allow_negative == "true"
        allow_negative_src = "cli_explicit"

    # Resolve target/canonical unit contract & detect per-row unit mixing without silent guessing
    canonical_unit: Optional[str] = explicit_canonical_unit
    unit_conversion_active = False
    if proportion_mode:
        if args.y_unit:
            y_unit, y_unit_src = args.y_unit.strip(), "cli_explicit"
        elif math.isclose(rate_scale, 100.0):
            y_unit, y_unit_src = "%", "proportion_rate_scale_100"
        else:
            y_unit, y_unit_src = "proportion", "proportion_rate_scale_1"
    else:
        resolved_y_unit, resolved_y_unit_src = resolve_unit(args.y_unit, y_col, case_meta)
        declared_unit = explicit_canonical_unit or resolved_y_unit
        declared_src = "explicit_unit_conversion" if explicit_canonical_unit else resolved_y_unit_src
        if unit_col:
            observed_canon_to_raw: Dict[str, str] = {}
            for r_obs in loaded["rows"]:
                y_st_obs, _ = classify_numeric(r_obs["data"].get(y_col))
                if y_st_obs != "ok":
                    continue
                u_st_obs, u_str_obs = classify_categorical(r_obs["data"].get(unit_col))
                if u_st_obs == "ok" and u_str_obs:
                    cu_obs = canonicalize_unit_token(u_str_obs)
                    if cu_obs and cu_obs not in observed_canon_to_raw:
                        observed_canon_to_raw[cu_obs] = u_str_obs
            if declared_unit is not None:
                canonical_unit = declared_unit
                unit_conversion_active = True
                y_unit, y_unit_src = canonical_unit, declared_src
            elif len(observed_canon_to_raw) > 1:
                mixed_units_list = sorted(observed_canon_to_raw.values())
                raise ValueError(
                    f"Mixed units detected in column '{unit_col}' ({mixed_units_list}) without an explicit target/canonical "
                    "unit contract (--canonical-unit, --y-unit, case.json, or column header); refusing silent mixed-unit aggregation."
                )
            elif len(observed_canon_to_raw) == 1:
                sole_unit = next(iter(observed_canon_to_raw.values()))
                canonical_unit = sole_unit
                unit_conversion_active = True
                y_unit, y_unit_src = sole_unit, f"unit_column_uniform:{unit_col}"
            else:
                y_unit, y_unit_src = None, "missing"
        else:
            if explicit_canonical_unit:
                y_unit, y_unit_src = explicit_canonical_unit, "explicit_unit_conversion"
            else:
                y_unit, y_unit_src = resolved_y_unit, resolved_y_unit_src

    x_unit, x_unit_src = resolve_unit(args.x_unit, x_col, case_meta) if x_col else (None, "not_applicable")

    if y_unit is None:
        anomalies.append({
            "code": "missing_unit",
            "field": y_col,
            "severity": "warning",
            "message": f"Unit for numeric target '{y_col}' is not specified in CLI flags, case metadata, or column header; displayed as '[unit unspecified]' without fabrication.",
        })
        uncertainty.append(f"Unit for '{y_col}' is unspecified in provided materials and was not invented.")

    # Duplicate identification (exact full-row duplicates)
    raw_rows = loaded["rows"]
    dup_drop_map: Dict[int, int] = {}  # dropped_row_id -> first_row_id
    if profile["exact_duplicate_extra_rows"] > 0:
        anomalies.append({
            "code": "exact_duplicate_rows",
            "severity": "warning",
            "duplicate_extra_count": profile["exact_duplicate_extra_rows"],
            "duplicate_row_groups": profile["exact_duplicate_groups"],
            "handling": deduplicate_policy,
            "message": (
                f"Detected {profile['exact_duplicate_extra_rows']} exact duplicate row(s) across "
                f"{len(profile['exact_duplicate_groups'])} duplicate group(s). Handling policy: '{deduplicate_policy}'."
            ),
        })
        if deduplicate_policy == "exact":
            for grp in profile["exact_duplicate_groups"]:
                first_id = grp[0]
                for rid in grp[1:]:
                    dup_drop_map[rid] = first_id
            change_records.append({
                "action": "deduplicate_exact",
                "dropped_row_ids": sorted(dup_drop_map.keys()),
                "kept_row_count": len(raw_rows) - len(dup_drop_map),
                "reason": "Explicit exact duplicate policy (kept first occurrence, excluded subsequent duplicates)",
            })

    # Chart type selection
    x_profile = profile["column_profiles"].get(x_col, {}) if x_col else {}
    x_inferred = x_profile.get("inferred_type", "none")
    chart_type = args.chart_type.lower()
    intent = (args.intent or "").lower().strip()

    if proportion_mode and chart_type == "auto":
        chart_type = "grouped_comparison"
    elif chart_type == "auto":
        if intent in {"trend", "time_series", "series", "trajectory", "kinetics"}:
            chart_type = "trend"
        elif intent in {"correlation", "relationship", "scatter", "bivariate"}:
            chart_type = "scatter"
        elif intent in {"histogram", "frequency", "univariate_distribution"}:
            chart_type = "histogram"
        elif intent in {"distribution", "spread", "boxplot", "group_distribution"}:
            chart_type = "boxplot" if (x_col or group_col) else "histogram"
        elif intent in {"dot_interval", "comparison_nonzero", "interval_comparison"}:
            chart_type = "dot_interval"
        elif intent in {"comparison", "compare", "group_comparison", "grouped_comparison", "proportion", "rate"}:
            chart_type = "grouped_comparison"
        else:
            if not x_col:
                chart_type = "histogram"
            elif x_inferred == "datetime":
                chart_type = "trend"
            elif x_inferred == "numeric":
                chart_type = "scatter"
            else:
                chart_type = "grouped_comparison"

    if chart_type == "trend" and x_inferred == "categorical":
        anomalies.append({
            "code": "chart_type_adjusted_categorical_x",
            "severity": "warning",
            "requested_chart_type": "trend",
            "selected_chart_type": "grouped_comparison",
            "message": f"Requested 'trend' plot but x column '{x_col}' is unordered categorical; switched to 'grouped_comparison' to avoid implying false continuity.",
        })
        change_records.append({
            "action": "chart_type_guardrail",
            "from": "trend",
            "to": "grouped_comparison",
            "reason": f"x column '{x_col}' is categorical",
        })
        chart_type = "grouped_comparison"

    if chart_type in {"trend", "scatter"} and x_col and x_inferred == "numeric" and x_unit is None:
        anomalies.append({
            "code": "missing_unit",
            "field": x_col,
            "severity": "warning",
            "message": f"Unit for numeric x-axis '{x_col}' is unspecified; displayed as '[unit unspecified]' without fabrication.",
        })
        uncertainty.append(f"Unit for '{x_col}' is unspecified in provided materials and was not invented.")

    # Error bar semantics check (never guess unspecified semantics!)
    req_err = args.error_bar
    if req_err == "auto_contract":
        req_err = str(case_meta.get("error_bar_semantics", "none")).strip().lower()
    else:
        req_err = (req_err or "none").strip().lower()

    effective_error_bar = "none"
    if req_err in thresholds["allowed_error_bars"]:
        effective_error_bar = req_err
    elif req_err in thresholds["ambiguous_error_bar_tokens"]:
        effective_error_bar = "none"
        anomalies.append({
            "code": "ambiguous_error_bar_semantics",
            "severity": "error",
            "requested_value": args.error_bar,
            "message": (
                f"Error bar semantics '{args.error_bar}' is ambiguous/unspecified (SD vs SE vs 95% CI vs IQR). "
                "Per scientific integrity rules, unlabeled error bars were NOT drawn."
            ),
        })
        uncertainty.append(
            "Error bars were requested with ambiguous/unspecified semantics and therefore omitted rather than silently guessing SD/SE/CI."
        )
    else:
        effective_error_bar = "none"
        anomalies.append({
            "code": "ambiguous_error_bar_semantics",
            "severity": "error",
            "requested_value": args.error_bar,
            "message": (
                f"Unrecognized error bar type '{args.error_bar}'. Allowed explicit values: {thresholds['allowed_error_bars']}. "
                "Error bars were omitted."
            ),
        })
        uncertainty.append(f"Unrecognized error bar specification '{args.error_bar}' was omitted.")

    if args.request_significance:
        anomalies.append({
            "code": "significance_rejected_no_verified_test",
            "severity": "error",
            "message": (
                "Significance markers/stars were requested, but this visualization pipeline strictly forbids "
                "fabricating unverified significance annotations (*, **, p-values). No significance markers were added."
            ),
        })
        uncertainty.append(
            "No significance markers were added because unverified/fabricated statistical test annotations are forbidden."
        )

    # Row-by-row audit (every single source row receives an explicit audit record!)
    is_x_numeric = chart_type in {"trend", "scatter"} and x_inferred != "datetime"
    is_x_date = chart_type == "trend" and x_inferred == "datetime"
    need_x = chart_type != "histogram" and x_col is not None

    valid_records: List[Dict[str, Any]] = []
    audit_rows: List[Dict[str, Any]] = []
    invalid_row_log: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    converted_rows_log: List[Dict[str, Any]] = []

    for r in raw_rows:
        rid = r["_source_row_id"]
        d = r["data"]
        raw_x = d.get(x_col) if x_col else None
        raw_g = d.get(group_col) if group_col else None
        raw_y = d.get(y_col) if not proportion_mode else f"{d.get(num_col)}/{d.get(den_col)}"
        raw_u = d.get(unit_col) if unit_col else (y_unit or "")

        audit_entry: Dict[str, Any] = {
            "source_row_id": rid,
            "x_raw": "" if raw_x is None else str(raw_x),
            "group_raw": "" if raw_g is None else str(raw_g),
            "y_raw": "" if raw_y is None else str(raw_y),
            "unit_raw": "" if raw_u is None else str(raw_u),
            "audit_status": "included",
            "conversion_factor": 1.0,
            "normalized_value": None,
            "canonical_unit": y_unit or "",
            "reason": "",
        }
        if proportion_mode:
            audit_entry["numerator_raw"] = d.get(num_col)
            audit_entry["denominator_raw"] = d.get(den_col)

        # 1. Duplicate exclusion (if exact policy active)
        if rid in dup_drop_map:
            audit_entry["audit_status"] = "excluded_duplicate"
            audit_entry["reason"] = f"Exact duplicate of row {dup_drop_map[rid]}; kept first occurrence, excluded subsequent"
            audit_rows.append(audit_entry)
            continue

        # 2. Target numeric / proportion validation
        num_val: Optional[float] = None
        den_val: Optional[float] = None
        y_val: Optional[float] = None

        if proportion_mode:
            ns, nv = classify_numeric(d.get(num_col))
            ds, dv = classify_numeric(d.get(den_col))
            if ns != "ok":
                audit_entry["audit_status"] = f"excluded_numerator_{ns}"
                audit_entry["reason"] = f"Invalid numerator ({ns}): {d.get(num_col)!r}"
                invalid_row_log[f"numerator_{ns}"].append({"row_id": rid, "raw": d.get(num_col)})
                audit_rows.append(audit_entry)
                continue
            if ds != "ok":
                audit_entry["audit_status"] = f"excluded_denominator_{ds}"
                audit_entry["reason"] = f"Invalid denominator ({ds}): {d.get(den_col)!r}"
                invalid_row_log[f"denominator_{ds}"].append({"row_id": rid, "raw": d.get(den_col)})
                audit_rows.append(audit_entry)
                continue
            assert nv is not None and dv is not None
            if dv <= 0:
                audit_entry["audit_status"] = "excluded_non_positive_denominator"
                audit_entry["reason"] = f"Denominator must be > 0, got {dv}"
                invalid_row_log["non_positive_denominator"].append({"row_id": rid, "raw": dv})
                audit_rows.append(audit_entry)
                continue
            if nv < 0 or nv > dv:
                audit_entry["audit_status"] = "excluded_invalid_proportion"
                audit_entry["reason"] = f"Numerator {nv} outside [0, denominator={dv}]"
                invalid_row_log["invalid_proportion"].append({"row_id": rid, "raw": f"{nv}/{dv}"})
                audit_rows.append(audit_entry)
                continue
            num_val, den_val = float(nv), float(dv)
            y_val = rate_scale * num_val / den_val
            audit_entry["normalized_value"] = y_val
            audit_entry["reason"] = f"Valid proportion {format_count_num(num_val)}/{format_count_num(den_val)}"
        else:
            y_st, y_raw_num = classify_numeric(d.get(y_col))
            if y_st != "ok" or y_raw_num is None:
                is_nd = str(d.get(y_col) or "").strip().lower() in NON_DETECT_TOKENS
                audit_entry["audit_status"] = f"excluded_{y_st}"
                audit_entry["reason"] = (
                    f"Non-detect token {d.get(y_col)!r} treated as missing (zero_filled=false, imputed=false)"
                    if is_nd
                    else f"Target '{y_col}' is {y_st} ({d.get(y_col)!r})"
                )
                invalid_row_log[f"y_{y_st}"].append({"row_id": rid, "raw": d.get(y_col)})
                audit_rows.append(audit_entry)
                continue

            y_val = float(y_raw_num)

            # 3. Explicit-contract unit conversion
            if unit_conversion_active and unit_col and canonical_unit:
                u_st, u_str = classify_categorical(d.get(unit_col))
                if u_st != "ok" or not u_str:
                    audit_entry["audit_status"] = "excluded_missing_unit"
                    audit_entry["reason"] = f"Missing unit in column '{unit_col}'"
                    invalid_row_log["missing_row_unit"].append({"row_id": rid, "raw": d.get(unit_col)})
                    audit_rows.append(audit_entry)
                    continue
                if allowed_units_canon is not None and canonicalize_unit_token(u_str) not in allowed_units_canon:
                    audit_entry["audit_status"] = "excluded_disallowed_unit"
                    audit_entry["reason"] = f"Unit '{u_str}' not in allowed_units {allowed_units_raw}"
                    invalid_row_log["disallowed_unit"].append({"row_id": rid, "raw": u_str})
                    audit_rows.append(audit_entry)
                    continue
                factor, dim_name, err_msg = lookup_unit_conversion(u_str, canonical_unit, rules)
                if factor is None:
                    audit_entry["audit_status"] = "excluded_incompatible_unit"
                    audit_entry["reason"] = err_msg or f"Incompatible unit '{u_str}'"
                    invalid_row_log["incompatible_unit"].append({"row_id": rid, "raw": u_str})
                    audit_rows.append(audit_entry)
                    continue
                y_conv = y_val * factor
                audit_entry["conversion_factor"] = factor
                if not math.isclose(factor, 1.0, rel_tol=1e-12):
                    converted_rows_log.append({
                        "row_id": rid,
                        "raw_value": y_val,
                        "raw_unit": u_str,
                        "factor": factor,
                        "normalized_value": y_conv,
                        "canonical_unit": canonical_unit,
                        "dimension": dim_name,
                    })
                    audit_entry["reason"] = f"Converted {y_val:g} {u_str} * {factor:g} -> {y_conv:g} {canonical_unit}"
                else:
                    audit_entry["reason"] = f"Valid in canonical unit {canonical_unit}"
                y_val = y_conv

            # 4. Explicit non-negative contract check (ONLY when allow_negative == False)
            if not allow_negative and y_val < 0.0:
                audit_entry["audit_status"] = "excluded_negative"
                audit_entry["normalized_value"] = None
                audit_entry["reason"] = f"Negative value ({y_val:g}) disallowed by explicit contract ({allow_negative_src}=false); excluded without clipping to 0"
                invalid_row_log["y_negative"].append({"row_id": rid, "raw": d.get(y_col), "normalized": y_val})
                audit_rows.append(audit_entry)
                continue

            audit_entry["normalized_value"] = y_val
            if not audit_entry["reason"]:
                audit_entry["reason"] = "Valid observation"

        # 5. X & group validation
        x_val: Any = None
        x_label: Optional[str] = None
        if need_x and x_col is not None:
            if is_x_date:
                parsed = parse_date_value(d.get(x_col))
                if parsed is None:
                    st_c, _ = classify_categorical(d.get(x_col))
                    bucket = "x_missing" if st_c == "missing" else ("x_nan" if st_c == "nan" else "x_invalid")
                    audit_entry["audit_status"] = f"excluded_{bucket}"
                    audit_entry["normalized_value"] = None
                    audit_entry["reason"] = f"Invalid date x ({d.get(x_col)!r})"
                    invalid_row_log[bucket].append({"row_id": rid, "raw": d.get(x_col)})
                    audit_rows.append(audit_entry)
                    continue
                x_val, x_label = parsed
            elif is_x_numeric:
                x_st, xv = classify_numeric(d.get(x_col))
                if x_st != "ok" or xv is None:
                    audit_entry["audit_status"] = f"excluded_x_{x_st}"
                    audit_entry["normalized_value"] = None
                    audit_entry["reason"] = f"Invalid numeric x ({x_st}: {d.get(x_col)!r})"
                    invalid_row_log[f"x_{x_st}"].append({"row_id": rid, "raw": d.get(x_col)})
                    audit_rows.append(audit_entry)
                    continue
                x_val = xv
            else:
                x_st, xs = classify_categorical(d.get(x_col))
                if x_st != "ok" or xs is None:
                    bucket = "x_missing" if x_st == "missing" else "x_nan"
                    audit_entry["audit_status"] = f"excluded_{bucket}"
                    audit_entry["normalized_value"] = None
                    audit_entry["reason"] = f"Missing/NaN category x ({d.get(x_col)!r})"
                    invalid_row_log[bucket].append({"row_id": rid, "raw": d.get(x_col)})
                    audit_rows.append(audit_entry)
                    continue
                x_val = xs

        g_val = "All"
        if group_col:
            g_st, gs = classify_categorical(d.get(group_col))
            if g_st != "ok" or gs is None:
                audit_entry["audit_status"] = "excluded_group_missing"
                audit_entry["normalized_value"] = None
                audit_entry["reason"] = f"Missing group value ({d.get(group_col)!r})"
                invalid_row_log["group_missing"].append({"row_id": rid, "raw": d.get(group_col)})
                audit_rows.append(audit_entry)
                continue
            g_val = gs

        audit_rows.append(audit_entry)
        valid_records.append({
            "row_id": rid,
            "x": x_val,
            "x_label": x_label,
            "y": float(y_val),
            "group": g_val,
            "numerator": num_val,
            "denominator": den_val,
            "conversion_factor": audit_entry["conversion_factor"],
        })

    if converted_rows_log:
        change_records.append({
            "action": "unit_conversion",
            "canonical_unit": canonical_unit,
            "converted_count": len(converted_rows_log),
            "conversions": converted_rows_log,
        })

    total_excluded = sum(1 for a in audit_rows if a["audit_status"] != "included")
    for k, items in invalid_row_log.items():
        if items:
            anomalies.append({
                "code": f"excluded_{k}",
                "severity": "warning",
                "count": len(items),
                "row_ids": [it["row_id"] for it in items],
                "samples": items[:10],
                "message": f"Excluded {len(items)} row(s) due to {k} (row IDs: {compress_row_ids([it['row_id'] for it in items])}).",
            })
            change_records.append({
                "action": f"exclude_{k}",
                "row_ids": [it["row_id"] for it in items],
                "count": len(items),
            })

    if not valid_records:
        raise ValueError("No valid plottable rows remain after auditing missing/NaN/Inf/invalid/domain rules.")

    # Log10 scale validation
    y_scale = args.y_scale.lower()
    x_scale = args.x_scale.lower()
    if y_scale == "log10":
        non_pos = [rec["row_id"] for rec in valid_records if rec["y"] <= 0]
        if non_pos:
            anomalies.append({
                "code": "log_scale_non_positive_values",
                "axis": "y",
                "severity": "error",
                "count": len(non_pos),
                "row_ids": non_pos,
                "message": (
                    f"Requested log10 y-scale, but {len(non_pos)} valid row(s) have y <= 0 "
                    f"(row IDs: {compress_row_ids(non_pos)}). Fell back to linear y-scale to avoid silently dropping data."
                ),
            })
            uncertainty.append("Requested log10 y-scale was reverted to linear because non-positive values exist.")
            change_records.append({
                "action": "y_scale_fallback_linear",
                "reason": f"{len(non_pos)} rows with y <= 0",
                "row_ids": non_pos,
            })
            y_scale = "linear"

    if x_scale == "log10" and is_x_numeric:
        non_pos_x = [rec["row_id"] for rec in valid_records if rec["x"] <= 0]
        if non_pos_x:
            anomalies.append({
                "code": "log_scale_non_positive_values",
                "axis": "x",
                "severity": "error",
                "count": len(non_pos_x),
                "row_ids": non_pos_x,
                "message": (
                    f"Requested log10 x-scale, but {len(non_pos_x)} valid row(s) have x <= 0 "
                    f"(row IDs: {compress_row_ids(non_pos_x)}). Fell back to linear x-scale."
                ),
            })
            uncertainty.append("Requested log10 x-scale was reverted to linear because non-positive values exist.")
            x_scale = "linear"

    def ordered_unique(seq: Sequence[Any]) -> List[Any]:
        seen = set()
        out = []
        for item in seq:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    x_categories: List[str] = []
    if chart_type in {"grouped_comparison", "dot_interval", "boxplot"}:
        if x_col:
            x_categories = ordered_unique([str(rec["x"]) for rec in valid_records])
        elif group_col:
            x_categories = ordered_unique([str(rec["group"]) for rec in valid_records])
            for rec in valid_records:
                rec["x"] = rec["group"]
        else:
            x_categories = ["All"]
            for rec in valid_records:
                rec["x"] = "All"

    groups = ordered_unique([str(rec["group"]) for rec in valid_records])
    has_subgroups = bool(group_col and group_col != x_col and len(groups) > 1)

    # Pooled denominator-weighted activation (in proportion mode)
    pooled_active = False
    if proportion_mode:
        if args.pooled_mode == "on":
            pooled_active = True
        elif args.pooled_mode == "auto" and len(x_categories) >= 2:
            pooled_active = True

    # Stratum pairing check in proportion mode
    if proportion_mode and has_subgroups:
        strata_by_group = {g: {str(r["x"]) for r in valid_records if str(r["group"]) == g} for g in groups}
        all_strata_set = set(x_categories)
        for g, sset in strata_by_group.items():
            missing_s = sorted(all_strata_set - sset)
            if missing_s:
                anomalies.append({
                    "code": "unpaired_stratum",
                    "severity": "warning",
                    "group": g,
                    "missing_strata": missing_s,
                    "message": f"Group '{g}' is missing stratum/strata {missing_s}; check pairing before comparing strata.",
                })

    # Category cardinality warning
    max_cats = int(thresholds["max_categories_direct"])
    if len(x_categories) > max_cats:
        anomalies.append({
            "code": "high_category_cardinality",
            "field": x_col or group_col,
            "severity": "warning",
            "category_count": len(x_categories),
            "threshold": max_cats,
            "message": (
                f"Detected {len(x_categories)} categories on '{x_col or group_col}', exceeding the direct-encoding "
                f"readability threshold ({max_cats}). Consider faceting or top-k grouping for publication clarity."
            ),
        })
        uncertainty.append(
            f"High category cardinality ({len(x_categories)} > {max_cats}) may crowd single-column labels."
        )
    if len(groups) > max_cats:
        anomalies.append({
            "code": "high_group_cardinality",
            "field": group_col,
            "severity": "warning",
            "group_count": len(groups),
            "threshold": max_cats,
            "message": f"Detected {len(groups)} series groups on '{group_col}', exceeding Okabe-Ito 8-color direct encoding limit.",
        })

    # Physical canvas & journal dimensions (respect figure_spec / explicit CLI without silent widening!)
    fig_spec = case_meta.get("figure_spec") if isinstance(case_meta.get("figure_spec"), dict) else {}
    fixed_width = args.width_mm is not None or fig_spec.get("width_mm") is not None
    fixed_height = args.height_mm is not None or fig_spec.get("height_mm") is not None

    width_mm = float(args.width_mm) if args.width_mm is not None else float(fig_spec.get("width_mm", preset["width_mm"]))
    height_mm = float(args.height_mm) if args.height_mm is not None else float(fig_spec.get("height_mm", preset["height_mm"]))
    if len(x_categories) > max_cats and not fixed_width:
        width_mm = max(width_mm, min(183.0, width_mm + (len(x_categories) - max_cats) * 8.0))
    if proportion_mode and pooled_active and not fixed_width:
        width_mm = max(width_mm, 145.0)
        if not fixed_height:
            height_mm = max(height_mm, 90.0)

    W = width_mm * MM_TO_PT
    H = height_mm * MM_TO_PT

    # Pre-check orientation & layout for categorical comparison / dot_interval
    tick_pt = float(preset["tick_label_pt"])
    title_pt = float(preset["title_pt"])
    axis_title_pt = float(preset["axis_title_pt"])
    legend_pt = float(preset["legend_pt"])
    stroke_axis = float(preset["stroke_axis_pt"])
    stroke_data = float(preset["stroke_data_pt"])
    marker_r = float(preset["marker_r_pt"])

    # Compact canvas font tuning (e.g., 85x60 mm single-column)
    compact_canvas = width_mm <= 95.0 or height_mm <= 66.0
    if compact_canvas:
        title_pt = min(title_pt, 7.6)
        axis_title_pt = min(axis_title_pt, 7.0)
        tick_pt = min(tick_pt, 6.5)
        legend_pt = min(legend_pt, 6.4)
        marker_r = min(marker_r, 2.2)

    orientation = args.orientation.lower()
    if chart_type not in {"grouped_comparison", "dot_interval"} or proportion_mode:
        effective_orientation = "vertical"
    elif orientation in {"vertical", "horizontal"}:
        effective_orientation = orientation
    else:
        # Auto-detect whether vertical labels would clip/crowd
        est_slot = max(20.0, (W - 66.0) / max(1, len(x_categories)))
        max_lbl_w = max((est_text_width_pt(c, tick_pt) for c in x_categories), default=0.0)
        has_neg_y = any(r["y"] < 0 for r in valid_records)
        if max_lbl_w > est_slot * 1.45 or (len(x_categories) >= 5 and max_lbl_w > 58.0 and height_mm <= 75.0):
            effective_orientation = "horizontal"
            # When horizontal + negative values or tight multi-series error bars, dot_interval is far clearer than overlapping bars
            if chart_type == "grouped_comparison" and (has_neg_y or (has_subgroups and effective_error_bar != "none" and compact_canvas)):
                chart_type = "dot_interval"
                change_records.append({
                    "action": "auto_layout_horizontal_dot_interval",
                    "reason": (
                        f"Long category labels (max est {max_lbl_w:.1f}pt vs slot {est_slot:.1f}pt) on {width_mm:.0f}x{height_mm:.0f}mm canvas"
                        + (" with negative values" if has_neg_y else "")
                        + "; switched to horizontal dot-interval layout for zero-clipping readability."
                    ),
                })
        else:
            effective_orientation = "vertical"

    # Build statistics, data structures, and bounds
    evidence_elements: List[Dict[str, Any]] = []
    stats_summary: Dict[str, Any] = {}
    svg_data_layers: List[str] = []

    all_y_for_bounds: List[float] = []
    all_x_for_bounds: List[float] = []

    grouped_cells: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    prop_cells: Dict[Tuple[str, str], Dict[str, Any]] = {}
    pooled_stats_by_group: Dict[str, Dict[str, Any]] = {}
    hist_bins: List[Dict[str, Any]] = []
    trend_series: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    ols_result: Optional[Dict[str, Any]] = None

    display_categories = list(x_categories)
    if proportion_mode and pooled_active:
        display_categories.append("Pooled (weighted)")

    if proportion_mode:
        for rec in valid_records:
            gkey = str(rec["group"]) if has_subgroups else str(rec["x"])
            grouped_cells[(str(rec["x"]), gkey)].append(rec)

        for xc in x_categories:
            sub_keys = groups if has_subgroups else [xc]
            for gk in sub_keys:
                cell_recs = grouped_cells.get((xc, gk), [])
                if not cell_recs:
                    continue
                num_sum = sum(float(r["numerator"]) for r in cell_recs)
                den_sum = sum(float(r["denominator"]) for r in cell_recs)
                rate = rate_scale * num_sum / den_sum
                rids = [r["row_id"] for r in cell_recs]
                entry = {
                    "stratum": xc,
                    "group": gk,
                    "numerator": num_sum,
                    "denominator": den_sum,
                    "n": int(round(den_sum)) if abs(den_sum - round(den_sum)) < 1e-9 else den_sum,
                    "row_count": len(cell_recs),
                    "rate": rate,
                    "percent": rate if math.isclose(rate_scale, 100.0) else rate * 100.0,
                    "source_rows": rids,
                }
                prop_cells[(xc, gk)] = entry
                key_label = f"{xc} | {gk}" if has_subgroups else xc
                stats_summary[key_label] = entry
                all_y_for_bounds.append(rate)

        if pooled_active:
            pooled_cat = "Pooled (weighted)"
            sub_keys = groups if has_subgroups else ["All"]
            for gk in sub_keys:
                grecs = [r for r in valid_records if (str(r["group"]) == gk if has_subgroups else True)]
                if not grecs:
                    continue
                num_sum = sum(float(r["numerator"]) for r in grecs)
                den_sum = sum(float(r["denominator"]) for r in grecs)
                rate = rate_scale * num_sum / den_sum
                rids = [r["row_id"] for r in grecs]
                stratum_rates = [prop_cells[(xc, gk)]["rate"] for xc in x_categories if (xc, gk) in prop_cells]
                unweighted_ref = statistics.mean(stratum_rates) if stratum_rates else rate
                entry = {
                    "stratum": pooled_cat,
                    "group": gk,
                    "weighting": "denominator_weighted",
                    "numerator": num_sum,
                    "denominator": den_sum,
                    "n": int(round(den_sum)) if abs(den_sum - round(den_sum)) < 1e-9 else den_sum,
                    "row_count": len(grecs),
                    "rate": rate,
                    "percent": rate if math.isclose(rate_scale, 100.0) else rate * 100.0,
                    "unweighted_stratum_mean_not_used": unweighted_ref,
                    "source_rows": rids,
                }
                prop_cells[(pooled_cat, gk)] = entry
                pooled_stats_by_group[gk] = entry
                all_y_for_bounds.append(rate)
            stats_summary["pooled"] = pooled_stats_by_group

    elif chart_type in {"grouped_comparison", "dot_interval", "boxplot"}:
        for rec in valid_records:
            gkey = str(rec["group"]) if has_subgroups else str(rec["x"])
            grouped_cells[(str(rec["x"]), gkey)].append(rec)

        for xc in x_categories:
            sub_keys = groups if has_subgroups else [xc]
            for gk in sub_keys:
                cell_recs = grouped_cells.get((xc, gk), [])
                if not cell_recs:
                    continue
                vals = [r["y"] for r in cell_recs]
                st = compute_group_stats(vals, effective_error_bar)
                if st["n"] < int(thresholds["min_n_for_dispersion"]):
                    anomalies.append({
                        "code": "small_sample_size",
                        "severity": "warning",
                        "category": xc,
                        "group": gk,
                        "n": st["n"],
                        "message": f"Small sample size n={st['n']} in ({xc}, {gk}); dispersion/error-bar estimates should be interpreted with caution.",
                    })
                key_label = f"{xc} | {gk}" if has_subgroups else xc
                stats_summary[key_label] = {
                    **st,
                    "values": vals,
                    "source_rows": [r["row_id"] for r in cell_recs],
                }
                all_y_for_bounds.extend(vals)
                if st["err_low"] is not None:
                    all_y_for_bounds.append(st["err_low"])
                if st["err_high"] is not None:
                    all_y_for_bounds.append(st["err_high"])

        if chart_type == "grouped_comparison" and all_y_for_bounds:
            ymin_obs, ymax_obs = min(all_y_for_bounds), max(all_y_for_bounds)
            if ymin_obs > 0 and ymax_obs > 0 and ymin_obs > 0.75 * ymax_obs:
                uncertainty.append(
                    "All observed values are far above zero (min > 75% of max); bar chart retained true zero baseline "
                    "to avoid length distortion, though a dot-interval plot may offer finer resolution."
                )

    elif chart_type == "histogram":
        vals = [r["y"] for r in valid_records]
        n_total = len(vals)
        vmin, vmax = min(vals), max(vals)
        if math.isclose(vmin, vmax):
            bin_w, n_bins, b_start = 1.0, 1, vmin - 0.5
        else:
            q1 = quantile_linear(sorted(vals), 0.25)
            q3 = quantile_linear(sorted(vals), 0.75)
            iqr = q3 - q1
            if iqr > 0 and n_total >= 4:
                fd_w = 2.0 * iqr / (n_total ** (1.0 / 3.0))
                n_bins = max(5, min(20, int(math.ceil((vmax - vmin) / max(fd_w, 1e-9)))))
            else:
                n_bins = max(5, min(15, int(math.ceil(math.log2(n_total) + 1))))
            bin_w = nice_number((vmax - vmin) / n_bins, round_val=True)
            b_start = math.floor(vmin / bin_w) * bin_w
            n_bins = max(1, int(math.ceil((vmax - b_start) / bin_w)))
            if b_start + n_bins * bin_w <= vmax:
                n_bins += 1
        for bi in range(n_bins):
            lo = b_start + bi * bin_w
            hi = lo + bin_w
            members = [r for r in valid_records if (lo <= r["y"] <= hi + 1e-12 if bi == n_bins - 1 else lo <= r["y"] < hi)]
            hist_bins.append({
                "bin_index": bi,
                "x_low": lo,
                "x_high": hi,
                "count": len(members),
                "source_rows": [m["row_id"] for m in members],
            })
        all_x_for_bounds = [hist_bins[0]["x_low"], hist_bins[-1]["x_high"]]
        all_y_for_bounds = [0.0] + [float(b["count"]) for b in hist_bins]
        stats_summary["histogram"] = {
            "n": n_total, "bin_width": bin_w, "num_bins": len(hist_bins),
            "min": vmin, "max": vmax, "mean": statistics.mean(vals), "median": statistics.median(vals),
            "bins": hist_bins,
        }

    elif chart_type == "trend":
        for rec in valid_records:
            trend_series[str(rec["group"])].append(rec)
        for gname, grecs in trend_series.items():
            by_x: Dict[float, List[Dict[str, Any]]] = defaultdict(list)
            for rec in grecs:
                by_x[float(rec["x"])].append(rec)
            series_pts = []
            for xv in sorted(by_x.keys()):
                cell = by_x[xv]
                vals = [c["y"] for c in cell]
                st = compute_group_stats(vals, effective_error_bar)
                all_x_for_bounds.append(xv)
                all_y_for_bounds.extend(vals)
                if len(cell) > 1:
                    if st["err_low"] is not None:
                        all_y_for_bounds.append(st["err_low"])
                    if st["err_high"] is not None:
                        all_y_for_bounds.append(st["err_high"])
                series_pts.append({
                    "x": xv,
                    "x_label": cell[0]["x_label"],
                    "y_center": st["err_center"] if effective_error_bar == "iqr" else st["mean"],
                    "stats": st,
                    "records": cell,
                })
            stats_summary[gname] = {
                "n_points": len(series_pts), "n_rows": len(grecs),
                "x_min": min(p["x"] for p in series_pts), "x_max": max(p["x"] for p in series_pts),
                "y_min": min(r["y"] for r in grecs), "y_max": max(r["y"] for r in grecs),
                "source_rows": [r["row_id"] for r in grecs],
            }
            trend_series[gname] = series_pts

    elif chart_type == "scatter":
        for rec in valid_records:
            all_x_for_bounds.append(float(rec["x"]))
            all_y_for_bounds.append(float(rec["y"]))
        for gname in groups:
            grecs = [r for r in valid_records if str(r["group"]) == gname]
            xs = [float(r["x"]) for r in grecs]
            ys = [float(r["y"]) for r in grecs]
            stats_summary[gname] = {
                "n": len(grecs),
                "x_mean": statistics.mean(xs), "y_mean": statistics.mean(ys),
                "x_min": min(xs), "x_max": max(xs), "y_min": min(ys), "y_max": max(ys),
                "source_rows": [r["row_id"] for r in grecs],
            }
        if args.show_ols and len(valid_records) >= 2:
            xs = [float(r["x"]) for r in valid_records]
            ys = [float(r["y"]) for r in valid_records]
            mx, my = statistics.mean(xs), statistics.mean(ys)
            sxx = sum((x - mx) ** 2 for x in xs)
            syy = sum((y - my) ** 2 for y in ys)
            sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            if sxx > 0:
                slope = sxy / sxx
                intercept = my - slope * mx
                r2 = (sxy * sxy) / (sxx * syy) if syy > 0 else 0.0
                ols_result = {
                    "slope": slope, "intercept": intercept, "r_squared": r2,
                    "note": "Exploratory descriptive OLS fit only; no inferential p-value or significance claimed.",
                }
                stats_summary["exploratory_ols"] = ols_result

    # Compute margins & layout box
    legend_rows = max(1, math.ceil(len(groups) / 4.0)) if (has_subgroups or (chart_type in {"trend", "scatter"} and group_col)) else 0
    show_legend = legend_rows > 0

    wrapped_h_labels: Dict[str, List[str]] = {}
    h_cat_font_pt = tick_pt

    if effective_orientation == "horizontal":
        # Choose left margin & font size so ALL wrapped labels fit strictly inside [3pt, plot_x0 - 5pt]
        max_allowed_left = W * 0.44
        h_cat_font_pt = min(tick_pt, 5.8 if compact_canvas else 7.2)
        target_label_box = max_allowed_left - 8.0
        for cat in display_categories:
            lines = wrap_label_lines(cat, target_label_box, h_cat_font_pt, max_lines=2)
            wrapped_h_labels[cat] = lines
        # Shrink cat font slightly if any wrapped line still exceeds target_label_box
        max_line_w = max(est_text_width_pt(ln, h_cat_font_pt) for lines in wrapped_h_labels.values() for ln in lines)
        if max_line_w > target_label_box and max_line_w > 0:
            scale_f = target_label_box / max_line_w
            h_cat_font_pt = max(5.2, round(h_cat_font_pt * scale_f, 2))
            max_line_w = max(est_text_width_pt(ln, h_cat_font_pt) for lines in wrapped_h_labels.values() for ln in lines)
        margin_left = min(max_allowed_left, max(54.0, max_line_w + 10.0))
        margin_right = 10.0 if compact_canvas else 16.0
        margin_top = (18.0 if compact_canvas else 26.0) + (legend_rows * (10.0 if compact_canvas else 12.0) if show_legend else 0.0)
        margin_bottom = 30.0 if compact_canvas else 38.0
        rotate_x_labels = False
    else:
        est_v_slot = max(24.0, (W - 66.0) / max(1, len(display_categories)))
        rotate_x_labels = len(display_categories) > 5 or any(est_text_width_pt(c, tick_pt) > est_v_slot * 0.90 for c in display_categories)
        margin_left = 42.0 if compact_canvas else 48.0
        margin_right = 12.0 if compact_canvas else 18.0
        margin_top = (22.0 if compact_canvas else 30.0) + (legend_rows * (10.5 if compact_canvas else 12.0) if show_legend else 0.0)
        margin_bottom = (48.0 if rotate_x_labels else 36.0) + 12.0

    plot_x0 = margin_left
    plot_y0 = margin_top
    plot_w = max(80.0, W - margin_left - margin_right)
    plot_h = max(60.0, H - margin_top - margin_bottom)
    plot_x1 = plot_x0 + plot_w
    plot_y1 = plot_y0 + plot_h

    # Numeric axis ticks & coordinate transforms
    if y_scale == "log10" and effective_error_bar == "sd" and chart_type in {
        "dot_interval", "grouped_comparison", "trend", "boxplot"
    } and min(all_y_for_bounds) <= 0:
        message = (
            "A mean minus one sample SD is non-positive and cannot be displayed on a log10 axis. "
            "The value axis uses a linear scale; the original mean and SD interval are retained."
        )
        anomalies.append({"code": "log_sd_non_positive_endpoint", "axis": "y",
                          "severity": "warning", "message": message})
        change_records.append({"action": "y_scale_fallback_linear", "reason": message})
        y_scale = "linear"

    y_include_zero = (chart_type in {"grouped_comparison", "histogram"} or proportion_mode) and y_scale == "linear"
    val_min_raw = min(all_y_for_bounds)
    val_max_raw = max(all_y_for_bounds)
    if proportion_mode and math.isclose(rate_scale, 100.0):
        # Add headroom for value + events/n labels above bars
        val_min_raw = 0.0
        val_max_raw = max(100.0, val_max_raw * 1.18) if val_max_raw <= 100.0 else val_max_raw * 1.18
        if val_max_raw <= 115.0:
            val_max_raw = 115.0
    elif y_scale == "linear" and not y_include_zero:
        pad_v = (val_max_raw - val_min_raw) * 0.07 if val_max_raw > val_min_raw else 1.0
        val_min_raw -= pad_v
        val_max_raw += pad_v
    elif y_scale == "linear" and y_include_zero:
        pad_v = (val_max_raw - min(0.0, val_min_raw)) * 0.10 if val_max_raw > 0 else 1.0
        val_max_raw += pad_v

    val_dom_min, val_dom_max, val_ticks = generate_ticks(
        val_min_raw, val_max_raw, target_ticks=5, include_zero=y_include_zero, log10=(y_scale == "log10")
    )

    if effective_orientation == "horizontal":
        # Numeric response is along X axis!
        x_dom_min: Optional[float] = val_dom_min
        x_dom_max: Optional[float] = val_dom_max
        x_ticks: List[Tuple[float, str]] = val_ticks
        y_dom_min = 0.0
        y_dom_max = 1.0
        y_ticks: List[Tuple[float, str]] = []

        def val_to_x_svg(val: float) -> float:
            if y_scale == "log10":
                t = (math.log10(val) - math.log10(val_dom_min)) / (math.log10(val_dom_max) - math.log10(val_dom_min))
            else:
                t = (val - val_dom_min) / (val_dom_max - val_dom_min)
            return plot_x0 + t * plot_w

        def y_to_svg(val: float) -> float:
            return plot_y1 - val * plot_h

        def x_to_svg(val: float) -> float:
            return val_to_x_svg(val)
    else:
        y_dom_min = val_dom_min
        y_dom_max = val_dom_max
        y_ticks = val_ticks
        x_dom_min = None
        x_dom_max = None
        x_ticks = []

        def y_to_svg(val: float) -> float:
            if y_scale == "log10":
                t = (math.log10(val) - math.log10(y_dom_min)) / (math.log10(y_dom_max) - math.log10(y_dom_min))
            else:
                t = (val - y_dom_min) / (y_dom_max - y_dom_min)
            return plot_y1 - t * plot_h

        if chart_type in {"trend", "scatter", "histogram"}:
            xmin_r, xmax_r = min(all_x_for_bounds), max(all_x_for_bounds)
            if chart_type in {"trend", "scatter"} and x_scale == "linear":
                padx = (xmax_r - xmin_r) * 0.04 if xmax_r > xmin_r else 1.0
                xmin_r -= padx
                xmax_r += padx
            x_dom_min, x_dom_max, x_ticks = generate_ticks(
                xmin_r, xmax_r, target_ticks=5, include_zero=False, log10=(x_scale == "log10"), is_date=is_x_date
            )

        def x_to_svg(val: float) -> float:
            assert x_dom_min is not None and x_dom_max is not None
            if x_scale == "log10":
                t = (math.log10(val) - math.log10(x_dom_min)) / (math.log10(x_dom_max) - math.log10(x_dom_min))
            else:
                t = (val - x_dom_min) / (x_dom_max - x_dom_min)
            return plot_x0 + t * plot_w

    # Render data elements with complete element-to-row traceability
    el_counter = 0

    def next_el_id(prefix: str) -> str:
        nonlocal el_counter
        el_counter += 1
        return f"{prefix}-{el_counter:04d}"

    extra_decorations_svg: List[str] = []

    if proportion_mode:
        # Vertical grouped bars for strata + visually separated denominator-weighted Pooled
        n_cats = len(display_categories)
        cat_slot = plot_w / max(1, n_cats)
        sub_keys = groups if has_subgroups else ["__single__"]
        n_sub = len(sub_keys)
        cluster_w = cat_slot * 0.72
        bar_w = cluster_w / max(1, n_sub)
        bar_pad = bar_w * 0.10 if n_sub > 1 else bar_w * 0.14
        eff_bar_w = max(6.0, bar_w - 2.0 * bar_pad)
        y_zero_svg = y_to_svg(0.0)

        if pooled_active and n_cats >= 2:
            div_x = plot_x0 + (n_cats - 1) * cat_slot
            extra_decorations_svg.append(
                f'  <line id="pooled-divider" x1="{div_x:.3f}" y1="{plot_y0:.3f}" x2="{div_x:.3f}" y2="{plot_y1:.3f}" '
                f'stroke="#6B7280" stroke-width="0.8" stroke-dasharray="4,3"/>'
            )

        bar_lbl_pt = max(5.8, min(tick_pt - 0.8, 6.8))
        for ci, xc in enumerate(display_categories):
            slot_left = plot_x0 + ci * cat_slot
            cluster_left = slot_left + (cat_slot - cluster_w) / 2.0
            is_pooled_cat = (xc == "Pooled (weighted)")
            for si, sk in enumerate(sub_keys):
                gk = sk if has_subgroups else ("All" if is_pooled_cat else xc)
                cell = prop_cells.get((xc, gk))
                if not cell:
                    continue
                p_idx = (si if has_subgroups else ci) % len(palette)
                cx = cluster_left + (si + 0.5) * bar_w
                bar_val = cell["rate"]
                y_top = min(y_to_svg(bar_val), y_zero_svg)
                y_bot = max(y_to_svg(bar_val), y_zero_svg)
                bh = max(0.0, y_bot - y_top)
                bx = cx - eff_bar_w / 2.0
                rids = cell["source_rows"]
                eid = next_el_id("bar")
                svg_data_layers.append(
                    f'  <rect id="{eid}" class="data-mark bar{" pooled-bar" if is_pooled_cat else ""}" '
                    f'x="{bx:.3f}" y="{y_top:.3f}" width="{eff_bar_w:.3f}" height="{bh:.3f}" '
                    f'fill="url(#hatch-{p_idx})" stroke="#1F2937" stroke-width="{"1.0" if is_pooled_cat else "0.65"}" '
                    f'data-element-id="{eid}" data-element-type="bar" data-category="{xml_escape(xc)}" '
                    f'data-group="{xml_escape(gk)}" data-y="{bar_val:.6f}" '
                    f'data-numerator="{format_count_num(cell["numerator"])}" '
                    f'data-denominator="{format_count_num(cell["denominator"])}" '
                    f'data-n="{format_count_num(cell["denominator"])}" '
                    f'data-pooled="{"true" if is_pooled_cat else "false"}" '
                    f'data-source-rows="{compress_row_ids(rids)}"/>'
                )
                # Explicit bar annotation: rate% and numerator/denominator (n=den)
                pct_txt = f"{bar_val:.3f}%" if math.isclose(rate_scale, 100.0) else f"{bar_val:.4f}"
                cnt_txt = f"{format_count_num(cell['numerator'])}/{format_count_num(cell['denominator'])} (n={format_count_num(cell['denominator'])})"
                lbl_y_pct = max(plot_y0 + bar_lbl_pt + 1.0, y_top - bar_lbl_pt - 3.0)
                lbl_y_cnt = max(plot_y0 + 2 * bar_lbl_pt + 2.0, y_top - 2.2)
                if y_top - plot_y0 < 2 * bar_lbl_pt + 5.0:
                    lbl_y_pct = plot_y0 + bar_lbl_pt
                    lbl_y_cnt = plot_y0 + 2 * bar_lbl_pt + 1.5
                svg_data_layers.append(
                    f'  <text class="bar-value-label" x="{cx:.3f}" y="{lbl_y_pct:.3f}" text-anchor="middle" '
                    f'font-size="{bar_lbl_pt:.1f}" font-weight="600" fill="#111827">{xml_escape(pct_txt)}</text>'
                )
                svg_data_layers.append(
                    f'  <text class="bar-count-label" x="{cx:.3f}" y="{lbl_y_cnt:.3f}" text-anchor="middle" '
                    f'font-size="{max(5.5, bar_lbl_pt - 0.5):.1f}" fill="#374151">{xml_escape(cnt_txt)}</text>'
                )
                evidence_elements.append({
                    "element_id": eid,
                    "element_type": "bar",
                    "category": xc,
                    "group": gk,
                    "statistic": "denominator_weighted_rate" if is_pooled_cat else "stratum_rate",
                    "data_y": bar_val,
                    "numerator": cell["numerator"],
                    "denominator": cell["denominator"],
                    "n": cell["n"],
                    "baseline_y": 0.0,
                    "svg_geom": {"x": round(bx, 3), "y": round(y_top, 3), "width": round(eff_bar_w, 3), "height": round(bh, 3), "baseline_svg_y": round(y_zero_svg, 3)},
                    "source_rows": rids,
                })

    elif effective_orientation == "horizontal" and chart_type in {"grouped_comparison", "dot_interval"}:
        # Horizontal categories along Y (top to bottom), numeric response along X!
        n_cats = len(x_categories)
        cat_slot = plot_h / max(1, n_cats)
        sub_keys = groups if has_subgroups else ["__single__"]
        n_sub = len(sub_keys)
        dodge_span = cat_slot * (0.48 if n_sub > 1 else 0.0)
        x_zero_svg = x_to_svg(0.0) if (val_dom_min <= 0.0 <= val_dom_max) else plot_x0

        for ci, xc in enumerate(x_categories):
            band_top = plot_y0 + ci * cat_slot
            band_mid = band_top + cat_slot / 2.0
            # Subtle horizontal zebra guide
            if ci % 2 == 1:
                extra_decorations_svg.append(
                    f'  <rect x="{plot_x0:.3f}" y="{band_top:.3f}" width="{plot_w:.3f}" height="{cat_slot:.3f}" fill="#F9FAFB"/>'
                )
            for si, sk in enumerate(sub_keys):
                gk = sk if has_subgroups else xc
                cell_recs = grouped_cells.get((xc, gk), [])
                if not cell_recs:
                    continue
                p_idx = (si if has_subgroups else ci) % len(palette)
                p = palette[p_idx]
                col_hex = p["hex"]
                marker = p["marker"]
                hollow = bool(p.get("marker_hollow", False))
                dash = p.get("dasharray", "")
                cy = band_mid + (((si / (n_sub - 1.0)) - 0.5) * dodge_span if n_sub > 1 else 0.0)
                vals = [r["y"] for r in cell_recs]
                row_ids = [r["row_id"] for r in cell_recs]
                st = compute_group_stats(vals, effective_error_bar)

                if chart_type == "grouped_comparison":
                    bar_val = st["mean"]
                    bar_h = max(3.5, (cat_slot * 0.68) / max(1, n_sub) - 1.2)
                    x_left = min(x_to_svg(bar_val), x_zero_svg)
                    x_right = max(x_to_svg(bar_val), x_zero_svg)
                    bw = max(0.0, x_right - x_left)
                    by = cy - bar_h / 2.0
                    eid = next_el_id("bar")
                    svg_data_layers.append(
                        f'  <rect id="{eid}" class="data-mark bar" x="{x_left:.3f}" y="{by:.3f}" '
                        f'width="{bw:.3f}" height="{bar_h:.3f}" fill="url(#hatch-{p_idx})" '
                        f'stroke="#1F2937" stroke-width="0.6" '
                        f'data-element-id="{eid}" data-element-type="bar" data-category="{xml_escape(xc)}" '
                        f'data-group="{xml_escape(gk)}" data-y="{bar_val:.6g}" data-n="{st["n"]}" '
                        f'data-source-rows="{compress_row_ids(row_ids)}"/>'
                    )
                    evidence_elements.append({
                        "element_id": eid, "element_type": "bar", "category": xc, "group": gk,
                        "statistic": "mean", "data_y": bar_val, "baseline_y": 0.0, "n": st["n"],
                        "svg_geom": {"x": round(x_left, 3), "y": round(by, 3), "width": round(bw, 3), "height": round(bar_h, 3), "baseline_svg_x": round(x_zero_svg, 3)},
                        "source_rows": row_ids,
                    })

                # Explicit horizontal error bar (with solid vs dashed non-color encoding!)
                if effective_error_bar != "none" and st["err_low"] is not None and st["err_high"] is not None:
                    x_elo = x_to_svg(st["err_low"])
                    x_ehi = x_to_svg(st["err_high"])
                    cap = min(2.4, cat_slot * 0.14)
                    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
                    eid_e = next_el_id("errbar")
                    svg_data_layers.append(
                        f'  <g id="{eid_e}" class="data-mark error-bar" data-element-id="{eid_e}" '
                        f'data-element-type="error_bar" data-error-semantics="{effective_error_bar}" '
                        f'data-category="{xml_escape(xc)}" data-group="{xml_escape(gk)}" '
                        f'data-y-low="{st["err_low"]:.6g}" data-y-high="{st["err_high"]:.6g}" '
                        f'data-source-rows="{compress_row_ids(row_ids)}">'
                        f'<line x1="{x_elo:.3f}" y1="{cy:.3f}" x2="{x_ehi:.3f}" y2="{cy:.3f}" stroke="{col_hex}" stroke-width="0.95"{dash_attr}/>'
                        f'<line x1="{x_elo:.3f}" y1="{cy - cap:.3f}" x2="{x_elo:.3f}" y2="{cy + cap:.3f}" stroke="{col_hex}" stroke-width="0.85"/>'
                        f'<line x1="{x_ehi:.3f}" y1="{cy - cap:.3f}" x2="{x_ehi:.3f}" y2="{cy + cap:.3f}" stroke="{col_hex}" stroke-width="0.85"/>'
                        f"</g>"
                    )
                    evidence_elements.append({
                        "element_id": eid_e, "element_type": "error_bar", "error_semantics": effective_error_bar,
                        "category": xc, "group": gk, "data_y_low": st["err_low"], "data_y_high": st["err_high"],
                        "n": st["n"], "svg_geom": {"cy": round(cy, 3), "x_low_svg": round(x_elo, 3), "x_high_svg": round(x_ehi, 3)},
                        "source_rows": row_ids,
                    })

                if chart_type == "dot_interval":
                    pt_val = st["err_center"] if effective_error_bar == "iqr" else st["mean"]
                    px = x_to_svg(pt_val)
                    fill_col = "#FFFFFF" if hollow else col_hex
                    stroke_col = col_hex if hollow else "#111827"
                    sw = 0.95 if hollow else 0.55
                    eid = next_el_id("summary")
                    svg_data_layers.append(
                        "  " + svg_marker_element(
                            marker, px, cy, marker_r, fill_col, stroke_col, sw,
                            {
                                "id": eid, "class": "data-mark summary-point",
                                "data-element-id": eid, "data-element-type": "summary_point",
                                "data-category": xc, "data-group": gk,
                                "data-y": f"{pt_val:.6g}", "data-n": str(st["n"]),
                                "data-source-rows": compress_row_ids(row_ids),
                            },
                        )
                    )
                    evidence_elements.append({
                        "element_id": eid, "element_type": "summary_point", "category": xc, "group": gk,
                        "statistic": "median" if effective_error_bar == "iqr" else "mean",
                        "data_y": pt_val, "n": st["n"],
                        "svg_geom": {"cx": round(px, 3), "cy": round(cy, 3)},
                        "source_rows": row_ids,
                    })

    elif chart_type in {"grouped_comparison", "dot_interval", "boxplot"}:
        # Vertical layout
        n_cats = len(x_categories)
        cat_slot = plot_w / max(1, n_cats)
        sub_keys = groups if has_subgroups else ["__single__"]
        n_sub = len(sub_keys)
        cluster_w = cat_slot * 0.72
        bar_w = cluster_w / max(1, n_sub)
        bar_pad = bar_w * 0.10 if n_sub > 1 else bar_w * 0.14
        eff_bar_w = max(4.0, bar_w - 2.0 * bar_pad)
        y_zero_svg = y_to_svg(0.0) if (y_dom_min <= 0.0 <= y_dom_max) else plot_y1

        for ci, xc in enumerate(x_categories):
            slot_left = plot_x0 + ci * cat_slot
            cluster_left = slot_left + (cat_slot - cluster_w) / 2.0
            for si, sk in enumerate(sub_keys):
                gk = sk if has_subgroups else xc
                cell_recs = grouped_cells.get((xc, gk), [])
                if not cell_recs:
                    continue
                p_idx = (si if has_subgroups else ci) % len(palette)
                p = palette[p_idx]
                col_hex = p["hex"]
                marker = p["marker"]
                cx = cluster_left + (si + 0.5) * bar_w
                vals = [r["y"] for r in cell_recs]
                row_ids = [r["row_id"] for r in cell_recs]
                st = compute_group_stats(vals, effective_error_bar)

                if chart_type == "grouped_comparison":
                    bar_val = st["mean"]
                    y_top = min(y_to_svg(bar_val), y_zero_svg)
                    y_bot = max(y_to_svg(bar_val), y_zero_svg)
                    bh = max(0.0, y_bot - y_top)
                    bx = cx - eff_bar_w / 2.0
                    eid = next_el_id("bar")
                    svg_data_layers.append(
                        f'  <rect id="{eid}" class="data-mark bar" x="{bx:.3f}" y="{y_top:.3f}" '
                        f'width="{eff_bar_w:.3f}" height="{bh:.3f}" fill="url(#hatch-{p_idx})" '
                        f'stroke="#1F2937" stroke-width="0.6" '
                        f'data-element-id="{eid}" data-element-type="bar" data-category="{xml_escape(xc)}" '
                        f'data-group="{xml_escape(gk)}" data-y="{bar_val:.6g}" data-n="{st["n"]}" '
                        f'data-source-rows="{compress_row_ids(row_ids)}"/>'
                    )
                    evidence_elements.append({
                        "element_id": eid, "element_type": "bar", "category": xc, "group": gk,
                        "statistic": "mean", "data_y": bar_val, "baseline_y": 0.0, "n": st["n"],
                        "svg_geom": {"x": round(bx, 3), "y": round(y_top, 3), "width": round(eff_bar_w, 3), "height": round(bh, 3), "baseline_svg_y": round(y_zero_svg, 3)},
                        "source_rows": row_ids,
                    })

                elif chart_type == "dot_interval":
                    pt_val = st["err_center"] if effective_error_bar == "iqr" else st["mean"]
                    py = y_to_svg(pt_val)
                    eid = next_el_id("summary")
                    svg_data_layers.append(
                        "  " + svg_marker_element(
                            marker, cx, py, marker_r * 1.25, col_hex, "#111827", 0.7,
                            {
                                "id": eid, "class": "data-mark summary-point",
                                "data-element-id": eid, "data-element-type": "summary_point",
                                "data-category": xc, "data-group": gk,
                                "data-y": f"{pt_val:.6g}", "data-n": str(st["n"]),
                                "data-source-rows": compress_row_ids(row_ids),
                            },
                        )
                    )
                    evidence_elements.append({
                        "element_id": eid, "element_type": "summary_point", "category": xc, "group": gk,
                        "statistic": "median" if effective_error_bar == "iqr" else "mean",
                        "data_y": pt_val, "n": st["n"],
                        "svg_geom": {"cx": round(cx, 3), "cy": round(py, 3)},
                        "source_rows": row_ids,
                    })

                elif chart_type == "boxplot":
                    y_q1 = y_to_svg(st["q1"])
                    y_q3 = y_to_svg(st["q3"])
                    y_med = y_to_svg(st["median"])
                    y_wlo = y_to_svg(st["whisker_low"])
                    y_whi = y_to_svg(st["whisker_high"])
                    bx = cx - eff_bar_w / 2.0
                    box_h = max(0.0, y_q1 - y_q3)
                    cap = eff_bar_w * 0.28

                    eid_w = next_el_id("whisker")
                    svg_data_layers.append(
                        f'  <g id="{eid_w}" class="data-mark boxplot-whisker" data-element-id="{eid_w}" '
                        f'data-element-type="boxplot_whisker" data-category="{xml_escape(xc)}" '
                        f'data-group="{xml_escape(gk)}" data-y-low="{st["whisker_low"]:.6g}" '
                        f'data-y-high="{st["whisker_high"]:.6g}" data-source-rows="{compress_row_ids(row_ids)}">'
                        f'<line x1="{cx:.3f}" y1="{y_wlo:.3f}" x2="{cx:.3f}" y2="{y_whi:.3f}" stroke="#1F2937" stroke-width="0.9"/>'
                        f'<line x1="{cx - cap:.3f}" y1="{y_wlo:.3f}" x2="{cx + cap:.3f}" y2="{y_wlo:.3f}" stroke="#1F2937" stroke-width="0.9"/>'
                        f'<line x1="{cx - cap:.3f}" y1="{y_whi:.3f}" x2="{cx + cap:.3f}" y2="{y_whi:.3f}" stroke="#1F2937" stroke-width="0.9"/>'
                        f"</g>"
                    )
                    evidence_elements.append({
                        "element_id": eid_w, "element_type": "boxplot_whisker", "category": xc, "group": gk,
                        "data_y_low": st["whisker_low"], "data_y_high": st["whisker_high"], "n": st["n"],
                        "svg_geom": {"cx": round(cx, 3), "y_low_svg": round(y_wlo, 3), "y_high_svg": round(y_whi, 3)},
                        "source_rows": row_ids,
                    })

                    eid_b = next_el_id("box")
                    svg_data_layers.append(
                        f'  <rect id="{eid_b}" class="data-mark boxplot-box" x="{bx:.3f}" y="{y_q3:.3f}" '
                        f'width="{eff_bar_w:.3f}" height="{box_h:.3f}" fill="url(#hatch-{p_idx})" '
                        f'stroke="#1F2937" stroke-width="0.85" data-element-id="{eid_b}" '
                        f'data-element-type="boxplot_box" data-category="{xml_escape(xc)}" data-group="{xml_escape(gk)}" '
                        f'data-q1="{st["q1"]:.6g}" data-q3="{st["q3"]:.6g}" data-n="{st["n"]}" '
                        f'data-source-rows="{compress_row_ids(row_ids)}"/>'
                    )
                    evidence_elements.append({
                        "element_id": eid_b, "element_type": "boxplot_box", "category": xc, "group": gk,
                        "data_q1": st["q1"], "data_q3": st["q3"], "n": st["n"],
                        "svg_geom": {"x": round(bx, 3), "y": round(y_q3, 3), "width": round(eff_bar_w, 3), "height": round(box_h, 3), "y_q1_svg": round(y_q1, 3), "y_q3_svg": round(y_q3, 3)},
                        "source_rows": row_ids,
                    })

                    eid_m = next_el_id("median")
                    svg_data_layers.append(
                        f'  <line id="{eid_m}" class="data-mark boxplot-median" x1="{bx:.3f}" y1="{y_med:.3f}" '
                        f'x2="{bx + eff_bar_w:.3f}" y2="{y_med:.3f}" stroke="#111827" stroke-width="1.6" '
                        f'data-element-id="{eid_m}" data-element-type="boxplot_median" data-category="{xml_escape(xc)}" '
                        f'data-group="{xml_escape(gk)}" data-y="{st["median"]:.6g}" '
                        f'data-source-rows="{compress_row_ids(row_ids)}"/>'
                    )
                    evidence_elements.append({
                        "element_id": eid_m, "element_type": "boxplot_median", "category": xc, "group": gk,
                        "data_y": st["median"], "n": st["n"],
                        "svg_geom": {"y1": round(y_med, 3), "y2": round(y_med, 3)},
                        "source_rows": row_ids,
                    })

                if chart_type in {"grouped_comparison", "dot_interval"} and effective_error_bar != "none":
                    if st["err_low"] is not None and st["err_high"] is not None:
                        y_elo = y_to_svg(st["err_low"])
                        y_ehi = y_to_svg(st["err_high"])
                        cap = min(eff_bar_w * 0.25, 5.0)
                        eid_e = next_el_id("errbar")
                        svg_data_layers.append(
                            f'  <g id="{eid_e}" class="data-mark error-bar" data-element-id="{eid_e}" '
                            f'data-element-type="error_bar" data-error-semantics="{effective_error_bar}" '
                            f'data-category="{xml_escape(xc)}" data-group="{xml_escape(gk)}" '
                            f'data-y-low="{st["err_low"]:.6g}" data-y-high="{st["err_high"]:.6g}" '
                            f'data-source-rows="{compress_row_ids(row_ids)}">'
                            f'<line x1="{cx:.3f}" y1="{y_elo:.3f}" x2="{cx:.3f}" y2="{y_ehi:.3f}" stroke="#111827" stroke-width="1.05"/>'
                            f'<line x1="{cx - cap:.3f}" y1="{y_elo:.3f}" x2="{cx + cap:.3f}" y2="{y_elo:.3f}" stroke="#111827" stroke-width="1.05"/>'
                            f'<line x1="{cx - cap:.3f}" y1="{y_ehi:.3f}" x2="{cx + cap:.3f}" y2="{y_ehi:.3f}" stroke="#111827" stroke-width="1.05"/>'
                            f"</g>"
                        )
                        evidence_elements.append({
                            "element_id": eid_e, "element_type": "error_bar", "error_semantics": effective_error_bar,
                            "category": xc, "group": gk, "data_y_low": st["err_low"], "data_y_high": st["err_high"],
                            "n": st["n"], "svg_geom": {"cx": round(cx, 3), "y_low_svg": round(y_elo, 3), "y_high_svg": round(y_ehi, 3)},
                            "source_rows": row_ids,
                        })

                jitter_span = min(eff_bar_w * 0.30, 8.0)
                for idx_r, rec in enumerate(cell_recs):
                    px = cx + deterministic_jitter(rec["row_id"], idx_r, len(cell_recs), jitter_span)
                    py = y_to_svg(rec["y"])
                    eid_p = next_el_id("pt")
                    svg_data_layers.append(
                        "  " + svg_marker_element(
                            marker, px, py, max(1.6, marker_r * 0.68), "#FFFFFF", "#111827", 0.65,
                            {
                                "id": eid_p, "class": "data-mark raw-point",
                                "data-element-id": eid_p, "data-element-type": "raw_point",
                                "data-category": xc, "data-group": gk,
                                "data-y": f"{rec['y']:.6g}", "data-source-rows": str(rec["row_id"]),
                            },
                        )
                    )
                    evidence_elements.append({
                        "element_id": eid_p, "element_type": "raw_point", "category": xc, "group": gk,
                        "data_y": rec["y"], "svg_geom": {"cx": round(px, 3), "cy": round(py, 3)},
                        "source_rows": [rec["row_id"]],
                    })

    elif chart_type == "histogram":
        y_zero_svg = y_to_svg(0.0)
        for b in hist_bins:
            bx0 = x_to_svg(b["x_low"])
            bx1 = x_to_svg(b["x_high"])
            bw = max(1.0, bx1 - bx0)
            by = y_to_svg(float(b["count"]))
            bh = max(0.0, y_zero_svg - by)
            eid = next_el_id("bin")
            svg_data_layers.append(
                f'  <rect id="{eid}" class="data-mark histogram-bin" x="{bx0:.3f}" y="{by:.3f}" '
                f'width="{bw:.3f}" height="{bh:.3f}" fill="url(#hatch-0)" stroke="#1F2937" stroke-width="0.65" '
                f'data-element-id="{eid}" data-element-type="histogram_bin" '
                f'data-x-low="{b["x_low"]:.6g}" data-x-high="{b["x_high"]:.6g}" '
                f'data-y="{b["count"]}" data-source-rows="{compress_row_ids(b["source_rows"])}"/>'
            )
            evidence_elements.append({
                "element_id": eid, "element_type": "histogram_bin",
                "x_low": b["x_low"], "x_high": b["x_high"], "data_y": float(b["count"]),
                "baseline_y": 0.0, "n": b["count"],
                "svg_geom": {"x": round(bx0, 3), "y": round(by, 3), "width": round(bw, 3), "height": round(bh, 3), "baseline_svg_y": round(y_zero_svg, 3)},
                "source_rows": b["source_rows"],
            })

    elif chart_type == "trend":
        for gi, gname in enumerate(groups):
            pts = trend_series.get(gname, [])
            if not pts:
                continue
            p = palette[gi % len(palette)]
            col_hex, marker, dash = p["hex"], p["marker"], p["dasharray"]
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
            coords = [(x_to_svg(pt["x"]), y_to_svg(pt["y_center"])) for pt in pts]
            poly_str = " ".join(f"{cx:.3f},{cy:.3f}" for cx, cy in coords)
            all_series_rows = [r["row_id"] for pt in pts for r in pt["records"]]
            eid_l = next_el_id("series")
            svg_data_layers.append(
                f'  <polyline id="{eid_l}" class="data-mark trend-line" fill="none" stroke="{col_hex}" '
                f'stroke-width="{stroke_data:.2f}"{dash_attr} points="{poly_str}" '
                f'data-element-id="{eid_l}" data-element-type="trend_line" data-group="{xml_escape(gname)}" '
                f'data-source-rows="{compress_row_ids(all_series_rows)}"/>'
            )
            evidence_elements.append({
                "element_id": eid_l, "element_type": "trend_line", "group": gname,
                "n_points": len(pts), "source_rows": all_series_rows,
            })
            for pt, (cx, cy) in zip(pts, coords):
                row_ids = [r["row_id"] for r in pt["records"]]
                st = pt["stats"]
                if len(pt["records"]) > 1 and effective_error_bar != "none" and st["err_low"] is not None:
                    y_elo, y_ehi = y_to_svg(st["err_low"]), y_to_svg(st["err_high"])
                    cap = 3.0
                    eid_e = next_el_id("errbar")
                    svg_data_layers.append(
                        f'  <g id="{eid_e}" class="data-mark error-bar" data-element-id="{eid_e}" '
                        f'data-element-type="error_bar" data-error-semantics="{effective_error_bar}" '
                        f'data-group="{xml_escape(gname)}" data-x="{pt["x"]:.6g}" '
                        f'data-y-low="{st["err_low"]:.6g}" data-y-high="{st["err_high"]:.6g}" '
                        f'data-source-rows="{compress_row_ids(row_ids)}">'
                        f'<line x1="{cx:.3f}" y1="{y_elo:.3f}" x2="{cx:.3f}" y2="{y_ehi:.3f}" stroke="{col_hex}" stroke-width="0.9"/>'
                        f'<line x1="{cx - cap:.3f}" y1="{y_elo:.3f}" x2="{cx + cap:.3f}" y2="{y_elo:.3f}" stroke="{col_hex}" stroke-width="0.9"/>'
                        f'<line x1="{cx - cap:.3f}" y1="{y_ehi:.3f}" x2="{cx + cap:.3f}" y2="{y_ehi:.3f}" stroke="{col_hex}" stroke-width="0.9"/>'
                        f"</g>"
                    )
                    evidence_elements.append({
                        "element_id": eid_e, "element_type": "error_bar", "error_semantics": effective_error_bar,
                        "group": gname, "data_x": pt["x"], "data_y_low": st["err_low"], "data_y_high": st["err_high"],
                        "n": st["n"], "svg_geom": {"cx": round(cx, 3), "y_low_svg": round(y_elo, 3), "y_high_svg": round(y_ehi, 3)},
                        "source_rows": row_ids,
                    })
                eid_p = next_el_id("tpt")
                svg_data_layers.append(
                    "  " + svg_marker_element(
                        marker, cx, cy, marker_r, col_hex, "#FFFFFF", 0.65,
                        {
                            "id": eid_p, "class": "data-mark trend-point",
                            "data-element-id": eid_p, "data-element-type": "trend_point",
                            "data-group": gname, "data-x": f"{pt['x']:.6g}", "data-y": f"{pt['y_center']:.6g}",
                            "data-n": str(st["n"]), "data-source-rows": compress_row_ids(row_ids),
                        },
                    )
                )
                evidence_elements.append({
                    "element_id": eid_p, "element_type": "trend_point", "group": gname,
                    "data_x": pt["x"], "data_y": pt["y_center"],
                    "statistic": "raw" if st["n"] == 1 else ("median" if effective_error_bar == "iqr" else "mean"),
                    "n": st["n"], "svg_geom": {"cx": round(cx, 3), "cy": round(cy, 3)},
                    "source_rows": row_ids,
                })

    elif chart_type == "scatter":
        g_index = {g: i for i, g in enumerate(groups)}
        for rec in valid_records:
            gi = g_index[str(rec["group"])]
            p = palette[gi % len(palette)]
            cx, cy = x_to_svg(float(rec["x"])), y_to_svg(float(rec["y"]))
            eid_p = next_el_id("spt")
            svg_data_layers.append(
                "  " + svg_marker_element(
                    p["marker"], cx, cy, marker_r, p["hex"], "#FFFFFF", 0.55,
                    {
                        "id": eid_p, "class": "data-mark scatter-point",
                        "data-element-id": eid_p, "data-element-type": "scatter_point",
                        "data-group": str(rec["group"]), "data-x": f"{rec['x']:.6g}", "data-y": f"{rec['y']:.6g}",
                        "data-source-rows": str(rec["row_id"]),
                    },
                )
            )
            evidence_elements.append({
                "element_id": eid_p, "element_type": "scatter_point", "group": str(rec["group"]),
                "data_x": float(rec["x"]), "data_y": float(rec["y"]),
                "svg_geom": {"cx": round(cx, 3), "cy": round(cy, 3)},
                "source_rows": [rec["row_id"]],
            })
        if ols_result is not None and x_dom_min is not None and x_dom_max is not None:
            x_a = min(float(r["x"]) for r in valid_records)
            x_b = max(float(r["x"]) for r in valid_records)
            y_a = ols_result["slope"] * x_a + ols_result["intercept"]
            y_b = ols_result["slope"] * x_b + ols_result["intercept"]
            eid_ols = next_el_id("ols")
            svg_data_layers.append(
                f'  <line id="{eid_ols}" class="data-mark ols-line" '
                f'x1="{x_to_svg(x_a):.3f}" y1="{y_to_svg(y_a):.3f}" '
                f'x2="{x_to_svg(x_b):.3f}" y2="{y_to_svg(y_b):.3f}" '
                f'stroke="#1F2937" stroke-width="1.0" stroke-dasharray="5,3" '
                f'data-element-id="{eid_ols}" data-element-type="ols_line" '
                f'data-r2="{ols_result["r_squared"]:.4f}"/>'
            )

    # Assemble Axes, Gridlines, Ticks, Titles, Legend, Provenance Metadata
    font_family = "Hiragino Sans GB, PingFang SC, Noto Sans CJK SC, Arial, Helvetica, DejaVu Sans, sans-serif"

    def make_axis_label(col_nm: Optional[str], unit: Optional[str], override: Optional[str], numeric: bool) -> str:
        if override:
            if unit and unit not in override:
                return f"{override} ({unit})"
            return override
        if not col_nm:
            return "Value"
        if unit:
            return f"{col_nm} ({unit})"
        return f"{col_nm} [unit unspecified]" if numeric else col_nm

    numeric_axis_lbl = make_axis_label(y_col, y_unit, args.y_label, numeric=True)
    value_axis = "x" if effective_orientation == "horizontal" else "y"
    y_scale_downgraded = args.y_scale == "log10" and y_scale == "linear"
    if y_scale_downgraded:
        numeric_axis_lbl = replace_log_axis_claim(numeric_axis_lbl, value_axis, "linear scale")
        if "linear scale" not in numeric_axis_lbl.lower():
            numeric_axis_lbl += " [linear scale]"
    if y_scale == "log10":
        numeric_axis_lbl += " [log10]"

    if effective_orientation == "horizontal":
        x_axis_label = numeric_axis_lbl
        y_axis_label = ""  # Left-aligned full category names are self-describing; avoids colliding with wrapped labels
    elif chart_type == "histogram":
        x_axis_label = numeric_axis_lbl
        y_axis_label = "Count (n)"
    else:
        y_axis_label = numeric_axis_lbl
        x_axis_label = make_axis_label(x_col or group_col or "Category", x_unit, args.x_label, numeric=is_x_numeric)
        if x_scale == "log10" and is_x_numeric:
            x_axis_label += " [log10]"

    fig_title = args.title or f"{y_col} by {x_col or group_col or 'Distribution'}"
    if y_scale_downgraded:
        fig_title = replace_log_axis_claim(fig_title, value_axis, "linear scale")
    panel_label = args.panel_label or "A"

    # Build Gridlines & Ticks
    grid_svg: List[str] = []
    y_ticks_svg: List[str] = []
    x_ticks_svg: List[str] = []

    if effective_orientation == "horizontal":
        # Vertical gridlines & X numeric ticks
        for tval, tlbl in x_ticks:
            tx = x_to_svg(tval)
            grid_svg.append(
                f'  <line x1="{tx:.3f}" y1="{plot_y0:.3f}" x2="{tx:.3f}" y2="{plot_y1:.3f}" '
                f'stroke="#E5E7EB" stroke-width="0.5" stroke-dasharray="2,2"/>'
            )
            x_ticks_svg.append(
                f'  <line class="tick-mark" data-axis="x" data-tick-value="{tval:.12g}" '
                f'x1="{tx:.3f}" y1="{plot_y1:.3f}" x2="{tx:.3f}" y2="{plot_y1 + 3.0:.3f}" '
                f'stroke="#1F2937" stroke-width="{stroke_axis:.2f}"/>'
            )
            x_ticks_svg.append(
                f'  <text class="tick-label" data-axis="x" data-tick-value="{tval:.12g}" '
                f'x="{tx:.3f}" y="{plot_y1 + tick_pt + 3.2:.3f}" text-anchor="middle" '
                f'font-size="{tick_pt:.1f}" fill="#1F2937">{xml_escape(tlbl)}</text>'
            )
        # Left Y categorical labels (1 or 2 clean lines, strictly inside left margin!)
        n_cats = len(x_categories)
        cat_slot = plot_h / max(1, n_cats)
        line_h = h_cat_font_pt * 1.18
        for ci, xc in enumerate(x_categories):
            cy = plot_y0 + (ci + 0.5) * cat_slot
            lines = wrapped_h_labels.get(xc, [xc])
            y_ticks_svg.append(
                f'  <line class="tick-mark" data-axis="y" data-category="{xml_escape(xc)}" '
                f'x1="{plot_x0 - 3.0:.3f}" y1="{cy:.3f}" x2="{plot_x0:.3f}" y2="{cy:.3f}" '
                f'stroke="#1F2937" stroke-width="{stroke_axis:.2f}"/>'
            )
            if len(lines) == 1:
                y_ticks_svg.append(
                    f'  <text class="tick-label" data-axis="y" data-category="{xml_escape(xc)}" '
                    f'x="{plot_x0 - 5.0:.3f}" y="{cy + h_cat_font_pt * 0.34:.3f}" text-anchor="end" '
                    f'font-size="{h_cat_font_pt:.2f}" fill="#1F2937">{xml_escape(lines[0])}</text>'
                )
            else:
                first_y = cy - line_h * 0.5 + h_cat_font_pt * 0.34
                y_ticks_svg.append(
                    f'  <text class="tick-label" data-axis="y" data-category="{xml_escape(xc)}" '
                    f'x="{plot_x0 - 5.0:.3f}" y="{first_y:.3f}" text-anchor="end" '
                    f'font-size="{h_cat_font_pt:.2f}" fill="#1F2937">'
                    f'<tspan x="{plot_x0 - 5.0:.3f}" dy="0">{xml_escape(lines[0])}</tspan>'
                    f'<tspan x="{plot_x0 - 5.0:.3f}" dy="{line_h:.2f}">{xml_escape(lines[1])}</tspan>'
                    f"</text>"
                )
    else:
        for tval, tlbl in y_ticks:
            ty = y_to_svg(tval)
            grid_svg.append(
                f'  <line x1="{plot_x0:.3f}" y1="{ty:.3f}" x2="{plot_x1:.3f}" y2="{ty:.3f}" '
                f'stroke="#E5E7EB" stroke-width="0.5" stroke-dasharray="2,2"/>'
            )
            y_ticks_svg.append(
                f'  <line class="tick-mark" data-axis="y" data-tick-value="{tval:.12g}" '
                f'x1="{plot_x0 - 3.5:.3f}" y1="{ty:.3f}" x2="{plot_x0:.3f}" y2="{ty:.3f}" '
                f'stroke="#1F2937" stroke-width="{stroke_axis:.2f}"/>'
            )
            y_ticks_svg.append(
                f'  <text class="tick-label" data-axis="y" data-tick-value="{tval:.12g}" '
                f'x="{plot_x0 - 6.0:.3f}" y="{ty + tick_pt * 0.34:.3f}" text-anchor="end" '
                f'font-size="{tick_pt:.1f}" fill="#1F2937">{xml_escape(tlbl)}</text>'
            )

        if chart_type in {"grouped_comparison", "dot_interval", "boxplot"}:
            n_cats = len(display_categories)
            cat_slot = plot_w / max(1, n_cats)
            for ci, xc in enumerate(display_categories):
                tx = plot_x0 + (ci + 0.5) * cat_slot
                if proportion_mode:
                    lbl_text = xc
                else:
                    cat_n = sum(1 for r in valid_records if str(r["x"]) == xc)
                    lbl_text = f"{xc} (n={cat_n})" if not has_subgroups else xc
                x_ticks_svg.append(
                    f'  <line class="tick-mark" data-axis="x" data-category="{xml_escape(xc)}" '
                    f'x1="{tx:.3f}" y1="{plot_y1:.3f}" x2="{tx:.3f}" y2="{plot_y1 + 3.5:.3f}" '
                    f'stroke="#1F2937" stroke-width="{stroke_axis:.2f}"/>'
                )
                if rotate_x_labels:
                    x_ticks_svg.append(
                        f'  <text class="tick-label" data-axis="x" data-category="{xml_escape(xc)}" '
                        f'x="{tx:.3f}" y="{plot_y1 + 7.5:.3f}" text-anchor="end" '
                        f'transform="rotate(-32 {tx:.3f} {plot_y1 + 7.5:.3f})" '
                        f'font-size="{tick_pt:.1f}" fill="#1F2937">{xml_escape(lbl_text)}</text>'
                    )
                else:
                    x_ticks_svg.append(
                        f'  <text class="tick-label" data-axis="x" data-category="{xml_escape(xc)}" '
                        f'x="{tx:.3f}" y="{plot_y1 + tick_pt + 4.5:.3f}" text-anchor="middle" '
                        f'font-size="{tick_pt:.1f}" fill="#1F2937">{xml_escape(lbl_text)}</text>'
                    )
        else:
            for tval, tlbl in x_ticks:
                tx = x_to_svg(tval)
                x_ticks_svg.append(
                    f'  <line class="tick-mark" data-axis="x" data-tick-value="{tval:.12g}" '
                    f'x1="{tx:.3f}" y1="{plot_y1:.3f}" x2="{tx:.3f}" y2="{plot_y1 + 3.5:.3f}" '
                    f'stroke="#1F2937" stroke-width="{stroke_axis:.2f}"/>'
                )
                x_ticks_svg.append(
                    f'  <text class="tick-label" data-axis="x" data-tick-value="{tval:.12g}" '
                    f'x="{tx:.3f}" y="{plot_y1 + tick_pt + 4.5:.3f}" text-anchor="middle" '
                    f'font-size="{tick_pt:.1f}" fill="#1F2937">{xml_escape(tlbl)}</text>'
                )

    # Legend SVG
    legend_svg: List[str] = []
    if show_legend:
        cols_per_row = min(4, len(groups))
        item_w = (W - 20.0) / max(1, cols_per_row) if compact_canvas else plot_w / max(1, cols_per_row)
        leg_x0 = 14.0 if compact_canvas else plot_x0
        leg_y0 = 19.5 if compact_canvas else 23.0
        leg_step = 10.0 if compact_canvas else 11.5
        for gi, gname in enumerate(groups):
            row_i = gi // cols_per_row
            col_i = gi % cols_per_row
            lx = leg_x0 + col_i * item_w
            ly = leg_y0 + row_i * leg_step
            p = palette[gi % len(palette)]
            if chart_type in {"grouped_comparison", "boxplot"}:
                legend_svg.append(
                    f'  <rect x="{lx:.2f}" y="{ly - 5.2:.2f}" width="8.0" height="6.0" '
                    f'fill="url(#hatch-{gi % len(palette)})" stroke="#1F2937" stroke-width="0.5"/>'
                )
            elif chart_type == "dot_interval" and effective_orientation == "horizontal":
                hollow = bool(p.get("marker_hollow", False))
                dash = f' stroke-dasharray="{p["dasharray"]}"' if p.get("dasharray") else ""
                legend_svg.append(
                    f'  <line x1="{lx:.2f}" y1="{ly - 2.0:.2f}" x2="{lx + 11.0:.2f}" y2="{ly - 2.0:.2f}" '
                    f'stroke="{p["hex"]}" stroke-width="1.0"{dash}/>'
                )
                legend_svg.append(
                    "  " + svg_marker_element(
                        p["marker"], lx + 5.5, ly - 2.0, 2.0,
                        "#FFFFFF" if hollow else p["hex"],
                        p["hex"] if hollow else "#111827",
                        0.85 if hollow else 0.5, {},
                    )
                )
            elif chart_type == "trend":
                dash = f' stroke-dasharray="{p["dasharray"]}"' if p.get("dasharray") else ""
                legend_svg.append(
                    f'  <line x1="{lx:.2f}" y1="{ly - 2.2:.2f}" x2="{lx + 11.0:.2f}" y2="{ly - 2.2:.2f}" '
                    f'stroke="{p["hex"]}" stroke-width="1.2"{dash}/>'
                )
                legend_svg.append(
                    "  " + svg_marker_element(p["marker"], lx + 5.5, ly - 2.2, 2.2, p["hex"], "#FFFFFF", 0.5, {})
                )
            else:
                legend_svg.append(
                    "  " + svg_marker_element(p["marker"], lx + 4.5, ly - 2.2, 2.5, p["hex"], "#FFFFFF", 0.5, {})
                )

            if proportion_mode and gname in pooled_stats_by_group:
                gn_lbl = f"{gname} (pooled n={format_count_num(pooled_stats_by_group[gname]['denominator'])})"
            elif proportion_mode:
                den_tot = sum(float(r["denominator"]) for r in valid_records if str(r["group"]) == gname)
                gn_lbl = f"{gname} (n={format_count_num(den_tot)})"
            else:
                gn = sum(1 for r in valid_records if str(r["group"]) == gname)
                gn_lbl = f"{gname} (n={gn})"
            legend_svg.append(
                f'  <text x="{lx + 13.0:.2f}" y="{ly:.2f}" font-size="{legend_pt:.1f}" fill="#1F2937">'
                f'{xml_escape(gn_lbl)}</text>'
            )

    err_desc_map = {
        "none": "No error bars",
        "sd": "Error bars: mean ± 1 SD",
        "se": "Error bars: mean ± 1 SE",
        "ci95": "Error bars: mean ± 95% t-CI",
        "iqr": "Intervals: median & IQR",
    }
    err_note = err_desc_map.get(effective_error_bar, "No error bars")
    if any(a["code"] == "ambiguous_error_bar_semantics" for a in anomalies):
        err_note = "Error bars omitted (semantics unspecified)"

    if proportion_mode:
        total_den = sum(float(r["denominator"]) for r in valid_records)
        footer_text = (
            f"Source: {Path(loaded['source_path']).name} | Rows={len(valid_records)}/{len(raw_rows)}, Total denom n={format_count_num(total_den)} | "
            f"Denominator-weighted pooling | No unverified significance"
        )
    else:
        footer_text = (
            f"Source: {Path(loaded['source_path']).name} | n={len(valid_records)}/{len(raw_rows)} | "
            f"{err_note} | No unverified significance"
        )
    footer_pt = max(5.0, min(6.2, tick_pt - 1.2))
    # Ensure footer never overflows right edge
    while footer_pt > 4.6 and est_text_width_pt(footer_text, footer_pt) > (W - 14.0):
        footer_pt = round(footer_pt - 0.3, 2)

    provenance_meta = {
        "pipeline_version": "2.0.0",
        "case_id": case_id,
        "chart_type": chart_type,
        "orientation": effective_orientation,
        "proportion_mode": proportion_mode,
        "pooled_active": pooled_active,
        "source_type": loaded["source_type"],
        "source_sha256": loaded["source_sha256"],
        "row_id_kind": loaded["row_id_kind"],
        "preset": preset_name,
        "width_mm": width_mm,
        "height_mm": height_mm,
        "plot_bbox_pt": {
            "x0": round(plot_x0, 4), "y0": round(plot_y0, 4),
            "x1": round(plot_x1, 4), "y1": round(plot_y1, 4),
        },
        "x_scale": (y_scale if effective_orientation == "horizontal" else (x_scale if chart_type in {"trend", "scatter", "histogram"} else "categorical")),
        "y_scale": ("categorical" if effective_orientation == "horizontal" else y_scale),
        "x_domain": [x_dom_min, x_dom_max] if x_dom_min is not None else display_categories,
        "y_domain": display_categories if effective_orientation == "horizontal" else [y_dom_min, y_dom_max],
        "error_bar_semantics": effective_error_bar,
        "significance_added": False,
    }

    title_y = 10.5 if compact_canvas else 13.5
    max_title_w = W - 28.0
    while title_pt > 5.8 and est_text_width_pt(fig_title, title_pt) > max_title_w:
        title_pt = round(title_pt - 0.3, 2)
    svg_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_mm:.2f}mm" height="{height_mm:.2f}mm" '
        f'viewBox="0 0 {W:.2f} {H:.2f}" font-family="{font_family}">',
        f"  <title>{xml_escape(fig_title)}</title>",
        f"  <metadata id=\"viz-provenance\">{xml_escape(json.dumps(provenance_meta, ensure_ascii=False))}</metadata>",
        svg_hatch_defs(palette),
        f'  <rect x="0" y="0" width="{W:.2f}" height="{H:.2f}" fill="#FFFFFF"/>',
        f'  <text id="panel-label" x="6.0" y="{title_y:.1f}" font-size="{title_pt + 1.0:.1f}" font-weight="bold" fill="#111827">{xml_escape(panel_label)}</text>',
        f'  <text id="figure-title" x="{W / 2.0:.2f}" y="{title_y:.1f}" text-anchor="middle" font-size="{title_pt:.1f}" font-weight="bold" fill="#111827">{xml_escape(fig_title)}</text>',
    ]
    if legend_svg:
        svg_lines.append('  <g id="legend">')
        svg_lines.extend(legend_svg)
        svg_lines.append("  </g>")

    if extra_decorations_svg:
        svg_lines.append('  <g id="decorations">')
        svg_lines.extend(extra_decorations_svg)
        svg_lines.append("  </g>")

    svg_lines.append('  <g id="gridlines">')
    svg_lines.extend(grid_svg)
    svg_lines.append("  </g>")

    # Zero reference line if mixed signs
    if effective_orientation == "horizontal" and y_scale == "linear" and val_dom_min < 0.0 < val_dom_max:
        xz = x_to_svg(0.0)
        svg_lines.append(
            f'  <line id="zero-reference-line" x1="{xz:.3f}" y1="{plot_y0:.3f}" x2="{xz:.3f}" y2="{plot_y1:.3f}" '
            f'stroke="#6B7280" stroke-width="0.75" stroke-dasharray="3,2"/>'
        )
    elif effective_orientation == "vertical" and y_scale == "linear" and y_dom_min < 0.0 < y_dom_max:
        yz = y_to_svg(0.0)
        svg_lines.append(
            f'  <line id="zero-reference-line" x1="{plot_x0:.3f}" y1="{yz:.3f}" x2="{plot_x1:.3f}" y2="{yz:.3f}" '
            f'stroke="#6B7280" stroke-width="0.75"/>'
        )

    svg_lines.append('  <g id="data-layer">')
    svg_lines.extend(svg_data_layers)
    svg_lines.append("  </g>")

    svg_lines.append('  <g id="axes">')
    svg_lines.append(
        f'    <line id="axis-y-spine" x1="{plot_x0:.3f}" y1="{plot_y0:.3f}" x2="{plot_x0:.3f}" y2="{plot_y1:.3f}" '
        f'stroke="#1F2937" stroke-width="{stroke_axis:.2f}"/>'
    )
    svg_lines.append(
        f'    <line id="axis-x-spine" x1="{plot_x0:.3f}" y1="{plot_y1:.3f}" x2="{plot_x1:.3f}" y2="{plot_y1:.3f}" '
        f'stroke="#1F2937" stroke-width="{stroke_axis:.2f}"/>'
    )
    svg_lines.append("  </g>")

    svg_lines.append('  <g id="axis-y-ticks">')
    svg_lines.extend(y_ticks_svg)
    svg_lines.append("  </g>")

    svg_lines.append('  <g id="axis-x-ticks">')
    svg_lines.extend(x_ticks_svg)
    svg_lines.append("  </g>")

    x_lbl_y = H - (11.5 if compact_canvas else 15.0)
    svg_lines.append(
        f'  <text id="axis-x-label" x="{plot_x0 + plot_w / 2.0:.2f}" y="{x_lbl_y:.2f}" text-anchor="middle" '
        f'font-size="{axis_title_pt:.1f}" font-weight="600" fill="#111827">{xml_escape(x_axis_label)}</text>'
    )
    if y_axis_label:
        y_lbl_x = 12.0 if compact_canvas else 13.0
        y_lbl_y = plot_y0 + plot_h / 2.0
        svg_lines.append(
            f'  <text id="axis-y-label" x="{y_lbl_x:.2f}" y="{y_lbl_y:.2f}" text-anchor="middle" '
            f'transform="rotate(-90 {y_lbl_x:.2f} {y_lbl_y:.2f})" '
            f'font-size="{axis_title_pt:.1f}" font-weight="600" fill="#111827">{xml_escape(y_axis_label)}</text>'
        )

    svg_lines.append(
        f'  <text id="provenance-footer" x="6.0" y="{H - 3.2:.2f}" '
        f'font-size="{footer_pt:.2f}" fill="#4B5563">{xml_escape(footer_text)}</text>'
    )
    svg_lines.append("</svg>\n")

    svg_path = out_dir / "figure.svg"
    svg_path.write_text("\n".join(svg_lines), encoding="utf-8")

    # Export additional formats (respecting CLI or case.json figure_spec.requested_formats)
    if args.formats == "auto":
        req_fmts_raw = fig_spec.get("requested_formats") or ["svg"]
        requested_formats = [str(f).strip().lower() for f in req_fmts_raw if str(f).strip()]
    else:
        requested_formats = [fmt.strip().lower() for fmt in args.formats.split(",") if fmt.strip()]
    if "svg" not in requested_formats:
        requested_formats = ["svg"] + requested_formats

    backends = detect_export_backends()
    export_results: Dict[str, Any] = {
        "svg": {
            "format": "svg", "exported": True, "path": str(svg_path),
            "backend": "pure_python_stdlib", "bytes": svg_path.stat().st_size,
            "width_mm": width_mm, "height_mm": height_mm,
        }
    }
    for fmt in requested_formats:
        if fmt == "svg":
            continue
        if fmt not in {"png", "pdf"}:
            anomalies.append({
                "code": "unsupported_export_format", "format": fmt, "severity": "warning",
                "message": f"Requested format '{fmt}' is not supported by this exporter.",
            })
            continue
        out_fmt_path = out_dir / f"figure.{fmt}"
        res_exp = export_additional_format(svg_path, out_fmt_path, fmt, int(args.dpi), backends)
        export_results[fmt] = res_exp
        if not res_exp["exported"]:
            anomalies.append({
                "code": "missing_export_backend", "format": fmt, "severity": "warning",
                "message": res_exp["reason"],
            })
            uncertainty.append(res_exp["reason"])

    # Write per-row audit_table.csv
    audit_csv_path = out_dir / "audit_table.csv"
    audit_fieldnames = [
        "source_row_id", "x_raw", "group_raw", "y_raw", "unit_raw",
        "audit_status", "conversion_factor", "normalized_value", "canonical_unit", "reason",
    ]
    with open(audit_csv_path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=audit_fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(audit_rows)

    excluded_by_reason = Counter(a["audit_status"] for a in audit_rows if a["audit_status"] != "included")
    audit_summary = {
        "total_rows": len(raw_rows),
        "included_rows": len(valid_records),
        "excluded_rows": total_excluded,
        "excluded_by_reason": dict(excluded_by_reason),
        "zero_filled": False,
        "imputed": False,
        "allow_negative": allow_negative,
        "allow_negative_source": allow_negative_src,
        "unit_conversion_active": unit_conversion_active,
        "canonical_unit": canonical_unit,
    }

    chart_rule = rules["chart_selection_rules"].get(chart_type, {})

    # Write evidence_map.json
    evidence_map = {
        "schema_version": "2.0.0",
        "case_id": case_id,
        "source": {
            "type": loaded["source_type"], "path": loaded["source_path"], "sha256": loaded["source_sha256"],
            "table": loaded["table"], "query": loaded["query"], "row_id_kind": loaded["row_id_kind"],
            "total_source_rows": len(raw_rows), "valid_plotted_rows": len(valid_records),
        },
        "mapping": {
            "chart_type": chart_type, "orientation": effective_orientation,
            "proportion_mode": proportion_mode, "pooled_active": pooled_active,
            "numerator_col": num_col, "denominator_col": den_col, "rate_scale": rate_scale,
            "x_col": x_col, "y_col": y_col, "group_col": group_col,
            "unit_col": unit_col, "canonical_unit": canonical_unit,
            "allowed_units": allowed_units_raw, "allow_negative": allow_negative,
            "x_unit": x_unit, "y_unit": y_unit,
            "x_scale": provenance_meta["x_scale"], "y_scale": provenance_meta["y_scale"],
            "x_is_date": is_x_date, "error_bar_semantics": effective_error_bar,
            "deduplicate": deduplicate_policy,
        },
        "audit_summary": audit_summary,
        "excluded_row_ids": [a["source_row_id"] for a in audit_rows if a["audit_status"] != "included"],
        "svg_provenance": provenance_meta,
        "elements": evidence_elements,
    }
    evidence_path = out_dir / "evidence_map.json"
    evidence_path.write_text(json.dumps(evidence_map, ensure_ascii=False, indent=2), encoding="utf-8")

    # Write caption.md
    caption_lines = [
        f"### Figure {panel_label}. {fig_title}",
        "",
        f"- **Chart Type & Layout**: `{chart_type}` (`{effective_orientation}` orientation). {chart_rule.get('rationale', '')}",
        f"- **Axes & Units**: X-axis = `{x_axis_label}` ({provenance_meta['x_scale']}); Y-axis = `{y_axis_label or 'Categories'}` ({provenance_meta['y_scale']}).",
        f"- **Data Scope & Audit**: Loaded read-only from `{Path(loaded['source_path']).name}`; included `n = {len(valid_records)}` / `{len(raw_rows)}` source rows (excluded `{total_excluded}`, `zero_filled=false`, `imputed=false`).",
    ]
    if proportion_mode:
        caption_lines.append(
            f"- **Proportion Weighting**: Denominator-weighted rates (`{rate_scale:g} × SUM({num_col}) / SUM({den_col})`), displaying exact `events/n (n=denominator)` per bar"
            + (" and denominator-weighted `Pooled` summary (refusing unweighted average of stratum percentages)." if pooled_active else ".")
        )
    if unit_conversion_active:
        caption_lines.append(
            f"- **Unit Normalization**: Standardized `{unit_col}` to canonical unit `{canonical_unit}` ({len(converted_rows_log)} row(s) converted via SI factor; full per-row trace in `audit_table.csv`)."
        )
    caption_lines.extend([
        f"- **Uncertainty / Error Bars**: {err_note}.",
        "- **Statistical Significance**: No significance stars (`*`, `**`, `***`) or unverified `p`-values were added.",
        f"- **Visual Accessibility**: Okabe-Ito colorblind-safe palette paired with non-color markers (solid/hollow shapes, solid/dashed lines, hatch patterns); canvas `{width_mm:.1f} mm × {height_mm:.1f} mm` (`{preset_name}`).",
    ])
    if ols_result is not None:
        caption_lines.append(
            f"- **Exploratory Linear Fit**: `y = {ols_result['slope']:.4g}x + {ols_result['intercept']:.4g}` (`R² = {ols_result['r_squared']:.4f}`; descriptive only, no inferential claim)."
        )
    if anomalies:
        caption_lines.append(f"- **Recorded Data / Method Anomalies ({len(anomalies)})**:")
        for a in anomalies:
            caption_lines.append(f"  - `[{a['code']}]` ({a['severity']}): {a['message']}")
    else:
        caption_lines.append("- **Recorded Data / Method Anomalies**: None detected.")

    caption_text = "\n".join(caption_lines) + "\n"
    caption_path = out_dir / "caption.md"
    caption_path.write_text(caption_text, encoding="utf-8")

    # Write audit_log.json
    audit_log = {
        "schema_version": "2.0.0",
        "case_id": case_id,
        "python_version": sys.version,
        "source_profile": profile,
        "audit_summary": audit_summary,
        "unit_resolution": {
            "x_col": x_col, "x_unit": x_unit, "x_unit_source": x_unit_src,
            "y_col": y_col, "y_unit": y_unit, "y_unit_source": y_unit_src,
            "unit_col": unit_col, "canonical_unit": canonical_unit,
        },
        "chart_selection": {
            "requested_chart_type": args.chart_type, "requested_intent": args.intent,
            "selected_chart_type": chart_type, "orientation": effective_orientation,
            "proportion_mode": proportion_mode, "pooled_active": pooled_active,
            "rationale": chart_rule.get("rationale"),
            "rejected_alternatives": chart_rule.get("rejected_alternatives", []),
        },
        "accessibility": {
            "palette": "Okabe-Ito (colorblind-safe + redundant solid/hollow markers + solid/dashed lines + hatch)",
            "preset": preset_name, "width_mm": width_mm, "height_mm": height_mm,
            "min_font_pt": min(tick_pt, h_cat_font_pt),
        },
        "export_backends_detected": backends,
        "export_results": export_results,
        "anomalies": anomalies,
        "uncertainty": uncertainty,
        "change_records": change_records,
    }
    audit_path = out_dir / "audit_log.json"
    audit_path.write_text(json.dumps(audit_log, ensure_ascii=False, indent=2), encoding="utf-8")

    # Write reproducible repro_plot.py
    repro_args = [
        "render",
        "--source", str(Path(loaded["source_path"])),
        "--source-type", loaded["source_type"],
        "--chart-type", args.chart_type,
        "--orientation", args.orientation,
        "--error-bar", args.error_bar,
        "--x-scale", args.x_scale,
        "--y-scale", args.y_scale,
        "--preset", preset_name,
        "--formats", args.formats,
        "--dpi", str(args.dpi),
        "--deduplicate", args.deduplicate,
        "--allow-negative", args.allow_negative,
        "--pooled-mode", args.pooled_mode,
        "--rate-scale", str(args.rate_scale),
        "--panel-label", panel_label,
        "--case-id", case_id,
        "--output-dir", str(out_dir),
    ]
    if args.y:
        repro_args += ["--y", args.y]
    if x_col:
        repro_args += ["--x", x_col]
    if group_col:
        repro_args += ["--group", group_col]
    if num_col:
        repro_args += ["--numerator", num_col]
    if den_col:
        repro_args += ["--denominator", den_col]
    if args.unit_col:
        repro_args += ["--unit-col", args.unit_col]
    if args.canonical_unit:
        repro_args += ["--canonical-unit", args.canonical_unit]
    if args.allowed_units:
        repro_args += ["--allowed-units", args.allowed_units]
    if loaded["table"]:
        repro_args += ["--table", loaded["table"]]
    if args.query:
        repro_args += ["--query", args.query]
    if args.x_unit:
        repro_args += ["--x-unit", args.x_unit]
    if args.y_unit:
        repro_args += ["--y-unit", args.y_unit]
    if args.x_label:
        repro_args += ["--x-label", args.x_label]
    if args.y_label:
        repro_args += ["--y-label", args.y_label]
    if args.title:
        repro_args += ["--title", args.title]
    if args.intent:
        repro_args += ["--intent", args.intent]
    if args.width_mm is not None:
        repro_args += ["--width-mm", str(args.width_mm)]
    if args.height_mm is not None:
        repro_args += ["--height-mm", str(args.height_mm)]
    if args.sql_files:
        repro_args += ["--sql-files", args.sql_files]
    if args.case_json:
        repro_args += ["--case-json", str(Path(args.case_json).resolve())]
    if args.show_ols:
        repro_args += ["--show-ols"]
    if args.request_significance:
        repro_args += ["--request-significance"]

    repro_script = (
        "#!/usr/bin/env python3\n"
        '"""Auto-generated reproducible plotting script for verifiable re-execution."""\n'
        "import hashlib\n"
        "import subprocess\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        f"EXPECTED_SOURCE_SHA256 = {loaded['source_sha256']!r}\n"
        f"SOURCE_PATH = Path({str(Path(loaded['source_path']))!r})\n"
        f"PIPELINE_SCRIPT = Path({str(Path(__file__).resolve())!r})\n"
        f"ARGS = {repro_args!r}\n\n"
        "def main() -> None:\n"
        "    h = hashlib.sha256(SOURCE_PATH.read_bytes()).hexdigest()\n"
        "    if h != EXPECTED_SOURCE_SHA256:\n"
        "        raise SystemExit(f'Source SHA-256 mismatch: expected {EXPECTED_SOURCE_SHA256}, got {h}')\n"
        "    cmd = [sys.executable, str(PIPELINE_SCRIPT)] + ARGS\n"
        "    subprocess.run(cmd, check=True)\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )
    repro_path = out_dir / "repro_plot.py"
    repro_path.write_text(repro_script, encoding="utf-8")

    # Determine honest status
    has_blocking_anomaly = any(
        a["severity"] == "error" or a["code"] == "missing_export_backend"
        for a in anomalies
    )
    status = "partial" if has_blocking_anomaly or y_scale_downgraded else "ok"

    sql_paths_list = [p.strip() for p in (args.sql_files or "").split(",") if p.strip()]
    if loaded["query"] and not sql_paths_list:
        sql_dump = out_dir / "executed_query.sql"
        sql_dump.write_text(loaded["query"].strip() + ";\n", encoding="utf-8")
        sql_paths_list = [str(sql_dump)]

    artifacts = {
        "svg": str(svg_path),
        "repro_script": str(repro_path),
        "caption": str(caption_path),
        "evidence_map": str(evidence_path),
        "audit_log": str(audit_path),
        "audit_table_csv": str(audit_csv_path),
        "exports": export_results,
    }

    base_result: Dict[str, Any] = {
        "case_id": case_id,
        "status": status,
        "summary": (
            f"Generated verifiable {chart_type} ({effective_orientation}) SVG from {Path(loaded['source_path']).name} "
            f"(included {len(valid_records)}/{len(raw_rows)} rows, {len(evidence_elements)} traceable elements, "
            f"{len(anomalies)} recorded anomaly/warning item(s))."
        ),
        "chart_spec": {
            "chart_type": chart_type, "orientation": effective_orientation,
            "proportion_mode": proportion_mode, "pooled_active": pooled_active,
            "x_col": x_col, "y_col": y_col, "group_col": group_col,
            "numerator_col": num_col, "denominator_col": den_col,
            "x_unit": x_unit, "y_unit": y_unit,
            "x_scale": provenance_meta["x_scale"], "y_scale": provenance_meta["y_scale"],
            "error_bar_semantics": effective_error_bar, "significance_added": False,
            "preset": preset_name, "width_mm": width_mm, "height_mm": height_mm,
            "rationale": chart_rule.get("rationale"),
            "rejected_alternatives": chart_rule.get("rejected_alternatives", []),
        },
        "sources": [
            {
                "type": loaded["source_type"], "path": loaded["source_path"], "sha256": loaded["source_sha256"],
                "table": loaded["table"], "query": loaded["query"], "row_id_kind": loaded["row_id_kind"],
                "total_rows": len(raw_rows), "valid_rows": len(valid_records),
            }
        ],
        "statistics": stats_summary,
        "audit_summary": audit_summary,
        "audit_rows": audit_rows,
        "caption": caption_text.strip(),
        "anomalies": anomalies,
        "uncertainty": uncertainty,
        "change_records": change_records,
        "artifacts": artifacts,
        "evidence_map_path": str(evidence_path),
        "export_status": export_results,
        "sql_paths": sql_paths_list,
        "output_contract_checked": extract_contract_fields(case_meta),
    }

    contract_fields = extract_contract_fields(case_meta)
    alias_map = {
        "figure_path": str(svg_path),
        "svg_path": str(svg_path),
        "figures": [v["path"] for v in export_results.values() if v.get("exported") and v.get("path")],
        "script_path": str(repro_path),
        "code_path": str(repro_path),
        "caption_path": str(caption_path),
        "figure_caption": caption_text.strip(),
        "chart_type": chart_type,
        "chart_recommendation": base_result["chart_spec"],
        "data_quality": {
            **audit_summary,
            "exact_duplicate_extra_rows": profile["exact_duplicate_extra_rows"],
            "anomalies": anomalies,
        },
        "evidence": {
            "evidence_map_path": str(evidence_path),
            "audit_log_path": str(audit_path),
            "audit_table_csv": str(audit_csv_path),
            "element_count": len(evidence_elements),
        },
        "quality_checks": {
            "zero_baseline_enforced": y_include_zero,
            "colorblind_safe_palette": True,
            "non_color_series_encoding": True,
            "significance_fabricated": False,
            "min_font_pt": min(tick_pt, h_cat_font_pt),
        },
    }
    unmapped_contract_fields = []
    for cf in contract_fields:
        if cf in base_result:
            continue
        if cf in alias_map:
            base_result[cf] = alias_map[cf]
        else:
            unmapped_contract_fields.append(cf)
            base_result[cf] = {
                "status": "requires_case_specific_mapping",
                "note": f"Contract field '{cf}' was declared in case.json; review audit_log.json and evidence_map.json.",
            }
    if unmapped_contract_fields:
        base_result["uncertainty"].append(
            f"Unrecognized output_contract field(s) populated with explicit notice: {unmapped_contract_fields}"
        )

    result_path = out_dir / "result.json"
    result_path.write_text(json.dumps(base_result, ensure_ascii=False, indent=2), encoding="utf-8")
    return base_result


# ---------------------------------------------------------------------------
# Independent Read-Back Verifier
# ---------------------------------------------------------------------------

def fit_linear_axis_from_ticks(ticks: List[Tuple[float, float]]) -> Tuple[float, float, float]:
    if len(ticks) < 2:
        raise ValueError("Need at least 2 rendered ticks to reconstruct axis scale.")
    xs = [t[0] for t in ticks]
    ys = [t[1] for t in ticks]
    mx = statistics.mean(xs)
    my = statistics.mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        raise ValueError("Degenerate tick values (zero variance).")
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    b = my - a * mx
    max_res = max(abs((a * x + b) - y) for x, y in zip(xs, ys))
    return a, b, max_res


def verify_pipeline(args: argparse.Namespace) -> Dict[str, Any]:
    rules = load_rules()
    tol_pt = float(args.tolerance_pt or rules["thresholds"]["max_svg_coord_tolerance_pt"])

    svg_path = Path(args.svg).resolve()
    ev_path = Path(args.evidence_map).resolve()
    res_path = Path(args.result_json).resolve() if args.result_json else None

    ev = json.loads(ev_path.read_text(encoding="utf-8"))
    res_obj = json.loads(res_path.read_text(encoding="utf-8")) if (res_path and res_path.exists()) else None

    src_info = ev["source"]
    src_path = Path(args.source).resolve() if args.source else Path(src_info["path"]).resolve()
    loaded = load_source_readonly(
        src_path,
        source_type=src_info["type"],
        table=args.table if args.table is not None else src_info.get("table"),
        query=args.query if args.query is not None else src_info.get("query"),
    )

    checks: List[Dict[str, Any]] = []
    failures: List[str] = []

    def record_check(name: str, passed: bool, details: Any) -> None:
        checks.append({"check": name, "passed": passed, "details": details})
        if not passed:
            failures.append(f"{name}: {details}")

    record_check("source_sha256_match", loaded["source_sha256"] == src_info["sha256"], {
        "expected": src_info["sha256"], "actual": loaded["source_sha256"],
    })

    row_by_id = {r["_source_row_id"]: r["data"] for r in loaded["rows"]}

    tree = ET.parse(svg_path)
    root = tree.getroot()
    ns_strip = lambda tag: tag.split("}", 1)[-1] if "}" in tag else tag
    vb_parts = [float(x) for x in root.attrib.get("viewBox", "0 0 0 0").split()]
    svg_w_pt = vb_parts[2] if len(vb_parts) == 4 else 0.0
    svg_h_pt = vb_parts[3] if len(vb_parts) == 4 else 0.0
    record_check("svg_xml_root", ns_strip(root.tag) == "svg" and len(vb_parts) == 4 and svg_w_pt > 0 and svg_h_pt > 0, {
        "tag": ns_strip(root.tag), "width": root.attrib.get("width"),
        "height": root.attrib.get("height"), "viewBox": root.attrib.get("viewBox"),
    })

    svg_by_id: Dict[str, ET.Element] = {}
    for elem in root.iter():
        eid = elem.attrib.get("id")
        if eid:
            svg_by_id[eid] = elem

    mapping = ev["mapping"]
    orientation = mapping.get("orientation", "vertical")
    proportion_mode = bool(mapping.get("proportion_mode", False))
    chart_type = mapping["chart_type"]
    x_is_date = bool(mapping.get("x_is_date"))
    num_col = mapping.get("numerator_col")
    den_col = mapping.get("denominator_col")
    rate_scale = float(mapping.get("rate_scale", 100.0))
    unit_col = mapping.get("unit_col")
    canonical_unit = mapping.get("canonical_unit")
    allow_negative = bool(mapping.get("allow_negative", True))
    excluded_rids = set(ev.get("excluded_row_ids", []))

    value_axis = "x" if orientation == "horizontal" else "y"
    if mapping[value_axis + "_scale"] == "linear":
        label = svg_by_id.get(f"axis-{value_axis}-label")
        label_text = "".join(label.itertext()) if label is not None else ""
        record_check("linear_axis_label_consistent",
                     replace_log_axis_claim(label_text, value_axis, "") == label_text,
                     {"axis": value_axis, "label": label_text})

    # Reconstruct numeric axis transform(s) directly from rendered SVG ticks
    ax = bx = ay = by = None
    if orientation == "horizontal":
        val_scale = mapping["x_scale"]
        x_tick_group = svg_by_id.get("axis-x-ticks")
        x_tick_pairs: List[Tuple[float, float]] = []
        if x_tick_group is not None:
            marks = [e for e in x_tick_group if ns_strip(e.tag) == "line" and "tick-mark" in e.attrib.get("class", "")]
            labels = [e for e in x_tick_group if ns_strip(e.tag) == "text" and "tick-label" in e.attrib.get("class", "")]
            for m, lb in zip(marks, labels):
                v_lbl = float((lb.text or "").strip())
                x_svg = float(m.attrib["x1"])
                t_in = math.log10(v_lbl) if val_scale == "log10" else v_lbl
                x_tick_pairs.append((t_in, x_svg))
        ax, bx, x_tick_res = fit_linear_axis_from_ticks(x_tick_pairs)
        record_check("x_axis_ticks_reconstructed", len(x_tick_pairs) >= 2 and x_tick_res <= tol_pt and ax > 0, {
            "tick_count": len(x_tick_pairs), "slope_pt_per_unit": round(ax, 6),
            "intercept_pt": round(bx, 4), "max_tick_fit_residual_pt": round(x_tick_res, 6), "scale": val_scale,
        })

        def pred_val_svg(val: float) -> float:
            assert ax is not None and bx is not None
            return ax * (math.log10(val) if val_scale == "log10" else val) + bx
    else:
        val_scale = mapping["y_scale"]
        y_tick_group = svg_by_id.get("axis-y-ticks")
        y_tick_pairs: List[Tuple[float, float]] = []
        y_tick_label_checks = []
        if y_tick_group is not None:
            marks = [e for e in y_tick_group if ns_strip(e.tag) == "line" and "tick-mark" in e.attrib.get("class", "")]
            labels = [e for e in y_tick_group if ns_strip(e.tag) == "text" and "tick-label" in e.attrib.get("class", "")]
            for m, lb in zip(marks, labels):
                v_lbl = float((lb.text or "").strip())
                v_attr = float(m.attrib["data-tick-value"])
                y_svg = float(m.attrib["y1"])
                y_tick_label_checks.append(abs(v_lbl - v_attr))
                t_in = math.log10(v_lbl) if val_scale == "log10" else v_lbl
                y_tick_pairs.append((t_in, y_svg))
        ay, by, y_tick_res = fit_linear_axis_from_ticks(y_tick_pairs)
        y_ticks_ok = (
            len(y_tick_pairs) >= 2 and y_tick_res <= tol_pt and ay < 0
            and all(diff <= 1e-4 * max(1.0, abs(p[0])) + 1e-6 for diff, p in zip(y_tick_label_checks, y_tick_pairs))
        )
        record_check("y_axis_ticks_reconstructed", y_ticks_ok, {
            "tick_count": len(y_tick_pairs), "slope_pt_per_unit": round(ay, 6),
            "intercept_pt": round(by, 4), "max_tick_fit_residual_pt": round(y_tick_res, 6), "scale": val_scale,
        })

        def pred_val_svg(val: float) -> float:
            assert ay is not None and by is not None
            return ay * (math.log10(val) if val_scale == "log10" else val) + by

        if chart_type in {"trend", "scatter", "histogram"}:
            x_scale = mapping["x_scale"]
            x_tick_group = svg_by_id.get("axis-x-ticks")
            x_tick_pairs = []
            if x_tick_group is not None:
                marks = [e for e in x_tick_group if ns_strip(e.tag) == "line" and "tick-mark" in e.attrib.get("class", "")]
                labels = [e for e in x_tick_group if ns_strip(e.tag) == "text" and "tick-label" in e.attrib.get("class", "")]
                for m, lb in zip(marks, labels):
                    lbl_txt = (lb.text or "").strip()
                    if x_is_date:
                        parsed = parse_date_value(lbl_txt)
                        v_lbl = parsed[0] if parsed else float(m.attrib["data-tick-value"])
                    else:
                        v_lbl = float(lbl_txt)
                    x_svg = float(m.attrib["x1"])
                    t_in = math.log10(v_lbl) if x_scale == "log10" else v_lbl
                    x_tick_pairs.append((t_in, x_svg))
            ax, bx, x_tick_res = fit_linear_axis_from_ticks(x_tick_pairs)
            record_check("x_axis_ticks_reconstructed", len(x_tick_pairs) >= 2 and x_tick_res <= tol_pt and ax > 0, {
                "tick_count": len(x_tick_pairs), "slope_pt_per_unit": round(ax, 6),
                "intercept_pt": round(bx, 4), "max_tick_fit_residual_pt": round(x_tick_res, 6), "scale": x_scale,
            })

            def pred_x_svg(val: float) -> float:
                assert ax is not None and bx is not None
                return ax * (math.log10(val) if x_scale == "log10" else val) + bx

    # Zero-baseline check for bar/histogram/proportion charts
    if (chart_type in {"grouped_comparison", "histogram"} or proportion_mode) and val_scale == "linear":
        tick_vals = [p[0] for p in (x_tick_pairs if orientation == "horizontal" else y_tick_pairs)]
        record_check("zero_baseline_present", min(tick_vals) <= 0.0 <= max(tick_vals), {
            "chart_type": chart_type, "tick_min": min(tick_vals), "tick_max": max(tick_vals),
        })

    # No fabricated significance markers check + SVG text canvas containment check
    sig_re = re.compile(r"(^\s*\*{1,4}\s*$|\bp\s*[<≤=]\s*0?\.\d+|\bn\.s\.\b)", re.IGNORECASE)
    suspicious_texts = []
    overflow_texts = []
    for elem in root.iter():
        if ns_strip(elem.tag) == "text":
            tspans = [c for c in elem if ns_strip(c.tag) == "tspan"]
            lines = [(t.text or "").strip() for t in tspans] if tspans else [(elem.text or "").strip()]
            full_txt = " ".join(l for l in lines if l)
            if full_txt and sig_re.search(full_txt):
                suspicious_texts.append(full_txt)
            # Check canvas containment (skip rotated axis-y-label which is vertical)
            tf = elem.attrib.get("transform", "")
            if "rotate(" not in tf and "x" in elem.attrib and "y" in elem.attrib:
                tx = float(elem.attrib["x"])
                ty = float(elem.attrib["y"])
                fpt = float(elem.attrib.get("font-size", "7.0"))
                anchor = elem.attrib.get("text-anchor", "start")
                max_w = max((est_text_width_pt(ln, fpt) for ln in lines if ln), default=0.0)
                if anchor == "end":
                    x0_t, x1_t = tx - max_w, tx
                elif anchor == "middle":
                    x0_t, x1_t = tx - max_w / 2.0, tx + max_w / 2.0
                else:
                    x0_t, x1_t = tx, tx + max_w
                y_bot_t = ty + (len(lines) - 1) * fpt * 1.18
                if x0_t < -2.0 or x1_t > svg_w_pt + 2.0 or y_bot_t > svg_h_pt + 1.5 or ty - fpt < -2.0:
                    overflow_texts.append({
                        "text": full_txt[:40], "x_bounds": [round(x0_t, 1), round(x1_t, 1)],
                        "y_bot": round(y_bot_t, 1), "canvas": [round(svg_w_pt, 1), round(svg_h_pt, 1)],
                    })

    record_check("no_fabricated_significance_markers", len(suspicious_texts) == 0, {
        "suspicious_text_nodes": suspicious_texts,
    })
    record_check("text_within_canvas_bounds", len(overflow_texts) == 0, {
        "overflow_count": len(overflow_texts), "samples": overflow_texts[:5],
    })

    # Element-by-element independent read-back & geometry check
    def extract_svg_marker_center(node: ET.Element) -> Tuple[float, float]:
        tag = ns_strip(node.tag)
        if tag == "circle":
            return float(node.attrib["cx"]), float(node.attrib["cy"])
        if tag == "rect":
            return (
                float(node.attrib["x"]) + float(node.attrib["width"]) / 2.0,
                float(node.attrib["y"]) + float(node.attrib["height"]) / 2.0,
            )
        if tag == "polygon":
            pts = [tuple(float(v) for v in p.split(",")) for p in node.attrib["points"].strip().split()]
            return statistics.mean(p[0] for p in pts), statistics.mean(p[1] for p in pts)
        if tag == "path":
            nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", node.attrib["d"])]
            return statistics.mean(nums[0::2]), statistics.mean(nums[1::2])
        raise ValueError(f"Unsupported SVG marker tag: {tag}")

    x_col = mapping["x_col"]
    y_col = mapping["y_col"]
    err_sem = mapping["error_bar_semantics"]

    checked_elements = 0
    max_svg_err_pt = 0.0
    max_data_err = 0.0
    element_failures = []
    excluded_leaks = []

    for el in ev["elements"]:
        eid = el["element_id"]
        etype = el["element_type"]
        rids = el.get("source_rows", [])
        svg_node = svg_by_id.get(eid)
        if svg_node is None:
            element_failures.append(f"{eid}: missing in SVG DOM")
            continue

        leaked = [rid for rid in rids if rid in excluded_rids]
        if leaked:
            excluded_leaks.append({"element_id": eid, "leaked_excluded_rows": leaked})

        missing_rids = [rid for rid in rids if rid not in row_by_id]
        if missing_rids:
            element_failures.append(f"{eid}: referenced source row(s) not found: {missing_rids[:5]}")
            continue

        raw_ys: List[float] = []
        raw_xs: List[float] = []
        raw_nums: List[float] = []
        raw_dens: List[float] = []

        for rid in rids:
            rec = row_by_id[rid]
            if proportion_mode and num_col and den_col:
                _, nv = classify_numeric(rec.get(num_col))
                _, dv = classify_numeric(rec.get(den_col))
                if nv is None or dv is None or dv <= 0:
                    element_failures.append(f"{eid}: invalid proportion row {rid}")
                    continue
                raw_nums.append(nv)
                raw_dens.append(dv)
                raw_ys.append(rate_scale * nv / dv)
            else:
                st_y, vy = classify_numeric(rec.get(y_col))
                if st_y != "ok" or vy is None:
                    element_failures.append(f"{eid}: row {rid} has non-numeric y={rec.get(y_col)!r}")
                    continue
                if unit_col and canonical_unit:
                    factor, _, err_m = lookup_unit_conversion(str(rec.get(unit_col) or ""), canonical_unit, rules)
                    if factor is None:
                        element_failures.append(f"{eid}: row {rid} unit conversion failed: {err_m}")
                        continue
                    vy = vy * factor
                if not allow_negative and vy < 0.0:
                    element_failures.append(f"{eid}: row {rid} negative value {vy} leaked despite allow_negative=false")
                    continue
                raw_ys.append(vy)
                if x_col and chart_type in {"trend", "scatter"}:
                    if x_is_date:
                        p_dt = parse_date_value(rec.get(x_col))
                        if p_dt is None:
                            element_failures.append(f"{eid}: row {rid} unparseable date x")
                            continue
                        raw_xs.append(p_dt[0])
                    else:
                        st_x, vx = classify_numeric(rec.get(x_col))
                        if st_x != "ok" or vx is None:
                            element_failures.append(f"{eid}: row {rid} non-numeric x")
                            continue
                        raw_xs.append(vx)

        if not raw_ys and etype != "histogram_bin":
            continue
        checked_elements += 1

        if etype == "bar":
            exp_val = (rate_scale * sum(raw_nums) / sum(raw_dens)) if proportion_mode else statistics.mean(raw_ys)
            d_err = abs(exp_val - float(el["data_y"]))
            if "data-y" in svg_node.attrib:
                d_err = max(d_err, abs(exp_val - float(svg_node.attrib["data-y"])))
            max_data_err = max(max_data_err, d_err)
            if val_scale == "log10":
                # The log bar starts at the lowest decade tick, at the plot edge.
                value_ticks = x_tick_pairs if orientation == "horizontal" else y_tick_pairs
                baseline_svg = min(value_ticks)[1]
            else:
                baseline_svg = pred_val_svg(0.0)
            if orientation == "horizontal":
                exp_x0 = min(pred_val_svg(exp_val), baseline_svg)
                exp_x1 = max(pred_val_svg(exp_val), baseline_svg)
                act_x = float(svg_node.attrib["x"])
                act_w = float(svg_node.attrib["width"])
                s_err = max(abs(act_x - exp_x0), abs((act_x + act_w) - exp_x1))
            else:
                exp_y0 = min(pred_val_svg(exp_val), baseline_svg)
                exp_y1 = max(pred_val_svg(exp_val), baseline_svg)
                act_y = float(svg_node.attrib["y"])
                act_h = float(svg_node.attrib["height"])
                s_err = max(abs(act_y - exp_y0), abs((act_y + act_h) - exp_y1))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt or d_err > 1e-4 * max(1.0, abs(exp_val)):
                element_failures.append(f"{eid}: bar mismatch svg_err={s_err:.3f}pt data_err={d_err:.6g}")

        elif etype == "summary_point":
            exp_val = statistics.median(raw_ys) if el.get("statistic") == "median" else statistics.mean(raw_ys)
            d_err = abs(exp_val - float(el["data_y"]))
            max_data_err = max(max_data_err, d_err)
            act_cx, act_cy = extract_svg_marker_center(svg_node)
            act_coord = act_cx if orientation == "horizontal" else act_cy
            s_err = abs(act_coord - pred_val_svg(exp_val))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt:
                element_failures.append(f"{eid}: summary_point mismatch svg_err={s_err:.3f}pt")

        elif etype == "raw_point":
            exp_y = raw_ys[0]
            d_err = abs(exp_y - float(el["data_y"]))
            max_data_err = max(max_data_err, d_err)
            act_cx, act_cy = extract_svg_marker_center(svg_node)
            act_coord = act_cx if orientation == "horizontal" else act_cy
            s_err = abs(act_coord - pred_val_svg(exp_y))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt:
                element_failures.append(f"{eid}: raw_point mismatch svg_err={s_err:.3f}pt")

        elif etype == "error_bar":
            st_re = compute_group_stats(raw_ys, err_sem)
            if st_re["err_low"] is None or st_re["err_high"] is None:
                element_failures.append(f"{eid}: error_bar rendered despite undefined interval")
                continue
            d_err = max(abs(st_re["err_low"] - float(el["data_y_low"])), abs(st_re["err_high"] - float(el["data_y_high"])))
            max_data_err = max(max_data_err, d_err)
            lines = [c for c in svg_node if ns_strip(c.tag) == "line"]
            main_line = lines[0]
            if orientation == "horizontal":
                act_c1, act_c2 = float(main_line.attrib["x1"]), float(main_line.attrib["x2"])
            else:
                act_c1, act_c2 = float(main_line.attrib["y1"]), float(main_line.attrib["y2"])
            s_err = max(abs(act_c1 - pred_val_svg(st_re["err_low"])), abs(act_c2 - pred_val_svg(st_re["err_high"])))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt:
                element_failures.append(f"{eid}: error_bar mismatch svg_err={s_err:.3f}pt")

        elif etype == "boxplot_box":
            st_re = compute_group_stats(raw_ys, "none")
            act_y, act_h = float(svg_node.attrib["y"]), float(svg_node.attrib["height"])
            s_err = max(abs(act_y - pred_val_svg(st_re["q3"])), abs((act_y + act_h) - pred_val_svg(st_re["q1"])))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > max(tol_pt, 1.0):
                element_failures.append(f"{eid}: boxplot_box mismatch svg_err={s_err:.3f}pt")

        elif etype == "boxplot_median":
            exp_med = statistics.median(raw_ys)
            s_err = abs(float(svg_node.attrib["y1"]) - pred_val_svg(exp_med))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt:
                element_failures.append(f"{eid}: boxplot_median mismatch svg_err={s_err:.3f}pt")

        elif etype == "boxplot_whisker":
            st_re = compute_group_stats(raw_ys, "none")
            lines = [c for c in svg_node if ns_strip(c.tag) == "line"]
            act_y1, act_y2 = float(lines[0].attrib["y1"]), float(lines[0].attrib["y2"])
            s_err = max(abs(act_y1 - pred_val_svg(st_re["whisker_low"])), abs(act_y2 - pred_val_svg(st_re["whisker_high"])))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt:
                element_failures.append(f"{eid}: boxplot_whisker mismatch svg_err={s_err:.3f}pt")

        elif etype == "histogram_bin":
            lo, hi = float(el["x_low"]), float(el["x_high"])
            for val in raw_ys:
                if not (lo - 1e-9 <= val <= hi + 1e-9):
                    element_failures.append(f"{eid}: value {val} outside bin [{lo}, {hi}]")
            act_y, act_h = float(svg_node.attrib["y"]), float(svg_node.attrib["height"])
            s_err = max(abs(act_y - pred_val_svg(float(len(rids)))), abs((act_y + act_h) - pred_val_svg(0.0)))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt:
                element_failures.append(f"{eid}: histogram_bin mismatch svg_err={s_err:.3f}pt")

        elif etype in {"trend_point", "scatter_point"}:
            exp_x = statistics.mean(raw_xs)
            exp_y = statistics.median(raw_ys) if el.get("statistic") == "median" else statistics.mean(raw_ys)
            d_err = max(abs(exp_x - float(el["data_x"])), abs(exp_y - float(el["data_y"])))
            max_data_err = max(max_data_err, d_err)
            act_cx, act_cy = extract_svg_marker_center(svg_node)
            s_err = max(abs(act_cx - pred_x_svg(exp_x)), abs(act_cy - pred_val_svg(exp_y)))
            max_svg_err_pt = max(max_svg_err_pt, s_err)
            if s_err > tol_pt:
                element_failures.append(f"{eid}: {etype} mismatch svg_err={s_err:.3f}pt")

    record_check("no_excluded_rows_plotted", len(excluded_leaks) == 0, {
        "excluded_count": len(excluded_rids), "leaks": excluded_leaks[:5],
    })
    record_check("element_readback_and_coord_verification", len(element_failures) == 0 and checked_elements > 0, {
        "checked_elements": checked_elements, "max_svg_coord_error_pt": round(max_svg_err_pt, 5),
        "tolerance_pt": tol_pt, "max_data_error": max_data_err,
        "failure_count": len(element_failures), "sample_failures": element_failures[:10],
    })

    # Verify result.json contract & real exported binaries (PNG/PDF)
    if res_obj is not None:
        required_base = ["case_id", "status", "sources", "uncertainty", "anomalies", "change_records", "artifacts"]
        missing_base = [k for k in required_base if k not in res_obj]
        contract_req = res_obj.get("output_contract_checked", [])
        missing_contract = [k for k in contract_req if k not in res_obj]
        record_check("result_json_contract_complete", len(missing_base) == 0 and len(missing_contract) == 0, {
            "status": res_obj.get("status"), "missing_base_fields": missing_base,
            "missing_contract_fields": missing_contract, "contract_fields_checked": contract_req,
        })

        exp_map = res_obj.get("export_status") or {}
        target_w_mm = float(ev["svg_provenance"]["width_mm"])
        target_h_mm = float(ev["svg_provenance"]["height_mm"])
        export_check_details = {}
        exports_ok = True
        for fmt in ("png", "pdf"):
            einfo = exp_map.get(fmt)
            if not einfo or not einfo.get("exported"):
                continue
            p = Path(einfo["path"])
            if not p.exists():
                exports_ok = False
                export_check_details[fmt] = "missing_file"
                continue
            if fmt == "png":
                hdr = inspect_png_header(p)
                dim_ok = (
                    hdr.get("valid_png")
                    and abs(float(hdr.get("width_mm", 0)) - target_w_mm) <= 0.6
                    and abs(float(hdr.get("height_mm", 0)) - target_h_mm) <= 0.6
                )
                exports_ok = exports_ok and bool(dim_ok)
                export_check_details["png"] = hdr
            elif fmt == "pdf":
                hdr = inspect_pdf_header(p)
                dim_ok = hdr.get("valid_pdf")
                if "width_mm" in hdr:
                    dim_ok = dim_ok and abs(hdr["width_mm"] - target_w_mm) <= 0.6 and abs(hdr["height_mm"] - target_h_mm) <= 0.6
                exports_ok = exports_ok and bool(dim_ok)
                export_check_details["pdf"] = hdr
        if export_check_details:
            record_check("exported_binaries_verified", exports_ok, export_check_details)

    passed_all = len(failures) == 0
    verify_out = {
        "passed": passed_all, "svg_path": str(svg_path), "source_path": str(src_path),
        "source_type": loaded["source_type"], "chart_type": chart_type, "orientation": orientation,
        "checked_elements": checked_elements, "max_svg_coord_error_pt": round(max_svg_err_pt, 5),
        "max_data_error": max_data_err, "checks": checks, "failures": failures,
    }

    if args.out:
        out_p = Path(args.out).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(verify_out, ensure_ascii=False, indent=2), encoding="utf-8")

    return verify_out


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Verifiable Scientific Data Visualization Pipeline v2 (Pure Python stdlib).")
    sub = p.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Read-only inspect CSV or SQLite data source.")
    p_ins.add_argument("--source", required=True)
    p_ins.add_argument("--source-type", default="auto", choices=["auto", "csv", "sqlite"])
    p_ins.add_argument("--table", default=None)
    p_ins.add_argument("--query", default=None)
    p_ins.add_argument("--out", default=None)

    p_ren = sub.add_parser("render", help="Run read-only audit and generate traceable SVG + artifacts.")
    p_ren.add_argument("--source", required=True)
    p_ren.add_argument("--source-type", default="auto", choices=["auto", "csv", "sqlite"])
    p_ren.add_argument("--table", default=None)
    p_ren.add_argument("--query", default=None)
    p_ren.add_argument("--x", default=None)
    p_ren.add_argument("--y", default=None, help="Numeric Y column (optional when --numerator and --denominator are given).")
    p_ren.add_argument("--group", default=None)
    p_ren.add_argument("--numerator", default=None, help="Event/numerator count column for denominator-weighted proportions.")
    p_ren.add_argument("--denominator", default=None, help="Sample/denominator count column for denominator-weighted proportions.")
    p_ren.add_argument("--rate-scale", type=float, default=100.0, help="Multiplier for numerator/denominator (default 100 for percent).")
    p_ren.add_argument("--pooled-mode", default="auto", choices=["auto", "on", "off"], help="Denominator-weighted pooled summary bar.")
    p_ren.add_argument("--unit-col", default=None, help="Per-row unit column for explicit-contract unit normalization.")
    p_ren.add_argument("--canonical-unit", default=None, help="Target canonical unit for explicit conversion.")
    p_ren.add_argument("--allowed-units", default=None, help="Comma-separated allowed raw units.")
    p_ren.add_argument("--allow-negative", default="auto", choices=["auto", "true", "false"], help="Explicit non-negative domain rule.")
    p_ren.add_argument("--intent", default="")
    p_ren.add_argument("--chart-type", default="auto", choices=["auto", "grouped_comparison", "dot_interval", "boxplot", "histogram", "trend", "scatter"])
    p_ren.add_argument("--orientation", default="auto", choices=["auto", "vertical", "horizontal"])
    p_ren.add_argument("--x-unit", default=None)
    p_ren.add_argument("--y-unit", default=None)
    p_ren.add_argument("--x-label", default=None)
    p_ren.add_argument("--y-label", default=None)
    p_ren.add_argument("--title", default=None)
    p_ren.add_argument("--panel-label", default="A")
    p_ren.add_argument("--error-bar", default="auto_contract", help="Explicit semantics: none, sd, se, ci95, iqr (or auto_contract from case.json; ambiguous tokens flagged & omitted).")
    p_ren.add_argument("--x-scale", default="linear", choices=["linear", "log10"])
    p_ren.add_argument("--y-scale", default="linear", choices=["linear", "log10"])
    p_ren.add_argument("--preset", default="one_half_column", choices=["single_column", "one_half_column", "double_column", "report_wide"])
    p_ren.add_argument("--width-mm", type=float, default=None)
    p_ren.add_argument("--height-mm", type=float, default=None)
    p_ren.add_argument("--formats", default="auto", help="Comma-separated formats (svg,png,pdf) or 'auto' from case.json figure_spec.")
    p_ren.add_argument("--dpi", type=int, default=300)
    p_ren.add_argument("--deduplicate", default="auto", choices=["auto", "keep", "exact"])
    p_ren.add_argument("--sql-files", default=None, help="Optional comma-separated SQL file paths for sql_paths contract field.")
    p_ren.add_argument("--show-ols", action="store_true")
    p_ren.add_argument("--request-significance", action="store_true")
    p_ren.add_argument("--case-json", default=None)
    p_ren.add_argument("--case-id", default=None)
    p_ren.add_argument("--output-dir", required=True)

    p_ver = sub.add_parser("verify", help="Independent read-back verification of SVG, ticks, contracts, and exports.")
    p_ver.add_argument("--svg", required=True)
    p_ver.add_argument("--evidence-map", required=True)
    p_ver.add_argument("--result-json", default=None)
    p_ver.add_argument("--source", default=None)
    p_ver.add_argument("--table", default=None)
    p_ver.add_argument("--query", default=None)
    p_ver.add_argument("--tolerance-pt", type=float, default=None)
    p_ver.add_argument("--out", default=None)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "inspect":
        loaded = load_source_readonly(Path(args.source), source_type=args.source_type, table=args.table, query=args.query)
        prof = profile_dataset(loaded)
        if args.out:
            out_p = Path(args.out).resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(prof, ensure_ascii=False, indent=2))

    elif args.command == "render":
        res = render_pipeline(args)
        print(json.dumps({
            "case_id": res["case_id"], "status": res["status"], "summary": res["summary"],
            "svg": res["artifacts"]["svg"], "anomalies_count": len(res["anomalies"]),
            "exports": {k: v.get("exported") for k, v in res["export_status"].items()},
        }, ensure_ascii=False, indent=2))

    elif args.command == "verify":
        ver = verify_pipeline(args)
        print(json.dumps({
            "passed": ver["passed"], "checked_elements": ver["checked_elements"],
            "max_svg_coord_error_pt": ver["max_svg_coord_error_pt"], "failures": ver["failures"],
        }, ensure_ascii=False, indent=2))
        if not ver["passed"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
