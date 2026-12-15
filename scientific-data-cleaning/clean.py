"""Dictionary-directed cleaning of aggregate tables. Python 3.9+, standard library."""
import argparse
import csv
import hashlib
import io
import json
import platform
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, localcontext, Inexact
from pathlib import Path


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
    s = str(s)
    require(len(s) <= 256 and re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", s),
        "invalid decimal")
    d = Decimal(s)
    require(abs(d.as_tuple().exponent) <= 1000, "unsupported exponent")
    return d


def canonical(x):
    s = format(x, "f")
    return "0" if not x else (s.rstrip("0").rstrip(".") if "." in s else s)


def check_rule(r):
    if "invalid_units" in r:
        invalid = r["invalid_units"]
        require("units" in r and isinstance(invalid,list)
                and all(isinstance(v,str) and v for v in invalid)
                and not set(invalid).intersection(r["units"]) and r["target"] not in invalid,
                "invalid_units must be distinct from conversion units")
    if "units" in r:
        require(r.get("target") and r["units"], "target and conversion factors required")
        for factor in r["units"].values():
            require(decimal(factor) > 0, "expected positive factor")
        if r["target"] in r["units"]:
            require(decimal(r["units"][r["target"]]) == 1, "target factor must be 1")
    bounds = {k: decimal(r[k]) for k in ("min", "max") if k in r}
    if len(bounds) == 2:
        require(bounds["min"] <= bounds["max"], "inverted QC bounds")
    if "missing" in r:
        require(isinstance(r["missing"], dict)
                and all(isinstance(v, str) and v for v in r["missing"].values()),
                "expected string mapping")


def validate(cfg):
    require(not set(cfg) - {"keys","fields","encoding","delimiter","source","status_values"}, "unknown config key")
    mapping = cfg.get("status_values", {})
    require(isinstance(mapping, dict) and set(mapping) <= {"partial","complete"}
            and all(isinstance(v,str) and v for v in mapping.values())
            and len(set(mapping.values())) == len(mapping), "invalid status_values")
    fields, keys = cfg["fields"], cfg["keys"]
    require(isinstance(keys, list) and keys and len(set(keys)) == len(keys)
            and set(keys) <= fields.keys(), "invalid or missing keys")
    targets = set()
    for name, rule in fields.items():
        kind = rule["type"]
        require(kind in ("text","id","date","datetime","number"), "unknown type: "+name)
        basic = {"type","map","missing","casefold","trim","required","source"}
        numeric = {"min","max","target","units","missing","source","invalid_units"}
        extra = numeric | {"by","metrics","unit_field","decimal_comma"} if kind=="number" else set()
        if kind in ("date","datetime"):
            extra.add("format")
            require(rule.get("format"), "date format missing")
        require(not set(rule)-basic-extra, "unknown rule for "+name)
        require(all(isinstance(v,str) and v for k in ("map","missing")
                    for v in rule.get(k,{}).values()), "expected string mapping")
        for option in ("trim","casefold","required","decimal_comma"):
            require(isinstance(rule.get(option,False),bool), "expected boolean "+option)
        if kind != "number":
            continue
        by, unit = rule.get("by"), rule.get("unit_field")
        if unit:
            require(fields[unit]["type"]=="text" and unit not in keys and unit not in targets,
                    "use a distinct text unit column outside the key")
            targets.add(unit)
        if by:
            require(fields[by]["type"] in ("text","id") and rule.get("metrics") and by != unit,
                    "expected metric dictionary")
        else:
            require("metrics" not in rule, "by required")
        for sub in rule["metrics"].values() if by else [{}]:
            require(not set(sub)-numeric, "unknown metric option")
            merged = dict(rule, **sub)
            require(bool(unit)==("units" in merged)==("target" in merged), "unit rule incomplete")
            check_rule(merged)
    require(not targets.intersection(r.get("by") for r in fields.values()), "unit used as metric")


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
            flag(name,"missing:"+r.get("missing",{}).get(s,"blank"))
            continue
        if s in r.get("map",{}):
            s = r["map"][s]
            actions[name].append("map")
        if r.get("casefold") and s != s.casefold():
            s = s.casefold()
            actions[name].append("casefold")
        if r["type"] in ("date","datetime"):
            try:
                dt = datetime.strptime(s,r["format"])
                if r["type"]=="date":
                    require(not (dt.hour or dt.minute or dt.second or dt.microsecond or dt.tzinfo),
                            "time would be lost")
                    dt = dt.date()
                elif dt.tzinfo:
                    dt = dt.astimezone(timezone.utc)
                s = dt.isoformat()
                actions[name].append("iso8601")
            except (ValueError, OverflowError):
                flag(name,"invalid_date")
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
                flag(name,"unknown_metric")
                continue
            r = dict(r, **sub)
        s = values[name]
        if s and s in r.get("missing",{}):
            flag(name,"missing:"+r["missing"][s])
            continue
        if not s:
            continue
        if r.get("decimal_comma") and "," in s:
            s = s.replace(",",".")
            actions[name].append("decimal_comma")
        try:
            x = decimal(s)
        except ValueError:
            flag(name,"invalid_number")
            continue
        unit = r.get("unit_field")
        if unit:
            factor = r["units"].get(values[unit])
            if values[unit] in r.get("invalid_units", []):
                flag(name,"invalid_unit")
                issues[unit] = "invalid_unit"
                continue
            if factor is None or unit in issues:
                flag(name,"unknown_unit")
                issues.setdefault(unit,"unknown_unit")
                continue
            with localcontext() as ctx:
                ctx.prec = 520
                ctx.traps[Inexact] = True
                x *= decimal(factor)
            if values[unit] != r["target"]:
                actions[name].append("multiply:"+str(factor))
                actions[unit].append("convert_to:"+r["target"])
                values[unit] = r["target"]
        values[name] = canonical(x)
        if values[name] != s:
            actions[name].append("canonical_decimal")
        for bound in ("min","max"):
            if bound in r and (x < decimal(r[bound]) if bound=="min" else x > decimal(r[bound])):
                actions[name].append("candidate:"+values[name])
                flag(name,"out_of_range:"+bound)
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
        if len(group)>1:
            conflict = any(r["values"] != first["values"] or r["issues"] != first["issues"]
                           or any(r["raw"][k]!=first["raw"][k] for k in r["issues"])
                           for r in group)
            duplicates.append(dict(key=key, conflict=conflict, rows=[r["ref"] for r in group]))
            if conflict:
                for r in group:
                    r["status"]="conflict"
                continue
            for r in group[1:]:
                r.update(status="duplicate",duplicate_of=first["ref"])
        first["status"] = "review" if any(
            not issue.startswith("missing:") or cfg["fields"][name].get("required")
            for name,issue in first["issues"].items()) else "kept"
    return duplicates


