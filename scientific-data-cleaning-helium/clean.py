"""Dictionary-directed cleaning of aggregate tables. Python 3.9+, standard library."""
import argparse
import codecs
import csv
import hashlib
import io
import json
import platform
import re
import shutil
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, Inexact, InvalidOperation, localcontext
from pathlib import Path

FORMULA_PREFIX_RE = re.compile(r"^[+-]\s*[A-Za-z_(]")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON keys")
    return obj


def load(data, parse_float=float):
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique, parse_float=parse_float,
                      parse_constant=lambda x: require(False, "nonfinite JSON"))


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def decimal(s):
    require(not isinstance(s, bool) and isinstance(s, (str, int, float, Decimal)),
            "invalid decimal")
    s = str(s)
    require(len(s) <= 256 and re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", s),
        "invalid decimal")
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        raise ValueError("invalid decimal")
    require(d.is_finite() and abs(d.as_tuple().exponent) <= 1000, "unsupported exponent")
    return d


def canonical(x):
    require(x.is_finite() and abs(x.as_tuple().exponent) <= 2500, "unsupported converted exponent")
    s = format(x, "f")
    return "0" if not x else (s.rstrip("0").rstrip(".") if "." in s else s)


def check_string_map(mapping, label, allow_empty_key=False):
    require(isinstance(mapping, dict), f"expected object mapping for {label}")
    for k, v in mapping.items():
        require(isinstance(k, str) and (allow_empty_key or k), f"invalid key in {label}")
        require(isinstance(v, str) and v, f"expected non-empty string value in {label}")


def check_rule(r):
    require(isinstance(r, dict), "rule must be object")
    if "source" in r:
        require(isinstance(r["source"], str), "expected string source")
    if "units" in r:
        require(isinstance(r.get("target"), str) and r["target"]
                and isinstance(r["units"], dict) and r["units"],
                "target and conversion factors required")
        for u, factor in r["units"].items():
            require(isinstance(u, str) and u, "invalid unit key")
            require(decimal(factor) > 0, "expected positive factor")
        if r["target"] in r["units"]:
            require(decimal(r["units"][r["target"]]) == 1, "target factor must be 1")
    if "invalid_units" in r:
        invalid = r["invalid_units"]
        require("units" in r and "target" in r and isinstance(invalid, list)
                and all(isinstance(v, str) and v for v in invalid)
                and not set(invalid).intersection(r["units"]) and r["target"] not in invalid,
                "invalid_units must be distinct from conversion units")
    bounds = {k: decimal(r[k]) for k in ("min", "max") if k in r}
    if len(bounds) == 2:
        require(bounds["min"] <= bounds["max"], "inverted QC bounds")
    if "missing" in r:
        check_string_map(r["missing"], "missing", allow_empty_key=True)


