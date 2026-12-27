"""Independent disk-readback verifier, Markdown report builder, and output_contract auditor.

Advisory by default (exit 0 unless --strict is given). Python 3.9+, stdlib only.
"""
import argparse
import csv
import hashlib
import io
import json
import platform
import re
import sys
from collections import Counter
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import clean as _clean  # noqa: E402

PLACEHOLDER_RE = re.compile(r"\b(?:TODO|TBD|FIXME|PLACEHOLDER|pending_contract)\b", re.I)
CENSORED_RE = re.compile(r"^(?:<=|>=|<|>)\s*[+-]?[0-9]")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CORE_MANIFEST_FILES = ("clean.csv", "review.csv", "audit.jsonl", "report.json", "rules.json", "clean.py")


def sha256_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_zero(val):
    return _clean.is_zero_text(val)


def read_and_profile_csv(csv_path, keys=None):
    _clean._set_csv_limit()
    data = csv_path.read_bytes()
    text = data.decode("utf-8-sig")
    enc_audit = _clean.audit_decoded_text(text, "utf-8")
    errors, warnings = [], []
    if enc_audit["nul_count"] or enc_audit["replacement_char_count"]:
        errors.append(f"{csv_path.name}: decode errors nul={enc_audit['nul_count']} fffd={enc_audit['replacement_char_count']}")
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    header = next(reader, None)
    if not header or any(not h for h in header) or len(set(header)) != len(header):
        errors.append(f"{csv_path.name}: empty or duplicate header")
        return dict(path=str(csv_path), sha256=sha256_file(csv_path), rows=0, columns=[], parsed_rows=[], errors=errors, warnings=warnings)
    rows = []
    for rec in reader:
        if len(rec) != len(header):
            errors.append(f"{csv_path.name}:{reader.line_num}: wrong width {len(rec)} != {len(header)}")
            continue
        rows.append(dict(zip(header, rec)))
    col_stats = {}
    excel_leaks = {}
    formula_risks = []
    for col in header:
        blank = sum(1 for r in rows if r[col] == "")
        zero = sum(1 for r in rows if _is_zero(r[col]))
        censored = sum(1 for r in rows if CENSORED_RE.match(r[col].strip()))
        uncert = sum(1 for r in rows if "±" in r[col])
        ex_err = [r[col] for r in rows if r[col].strip().upper() in _clean.EXCEL_ERRORS]
        if ex_err:
            excel_leaks[col] = dict(Counter(ex_err))
        for i, r in enumerate(rows, 2):
            v = r[col]
            st = v.lstrip(" \t\r")
            if v and (v[0] in ("=", "@", "\t", "\r") or (st and st[0] in ("=", "@")) or _clean.FORMULA_PREFIX_RE.match(st)):
                if len(formula_risks) < 20:
                    formula_risks.append(dict(line=i, field=col, prefix=v[0]))
        col_stats[col] = dict(
            non_empty=len(rows) - blank,
            blank=blank,
            blank_rate=(blank / len(rows)) if rows else None,
            literal_zero=zero,
            censored=censored,
            uncertainty=uncert,
            denominator=len(rows),
        )
    if excel_leaks:
        warnings.append(f"Excel error literals remain in {csv_path.name}: {excel_leaks}")
    dup_keys = 0
    if keys:
        missing_k = [k for k in keys if k not in header]
        if missing_k:
            errors.append(f"Specified key columns missing from {csv_path.name}: {missing_k}")
        else:
            seen = Counter(tuple(r[k] for k in keys) for r in rows)
            dup_keys = sum(c - 1 for c in seen.values() if c > 1)
            empty_keys = sum(1 for r in rows if any(not r[k] for k in keys))
            if dup_keys:
                warnings.append(f"Duplicate keys found in {csv_path.name}: {dup_keys}")
            if empty_keys:
                warnings.append(f"Empty key values found in {csv_path.name}: {empty_keys}")
    return dict(
        path=str(csv_path),
        sha256=sha256_file(csv_path),
        rows=len(rows),
        columns=header,
        parsed_rows=rows,
        encoding_audit=enc_audit,
        column_stats=col_stats,
        excel_error_leaks=excel_leaks,
        formula_risk_cells=formula_risks,
        duplicate_key_excess=dup_keys,
        errors=errors,
        warnings=warnings,
    )


