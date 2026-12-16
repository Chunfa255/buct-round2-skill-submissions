"""Paper to slides. Semantic planning belongs to the calling agent."""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pptx
from pptx import Presentation
from pptx.util import Pt
from pptx.enum.text import MSO_AUTO_SIZE

from contract import atomic_write_json, finalize_result, summarize_contract, validate_contract
from deck_adapt import (
    apply_carry_over,
    audit_fonts,
    check_deck_origin,
    check_slide_geometry,
    check_text_overflow,
    describe_shapes,
    extract_requested_fonts,
)
from sources import SourceBundle, fitz, norm_key, render_pdf_previews


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, value):
    atomic_write_json(path, value)


def key(s):
    return norm_key(s)


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def _hash_input(path):
    p = Path(path)
    if p.is_file():
        return hashlib.sha256(p.read_bytes()).hexdigest()
    h = hashlib.sha256()
    for child in sorted(c for c in p.rglob("*") if c.is_file()):
        h.update(str(child.relative_to(p)).encode("utf-8"))
        h.update(hashlib.sha256(child.read_bytes()).digest())
    return f"dir:{h.hexdigest()}"


def _isolate_stale_outputs(out_dir, work_dir, run_id):
    """Move any previous managed build artifacts out of out_dir into work_dir/archive/<run_id>/."""
    managed = []
    for name in ("deck.pptx", "deck.pdf", "evidence.json"):
        p = out_dir / name
        if p.exists():
            managed.append(p)
    for p in sorted(out_dir.glob("page-*.png")):
        if re.match(r"^page-\d+\.png$", p.name):
            managed.append(p)
    if not managed:
        return []
    archive_dir = work_dir / "archive" / run_id
    archive_dir.mkdir(parents=True, exist_ok=True)
    moved = []
    for src in managed:
        dst = archive_dir / src.name
        shutil.move(str(src), str(dst))
        moved.append(src.name)
    return moved


def inspect(deck, source_bundle, work, template_deck=None):
    target_deck = template_deck if template_deck is not None else deck
    layouts = []
    for i, m in enumerate(target_deck.slide_masters):
        for j, l in enumerate(m.slide_layouts):
            layouts.append(dict(master=i, layout=j, name=l.name, shapes=describe_shapes(l)))
    inv = dict(
        layouts=layouts,
        starting=[describe_shapes(s) for s in deck.slides],
        slide_size_pt=[round(target_deck.slide_width / 12700.0, 1), round(target_deck.slide_height / 12700.0, 1)],
    )
    if template_deck is not None:
        inv["origin_check"] = check_deck_origin(template_deck, deck)
    write(work / "inventory.json", inv)
    write(work / "pages.json", source_bundle.pages)
    write(work / "sources.json", source_bundle.page_meta)
    msg = f"{len(layouts)} layouts, {len(deck.slides)} existing slides, {len(source_bundle.pages)} source pages"
    if template_deck is not None:
        same = inv["origin_check"]["same_origin"]
        msg += f", origin={'same' if same else 'heterogeneous'}"
    print(msg)


def fill(s, value, warnings, page):
    require(s.has_text_frame and value.strip(), f"{page}: invalid text slot {s.name}")
    tf = s.text_frame
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.NONE
    lines = value.splitlines()
    while len(tf.paragraphs) > len(lines):
        p = tf.paragraphs[-1]._p
        p.getparent().remove(p)
    for i, line in enumerate(lines):
        p = tf.paragraphs[i] if i < len(tf.paragraphs) else tf.add_paragraph()
        if p.runs:
            p.runs[0].text = line
            for r in p.runs[1:]:
                r.text = ""
        else:
            p.text = line
    check_text_overflow(s, value, warnings, page)


def check_source(e, pages):
    pg = e["page"]
    q_key = key(e.get("quote", ""))
    in_range = isinstance(pg, int) and 1 <= pg <= len(pages)
    if not (in_range and q_key and q_key in key(pages[pg - 1])):
        hint = ""
        if q_key:
            other_pages = [idx for idx, txt in enumerate(pages, 1) if idx != pg and q_key in key(txt)]
            if other_pages:
                hint = f" (found on page {other_pages[0]})"
        raise ValueError(f"unmatched quote on page {pg}{hint}: {str(e.get('quote', ''))[:60]}")
    require(str(e.get("locator", "")).strip(), "missing locator")
    return f"p.{pg} {e['locator']}"


