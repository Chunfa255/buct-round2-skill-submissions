"""Read-only input discovery, SHA-256 snapshotting, encoding & layout forensics. Python 3.9+, stdlib only."""
import argparse
import csv
import hashlib
import io
import json
import re
import shutil
import sys
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

# Import shared helpers from sibling clean.py
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import clean as _clean  # noqa: E402

TABULAR_EXTS = {".csv", ".tsv", ".txt", ".json", ".jsonl", ".xlsx", ".xlsm", ".xls"}
AMBIGUOUS_DOMAIN_TOKENS = {"Na", "None", "N", "NA", "N/A", "ND", "n.d.", "TRACE", "NULL", "null", "nan", "NaN", "-999", "−999", "-9999", "9999"}
UNIT_HINT_RE = re.compile(
    r"^(?:[°℃℉]|%|[‰]|ppm|ppb|mg/L|ug/L|μg/L|µg/L|mg/mL|ug/mL|μg/mL|µg/mL|g/L|kg|g|mg|ug|μg|µg|"
    r"m|cm|mm|um|μm|µm|nm|km|L|mL|uL|μL|µL|s|ms|min|h|hr|d|K|°C|°F|Pa|kPa|MPa|mPa|M|mM|uM|μM|µM|nM|S|mS|"
    r"\([A-Za-z°μµ%/·^-]+\)|[-—–]|)$"
)
FOOTER_HINT_RE = re.compile(r"^(?:note|source|total|sum|footnote|legend|注[：:]|备注|合计|来源|说明)", re.I)
CASE_SENSITIVE_PAIRS = [("mM", "mm"), ("MPa", "mPa"), ("mS", "ms"), ("M", "m"), ("K", "k")]


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def safe_rel(path, root):
    rel = path.resolve().relative_to(root.resolve())
    if ".." in rel.parts:
        raise ValueError(f"path traversal refused: {path}")
    return rel


def snapshot_file(src, root, snap_root):
    rel = safe_rel(src, root)
    dst = snap_root / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    dst.write_bytes(data)
    return dict(
        source=str(src),
        relative=str(rel),
        snapshot=str(dst),
        bytes=len(data),
        sha256=sha256_bytes(data),
    )


def _scan_values(rows_iter):
    stats = Counter()
    ambig = Counter()
    excel_errs = Counter()
    formula_risks = []
    unit_tokens = set()
    zero_count = 0
    leading_zero_ids = 0
    for r_ref, cells in rows_iter:
        for val in cells:
            s = str(val).strip()
            if not s:
                continue
            if s in AMBIGUOUS_DOMAIN_TOKENS:
                ambig[s] += 1
            if s.upper() in _clean.EXCEL_ERRORS:
                excel_errs[s] += 1
            if re.fullmatch(r"[+-]?0+(?:\.0+)?", s):
                zero_count += 1
            if "\u2212" in s or "\uff0d" in s:
                stats["unicode_minus"] += 1
            if "±" in s or "+/-" in s:
                stats["uncertainty_plus_minus"] += 1
            if "–" in s or "—" in s:
                stats["en_em_dash_interval"] += 1
            if re.match(r"^(?:<=|>=|≤|≥|<|>)\s*[0-9]", s):
                stats["censored_bound"] += 1
            if re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?", s):
                stats["thousands_comma"] += 1
            if re.fullmatch(r"0[0-9]{2,}", s):
                leading_zero_ids += 1
            if "\u00b5" in s:
                stats["micro_sign_u00b5"] += 1
            if "\u03bc" in s:
                stats["greek_mu_u03bc"] += 1
            if s[0] in ("=", "@") or _clean.FORMULA_PREFIX_RE.match(s):
                if len(formula_risks) < 10:
                    formula_risks.append(dict(ref=r_ref, sample=s[:40]))
            if len(s) <= 12 and s in {"mM", "mm", "MPa", "mPa", "mS", "ms", "M", "m", "K", "k"}:
                unit_tokens.add(s)
    collisions = [pair for pair in CASE_SENSITIVE_PAIRS if pair[0] in unit_tokens and pair[1] in unit_tokens]
    return dict(
        zero_literal_count=zero_count,
        leading_zero_id_like=leading_zero_ids,
        ambiguous_domain_tokens=dict(ambig.most_common(20)),
        excel_errors=dict(excel_errs.most_common(20)),
        semantic_signals=dict(stats),
        formula_risk_samples=formula_risks,
        case_sensitive_unit_pairs=collisions,
    )