def verify_run_manifest(clean_dir, run_obj, require_case=False):
    """Strictly verify run.json and EVERY sha256-declared artifact on disk."""
    errors = []
    verified_hashes = {}
    if not isinstance(run_obj, dict):
        return False, ["run.json missing or not a JSON object"], verified_hashes
    if run_obj.get("verified") is not True:
        errors.append(f"run.json verified flag is not True (got {run_obj.get('verified')!r})")
    declared = run_obj.get("sha256")
    if not isinstance(declared, dict) or not declared:
        return False, errors + ["run.json sha256 manifest missing, empty, or not an object"], verified_hashes

    required = list(CORE_MANIFEST_FILES)
    if require_case:
        required.append("case.json")
    for req_name in required:
        if req_name not in declared:
            errors.append(f"run.json sha256 manifest missing required artifact: {req_name}")

    root = clean_dir.resolve()
    for fname, expected in declared.items():
        if not isinstance(fname, str) or not fname or "/" in fname or "\\" in fname or fname in (".", ".."):
            errors.append(f"Invalid manifest artifact name: {fname!r}")
            continue
        if not isinstance(expected, str) or not SHA256_RE.match(expected):
            errors.append(f"Invalid SHA-256 digest declared for {fname}: {expected!r}")
            continue
        target = clean_dir / fname
        if target.is_symlink():
            errors.append(f"Manifest artifact is a symlink (refused): {fname}")
            continue
        try:
            resolved = target.resolve()
            resolved.relative_to(root)
        except ValueError:
            errors.append(f"Manifest artifact escapes clean_dir: {fname}")
            continue
        if not target.exists() or not target.is_file():
            errors.append(f"Manifest artifact missing on disk: {fname}")
            continue
        actual = sha256_file(target)
        if actual != expected:
            errors.append(f"Manifest SHA-256 mismatch for {fname}: expected {expected}, got {actual}")
        else:
            verified_hashes[fname] = actual

    return len(errors) == 0, errors, verified_hashes


