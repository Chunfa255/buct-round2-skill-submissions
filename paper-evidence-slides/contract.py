"""Dynamic output_contract inspection, validation, and atomic result.json write-back."""
import json
import os
import re
from pathlib import Path

TYPE_MAP = {
    "string": str,
    "str": str,
    "file": str,
    "path": str,
    "integer": int,
    "int": int,
    "number": (int, float),
    "float": (int, float),
    "boolean": bool,
    "bool": bool,
    "array": list,
    "list": list,
    "object": dict,
    "dict": dict,
    "null": type(None),
}

PATH_FIELD_HINTS = (
    "path", "file", "pptx", "pdf", "png", "preview", "previews",
    "deck", "editable_deck", "rendered_pdf", "evidence_file", "audit_file"
)


def atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _check_type(value, expected):
    if isinstance(expected, list):
        return any(_check_type(value, t) for t in expected)
    if not isinstance(expected, str):
        return True
    exp = expected.strip().lower()
    if exp in ("any", ""):
        return True
    if exp in ("integer", "int"):
        return isinstance(value, int) and not isinstance(value, bool)
    if exp in ("number", "float"):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    py_type = TYPE_MAP.get(exp)
    if py_type is None:
        return True
    return isinstance(value, py_type)


def _flat_spec(value):
    description = value.strip().lower()
    if description in ("relative path", "relative file path"):
        return {"type":"string", "format":"path", "relative":True, "minLength":1}
    match = re.fullmatch(r"array of (?:records|objects) with (.+)", value.strip(), re.I)
    if match:
        names = re.split(r"\s*,\s*|\s+and\s+", match.group(1))
        if all(name.isidentifier() for name in names):
            return {"type":"array", "items":{"type":"object", "required":names}}
    return {"type":value}


def _normalize_contract(raw_contract):
    """Normalize diverse output_contract representations into a unified spec dict."""
    if not raw_contract:
        return {
            "style": "empty",
            "required": [],
            "properties": {},
            "required_files": [],
            "additional_properties": True,
        }

    # Case 1: list of field names or list of field spec dicts
    if isinstance(raw_contract, list):
        required = []
        props = {}
        for item in raw_contract:
            if isinstance(item, str):
                required.append(item)
                props[item] = {}
            elif isinstance(item, dict) and item.get("name"):
                name = item["name"]
                if item.get("required", True):
                    required.append(name)
                props[name] = {k: v for k, v in item.items() if k not in ("name", "required")}
        return {
            "style": "field_list",
            "required": required,
            "properties": props,
            "required_files": [],
            "additional_properties": True,
        }

    if not isinstance(raw_contract, dict):
        return {
            "style": "unknown",
            "required": [],
            "properties": {},
            "required_files": [],
            "additional_properties": True,
        }

    # Unwrap nested "schema" / "result_schema" if present alongside Harbor keys
    schema_part = raw_contract.get("schema") or raw_contract.get("result_schema") or raw_contract

    # Case 2: JSON Schema object style (has properties or type=="object" or required list)
    is_json_schema = isinstance(schema_part, dict) and (
        "properties" in schema_part
        or schema_part.get("type") == "object"
        or isinstance(schema_part.get("required"), list)
    )

    required = []
    props = {}
    required_files = []
    additional_props = True
    style = "json_schema" if is_json_schema else "flat_contract"

    if is_json_schema:
        required.extend(schema_part.get("required", []))
        for k, v in (schema_part.get("properties") or {}).items():
            props[k] = v if isinstance(v, dict) else {"type": str(v)}
        if "additionalProperties" in schema_part:
            additional_props = schema_part["additionalProperties"]

    # Case 3: Harbor-style keys: required_fields, fields, required_files, output_files
    for rk in ("required_fields", "fields_required"):
        if isinstance(raw_contract.get(rk), list):
            style = "harbor_contract" if not is_json_schema else "hybrid_contract"
            for f in raw_contract[rk]:
                if isinstance(f, str) and f not in required:
                    required.append(f)

    if isinstance(raw_contract.get("fields"), dict):
        style = "harbor_contract" if not is_json_schema else "hybrid_contract"
        for k, v in raw_contract["fields"].items():
            if isinstance(v, str):
                props.setdefault(k, {"type": v})
            elif isinstance(v, dict):
                if v.get("required") and k not in required:
                    required.append(k)
                props.setdefault(k, v)
    elif isinstance(raw_contract.get("fields"), list):
        style = "harbor_contract" if not is_json_schema else "hybrid_contract"
        for item in raw_contract["fields"]:
            if isinstance(item, str) and item not in required:
                required.append(item)
                props.setdefault(item, {})
            elif isinstance(item, dict) and item.get("name"):
                name = item["name"]
                if item.get("required", True) and name not in required:
                    required.append(name)
                props.setdefault(name, item)

    for fk in ("required_files", "output_files", "expected_files", "expected_artifacts"):
        val = raw_contract.get(fk)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, str):
                    required_files.append(entry)
                elif isinstance(entry, dict) and entry.get("path"):
                    required_files.append(entry["path"])

    # Case 4: Simple flat map like {"case_id": "string", "pptx_path": "file"}
    meta_keys = {
        "type", "required", "properties", "additionalProperties", "schema", "result_schema",
        "required_fields", "fields_required", "optional_fields", "fields",
        "required_files", "output_files", "expected_files", "expected_artifacts",
        "$schema", "title", "description", "version", "notes"
    }
    if not is_json_schema and not required and not props:
        flat_entries = {k: v for k, v in raw_contract.items() if k not in meta_keys}
        if flat_entries:
            style = "flat_type_map"
            for k, v in flat_entries.items():
                if isinstance(v, str):
                    required.append(k)
                    props[k] = _flat_spec(v)
                elif isinstance(v, dict):
                    if v.get("required", True):
                        required.append(k)
                    props[k] = v
                else:
                    required.append(k)
                    props[k] = {}

    return {
        "style": style,
        "required": required,
        "properties": props,
        "required_files": required_files,
        "additional_properties": additional_props,
    }


