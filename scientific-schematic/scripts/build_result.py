"""Assemble and validate structured result.json for scientific schematic tasks.

Python 3.9+ standard library only. Aligns with the public challenge output
contract: case_id, honest status, editable sources, verified exports,
element-level provenance, uncertainty list, change records, and limits.
"""

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(cond, msg):
    if not cond:
        raise ValueError(msg)


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description="Build and validate structured result.json.")
    parser.add_argument("--graph", type=Path, required=True, help="Source-bound graph JSON")
    parser.add_argument("--svg", type=Path, required=True, help="Editable SVG file")
    parser.add_argument("--audit", type=Path, required=True, help="Audit JSON from schematic.py or diagram_engine.py")
    parser.add_argument("--export", type=Path, default=None, help="Export report JSON from export_check.py")
    parser.add_argument("--case-json", type=Path, default=None, help="Optional /input/case.json for contract echo")
    parser.add_argument("--status", choices=["completed", "partial", "failed"], default=None)
    parser.add_argument("--limit", action="append", default=[], help="Known limit or caveat (repeatable)")
    parser.add_argument("--note", default="", help="Summary note for reviewers")
    parser.add_argument("--out", type=Path, required=True, help="Output result.json path")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting existing result.json")
    args = parser.parse_args()

    if args.out.exists() and not args.overwrite:
        raise FileExistsError(f"Target already exists (pass --overwrite to replace): {args.out}")

    check(args.graph.is_file(), f"Missing graph file: {args.graph}")
    check(args.svg.is_file(), f"Missing SVG file: {args.svg}")
    check(args.audit.is_file(), f"Missing audit file: {args.audit}")

    graph = load_json(args.graph)
    audit = load_json(args.audit)
    export_rep = load_json(args.export) if args.export else None
    case_spec = load_json(args.case_json) if (args.case_json and args.case_json.is_file()) else None

    case_id = graph.get("case_id")
    check(isinstance(case_id, str) and case_id.strip(), "graph missing case_id")
    check(audit.get("case_id") == case_id, "audit case_id does not match graph case_id")
    if case_spec and case_spec.get("case_id"):
        check(case_spec["case_id"] == case_id, "case.json case_id does not match graph case_id")

    svg_sha = sha256_file(args.svg)
    graph_sha = sha256_file(args.graph)
    check(
        audit.get("svg_sha256") == svg_sha,
        f"SVG SHA-256 mismatch between file ({svg_sha[:12]}) and audit ({str(audit.get('svg_sha256'))[:12]})",
    )
    check(
        audit.get("graph_sha256") == graph_sha,
        "Graph SHA-256 mismatch between file and audit",
    )

    # Verify export files exist on disk and match recorded hashes.
    verified_exports = {}
    export_ok = False
    if export_rep:
        check(
            export_rep.get("svg_preflight", {}).get("svg_sha256") == svg_sha,
            "export_check SVG SHA-256 does not match SVG file",
        )
        export_ok = export_rep.get("status") == "passed"
        for fmt, info in export_rep.get("exports", {}).items():
            p = Path(info["path"])
            check(p.is_file(), f"Exported {fmt} file missing on disk: {p}")
            actual_sha = sha256_file(p)
            check(actual_sha == info["sha256"], f"Exported {fmt} SHA-256 mismatch on disk")
            verified_exports[fmt] = info

    limits = list(args.limit)
    if not export_rep:
        limits.append("No export_check.json provided; PNG/PDF rendering compliance not verified.")
    elif not export_ok:
        limits.append(f"Export compliance check reported errors: {export_rep.get('errors', [])}")

    status = args.status
    if status is None:
        if audit.get("status") == "svg_checked" and export_ok and verified_exports:
            status = "completed"
        elif audit.get("status") == "svg_checked":
            status = "partial"
        else:
            status = "failed"
    if status == "completed":
        check(
            audit.get("status") == "svg_checked" and export_ok and bool(verified_exports),
            "Cannot mark status='completed' without passed SVG audit and verified rendered exports",
        )

    # Build uncertainty & human review items directly from audit elements.
    uncertain_ids = audit.get("uncertain", [])
    elements = audit.get("elements", {})
    uncertainty_records = []
    for uid in uncertain_ids:
        el = elements.get(uid, {})
        fact = el.get("fact", {})
        uncertainty_records.append(
            {
                "element_id": uid,
                "source": el.get("source"),
                "locator": fact.get("locator"),
                "quote": fact.get("quote"),
                "rendered_text": el.get("text"),
                "requires_human_confirmation": True,
            }
        )

    # Build concise source/evidence table.
    sources = []
    for fid, fact in graph.get("facts", {}).items():
        sources.append(
            {
                "fact_id": fid,
                "kind": fact.get("kind"),
                "status": fact.get("status"),
                "locator": fact.get("locator"),
                "quote": fact.get("quote"),
            }
        )

    result = {
        "case_id": case_id,
        "status": status,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": args.note or f"Source-bound editable schematic ({len(elements)} audited elements).",
        "editable_sources": {
            "svg": {
                "path": str(args.svg),
                "sha256": svg_sha,
                "audit_status": audit.get("status"),
                "schema": audit.get("schema", "linear_procedure_core_v1"),
                "editable_text_count": (
                    export_rep.get("svg_preflight", {}).get("editable_text_count") if export_rep else None
                ),
                "named_group_count": (
                    export_rep.get("svg_preflight", {}).get("named_group_count") if export_rep else None
                ),
            },
            "graph_json": {
                "path": str(args.graph),
                "sha256": graph_sha,
            },
        },
        "exports": {
            "compliance_status": export_rep.get("status") if export_rep else "not_run",
            "tool_versions": export_rep.get("tool_versions", {}) if export_rep else {},
            "font_resolution": export_rep.get("font_resolution", {}) if export_rep else {},
            "artifacts": verified_exports,
            "warnings": export_rep.get("warnings", []) if export_rep else [],
            "errors": export_rep.get("errors", []) if export_rep else [],
        },
        "provenance": {
            "sources": sources,
            "elements": elements,
            "geometry_checks": audit.get("geometry_checks"),
            "legend_and_data_mapping": audit.get("legend_check"),
        },
        "uncertainty": {
            "count": len(uncertainty_records),
            "items": uncertainty_records,
        },
        "change_records": audit.get("changes", graph.get("changes", [])),
        "limits": limits,
    }

    # Echo any extra output_contract keys declared by /input/case.json without fabricating values.
    if case_spec and isinstance(case_spec.get("output_contract"), dict):
        contract_keys = list(case_spec["output_contract"].keys())
        result["output_contract_check"] = {
            "declared_fields": contract_keys,
            "present_top_level": [k for k in contract_keys if k in result],
            "unmapped_fields": [k for k in contract_keys if k not in result],
        }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "result_written",
                "case_id": case_id,
                "result_status": status,
                "out": str(args.out),
                "exports_verified": sorted(verified_exports.keys()),
                "uncertain_count": len(uncertainty_records),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def error_hint(exc):
    msg = str(exc)
    if isinstance(exc, FileExistsError):
        return "Pass --overwrite or write to a new result.json path."
    if "Cannot mark status='completed'" in msg:
        return "Run export_check.py and pass --export <json>, or honestly mark --status partial with --limit."
    if "SHA-256 mismatch" in msg:
        return "Re-run verify and export_check.py on the latest SVG/graph so hashes match the files on disk."
    return None


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as exc:
        payload = {"status": "error", "error": str(exc)}
        hint = error_hint(exc)
        if hint:
            payload["hint"] = hint
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