def verify_run_artifacts_consistency(clean_dir, report_obj, rules_obj, run_result_obj, case_obj, case_loaded):
    """Cross-verify clean.csv, review.csv, audit.jsonl, report.json, and result.json row-for-row."""
    errors = []
    if not isinstance(report_obj, dict):
        return False, ["report.json missing or not a JSON object"]
    if not isinstance(rules_obj, dict) or not isinstance(rules_obj.get("fields"), dict):
        return False, ["rules.json missing or malformed"]

    audit_path = clean_dir / "audit.jsonl"
    review_path = clean_dir / "review.csv"
    run_clean_path = clean_dir / "clean.csv"
    for p in (audit_path, review_path, run_clean_path):
        if not p.exists() or not p.is_file():
            errors.append(f"Required run artifact missing: {p.name}")
    if errors:
        return False, errors

    audit_rows = []
    try:
        raw_lines = audit_path.read_bytes().splitlines()
        for ln, raw_line in enumerate(raw_lines, 1):
            rec = _clean.load(raw_line)
            if not isinstance(rec, dict) or "ref" not in rec or "status" not in rec or not isinstance(rec.get("values"), dict):
                errors.append(f"audit.jsonl:{ln}: malformed audit record")
                continue
            audit_rows.append(rec)
    except Exception as err:
        return False, [f"audit.jsonl unreadable: {err}"]

    try:
        _clean._set_csv_limit()
        with run_clean_path.open(encoding="utf-8", newline="") as f:
            clean_rows = list(csv.DictReader(f, strict=True))
    except Exception as err:
        return False, [f"clean.csv unreadable: {err}"]

    try:
        with review_path.open(encoding="utf-8", newline="") as f:
            review_rows = list(csv.DictReader(f, strict=True))
    except Exception as err:
        return False, [f"review.csv unreadable: {err}"]

    names = list(rules_obj["fields"])
    out_cols = list(rules_obj.get("output_column_order", names))
    expected_kept = [r for r in audit_rows if r["status"] == "kept"]
    if rules_obj.get("duplicate_policy", {}).get("sort_output"):
        expected_kept.sort(key=lambda r: (tuple(r["values"][k] for k in rules_obj["keys"]), _clean._canonical_row_tie(r)))
    expected_review = [r for r in audit_rows if r["status"] != "kept"]

    if report_obj.get("accounting_ok") is not True:
        errors.append("report.json accounting_ok is not True")
    if len(audit_rows) != report_obj.get("input_rows"):
        errors.append(f"audit.jsonl row count {len(audit_rows)} != report input_rows {report_obj.get('input_rows')}")
    if len(clean_rows) != report_obj.get("clean_rows") or len(clean_rows) != len(expected_kept):
        errors.append(
            f"clean.csv rows {len(clean_rows)} != report {report_obj.get('clean_rows')} / audit kept {len(expected_kept)}"
        )
    if len(review_rows) != report_obj.get("review_rows") or len(review_rows) != len(expected_review):
        errors.append(
            f"review.csv rows {len(review_rows)} != report {report_obj.get('review_rows')} / audit review {len(expected_review)}"
        )

    if len(clean_rows) == len(expected_kept):
        for idx, (act, exp) in enumerate(zip(clean_rows, expected_kept), 1):
            missing_cols = [c for c in out_cols if c not in act]
            if missing_cols:
                errors.append(f"clean.csv missing expected column(s): {missing_cols}")
                break
            act_core = {c: act[c] for c in out_cols}
            exp_core = {c: exp["values"].get(c) for c in out_cols}
            if act_core != exp_core:
                diff = [c for c in out_cols if act_core[c] != exp_core[c]]
                errors.append(f"clean.csv row {idx} (ref={exp['ref']}) disagrees with audit.jsonl on column(s) {diff}")
                if len(errors) >= 10:
                    break

    if [(r.get("ref"), r.get("status")) for r in review_rows] != [(r["ref"], r["status"]) for r in expected_review]:
        errors.append("review.csv ref/status sequence disagrees with audit.jsonl")

    if len(review_rows) == len(expected_review):
        for idx, (act, exp) in enumerate(zip(review_rows, expected_review), 1):
            for field in ("issues", "raw"):
                try:
                    parsed = _clean.load(act[field].encode("utf-8"))
                except Exception as err:
                    errors.append(f"review.csv row {idx} invalid {field}: {err}")
                    continue
                if parsed != exp.get(field):
                    errors.append(f"review.csv row {idx} {field} disagrees with audit.jsonl")
    clean_fields = report_obj.get("clean_fields", {})
    for col in names:
        if col in clean_fields and all(col in r for r in clean_rows):
            act_blank = sum(1 for r in clean_rows if not r[col])
            if act_blank != clean_fields[col].get("blank"):
                errors.append(f"clean.csv blank count mismatch on {col}: disk={act_blank} vs report={clean_fields[col].get('blank')}")
    for col, exp_zero in (report_obj.get("zero_values") or {}).items():
        if all(col in r for r in clean_rows):
            act_zero = sum(1 for r in clean_rows if _is_zero(r[col]))
            if act_zero != exp_zero:
                errors.append(f"clean.csv zero_values mismatch on {col}: disk={act_zero} vs report={exp_zero}")

    if not isinstance(run_result_obj, dict):
        errors.append("clean_dir/result.json missing or not a JSON object")
    else:
        if run_result_obj.get("execution_succeeded") is not True:
            errors.append("clean_dir/result.json execution_succeeded is not True")
        if run_result_obj.get("input_rows") != report_obj.get("input_rows"):
            errors.append(f"clean_dir/result.json input_rows {run_result_obj.get('input_rows')} != report {report_obj.get('input_rows')}")
        if run_result_obj.get("clean_rows") != report_obj.get("clean_rows"):
            errors.append(f"clean_dir/result.json clean_rows {run_result_obj.get('clean_rows')} != report {report_obj.get('clean_rows')}")
        exp_unres = report_obj.get("unresolved", [])
        if run_result_obj.get("has_unresolved") is not bool(exp_unres):
            errors.append("clean_dir/result.json has_unresolved disagrees with report.json unresolved")
        if run_result_obj.get("unresolved") != exp_unres:
            errors.append("clean_dir/result.json unresolved payload disagrees with report.json")
        if case_loaded and case_obj.get("output_contract") is not None:
            contract = case_obj["output_contract"]
            exp_status = _clean.status_literal(contract, bool(exp_unres), rules_obj.get("status_values", {}))
            act_status = run_result_obj.get("status")
            enum_opts = _clean.contract_status_enum(contract)
            if exp_status is not None and act_status != exp_status:
                errors.append(f"clean_dir/result.json status {act_status!r} != expected {exp_status!r}")
            elif enum_opts is not None and act_status is not None and act_status not in enum_opts:
                errors.append(f"clean_dir/result.json status {act_status!r} not in contract enum {enum_opts}")

    return len(errors) == 0, errors