def validate(cfg):
    require(isinstance(cfg, dict), "config must be a JSON object")
    require(not set(cfg) - {"keys", "fields", "encoding", "delimiter", "source", "status_values"},
            "unknown config key")
    require("keys" in cfg and "fields" in cfg, "keys and fields required")
    if "encoding" in cfg:
        enc = cfg["encoding"]
        require(isinstance(enc, str) and enc, "invalid encoding")
        try:
            codecs.lookup(enc)
        except LookupError as err:
            raise ValueError(f"unknown encoding: {enc}") from err
    if "delimiter" in cfg:
        sep = cfg["delimiter"]
        require(isinstance(sep, str) and len(sep) == 1 and sep not in ("\r", "\n", '"'),
                "invalid delimiter")
    if "source" in cfg:
        require(isinstance(cfg["source"], str), "expected string source")
    mapping = cfg.get("status_values", {})
    require(isinstance(mapping, dict) and set(mapping) <= {"partial", "complete"}
            and all(isinstance(v, str) and v for v in mapping.values())
            and len(set(mapping.values())) == len(mapping), "invalid status_values")
    fields, keys = cfg["fields"], cfg["keys"]
    require(isinstance(fields, dict) and fields and all(isinstance(k, str) and k for k in fields),
            "invalid or missing fields")
    require(isinstance(keys, list) and keys and all(isinstance(k, str) and k for k in keys)
            and len(set(keys)) == len(keys) and set(keys) <= fields.keys(),
            "invalid or missing keys")
    targets = set()
    for name, rule in fields.items():
        require(isinstance(rule, dict), "rule must be object: " + name)
        kind = rule.get("type")
        require(isinstance(kind, str) and kind in ("text", "id", "date", "datetime", "number"),
                "unknown type: " + name)
        basic = {"type", "map", "missing", "casefold", "trim", "required", "source"}
        numeric = {"min", "max", "target", "units", "missing", "source", "invalid_units"}
        extra = numeric | {"by", "metrics", "unit_field", "decimal_comma"} if kind == "number" else set()
        if kind in ("date", "datetime"):
            extra.add("format")
            require(isinstance(rule.get("format"), str) and rule["format"], "date format missing")
        require(not set(rule) - basic - extra, "unknown rule for " + name)
        if "source" in rule:
            require(isinstance(rule["source"], str), "expected string source")
        if "map" in rule:
            check_string_map(rule["map"], f"{name}.map", allow_empty_key=False)
        if "missing" in rule:
            check_string_map(rule["missing"], f"{name}.missing", allow_empty_key=True)
        for option in ("trim", "casefold", "required", "decimal_comma"):
            require(isinstance(rule.get(option, False), bool), "expected boolean " + option)
        if kind != "number":
            continue
        by, unit = rule.get("by"), rule.get("unit_field")
        if unit is not None:
            require(isinstance(unit, str) and unit in fields
                    and fields[unit]["type"] == "text" and unit not in keys and unit not in targets,
                    "use a distinct text unit column outside the key")
            targets.add(unit)
        if by is not None:
            require(isinstance(by, str) and by in fields
                    and fields[by]["type"] in ("text", "id")
                    and isinstance(rule.get("metrics"), dict) and rule["metrics"]
                    and by != unit, "expected metric dictionary")
        else:
            require("metrics" not in rule, "by required")
        metric_entries = rule["metrics"].items() if by is not None else [("<default>", {})]
        for metric_key, sub in metric_entries:
            require(isinstance(metric_key, str) and isinstance(sub, dict),
                    "metric rule must be object")
            require(not set(sub) - numeric, "unknown metric option")
            merged = dict(rule, **sub)
            require(bool(unit) == ("units" in merged) == ("target" in merged), "unit rule incomplete")
            if not unit:
                require("invalid_units" not in merged, "unit_field required for invalid_units")
            check_rule(merged)
    require(not targets.intersection(r.get("by") for r in fields.values()), "unit used as metric")


def check_unit(name, r, values, issues, allow_blank):
    """Validate unit field against conversion table / invalid_units.

    When allow_blank is True (measurement value is missing or invalid_number):
    - Never convert the unit (missing measurements are not unit-converted).
    - Never overwrite issues[name] (preserve missing:* or invalid_number).
    - Never fabricate unknown_unit when the unit cell itself is blank/missing.
    - DO flag explicit invalid_units or non-empty unknown unit tokens on issues[unit].
    """
    unit = r.get("unit_field")
    if not unit:
        return None
    uval = values[unit]
    if uval in r.get("invalid_units", []):
        if not allow_blank:
            values[name] = ""
            issues[name] = "invalid_unit"
        issues[unit] = "invalid_unit"
        return None
    factor = r["units"].get(uval)
    if allow_blank:
        if unit in issues:
            return None
        if factor is None:
            issues[unit] = "unknown_unit"
        return None
    if factor is None or unit in issues:
        values[name] = ""
        issues[name] = "unknown_unit"
        issues.setdefault(unit, "unknown_unit")
        return None
    return factor