def profile(rows, names):
    result = {}
    for name in names:
        issues = Counter(r["issues"][name] for r in rows if name in r["issues"])
        missing = sum(v for k,v in issues.items() if k.startswith("missing:"))
        result[name] = dict(issues=issues, missing=missing,
            missing_rate=missing/len(rows) if rows else None,
            blank=sum(not r["values"][name] for r in rows),
            changed=sum(r["raw"][name]!=r["values"][name] for r in rows),
            actions=Counter(a.split(":")[0] for r in rows for a in r["actions"].get(name,[])))
    return result


def unresolved_items(rows, sources, cfg):
    decisions = []
    pending = [dict(ref=s["snapshot"], reason="empty_table") for s in sources if not s["rows"]]
    for row in rows:
        if row["status"] == "conflict":
            pending.append(dict(ref=row["ref"], reason="conflicting_key",
                                key={k: row["values"][k] for k in cfg["keys"]}))
        for name, issue in row["issues"].items():
            rule = cfg["fields"][name]
            if rule["type"] != "number":
                continue
            if issue in ("unknown_unit", "invalid_unit"):
                field = rule["unit_field"]
                sub = rule.get("metrics", {}).get(row["values"].get(rule.get("by")), {})
                effective = dict(rule, **sub)
                final = issue == "invalid_unit"
                item = dict(ref=row["ref"], field=name, unit_field=field,
                            raw_unit=row["raw"][field], target=effective["target"],
                            action="quarantine", unresolved=not final, reason=issue,
                            basis="explicit_invalid_units" if final else "no_conversion_rule",
                            source=effective.get("source", cfg.get("source")))
                decisions.append(item)
                if not final and row["status"] != "duplicate":
                    pending.append(dict(item, allowed_units=sorted(effective["units"]),
                                        needed="documented conversion or explicit final exclusion"))
            elif issue == "unknown_metric" and row["status"] != "duplicate":
                field = rule["by"]
                pending.append(dict(ref=row["ref"], reason=issue, field=name,
                                    metric_field=field, raw_metric=row["raw"][field]))
    return pending, decisions