def _check_json_type(val, expected):
    if isinstance(expected, list):
        return any(_check_json_type(val, t) for t in expected)
    mapping = {
        "object": dict,
        "array": list,
        "string": str,
        "boolean": bool,
        "null": type(None),
    }
    if expected == "integer":
        return not isinstance(val, bool) and isinstance(val, int)
    if expected == "number":
        return not isinstance(val, bool) and isinstance(val, (int, float))
    py_t = mapping.get(expected)
    return isinstance(val, py_t) if py_t else True


def validate_contract(payload, contract, path="$"):
    errors, warnings = [], []
    if not isinstance(contract, dict):
        return errors, warnings
    if "type" in contract and not _check_json_type(payload, contract["type"]):
        errors.append(f"{path}: expected type {contract['type']}, got {type(payload).__name__}")
        return errors, warnings
    if "enum" in contract and isinstance(contract["enum"], list) and payload not in contract["enum"]:
        errors.append(f"{path}: value {payload!r} not in enum {contract['enum']}")
    if isinstance(payload, dict):
        props = contract.get("properties")
        req = contract.get("required", [])
        if isinstance(req, list):
            for k in req:
                if k not in payload:
                    errors.append(f"{path}: missing required key {k!r}")
        if isinstance(props, dict):
            for k, sub_schema in props.items():
                if k in payload and isinstance(sub_schema, dict):
                    e2, w2 = validate_contract(payload[k], sub_schema, f"{path}.{k}")
                    errors.extend(e2)
                    warnings.extend(w2)
        elif "type" not in contract:
            for k, spec in contract.items():
                if k not in payload:
                    warnings.append(f"{path}: flat contract key {k!r} absent")
                elif isinstance(spec, list) and payload[k] not in spec:
                    errors.append(f"{path}.{k}: value {payload[k]!r} not in {spec}")
                elif isinstance(spec, str) and spec in ("string", "integer", "number", "boolean", "object", "array"):
                    if not _check_json_type(payload[k], spec):
                        errors.append(f"{path}.{k}: expected {spec}, got {type(payload[k]).__name__}")
    return errors, warnings


def _build_result_for_contract(case_obj, report_obj, csv_stats, clean_dir, out_dir, status_val, contract_map, verification_ok):
    contract = case_obj.get("output_contract")
    summary = dict(
        input_rows=report_obj.get("input_rows", csv_stats["rows"]) if isinstance(report_obj, dict) else csv_stats["rows"],
        clean_rows=csv_stats["rows"],
        review_rows=report_obj.get("review_rows", 0) if isinstance(report_obj, dict) else 0,
        accounting_ok=bool(report_obj.get("accounting_ok", True)) if isinstance(report_obj, dict) else True,
    )
    outputs = dict(cleaned_table=csv_stats["path"])
    if clean_dir:
        for key, fn in (("review_table", "review.csv"), ("audit_log", "audit.jsonl"), ("report_json", "report.json"), ("run_json", "run.json")):
            cand = Path(clean_dir) / fn
            if cand.exists():
                outputs[key] = str(cand)
    outputs["data_quality_report"] = str(out_dir / "data_quality_report.md")
    outputs["reproducibility_log"] = str(out_dir / "reproducibility_log.md")

    base = dict(
        case_id=case_obj.get("case_id"),
        status=status_val if verification_ok else None,
        execution_succeeded=bool(verification_ok),
        has_unresolved=bool(report_obj.get("unresolved")) if isinstance(report_obj, dict) else False,
        summary=summary,
        outputs=outputs,
        input_rows=summary["input_rows"],
        clean_rows=summary["clean_rows"],
        review_rows=summary["review_rows"],
        accounting_ok=summary["accounting_ok"],
        unresolved=report_obj.get("unresolved", []) if isinstance(report_obj, dict) else [],
        unit_decisions=report_obj.get("unit_decisions", []) if isinstance(report_obj, dict) else [],
    )
    if isinstance(contract, dict) and isinstance(contract.get("properties"), dict):
        result = {}
        for k in contract["properties"]:
            if k in contract_map:
                result[k] = contract_map[k]
            elif k in base and base[k] is not None:
                result[k] = base[k]
        for k in contract.get("required", []):
            if k not in result and k in base and base[k] is not None:
                result[k] = base[k]
        return result
    if base["status"] is None:
        del base["status"]
    base.update(contract_map)
    return base