def normalize(raw, fields):
    values, issues, actions = {}, {}, defaultdict(list)

    def flag(name, reason):
        values[name] = ""
        issues[name] = reason

    for name, r in fields.items():
        s = raw[name]
        if r.get("trim", True) and s != s.strip():
            s = s.strip()
            actions[name].append("trim")
        if not s or s in r.get("missing", {}):
            flag(name, "missing:" + r.get("missing", {}).get(s, "blank"))
            continue
        if s in r.get("map", {}):
            s = r["map"][s]
            actions[name].append("map")
        if r.get("casefold") and s != s.casefold():
            s = s.casefold()
            actions[name].append("casefold")
        if r["type"] in ("date", "datetime"):
            try:
                parse_s = s
                if r["type"] == "datetime" and "%z" in r["format"] and len(s) > 1 and s[-1] in ("Z", "z"):
                    parse_s = s[:-1] + "+0000"
                dt = datetime.strptime(parse_s, r["format"])
                if r["type"] == "date":
                    require(not (dt.hour or dt.minute or dt.second or dt.microsecond or dt.tzinfo),
                            "time would be lost")
                    dt = dt.date()
                elif dt.tzinfo:
                    dt = dt.astimezone(timezone.utc)
                s = dt.isoformat()
                actions[name].append("iso8601")
            except (ValueError, OverflowError):
                flag(name, "invalid_date")
                continue
        values[name] = s

    for name, r in fields.items():
        if r["type"] != "number":
            continue
        if "by" in r:
            sub = r["metrics"].get(values[r["by"]])
            if sub is None:
                if name in issues:
                    actions[name].append(issues[name])
                flag(name, "unknown_metric")
                continue
            r = dict(r, **sub)
        s = values[name]
        if s and s in r.get("missing", {}):
            flag(name, "missing:" + r["missing"][s])
            check_unit(name, r, values, issues, allow_blank=True)
            continue
        if not s:
            check_unit(name, r, values, issues, allow_blank=True)
            continue
        if r.get("decimal_comma") and "," in s:
            s = s.replace(",", ".")
            actions[name].append("decimal_comma")
        try:
            x = decimal(s)
        except ValueError:
            flag(name, "invalid_number")
            check_unit(name, r, values, issues, allow_blank=True)
            continue
        unit = r.get("unit_field")
        if unit:
            factor = check_unit(name, r, values, issues, allow_blank=False)
            if factor is None:
                continue
            try:
                with localcontext() as ctx:
                    ctx.prec = 520
                    ctx.traps[Inexact] = True
                    x *= decimal(factor)
                converted = canonical(x)
            except (Inexact, DecimalException, ValueError) as err:
                raise ValueError(
                    f"{name}: exact decimal conversion failed for unit {values[unit]!r} "
                    f"(factor {factor}): {err}"
                ) from err
            if values[unit] != r["target"]:
                actions[name].append("multiply:" + str(factor))
                actions[unit].append("convert_to:" + r["target"])
                values[unit] = r["target"]
            values[name] = converted
        else:
            values[name] = canonical(x)
        if values[name] != s:
            actions[name].append("canonical_decimal")
        for bound in ("min", "max"):
            if bound in r and (x < decimal(r[bound]) if bound == "min" else x > decimal(r[bound])):
                actions[name].append("candidate:" + values[name])
                flag(name, "out_of_range:" + bound)
    return values, issues, dict(actions)


def classify(rows, cfg):
    groups = defaultdict(list)
    for row in rows:
        key = tuple(row["values"][k] for k in cfg["keys"])
        if not all(key) or any(k in row["issues"] for k in cfg["keys"]):
            row["status"] = "invalid_key"
        else:
            groups[key].append(row)
    duplicates = []
    for key, group in groups.items():
        first = group[0]
        if len(group) > 1:
            conflict = any(r["values"] != first["values"] or r["issues"] != first["issues"]
                           or any(r["raw"][k] != first["raw"][k] for k in r["issues"])
                           for r in group)
            duplicates.append(dict(key=key, conflict=conflict, rows=[r["ref"] for r in group]))
            if conflict:
                for r in group:
                    r["status"] = "conflict"
                continue
            for r in group[1:]:
                r.update(status="duplicate", duplicate_of=first["ref"])
        first["status"] = "review" if any(
            not issue.startswith("missing:") or cfg["fields"][name].get("required")
            for name, issue in first["issues"].items()) else "kept"
    return duplicates


def profile(rows, names):
    result = {}
    for name in names:
        issues = Counter(r["issues"][name] for r in rows if name in r["issues"])
        missing = sum(v for k, v in issues.items() if k.startswith("missing:"))
        result[name] = dict(issues=issues, missing=missing,
            missing_rate=missing / len(rows) if rows else None,
            blank=sum(not r["values"][name] for r in rows),
            changed=sum(r["raw"][name] != r["values"][name] for r in rows),
            actions=Counter(a.split(":")[0] for r in rows for a in r["actions"].get(name, [])))
    return result


def formula_risk_cells(rows, fields):
    """Advisory detection of spreadsheet formula-like prefixes in kept text/id cells."""
    risks = []
    for row in rows:
        for name, rule in fields.items():
            if rule["type"] not in ("text", "id"):
                continue
            val = row["values"][name]
            if not val:
                continue
            if val[0] in ("=", "@", "\t", "\r") or FORMULA_PREFIX_RE.match(val):
                risks.append(dict(ref=row["ref"], field=name, prefix=val[0]))
    return risks