def compose(deck, source_bundle, plan, result, template_deck=None):
    pages = source_bundle.pages
    slides = plan["slides"]
    n = len(slides)
    from claims import verify
    verify(slides)
    require(0 < n <= plan["max_slides"] and n == plan.get("exact_slides", n), "slide count violates plan")
    require(sum(s["seconds"] for s in slides) <= plan["seconds"] and plan.get("audience"), "audience/time")
    mode = plan["mode"]
    require(mode in ("new", "edit", "adapt"), "invalid mode")

    starting_deck = None
    if mode == "adapt":
        require(template_deck is not None, "adapt mode requires --template pointing to target template pptx")
        origin = check_deck_origin(template_deck, deck)
        result["origin_check"] = origin
        starting_deck = deck
        deck = template_deck
        for sid in list(deck.slides._sldIdLst):
            deck.part.drop_rel(sid.rId)
            deck.slides._sldIdLst.remove(sid)
    elif mode == "edit":
        require(len(deck.slides) <= n, "retain every starting slide in edit mode")
    else:
        if template_deck is not None:
            deck = template_deck
        for sid in list(deck.slides._sldIdLst):
            deck.part.drop_rel(sid.rId)
            deck.slides._sldIdLst.remove(sid)

    for num, item in enumerate(slides, 1):
        refs = [check_source(e, pages) for e in item["evidence"]]
        require(refs and item["notes"].strip() and item["seconds"] > 0, f"{num}: missing evidence/notes/time")
        old = (mode == "edit") and (num <= len(deck.slides))
        slide = (
            deck.slides[num - 1]
            if old
            else deck.slides.add_slide(deck.slide_masters[item.get("master", 0)].slide_layouts[item["layout"]])
        )

        def slot(k):
            if str(k).startswith("#"):
                return next(s for s in slide.shapes if s.shape_id == int(k[1:]))
            return slide.placeholders[int(k)]

        src_slide = None
        if mode == "adapt" and item.get("source_slide") is not None:
            src_idx = int(item["source_slide"])
            require(1 <= src_idx <= len(starting_deck.slides), f"{num}: invalid source_slide {src_idx}")
            src_slide = starting_deck.slides[src_idx - 1]
            apply_carry_over(
                slide, src_slide, item.get("carry_over"), deck, starting_deck, num, slot, fill, result
            )

        fields = item["fields"]
        for k, v in fields.items():
            s = slot(k)
            result["changes"].append(dict(slide=num, slot=k, before=getattr(s, "text", ""), after=v))
            fill(s, v, result["uncertainty"], num)

        claim = item["claim"].strip()
        slide_texts = [getattr(s, "text", "") for s in slide.shapes if s.has_text_frame]
        claim_present = (claim in fields.values()) or ((old or mode == "adapt") and any(claim in t for t in slide_texts))
        require(bool(claim) and claim_present, "claim must appear in a field")
        require(key(item["notes"]) not in key("".join(fields.values()) + "".join(slide_texts)), "notes repeat slide")

        occupied = {slot(k).shape_id for k in fields}
        for spec in item.get("tables", []):
            rows = spec["rows"]
            require(rows and rows[0] and all(isinstance(row,list) and len(row)==len(rows[0]) for row in rows), "invalid table grid")
            target = slot(spec["slot"])
            require(target.is_placeholder and target.shape_id not in occupied and not target.text.strip() or
                    (target.is_placeholder and target.shape_id not in occupied and spec.get("replace_text") == target.text),
                    "table needs empty placeholder or exact replace_text")
            occupied.add(target.shape_id)
            box = (target.left,target.top,target.width,target.height)
            obj = slide.shapes.add_table(len(rows),len(rows[0]),*box)
            obj.name = spec["caption"]
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    cell = obj.table.cell(r,c)
                    cell.text = str(value)
                    cell.text_frame.word_wrap = True
                    for para in cell.text_frame.paragraphs:
                        para.font.size = Pt(spec.get("font_pt",18))
            result["changes"].append(dict(slide=num, before=target.text, table=spec))
            target.text = ""

        for fig in item.get("figures", []):
            e = item["evidence"][fig["evidence_index"]]
            require(bool(fig.get("kind")), "invalid crop")
            s = slot(fig["slot"])
            require(s.shape_id not in occupied and str(fig["slot"]) not in fields and not getattr(s, "text", ""), "occupied figure slot")
            if old:
                for sh in slide.shapes:
                    if sh.shape_type == 13:
                        ox = min(sh.left + sh.width, s.left + s.width) - max(sh.left, s.left)
                        oy = min(sh.top + sh.height, s.top + s.height) - max(sh.top, s.top)
                        if ox > 0 and oy > 0 and (ox * oy) > 0.25 * min(sh.width * sh.height, max(1, s.width * s.height)):
                            raise ValueError("occupied figure slot (existing picture overlaps slot)")
            img_bytes, bw, bh = source_bundle.crop_figure(fig, e["page"])
            scale = min(s.width / bw, s.height / bh)
            w, h = int(bw * scale), int(bh * scale)
            pic = slide.shapes.add_picture(
                BytesIO(img_bytes), int(s.left + (s.width - w) / 2), int(s.top + (s.height - h) / 2), w, h
            )
            occupied.add(s.shape_id)
            pic.name = fig["kind"] + " " + refs[fig["evidence_index"]]
            result["changes"].append(dict(slide=num, crop=fig))

        notes = slide.notes_slide.notes_text_frame
        require(notes is not None, "missing notes placeholder")
        if old and notes.text:
            result["changes"].append(dict(slide=num, previous_notes=notes.text))
        prev_adapt_notes = ""
        if src_slide is not None and (item.get("carry_over") or {}).get("keep_notes"):
            src_ntf = src_slide.notes_slide.notes_text_frame
            if src_ntf and src_ntf.text.strip():
                prev_adapt_notes = src_ntf.text.strip()
                result["changes"].append(dict(slide=num, previous_notes=prev_adapt_notes))
        final_notes = item["notes"] + "\n" + " | ".join(refs)
        if prev_adapt_notes:
            final_notes += "\n[Carried Notes]\n" + prev_adapt_notes
        notes.text = final_notes

        check_slide_geometry(slide, deck, result["uncertainty"], num)
        result["evidence"].append(dict(slide=num, layout_name=slide.slide_layout.name, **item))

    return deck