def status_literal(contract, partial, mapping):
    # Interpret only explicit alternatives. Free-text contracts need an Agent.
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
    key = "partial" if partial else "complete"
    if key in mapping:
        require(mapping[key] in options, "status_values contradicts contract enum")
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
    rows, sources, files = [], [], {"rules.json":rule_bytes,"clean.py":Path(__file__).read_bytes()}
    if case_bytes is not None:
        files["case.json"]=case_bytes
    for i,path in enumerate(args.input,1):
        data = path.read_bytes()
        enc = cfg.get("encoding","utf-8-sig")
        sep = cfg.get("delimiter","\t" if path.suffix.lower()==".tsv" else ",")
        decoded = data.decode(enc)
        require("\x00" not in decoded and "\ufffd" not in decoded, "suspect encoding")
        reader = csv.reader(io.StringIO(decoded,newline=""),delimiter=sep,strict=True)
        header = next(reader,None)
        require(header and len(header)==len(names) and set(header)==set(names),
                f"{path}: absent, duplicate or unmatched header; expected {names}")
        snapshot = f"input{i}"+(".tsv" if sep=="\t" else ".csv")
        files[snapshot] = data
        start = len(rows)
        for record in reader:
            require(len(record)==len(header),f"{path}:{reader.line_num}: wrong width")
            raw = dict(zip(header,record))
            values,issues,actions = normalize(raw,cfg["fields"])
            rows.append(dict(ref=f"{snapshot}:{reader.line_num}",raw=raw,values=values,
                             issues=issues,actions=actions))
        sources.append(dict(input=str(path),snapshot=snapshot,sha256=digest(data),
                            encoding=enc,delimiter=sep,rows=len(rows)-start))
    groups = classify(rows,cfg)
    kept = [r for r in rows if r["status"]=="kept"]
    review = [r for r in rows if r["status"]!="kept"]
    counts = Counter(r["status"] for r in rows)
    pending, decisions = unresolved_items(rows, sources, cfg)
    contract = case.get("output_contract")
    literal = status_literal(contract, bool(pending), cfg.get("status_values", {}))
    warnings = sorted({item["reason"] for item in pending})
    report = dict(input_rows=len(rows),clean_rows=len(kept),review_rows=len(review),
                  statuses=counts,duplicate_groups=groups,input_fields=profile(rows,names),
                  clean_fields=profile(kept,names),warnings=warnings,unresolved=pending,unit_decisions=decisions)
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    for filename,data in files.items():
        (out/filename).write_bytes(data)
    def save(filename,obj):
        (out/filename).write_text(dump(obj)+"\n",encoding="utf8")
    with (out/"audit.jsonl").open("w",encoding="utf8") as f:
        for r in rows:
            f.write(dump(r)+"\n")
    for filename,subset in (("clean.csv",kept),("review.csv",review)):
        with (out/filename).open("w",encoding="utf8",newline="") as f:
            writer = csv.writer(f)
            if subset is kept:
                writer.writerow(names)
                writer.writerows([r["values"][n] for n in names] for r in kept)
            else:
                writer.writerow(["ref","status","issues","raw"])
                writer.writerows([r["ref"],r["status"],dump(r["issues"]),dump(r["raw"])] for r in review)
    save("report.json",report)
    audit = [load(s) for s in (out/"audit.jsonl").read_bytes().splitlines()]
    recorded = load((out/"report.json").read_bytes())
    with (out/"clean.csv").open(encoding="utf8",newline="") as f:
        actual = list(csv.DictReader(f))
    with (out/"review.csv").open(encoding="utf8",newline="") as f:
        refs = [r["ref"] for r in csv.DictReader(f)]
    require(actual==[r["values"] for r in audit if r["status"]=="kept"]
            and refs==[r["ref"] for r in audit if r["status"]!="kept"]
            and len(actual)+len(refs)==recorded["input_rows"]==len(audit)
            and len(actual)==recorded["clean_rows"] and len(refs)==recorded["review_rows"]
            and len({tuple(r[k] for k in cfg["keys"]) for r in actual})==len(actual)
            and all(sum(not r[n] for r in actual)==recorded["clean_fields"][n]["blank"]
                    for n in names), "output reconciliation failed")
    replay = ["python3","clean.py","--rules","rules.json","--out","repeat"]
    for s in sources:
        replay.extend(["--input",s["snapshot"]])
    if args.case:
        replay.extend(["--case","case.json"])
    save("run.json",dict(python=platform.python_version(),replay=replay,verified=True,
        sha256={p.name:digest(p.read_bytes()) for p in out.iterdir() if p.is_file()}))
    result = dict(case_id=case.get("case_id"),execution_succeeded=True,
        has_unresolved=bool(pending),unresolved=pending,unit_decisions=decisions,
        sources=sources,uncertainty=warnings,changes="audit.jsonl",quality="report.json",
        main_result="clean.csv",review="review.csv",reproduction="run.json",
        clean_rows=len(actual),input_rows=len(rows))
    if literal is not None:
        result["status"] = literal
    if contract is not None:
        result["pending_contract"]=contract
    save("result.json",result)
    print(dump(result))


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input",type=Path,action="append",required=True)
    parser.add_argument("--rules",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--case",type=Path)
    try:
        run(parser.parse_args())
    except Exception as error:
        print(dump(dict(execution_succeeded=False,status="failed",reason=f"{type(error).__name__}: {error}")),file=sys.stderr)
        sys.exit(2)