def unresolved_items(rows, sources, cfg):
    decisions = []
    pending = [dict(ref=s["snapshot"], reason="empty_table") for s in sources if not s["rows"]]
    number_fields = [(name, rule) for name, rule in cfg["fields"].items() if rule["type"] == "number"]
    for row in rows:
        if row["status"] == "conflict":
            pending.append(dict(ref=row["ref"], reason="conflicting_key",
                                key={k: row["values"][k] for k in cfg["keys"]}))
        for name, rule in number_fields:
            if "by" in rule and row["issues"].get(name) == "unknown_metric":
                if row["status"] != "duplicate":
                    field = rule["by"]
                    pending.append(dict(ref=row["ref"], reason="unknown_metric", field=name,
                                        metric_field=field, raw_metric=row["raw"][field]))
                continue
            unit_field = rule.get("unit_field")
            if not unit_field:
                continue
            num_issue = row["issues"].get(name)
            unit_issue = num_issue if num_issue in ("unknown_unit", "invalid_unit") else (
                row["issues"].get(unit_field)
                if row["issues"].get(unit_field) in ("unknown_unit", "invalid_unit") else None
            )
            if not unit_issue:
                continue
            sub = rule.get("metrics", {}).get(row["values"].get(rule.get("by")), {})
            effective = dict(rule, **sub)
            final = unit_issue == "invalid_unit"
            item = dict(ref=row["ref"], field=name, unit_field=unit_field,
                        raw_unit=row["raw"][unit_field],
                        normalized_unit=row["values"][unit_field],
                        target=effective["target"],
                        action="quarantine", unresolved=not final, reason=unit_issue,
                        basis="explicit_invalid_units" if final else "no_conversion_rule",
                        source=effective.get("source", cfg.get("source")))
            decisions.append(item)
            if not final and row["status"] != "duplicate":
                pending.append(dict(item, allowed_units=sorted(effective["units"]),
                                    needed="documented conversion or explicit final exclusion"))
    return pending, decisions


def contract_status_enum(contract):
    if not isinstance(contract, dict):
        return None
    props = contract.get("properties", contract)
    if not isinstance(props, dict):
        return None
    options = props.get("status")
    if isinstance(options, dict):
        options = options.get("enum")
    if not isinstance(options, list) or not all(isinstance(v, str) for v in options):
        return None
    return options


def status_literal(contract, partial, mapping):
    # Interpret only explicit alternatives. Free-text contracts need an Agent.
    options = contract_status_enum(contract)
    if options is None:
        return None
    for v in mapping.values():
        require(v in options, "status_values contradicts contract enum")
    key = "partial" if partial else "complete"
    if key in mapping:
        return mapping[key]
    labels = ({"partial", "partial_success", "partially_completed", "部分完成"} if partial else
              {"ok", "success", "complete", "completed", "succeeded", "完成", "成功"})
    matches = [v for v in options if v.casefold() in labels]
    return matches[0] if len(matches) == 1 else None