def render(out, result, deck_for_fonts, pdf_backend="auto"):
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        result["failure_kind"] = "renderer_unavailable"
        raise ValueError("LibreOffice unavailable")
    result["versions"]["office"] = subprocess.check_output([exe, "--version"], timeout=20, text=True).strip()
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(
            [
                exe,
                "-env:UserInstallation=" + Path(d).resolve().as_uri(),
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                d,
                str(out / "deck.pptx"),
            ],
            check=True,
            timeout=120,
        )
        tmp_pdf = out / f".deck.pdf.tmp.{os.getpid()}"
        shutil.copyfile(Path(d) / "deck.pdf", tmp_pdf)
        os.replace(tmp_pdf, out / "deck.pdf")
    result["artifacts"].append("deck.pdf")

    render_records, render_warnings, render_backend = render_pdf_previews(
        out / "deck.pdf", out, result["evidence"], pdf_backend=pdf_backend
    )
    result["versions"]["render_pdf_backend"] = render_backend
    result["render"] = render_records
    for rec in render_records:
        result["artifacts"].append(rec["preview"])
    result["uncertainty"].extend(render_warnings)

    req_fonts = extract_requested_fonts(deck_for_fonts)
    font_audit, font_warnings = audit_fonts(req_fonts, render_records)
    result["font_audit"] = font_audit
    result["uncertainty"].extend(font_warnings)