def _render_quality_md(csv_stats, report_obj, case_obj, profile_obj, errors, warnings, verification_mode, manifest_ok):
    lines = ["# Data Quality & Audit Report", ""]
    if case_obj and case_obj.get("case_id"):
        lines.append(f"- **Case ID**: `{case_obj['case_id']}`")
    lines.append(f"- **Verification Mode**: `{verification_mode}`")
    lines.append(f"- **Manifest Verified**: `{manifest_ok}`")
    lines.append(f"- **Final CSV**: `{csv_stats['path']}`")
    lines.append(f"- **Final CSV SHA-256 (observed on disk)**: `{csv_stats['sha256']}`")
    lines.append(f"- **Clean rows (disk read-back)**: `{csv_stats['rows']}`")
    if isinstance(report_obj, dict):
        lines.append(f"- **Input rows**: `{report_obj.get('input_rows')}` | **Review rows**: `{report_obj.get('review_rows')}` | **Accounting OK**: `{report_obj.get('accounting_ok')}`")
        lines.append(f"- **Conflict groups**: `{report_obj.get('conflict_groups', 0)}` | **Unresolved items**: `{len(report_obj.get('unresolved', []))}`")
    lines.append("")
    lines.append("## Column Statistics (Verbatim Read-Back)")
    lines.append("| Column | Non-Empty | Blank | Blank Rate | Literal Zero | Censored | Uncertainty (±) | Denominator |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for col, st in csv_stats.get("column_stats", {}).items():
        br = f"{st['blank_rate']:.4f}" if st["blank_rate"] is not None else "null"
        lines.append(f"| `{col}` | {st['non_empty']} | {st['blank']} | {br} | {st['literal_zero']} | {st['censored']} | {st['uncertainty']} | {st['denominator']} |")
    lines.append("")
    if isinstance(report_obj, dict):
        ea = report_obj.get("encoding_audit", {})
        if ea:
            lines.append("## Post-Decode Encoding Audit")
            lines.append(
                f"- NUL: `{ea.get('nul_count', 0)}`, U+FFFD: `{ea.get('replacement_char_count', 0)}`, "
                f"Embedded BOM: `{ea.get('embedded_bom_count', 0)}`, Surrogates: `{ea.get('surrogate_count', 0)}`, "
                f"Controls: `{ea.get('control_char_count', 0)}`, Invisible: `{ea.get('invisible_char_count', 0)}`, "
                f"Mojibake hits: `{ea.get('mojibake_hits', 0)}`"
            )
            lines.append("")
        ud = report_obj.get("unit_decisions", [])
        if ud:
            lines.append("## Unit Decisions")
            lines.append("| Ref | Field | Raw Unit | Target | Action | Unresolved | Basis |")
            lines.append("|---|---|---|---|---|---|---|")
            for item in ud[:50]:
                lines.append(
                    f"| `{item.get('ref')}` | `{item.get('field')}` | `{item.get('raw_unit')}` | `{item.get('target')}` | "
                    f"`{item.get('action')}` | `{item.get('unresolved')}` | `{item.get('basis')}` |"
                )
            lines.append("")
        unres = report_obj.get("unresolved", [])
        if unres:
            lines.append("## Unresolved Items")
            for item in unres[:50]:
                lines.append(f"- `{item.get('ref')}`: `{item.get('reason')}` (field=`{item.get('field')}`, needed={item.get('needed')})")
            lines.append("")
        if report_obj.get("duplicate_conflicts"):
            lines.append("## Duplicate Conflicts Resolved")
            lines.append(f"- Count: `{len(report_obj['duplicate_conflicts'])}`")
            for c in report_obj["duplicate_conflicts"][:20]:
                lines.append(f"  - Key `{c.get('key')}`: resolution=`{c.get('resolution')}`, winner=`{c.get('winner_ref')}`, differing=`{c.get('differing_fields')}`")
            lines.append("")
        if report_obj.get("distribution_outliers"):
            lines.append("## Advisory Distribution Outliers (Unmodified)")
            for col, outs in report_obj["distribution_outliers"].items():
                lines.append(f"- `{col}`: {len(outs)} flagged")
            lines.append("")
        if report_obj.get("skipped_lines"):
            lines.append(f"## Skipped Non-Data Lines\n- Count: `{len(report_obj['skipped_lines'])}`\n")
        if report_obj.get("dropped_columns"):
            lines.append(f"## Dropped Extra Columns (Audited)\n- `{report_obj['dropped_columns']}`\n")
        if report_obj.get("formula_risk_cells"):
            lines.append(f"## Formula-Risk Advisory Cells\n- Count: `{len(report_obj['formula_risk_cells'])}` (unmodified)\n")
    if csv_stats.get("excel_error_leaks"):
        lines.append(f"## Warnings: Excel Error Literals in Clean Table\n- `{csv_stats['excel_error_leaks']}`\n")
    if profile_obj and profile_obj.get("manifest"):
        lines.append("## Input Snapshot Hashes")
        for m in profile_obj["manifest"]:
            lines.append(f"- `{m['relative']}`: `{m['sha256']}` ({m['bytes']} bytes)")
        lines.append("")
    lines.append("## Audit Verdict")
    lines.append(f"- Passed: `{len(errors) == 0}` | Errors: `{len(errors)}` | Warnings: `{len(warnings)}`")
    for e in errors:
        lines.append(f"  - ERROR: {e}")
    for w in warnings:
        lines.append(f"  - WARN: {w}")
    return "\n".join(lines) + "\n"


def _render_repro_md(csv_stats, clean_dir, run_obj, profile_obj, manifest_ok, verified_hashes):
    lines = ["# Reproducibility Log", ""]
    lines.append(f"- **Python**: `{platform.python_version()}`")
    lines.append(f"- **Manifest Verified**: `{manifest_ok}`")
    label = "verified" if manifest_ok is True else "observed on disk, UNVERIFIED"
    lines.append(f"- **Final CSV**: `{csv_stats['path']}` (`{csv_stats['sha256']}`, {label})")
    if isinstance(run_obj, dict):
        lines.append(f"- **Replay command**: `{' '.join(run_obj.get('replay', []))}`")
        lines.append(f"- **Run dir**: `{clean_dir}`")
        lines.append("\n## Artifact SHA-256 Manifest")
        declared = run_obj.get("sha256", {}) if isinstance(run_obj.get("sha256"), dict) else {}
        for fn, exp_h in sorted(declared.items()):
            state = "OK" if verified_hashes.get(fn) == exp_h else "FAILED"
            lines.append(f"- `{fn}`: `{exp_h}` [{state}]")
    if profile_obj and profile_obj.get("manifest"):
        lines.append("\n## Input Snapshots")
        for m in profile_obj["manifest"]:
            lines.append(f"- `{m['relative']}` -> `{m['sha256']}`")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--clean-dir", type=Path)
    parser.add_argument("--cleaned-csv", type=Path)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--case", type=Path)
    parser.add_argument("--keys", type=str, help="Comma-separated primary key columns")
    parser.add_argument("--contract-map", action="append", default=[], help="Override result key as k=v")
    parser.add_argument("--no-result", action="store_true")
    parser.add_argument("--strict", action="store_true", help="Exit 2 if contract_audit.passed is False")
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_dir = args.clean_dir.resolve() if args.clean_dir else None
    csv_path = args.cleaned_csv.resolve() if args.cleaned_csv else (clean_dir / "clean.csv" if clean_dir else out_dir / "clean.csv")

    errors, warnings = [], []
    checks = {}
    case_obj = {}
    case_loaded = None  # None when omitted (limited mode), True/False when explicitly provided.

    if args.case is not None:
        if not args.case.exists() or not args.case.is_file():
            errors.append(f"case file missing or not a file: {args.case}")
            case_loaded = False
            checks["case_loaded"] = False
            checks["contract_valid"] = False
        else:
            try:
                loaded_case = _clean.load(args.case.read_bytes())
                if not isinstance(loaded_case, dict):
                    errors.append(f"case.json must be a JSON object, got {type(loaded_case).__name__}")
                    case_loaded = False
                    checks["case_loaded"] = False
                    checks["contract_valid"] = False
                else:
                    case_obj = loaded_case
                    case_loaded = True
                    checks["case_loaded"] = True
            except Exception as err:
                errors.append(f"case.json load failed: {err}")
                case_loaded = False
                checks["case_loaded"] = False
                checks["contract_valid"] = False
    else:
        checks["case_loaded"] = None
        checks["contract_valid"] = None
        warnings.append("--case omitted; output_contract validation skipped (limited verification mode)")

    profile_obj = {}
    if args.work_dir and (args.work_dir / "case_profile.json").exists():
        try:
            profile_obj = json.loads((args.work_dir / "case_profile.json").read_text(encoding="utf-8"))
        except Exception as err:
            warnings.append(f"case_profile.json unreadable: {err}")

    report_obj = run_obj = rules_obj = run_result_obj = None
    manifest_ok = None
    verified_hashes = {}
    if clean_dir:
        for fn in ("report.json", "run.json", "rules.json", "result.json"):
            p = clean_dir / fn
            if p.exists():
                try:
                    val = _clean.load(p.read_bytes())
                except Exception as err:
                    errors.append(f"{fn} unreadable: {err}")
                    val = None
                if fn == "report.json":
                    report_obj = val
                elif fn == "run.json":
                    run_obj = val
                elif fn == "rules.json":
                    rules_obj = val
                else:
                    run_result_obj = val
            elif fn != "result.json":
                errors.append(f"Required manifest/run file missing in clean_dir: {fn}")

        snap_case = clean_dir / "case.json"
        if args.case is not None and case_loaded is True and snap_case.exists():
            try:
                snap_case_obj = _clean.load(snap_case.read_bytes())
                if snap_case_obj != case_obj:
                    errors.append("clean_dir/case.json differs semantically from explicit --case")
                elif sha256_file(snap_case) != sha256_file(args.case):
                    warnings.append("clean_dir/case.json bytes differ from --case (formatting only)")
            except Exception as err:
                errors.append(f"clean_dir/case.json unreadable: {err}")

        manifest_ok, m_errs, verified_hashes = verify_run_manifest(
            clean_dir, run_obj, require_case=(snap_case.exists() or args.case is not None and snap_case.exists())
        )
        errors.extend(m_errs)
        checks["manifest_verified"] = manifest_ok

        audit_ok, a_errs = verify_run_artifacts_consistency(
            clean_dir, report_obj, rules_obj, run_result_obj, case_obj, bool(case_loaded)
        )
        errors.extend(a_errs)
        checks["audit_reconciled"] = audit_ok
    else:
        checks["manifest_verified"] = None
        checks["audit_reconciled"] = None
        warnings.append("--clean-dir omitted; run.json manifest verification skipped (limited CSV-only mode)")

    keys = (
        [k.strip() for k in args.keys.split(",") if k.strip()]
        if args.keys
        else (rules_obj.get("keys") if isinstance(rules_obj, dict) and isinstance(rules_obj.get("keys"), list) else None)
    )
    if not csv_path.exists() or not csv_path.is_file():
        errors.append(f"Final CSV missing: {csv_path}")
        csv_stats = dict(path=str(csv_path), sha256="", rows=0, columns=[], parsed_rows=[], column_stats={}, errors=list(errors), warnings=[])
        checks["csv_readable"] = False
    else:
        try:
            csv_stats = read_and_profile_csv(csv_path, keys=keys)
        except (UnicodeError, csv.Error) as exc:
            csv_stats = dict(path=str(csv_path), sha256=sha256_file(csv_path), rows=0, columns=[], parsed_rows=[], column_stats={}, errors=[f"Final CSV unreadable: {exc}"], warnings=[])
        errors.extend(csv_stats["errors"])
        warnings.extend(csv_stats["warnings"])
        checks["csv_readable"] = not csv_stats["errors"]

    if isinstance(report_obj, dict) and csv_path.exists():
        # Full verification must bind the published CSV to the audited run, not merely its row count.
        if args.cleaned_csv is not None and (clean_dir / "clean.csv").is_file() and sha256_file(clean_dir / "clean.csv") != csv_stats["sha256"]:
            errors.append("Final CSV differs from clean_dir/clean.csv; rerun the clean audit or use explicit CSV-only limited mode for a hybrid output.")
        if report_obj.get("clean_rows") != csv_stats["rows"]:
            errors.append(f"Row mismatch: report clean_rows={report_obj.get('clean_rows')} vs disk={csv_stats['rows']}")
        if report_obj.get("accounting_ok") is not True:
            errors.append("report.json accounting_ok is not True")
        checks["accounting_reconciled"] = (
            report_obj.get("clean_rows") == csv_stats["rows"]
            and report_obj.get("accounting_ok") is True
            and checks.get("audit_reconciled", True) is not False
        )

    if clean_dir and args.case is not None and case_loaded is True and not (clean_dir / "case.json").exists():
        # Case supplied only at verify time is allowed; make note explicit.
        warnings.append("clean_dir has no case.json snapshot; validated against supplied --case")

    mode_parts = []
    if clean_dir is None:
        mode_parts.append("no_manifest")
    if args.case is None:
        mode_parts.append("no_case")
    elif case_loaded is False:
        mode_parts.append("invalid_case")
    verification_mode = "full" if not mode_parts else "limited_" + "_".join(mode_parts)
    limited_mode = (clean_dir is None or args.case is None)

    contract_map = {}
    for pair in args.contract_map:
        if "=" in pair:
            k, v = pair.split("=", 1)
            contract_map[k.strip()] = v.strip()

    status_val = None
    if case_loaded is True and case_obj.get("output_contract") is not None:
        partial = bool(report_obj.get("unresolved")) if isinstance(report_obj, dict) else False
        status_val = _clean.status_literal(
            case_obj["output_contract"],
            partial,
            rules_obj.get("status_values", {}) if isinstance(rules_obj, dict) else {},
        )
    elif case_loaded is True:
        warnings.append("case.json has no output_contract; schema validation skipped")
        checks["contract_valid"] = None

    pre_result_ok = (len(errors) == 0)
    result_obj = _build_result_for_contract(
        case_obj, report_obj, csv_stats, clean_dir, out_dir, status_val, contract_map, verification_ok=pre_result_ok
    )
    if not args.no_result:
        res_path = out_dir / "result.json"
        res_path.write_text(json.dumps(result_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        res_txt = res_path.read_text(encoding="utf-8")
        if PLACEHOLDER_RE.search(res_txt):
            errors.append("Placeholder / pending_contract token leaked into result.json")

    if case_loaded is True and case_obj.get("output_contract") is not None:
        ce, cw = validate_contract(result_obj, case_obj["output_contract"])
        errors.extend(ce)
        warnings.extend(cw)
        checks["contract_valid"] = not ce

    quality_md = _render_quality_md(csv_stats, report_obj, case_obj, profile_obj, errors, warnings, verification_mode, manifest_ok)
    repro_md = _render_repro_md(csv_stats, clean_dir, run_obj, profile_obj, manifest_ok, verified_hashes)
    (out_dir / "data_quality_report.md").write_text(quality_md, encoding="utf-8")
    (out_dir / "reproducibility_log.md").write_text(repro_md, encoding="utf-8")

    audit = dict(
        passed=(len(errors) == 0),
        verification_mode=verification_mode,
        limited_mode=limited_mode,
        errors=errors,
        warnings=warnings,
        checks=checks,
        file_stats=dict(
            clean_csv=csv_stats["path"],
            clean_rows=csv_stats["rows"],
            sha256=csv_stats["sha256"],
            sha256_verified=(manifest_ok is True and csv_path == (clean_dir / "clean.csv" if clean_dir else None)),
            columns=csv_stats["columns"],
        ),
    )
    (out_dir / "contract_audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False))
    if args.strict and not audit["passed"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