def run(args):
    rule_bytes = args.rules.read_bytes()
    cfg = load(rule_bytes, str)
    validate(cfg)
    names = list(cfg["fields"])
    case_bytes = args.case.read_bytes() if args.case else None
    case = load(case_bytes) if args.case else {}
    require(isinstance(case, dict), "case.json must be a JSON object")
    contract = case.get("output_contract")
    # Fail fast if declared status_values contradict contract enum, even on empty/untriggered branch.
    status_literal(contract, False, cfg.get("status_values", {}))

    rows, sources, files = [], [], {"rules.json": rule_bytes, "clean.py": Path(__file__).read_bytes()}
    if case_bytes is not None:
        files["case.json"] = case_bytes
    for i, path in enumerate(args.input, 1):
        data = path.read_bytes()
        enc = cfg.get("encoding", "utf-8-sig")
        sep = cfg.get("delimiter", "\t" if path.suffix.lower() == ".tsv" else ",")
        decoded = data.decode(enc)
        require("\x00" not in decoded and "\ufffd" not in decoded, "suspect encoding")
        reader = csv.reader(io.StringIO(decoded, newline=""), delimiter=sep, strict=True)
        header = next(reader, None)
        require(header and all(h for h in header) and len(header) == len(names) and set(header) == set(names),
                f"{path}: absent, empty, duplicate or unmatched header; expected {names}")
        snapshot = f"input{i}" + (".tsv" if sep == "\t" else ".csv")
        files[snapshot] = data
        start = len(rows)
        for record in reader:
            require(len(record) == len(header), f"{path}:{reader.line_num}: wrong width")
            raw = dict(zip(header, record))
            values, issues, actions = normalize(raw, cfg["fields"])
            rows.append(dict(ref=f"{snapshot}:{reader.line_num}", raw=raw, values=values,
                             issues=issues, actions=actions))
        sources.append(dict(input=str(path), snapshot=snapshot, sha256=digest(data),
                            encoding=enc, delimiter=sep, rows=len(rows) - start))
    groups = classify(rows, cfg)
    kept = [r for r in rows if r["status"] == "kept"]
    review = [r for r in rows if r["status"] != "kept"]
    counts = Counter(r["status"] for r in rows)
    pending, decisions = unresolved_items(rows, sources, cfg)
    literal = status_literal(contract, bool(pending), cfg.get("status_values", {}))
    warnings = sorted({item["reason"] for item in pending})
    zero_values = {
        name: sum(1 for r in kept if r["values"][name] == "0")
        for name in names if cfg["fields"][name]["type"] == "number"
    }
    report = dict(
        input_rows=len(rows),
        clean_rows=len(kept),
        review_rows=len(review),
        accounting_ok=(len(kept) + len(review) == len(rows)),
        statuses=counts,
        duplicate_groups=groups,
        conflict_groups=sum(1 for g in groups if g["conflict"]),
        input_fields=profile(rows, names),
        clean_fields=profile(kept, names),
        zero_values=zero_values,
        formula_risk_cells=formula_risk_cells(kept, cfg["fields"]),
        source_hashes=[
            {k: s[k] for k in ("snapshot", "sha256", "encoding", "delimiter", "rows")}
            for s in sources
        ],
        warnings=warnings,
        unresolved=pending,
        unit_decisions=decisions,
    )
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    try:
        for filename, data in files.items():
            (out / filename).write_bytes(data)

        def save(filename, obj):
            (out / filename).write_text(dump(obj) + "\n", encoding="utf8")

        with (out / "audit.jsonl").open("w", encoding="utf8") as f:
            for r in rows:
                f.write(dump(r) + "\n")
        for filename, subset in (("clean.csv", kept), ("review.csv", review)):
            with (out / filename).open("w", encoding="utf8", newline="") as f:
                writer = csv.writer(f)
                if subset is kept:
                    writer.writerow(names)
                    writer.writerows([r["values"][n] for n in names] for r in kept)
                else:
                    writer.writerow(["ref", "status", "issues", "raw"])
                    writer.writerows([r["ref"], r["status"], dump(r["issues"]), dump(r["raw"])] for r in review)
        save("report.json", report)
        audit = [load(s) for s in (out / "audit.jsonl").read_bytes().splitlines()]
        recorded = load((out / "report.json").read_bytes())
        with (out / "clean.csv").open(encoding="utf8", newline="") as f:
            actual = list(csv.DictReader(f, strict=True))
        with (out / "review.csv").open(encoding="utf8", newline="") as f:
            refs = [r["ref"] for r in csv.DictReader(f, strict=True)]
        require(actual == [r["values"] for r in audit if r["status"] == "kept"]
                and refs == [r["ref"] for r in audit if r["status"] != "kept"]
                and len(actual) + len(refs) == recorded["input_rows"] == len(audit)
                and len(actual) == recorded["clean_rows"] and len(refs) == recorded["review_rows"]
                and recorded["accounting_ok"] is True
                and len({tuple(r[k] for k in cfg["keys"]) for r in actual}) == len(actual)
                and all(sum(not r[n] for r in actual) == recorded["clean_fields"][n]["blank"]
                        for n in names)
                and all(sum(r[n] == "0" for r in actual) == recorded["zero_values"][n]
                        for n in recorded["zero_values"]),
                "output reconciliation failed")
        replay = ["python3", "clean.py", "--rules", "rules.json", "--out", "repeat"]
        for s in sources:
            replay.extend(["--input", s["snapshot"]])
        if args.case:
            replay.extend(["--case", "case.json"])
        save("run.json", dict(python=platform.python_version(), replay=replay, verified=True,
            sha256={p.name: digest(p.read_bytes()) for p in sorted(out.iterdir()) if p.is_file()}))
        result = dict(case_id=case.get("case_id"), execution_succeeded=True,
            has_unresolved=bool(pending), unresolved=pending, unit_decisions=decisions,
            sources=sources, uncertainty=warnings, changes="audit.jsonl", quality="report.json",
            main_result="clean.csv", review="review.csv", reproduction="run.json",
            clean_rows=len(actual), input_rows=len(rows))
        if literal is not None:
            result["status"] = literal
        if contract is not None:
            result["pending_contract"] = contract
        save("result.json", result)
        print(dump(result))
    except Exception:
        shutil.rmtree(out, ignore_errors=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, action="append", required=True)
    parser.add_argument("--rules", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", type=Path)
    try:
        run(parser.parse_args())
    except Exception as error:
        print(dump(dict(execution_succeeded=False, status="failed", reason=f"{type(error).__name__}: {error}")), file=sys.stderr)
        sys.exit(2)