def _guess_delimiter(text, ext):
    if ext == ".tsv":
        return "\t"
    lines = [ln for ln in text.splitlines()[:25] if ln.strip()]
    best_sep, best_score = ",", (-1, -1)
    for sep in (",", "\t", ";", "|"):
        try:
            widths = [len(r) for r in csv.reader(io.StringIO("\n".join(lines), newline=""), delimiter=sep, strict=True)]
        except csv.Error:
            continue
        if not widths or max(widths) <= 1:
            continue
        mode_w, freq = Counter(widths).most_common(1)[0]
        score = (freq, mode_w)
        if score > best_score:
            best_sep, best_score = sep, score
    return best_sep


def inspect_text_table(path, data):
    ext = path.suffix.lower()
    if not data:
        return dict(format="empty", error="zero_byte_file")
    try:
        enc, det = _clean.detect_encoding(data)
    except ValueError as err:
        return dict(format=ext.lstrip(".") or "text", unreadable=True, error=str(err))
    decoded = data.decode(enc)
    enc_audit = _clean.audit_decoded_text(decoded, enc)
    enc_audit.update(det)
    sep = _guess_delimiter(decoded, ext)
    _clean._set_csv_limit()
    try:
        reader = csv.reader(io.StringIO(decoded, newline=""), delimiter=sep, strict=True)
        recs = [(reader.line_num, row) for row in reader]
    except csv.Error as err:
        return dict(format="delimited", encoding_audit=enc_audit, delimiter=sep, csv_error=str(err))

    if not recs:
        return dict(format="delimited", encoding_audit=enc_audit, delimiter=sep, error="no_records")

    width_counts = Counter(len(r) for _, r in recs if any(c.strip() for c in r))
    dominant_width = width_counts.most_common(1)[0][0] if width_counts else 0
    header_idx = next((i for i, (_, r) in enumerate(recs) if len(r) == dominant_width and dominant_width > 1), 0)
    header_rn, header = recs[header_idx]
    preamble_lines = [dict(line=rn, sample=sep.join(r)[:100]) for rn, r in recs[:header_idx]]

    units_row = None
    data_start = header_idx + 1
    if data_start < len(recs):
        rn_u, row_u = recs[data_start]
        non_empty = [c.strip() for c in row_u if c.strip()]
        if non_empty and len(row_u) == len(header):
            unit_hits = sum(1 for c in row_u if UNIT_HINT_RE.match(c.strip()))
            if unit_hits == len(row_u) and any(c.strip() for c in row_u) and not all(re.fullmatch(r"[0-9.+-]+", c.strip()) for c in non_empty):
                units_row = dict(line=rn_u, values=row_u)
                data_start += 1

    blank_lines, footer_lines, comment_lines, ragged_lines = [], [], [], []
    data_recs = []
    for rn, row in recs[data_start:]:
        if all(not c.strip() for c in row):
            blank_lines.append(rn)
        elif row and row[0].lstrip().startswith("#"):
            comment_lines.append(dict(line=rn, sample=sep.join(row)[:100]))
        elif FOOTER_HINT_RE.search(sep.join(row).strip()) and (len(row) != len(header) or any(not c.strip() for c in row[1:])):
            footer_lines.append(dict(line=rn, sample=sep.join(row)[:100]))
        elif len(row) != len(header):
            ragged_lines.append(dict(line=rn, width=len(row), expected=len(header), sample=sep.join(row)[:100]))
        else:
            data_recs.append((rn, row))

    dup_headers = [h for h, c in Counter(header).items() if c > 1]
    padded_headers = [repr(h) for h in header if h != h.strip()]
    empty_headers = sum(1 for h in header if not h.strip())
    scan = _scan_values((f"L{rn}", r) for rn, r in data_recs[:5000])
    return dict(
        format="tsv" if sep == "\t" else "csv",
        encoding_audit=enc_audit,
        delimiter=sep,
        total_records=len(recs),
        data_row_count=len(data_recs),
        candidate_header_row=header_rn,
        headers=header,
        header_issues=dict(duplicates=dup_headers, padded=padded_headers, empty_count=empty_headers),
        preamble_lines=preamble_lines,
        units_row_candidate=units_row,
        blank_lines=blank_lines[:30],
        comment_lines=comment_lines[:10],
        footer_candidates=footer_lines[:10],
        ragged_lines=ragged_lines[:10],
        sample_rows=[dict(line=rn, row=r) for rn, r in data_recs[:5]],
        scan=scan,
    )