def summarize_contract(raw_contract, case_id=None):
    """Produce a human/agent-readable summary of output_contract for work/contract_summary.json."""
    norm = _normalize_contract(raw_contract)
    skeleton = {}
    if case_id is not None:
        skeleton["case_id"] = case_id
    for field in norm["required"]:
        if field in skeleton:
            continue
        spec = norm["properties"].get(field, {})
        t = spec.get("type", "any")
        if isinstance(t, list):
            t = t[0] if t else "any"
        if t in ("array", "list"):
            skeleton[field] = []
        elif t in ("object", "dict"):
            skeleton[field] = {}
        elif t in ("integer", "int", "number", "float"):
            skeleton[field] = 0
        elif t in ("boolean", "bool"):
            skeleton[field] = False
        else:
            skeleton[field] = ""
    return {
        "contract_style": norm["style"],
        "case_id": case_id,
        "required_fields": norm["required"],
        "properties": norm["properties"],
        "required_files": norm["required_files"],
        "skeleton": skeleton,
    }


def _validate_node(value, spec, path, errors):
    if not isinstance(spec, dict):
        return
    if "const" in spec and value != spec["const"]:
        errors.append(f"{path}: expected const {spec['const']!r}, got {value!r}")
    if "enum" in spec and value not in spec["enum"]:
        errors.append(f"{path}: value {value!r} not in enum {spec['enum']!r}")
    if "type" in spec and not _check_type(value, spec["type"]):
        errors.append(f"{path}: expected type {spec['type']!r}, got {type(value).__name__}")
        return
    if "anyOf" in spec and isinstance(spec["anyOf"], list):
        sub_ok = False
        for branch in spec["anyOf"]:
            branch_errs = []
            _validate_node(value, branch, path, branch_errs)
            if not branch_errs:
                sub_ok = True
                break
        if not sub_ok:
            errors.append(f"{path}: value does not satisfy anyOf schema")
    if "oneOf" in spec and isinstance(spec["oneOf"], list):
        matches = 0
        for branch in spec["oneOf"]:
            branch_errs = []
            _validate_node(value, branch, path, branch_errs)
            if not branch_errs:
                matches += 1
        if matches != 1:
            errors.append(f"{path}: value matched {matches} branches of oneOf (expected 1)")

    if isinstance(value, str):
        if "minLength" in spec and len(value) < spec["minLength"]:
            errors.append(f"{path}: string length {len(value)} < minLength {spec['minLength']}")
        if "maxLength" in spec and len(value) > spec["maxLength"]:
            errors.append(f"{path}: string length {len(value)} > maxLength {spec['maxLength']}")
        if "pattern" in spec and not re.search(spec["pattern"], value):
            errors.append(f"{path}: string does not match pattern {spec['pattern']!r}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in spec and value < spec["minimum"]:
            errors.append(f"{path}: value {value} < minimum {spec['minimum']}")
        if "maximum" in spec and value > spec["maximum"]:
            errors.append(f"{path}: value {value} > maximum {spec['maximum']}")
    elif isinstance(value, list):
        if "minItems" in spec and len(value) < spec["minItems"]:
            errors.append(f"{path}: list length {len(value)} < minItems {spec['minItems']}")
        if "maxItems" in spec and len(value) > spec["maxItems"]:
            errors.append(f"{path}: list length {len(value)} > maxItems {spec['maxItems']}")
        if "items" in spec and isinstance(spec["items"], dict):
            for idx, item in enumerate(value):
                _validate_node(item, spec["items"], f"{path}[{idx}]", errors)
    elif isinstance(value, dict):
        for req in spec.get("required", []):
            if req not in value:
                errors.append(f"{path}.{req}: missing required field")
        props = spec.get("properties") or {}
        for k, v in value.items():
            if k in props:
                _validate_node(v, props[k], f"{path}.{k}", errors)
            elif spec.get("additionalProperties") is False:
                errors.append(f"{path}.{k}: additional property not allowed")


def _looks_like_file_path(field_name, value, spec=None):
    if not isinstance(value, str) or not value.strip():
        return False
    if spec and isinstance(spec, dict) and str(spec.get("type", "")).lower() in ("file", "path"):
        return True
    if spec and isinstance(spec, dict) and str(spec.get("format", "")).lower() in ("file", "path", "file-path"):
        return True
    lower_name = field_name.lower()
    if any(h in lower_name for h in PATH_FIELD_HINTS):
        if re.search(r"\.(pptx|pdf|png|jpg|jpeg|json|md|txt|csv)$", value.strip(), re.IGNORECASE):
            return True
    return False


def _valid_output(target, out_dir):
    try:
        target.resolve().relative_to(Path(out_dir).resolve())
        return target.is_file() and target.stat().st_size > 0
    except (OSError, ValueError, RuntimeError):
        return False


def _resolve_out_file(out_dir, rel_or_abs):
    p = Path(rel_or_abs)
    if p.is_absolute():
        return p
    return Path(out_dir) / p


NON_OUTPUT_AUDIT_KEYS = {
    "inputs", "evidence", "changes", "archived_previous",
    "origin_check", "constraints", "contract_validation", "versions", "font_audit"
}


def _collect_file_refs(data, props, out_dir, checked_files, errors, warnings, prefix="$"):
    if isinstance(data, dict):
        for k, v in data.items():
            spec = props.get(k, {}) if isinstance(props, dict) else {}
            child_path = f"{prefix}.{k}"
            # Do not treat input-side provenance records as output artifacts under out_dir
            if prefix == "$" and k in NON_OUTPUT_AUDIT_KEYS and k not in (props or {}):
                continue
            if k == "artifacts" and isinstance(v, list):
                for idx, item in enumerate(v):
                    if isinstance(item, str):
                        target = _resolve_out_file(out_dir, item)
                        exists = _valid_output(target, out_dir)
                        checked_files.append({"field": f"{child_path}[{idx}]", "path": item, "exists": exists})
                        if not exists:
                            errors.append(f"{child_path}[{idx}]: referenced artifact missing or empty: {item}")
            elif _looks_like_file_path(k, v, spec):
                if isinstance(spec, dict) and spec.get("relative") and Path(v).is_absolute():
                    errors.append(f"{child_path}: expected a relative output path")
                target = _resolve_out_file(out_dir, v)
                exists = _valid_output(target, out_dir)
                checked_files.append({"field": child_path, "path": v, "exists": exists})
                if not exists:
                    errors.append(f"{child_path}: referenced file missing or empty: {v}")
            elif isinstance(v, list) and any(h in k.lower() for h in ("preview", "file", "artifact", "image")):
                for idx, item in enumerate(v):
                    if isinstance(item, str) and re.search(r"\.(pptx|pdf|png|jpg|jpeg|json|md|txt|csv)$", item, re.I):
                        target = _resolve_out_file(out_dir, item)
                        exists = _valid_output(target, out_dir)
                        checked_files.append({"field": f"{child_path}[{idx}]", "path": item, "exists": exists})
                        if not exists:
                            errors.append(f"{child_path}[{idx}]: referenced file missing or empty: {item}")
                    elif isinstance(item, dict):
                        _collect_file_refs(item, {}, out_dir, checked_files, errors, warnings, f"{child_path}[{idx}]")
            elif isinstance(v, dict):
                sub_props = spec.get("properties", {}) if isinstance(spec, dict) else {}
                _collect_file_refs(v, sub_props, out_dir, checked_files, errors, warnings, child_path)
            elif isinstance(v, list):
                item_props = (spec.get("items") or {}).get("properties", {}) if isinstance(spec, dict) else {}
                for idx, item in enumerate(v):
                    if isinstance(item, dict):
                        _collect_file_refs(item, item_props, out_dir, checked_files, errors, warnings, f"{child_path}[{idx}]")


def _collect_explicit_paths(value, spec, out_dir, checked_files, errors, path="$"):
    """Check paths declared by the schema even without file-like field names or extensions.

    Traversal follows declared object properties and nested array item schemas.
    Unspecified provenance fields are left to the existing heuristic checks.
    """
    if not isinstance(spec, dict):
        return
    type_hint = str(spec.get("type", "")).lower()
    format_hint = str(spec.get("format", "")).lower()
    is_path = type_hint in ("file", "path") or format_hint in ("file", "path", "file-path")
    if is_path:
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{path}: expected non-empty output path")
            return
        if spec.get("relative") and Path(value).is_absolute():
            message = f"{path}: expected a relative output path"
            if message not in errors:
                errors.append(message)
        if not any(row.get("field") == path and row.get("path") == value for row in checked_files):
            target = _resolve_out_file(out_dir, value)
            exists = _valid_output(target, out_dir)
            checked_files.append({"field": path, "path": value, "exists": exists})
            if not exists:
                errors.append(f"{path}: referenced file missing or empty: {value}")
    if isinstance(value, list) and isinstance(spec.get("items"), dict):
        for i, item in enumerate(value):
            _collect_explicit_paths(item, spec["items"], out_dir, checked_files, errors, f"{path}[{i}]")
    if isinstance(value, dict):
        props = spec.get("properties") or {}
        for key, val in value.items():
            if key in props:
                _collect_explicit_paths(val, props[key], out_dir, checked_files, errors, f"{path}.{key}")


def validate_contract(payload, raw_contract, out_dir, expected_case_id=None):
    """Validate result payload against dynamic output_contract and on-disk output files."""
    errors = []
    warnings = []
    checked_files = []
    norm = _normalize_contract(raw_contract)

    if not isinstance(payload, dict):
        return {
            "valid": False,
            "contract_style": norm["style"],
            "errors": ["result payload must be a JSON object"],
            "warnings": [],
            "checked_files": [],
        }

    # Check case_id
    if expected_case_id is not None:
        if "case_id" not in payload:
            errors.append(f"$.case_id: missing required case_id (expected {expected_case_id!r})")
        elif payload["case_id"] != expected_case_id:
            errors.append(f"$.case_id: mismatch (expected {expected_case_id!r}, got {payload['case_id']!r})")

    # Check top-level contract schema
    root_spec = {
        "type": "object",
        "required": norm["required"],
        "properties": norm["properties"],
        "additionalProperties": norm["additional_properties"],
    }
    _validate_node(payload, root_spec, "$", errors)

    # Check core provenance expectations when contract is empty
    if norm["style"] == "empty":
        for core_key in ("status", "artifacts", "evidence", "changes", "uncertainty"):
            if core_key not in payload:
                warnings.append(f"$.{core_key}: recommended provenance field absent")

    # Check required_files declared in output_contract
    for rf in norm["required_files"]:
        target = _resolve_out_file(out_dir, rf)
        exists = _valid_output(target, out_dir)
        checked_files.append({"field": "output_contract.required_files", "path": rf, "exists": exists})
        if not exists:
            errors.append(f"output_contract.required_files: missing or empty file {rf}")

    # Check file references inside payload
    _collect_file_refs(payload, norm["properties"], out_dir, checked_files, errors, warnings)
    _collect_explicit_paths(payload, root_spec, out_dir, checked_files, errors)

    # Consistency check on status vs uncertainty
    status = payload.get("status")
    uncertainty = payload.get("uncertainty")
    if status in ("completed", "ok", "success", "rendered_pending_review") and isinstance(uncertainty, list) and uncertainty:
        warnings.append(f"$.status is {status!r} while uncertainty list is non-empty ({len(uncertainty)} items)")

    return {
        "valid": len(errors) == 0,
        "contract_style": norm["style"],
        "errors": errors,
        "warnings": warnings,
        "checked_files": checked_files,
    }


def finalize_result(case_path, work_dir, out_dir, input_path=None, merge_audit=False, allow_partial=False):
    """Validate final result against output_contract and atomically write out/result.json without altering audit.json."""
    work_dir = Path(work_dir)
    out_dir = Path(out_dir)
    case_path = Path(case_path)

    raw_contract = {}
    expected_case_id = None
    if case_path.exists():
        case_data = json.loads(case_path.read_text(encoding="utf-8"))
        expected_case_id = case_data.get("case_id")
        raw_contract = case_data.get("output_contract", {})
    elif (work_dir / "contract.json").exists():
        raw_contract = json.loads((work_dir / "contract.json").read_text(encoding="utf-8"))

    # Resolve candidate payload
    if input_path:
        src = Path(input_path)
    elif (work_dir / "final_result.json").exists():
        src = work_dir / "final_result.json"
    elif (out_dir / "result.json").exists():
        src = out_dir / "result.json"
    elif (out_dir / "audit.json").exists():
        src = out_dir / "audit.json"
    else:
        raise FileNotFoundError("no candidate result JSON found (checked --input, work/final_result.json, out/result.json, out/audit.json)")

    payload = json.loads(src.read_text(encoding="utf-8"))

    if merge_audit and (out_dir / "audit.json").exists():
        audit = json.loads((out_dir / "audit.json").read_text(encoding="utf-8"))
        for key in ("case_id", "status", "artifacts", "evidence", "changes", "uncertainty", "versions", "inputs", "render", "font_audit"):
            if key not in payload and key in audit:
                payload[key] = audit[key]

    if expected_case_id is not None and "case_id" not in payload:
        payload["case_id"] = expected_case_id

    report = validate_contract(payload, raw_contract, out_dir, expected_case_id=expected_case_id)
    atomic_write_json(work_dir / "contract_check.json", report)

    if not report["valid"] and not allow_partial:
        raise ValueError("output_contract validation failed: " + "; ".join(report["errors"]))

    if not report["valid"] and allow_partial:
        payload.setdefault("status", "partial")
        if payload["status"] not in ("partial", "failed", "missing_input"):
            payload["status"] = "partial"
        unc = payload.setdefault("uncertainty", [])
        if isinstance(unc, list):
            for err in report["errors"]:
                msg = f"contract_gap: {err}"
                if msg not in unc:
                    unc.append(msg)

    atomic_write_json(out_dir / "result.json", payload)
    return report, payload