def main():
    a = argparse.ArgumentParser()
    a.add_argument("action", choices=["inspect", "build", "finalize"])
    a.add_argument("--paper", type=Path, required=False)
    a.add_argument("--deck", type=Path, required=False)
    a.add_argument("--template", type=Path, default=None, help="Optional target template PPTX when --deck is a starting draft")
    a.add_argument("--extra-source", type=Path, action="append", default=[], help="Optional extra PDF or non-PDF source material")
    a.add_argument("--work", type=Path, default=Path("/app/work"))
    a.add_argument("--out", type=Path, default=Path("/app/output"))
    a.add_argument("--case", type=Path, default=Path("/input/case.json"))
    a.add_argument("--pdf-backend", choices=["auto", "pymupdf", "poppler"], default=None)
    a.add_argument("--input", type=Path, default=None, help="Candidate result JSON for finalize action")
    a.add_argument("--merge-audit", action="store_true", help="Fill missing provenance fields from out/audit.json during finalize")
    a.add_argument("--allow-partial", action="store_true", help="Allow writing partial result.json with recorded contract gaps")
    args = a.parse_args()

    work, out = args.work, args.out
    work.mkdir(exist_ok=True, parents=True)
    out.mkdir(exist_ok=True, parents=True)

    if args.action == "finalize":
        report, payload = finalize_result(
            args.case, work, out, input_path=args.input, merge_audit=args.merge_audit, allow_partial=args.allow_partial
        )
        print("finalize", "valid" if report["valid"] else "partial", report["contract_style"], len(report["errors"]), "errors")
        return

    require(args.paper is not None and args.deck is not None, "--paper and --deck are required for inspect/build")

    t = time.monotonic()
    run_id = f"{int(time.time())}-{os.getpid()}"
    pdf_backend = args.pdf_backend or os.environ.get("PAPER_PDF_BACKEND", "auto")
    result = dict(
        status="failed",
        run_id=run_id,
        case_id=None,
        artifacts=[],
        evidence=[],
        changes=[],
        uncertainty=[],
        versions=dict(
            python=platform.python_version(),
            pptx=pptx.__version__,
            pymupdf=fitz.VersionBind if fitz is not None else None,
        ),
        inputs={},
    )
    source_bundle = None
    raw_contract = {}

    try:
        if args.action == "build":
            archived = _isolate_stale_outputs(out, work, run_id)
            if archived:
                result["archived_previous"] = dict(archive_dir=str(work / "archive" / run_id), files=archived)

        if args.case.exists():
            case = read(args.case)
            result["case_id"] = case.get("case_id")
            raw_contract = case.get("output_contract", {})
            write(work / "contract.json", raw_contract)
            write(work / "contract_summary.json", summarize_contract(raw_contract, case_id=result["case_id"]))

        input_paths = [args.paper, args.deck] + list(args.extra_source)
        if args.template is not None:
            input_paths.append(args.template)
        for f in input_paths:
            if not f.exists():
                raise FileNotFoundError(f"missing input: {f}")
            result["inputs"][str(f)] = _hash_input(f)

        source_bundle = SourceBundle(args.paper, extra_paths=args.extra_source, pdf_backend=pdf_backend)
        result["versions"]["source_backend"] = source_bundle.backend_used
        result["uncertainty"].extend(source_bundle.warnings)

        deck = Presentation(args.deck)
        template_deck = Presentation(args.template) if args.template is not None else None

        if args.action == "inspect":
            inspect(deck, source_bundle, work, template_deck=template_deck)
            return

        plan = read(work / "plan.json")
        result["constraints"] = {k: v for k, v in plan.items() if k != "slides"}
        result["uncertainty"].extend(plan.get("uncertainty", []))
        built_deck = compose(deck, source_bundle, plan, result, template_deck=template_deck)

        tmp_pptx = out / f".deck.pptx.tmp.{os.getpid()}"
        built_deck.save(tmp_pptx)
        os.replace(tmp_pptx, out / "deck.pptx")
        result["artifacts"].append("deck.pptx")
        result["status"] = "partial"

        reopened = Presentation(out / "deck.pptx")
        require(len(reopened.slides) == len(plan["slides"]), "round trip count")
        for slide, row in zip(reopened.slides, plan["slides"]):
            require(row["notes"] in slide.notes_slide.notes_text_frame.text, "lost notes")

        write(out / "evidence.json", result["evidence"])
        result["artifacts"].append("evidence.json")

        render(out, result, reopened, pdf_backend=pdf_backend)

        contract_check = validate_contract(result, raw_contract, out, expected_case_id=result["case_id"])
        result["contract_validation"] = contract_check
        if not contract_check["valid"]:
            result["uncertainty"].append(
                "output_contract requires finalize before delivery: " + "; ".join(contract_check["errors"][:5])
            )

        if not result["uncertainty"]:
            result["status"] = "rendered_pending_review"
    except Exception as exc:
        result["uncertainty"].append(f"{type(exc).__name__}: {exc}")
        if isinstance(exc, FileNotFoundError) and not result["artifacts"]:
            result["status"] = "missing_input"
            result.setdefault("failure_kind", "missing_input")
        elif "failure_kind" not in result:
            result["failure_kind"] = "validation_error" if isinstance(exc, ValueError) else "runtime_error"
        raise
    finally:
        if source_bundle is not None:
            source_bundle.close()
        result["elapsed_s"] = round(time.monotonic() - t, 3)
        if args.action == "build" or result["uncertainty"]:
            write(out / "audit.json", result)
            if not (out / "result.json").exists() or args.action == "build":
                write(out / "result.json", result)
            print(result["status"], result["artifacts"], result["uncertainty"])


if __name__ == "__main__":
    main()