def inspect_json_table(path, data):
    ext = path.suffix.lower()
    try:
        enc, det = _clean.detect_encoding(data)
        decoded = data.decode(enc)
    except ValueError as err:
        return dict(format=ext.lstrip("."), unreadable=True, error=str(err))
    enc_audit = _clean.audit_decoded_text(decoded, enc)
    enc_audit.update(det)
    try:
        if ext == ".jsonl":
            objs = [_clean.load(ln.encode("utf-8"), str) for ln in decoded.splitlines() if ln.strip()]
            rec_path = None
        else:
            obj = json.loads(decoded, object_pairs_hook=_clean.unique, parse_float=str,
                             parse_constant=lambda x: _clean.require(False, "nonfinite JSON"))
            if isinstance(obj, list):
                objs, rec_path = obj, None
            elif isinstance(obj, dict):
                list_keys = [k for k, v in obj.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
                if len(list_keys) == 1:
                    rec_path = list_keys[0]
                    objs = obj[rec_path]
                else:
                    return dict(format="json", encoding_audit=enc_audit, top_level_keys=list(obj.keys()), is_table=False)
            else:
                return dict(format="json", encoding_audit=enc_audit, is_table=False)
    except Exception as err:
        return dict(format=ext.lstrip("."), encoding_audit=enc_audit, parse_error=str(err))
    keys = []
    seen = set()
    for o in objs:
        if isinstance(o, dict):
            for k in o:
                if k not in seen:
                    seen.add(k)
                    keys.append(k)
    scan = _scan_values((f"R{i}", [o.get(k, "") for k in keys]) for i, o in enumerate(objs[:5000], 1) if isinstance(o, dict))
    return dict(
        format=ext.lstrip("."),
        encoding_audit=enc_audit,
        is_table=True,
        records_path=rec_path,
        data_row_count=len(objs),
        headers=keys,
        sample_rows=objs[:3],
        scan=scan,
    )


def inspect_xlsx(path, data):
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            wb = _clean._safe_xml_frombytes(_clean._read_zip_member(zf, "xl/workbook.xml"), "xl/workbook.xml")
            sheet_names = [el.attrib.get("name", "") for el in wb.iter() if _clean._local_tag(el.tag) == "sheet"]
        sheets_info = {}
        for sn in sheet_names:
            rows, meta = _clean.load_xlsx_sheet(data, sheet_name=sn)
            hdr = rows[0][1] if rows else []
            scan = _scan_values((f"{sn}!{rn}", r) for rn, r in rows[1:2001])
            sheets_info[sn] = dict(
                row_count=len(rows),
                headers=hdr,
                date1904=meta["date1904"],
                uncached_formulas=len(meta["uncached_formulas"]),
                error_cells=meta["error_cells"][:10],
                sample_rows=[dict(row=rn, values=r) for rn, r in rows[:4]],
                scan=scan,
            )
        return dict(format="xlsx", sheet_names=sheet_names, sheets=sheets_info)
    except Exception as err:
        return dict(format="xlsx", unreadable=True, error=str(err))


def inspect_dir(input_dir, work_dir, case_path=None, task_path=None):
    input_dir = Path(input_dir).resolve()
    work_dir = Path(work_dir).resolve()
    snap_root = work_dir / "snapshots"
    work_dir.mkdir(parents=True, exist_ok=True)
    snap_root.mkdir(parents=True, exist_ok=True)

    files = sorted(p for p in input_dir.rglob("*") if p.is_file() and not p.name.startswith("."))
    manifest = []
    tables = {}
    docs = {}
    unreadable = []
    case_info = None

    for p in files:
        snap = snapshot_file(p, input_dir, snap_root)
        manifest.append(snap)
        data = p.read_bytes()
        ext = p.suffix.lower()
        rel = snap["relative"]

        if p.name == "case.json" or (case_path and p.resolve() == Path(case_path).resolve()):
            try:
                cobj = _clean.load(data)
                case_info = dict(
                    path=rel,
                    case_id=cobj.get("case_id"),
                    output_contract=cobj.get("output_contract"),
                    top_keys=list(cobj.keys()) if isinstance(cobj, dict) else [],
                )
            except Exception as err:
                unreadable.append(dict(file=rel, reason=f"case.json parse error: {err}"))
            continue

        if ext in (".xlsx", ".xlsm"):
            info = inspect_xlsx(p, data)
            tables[rel] = info
            if info.get("unreadable"):
                unreadable.append(dict(file=rel, reason=info.get("error", "unreadable")))
        elif ext == ".xls":
            unreadable.append(dict(file=rel, reason=".xls legacy binary unsupported by stdlib; convert to .xlsx/CSV"))
        elif ext in (".json", ".jsonl"):
            info = inspect_json_table(p, data)
            if info.get("is_table"):
                tables[rel] = info
            else:
                docs[rel] = dict(bytes=len(data), preview=data.decode("utf-8-sig", errors="replace")[:500])
        elif ext in (".csv", ".tsv", ".txt"):
            # Treat .md / small prose docs separately; .csv/.tsv always as table.
            info = inspect_text_table(p, data)
            if info.get("unreadable") or info.get("error"):
                unreadable.append(dict(file=rel, reason=info.get("error", "unreadable")))
            tables[rel] = info
        elif ext in (".md", ".yaml", ".yml"):
            txt = data.decode("utf-8-sig", errors="replace")
            docs[rel] = dict(chars=len(txt), truncated=len(txt) > 1200, preview=txt[:1200])

    profile = dict(
        input_dir=str(input_dir),
        work_dir=str(work_dir),
        file_count=len(manifest),
        manifest=manifest,
        case=case_info,
        tables=tables,
        docs=docs,
        unreadable_files=unreadable,
    )
    (work_dir / "case_profile.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Emit concise, actionable case_brief.md
    lines = ["# Case Inspection Brief", ""]
    lines.append(f"- Input dir: `{input_dir}` ({len(manifest)} files snapshotted to `{snap_root}`)")
    if case_info:
        lines.append(f"- Case ID: `{case_info.get('case_id')}`")
        oc = case_info.get("output_contract")
        enum = _clean.contract_status_enum(oc)
        lines.append(f"- Status enum: `{enum}`" if enum else "- Status enum: not explicitly enumerated (read full contract!)")
    if unreadable:
        lines.append("\n## Unreadable / Unsupported Files")
        for u in unreadable:
            lines.append(f"- `{u['file']}`: {u['reason']}")
    lines.append("\n## Tabular Inputs")
    for rel, info in tables.items():
        fmt = info.get("format")
        if fmt == "xlsx":
            lines.append(f"- `{rel}` (xlsx, sheets={info.get('sheet_names')})")
            for sn, si in info.get("sheets", {}).items():
                lines.append(f"  - Sheet `{sn}`: {si['row_count']} rows, headers={si['headers']}, date1904={si['date1904']}, uncached_formulas={si['uncached_formulas']}, error_cells={len(si['error_cells'])}")
        else:
            ea = info.get("encoding_audit", {})
            lines.append(f"- `{rel}` ({fmt}, enc={ea.get('detected', ea.get('encoding'))}, conf={ea.get('confidence')}, rows={info.get('data_row_count')}, header_row={info.get('candidate_header_row', 1)})")
            if info.get("headers"):
                lines.append(f"  - Headers: `{info['headers']}`")
            if info.get("preamble_lines"):
                lines.append(f"  - Preamble lines: {len(info['preamble_lines'])}")
            if info.get("units_row_candidate"):
                lines.append(f"  - Units row candidate: line {info['units_row_candidate']['line']} -> `{info['units_row_candidate']['values']}`")
            if info.get("blank_lines") or info.get("footer_candidates") or info.get("ragged_lines"):
                lines.append(f"  - Layout alerts: blanks={info.get('blank_lines')}, footers={len(info.get('footer_candidates', []))}, ragged={len(info.get('ragged_lines', []))}")
            if ea.get("mojibake_hits") or ea.get("control_char_count") or ea.get("invisible_char_count"):
                lines.append(f"  - Post-decode alerts: mojibake={ea.get('mojibake_hits')}, controls={ea.get('control_char_count')}, invisible={ea.get('invisible_char_count')}")
            scan = info.get("scan", {})
            if scan.get("ambiguous_domain_tokens"):
                lines.append(f"  - Ambiguous domain tokens (protect Na/None/-999): `{scan['ambiguous_domain_tokens']}`")
            if scan.get("excel_errors"):
                lines.append(f"  - Excel errors: `{scan['excel_errors']}`")
            if scan.get("zero_literal_count"):
                lines.append(f"  - Literal zeros present: {scan['zero_literal_count']} (DO NOT treat as missing)")
            if scan.get("case_sensitive_unit_pairs"):
                lines.append(f"  - Case-sensitive unit pairs: `{scan['case_sensitive_unit_pairs']}`")
            if scan.get("semantic_signals"):
                lines.append(f"  - Numeric/text signals: `{scan['semantic_signals']}`")
    if docs:
        lines.append("\n## Documents")
        for rel, d in docs.items():
            lines.append(f"- `{rel}` ({d.get('chars', d.get('bytes'))} chars/bytes, truncated={d.get('truncated', False)})")
    lines.append("\n## Next Steps")
    lines.append("1. Read full `case.json`, `task.md`, and data dictionary before authoring `/app/work/rules.json`.")
    lines.append("2. Run `python3 clean.py --input <snapshot> --rules /app/work/rules.json --case /input/case.json --out /app/work/pass1`.")
    lines.append("3. Run `python3 verify_and_emit.py --work-dir /app/work --clean-dir /app/work/pass1 --out-dir /app/output --case /input/case.json`.")
    (work_dir / "case_brief.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--case", type=Path)
    parser.add_argument("--task", type=Path)
    args = parser.parse_args()
    prof = inspect_dir(args.input_dir, args.work_dir, args.case, args.task)
    print(json.dumps(dict(
        ok=True,
        file_count=prof["file_count"],
        tables=list(prof["tables"]),
        unreadable=len(prof["unreadable_files"]),
        profile=str(Path(args.work_dir) / "case_profile.json"),
        brief=str(Path(args.work_dir) / "case_brief.md"),
    ), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps(dict(ok=False, error=f"{type(error).__name__}: {error}"), ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
