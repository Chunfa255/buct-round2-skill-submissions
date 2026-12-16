"""Pure-text minimal reproducible runner for weekly-skill (deck.py).

Creates minimal synthetic templates and a minimal PNG inside a user-supplied
working directory, then executes inspect -> create (dropping sample slide) ->
edit (keeping slide 1 untouched) -> adapt (16:9 target template preserving
original table & figure) -> diff -> check -> finalize, plus negative tests.

Usage:
    python examples/repro_minimal.py /path/to/work_dir
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw
from pptx import Presentation
from pptx.util import Inches


def run_cli(cmd, expect_codes=(0,)):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode not in expect_codes:
        raise RuntimeError(
            f"Command failed (rc={proc.returncode}, expected {expect_codes}): {' '.join(map(str, cmd))}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def make_fixtures(work: Path):
    # 1. Template WITH an existing sample slide (4:3 default)
    tpl = Presentation()
    s0 = tpl.slides.add_slide(tpl.slide_layouts[0])
    s0.shapes.title.text = "Sample Template Cover (To Be Cleared)"
    tpl.save(str(work / "template_with_sample.pptx"))

    # 2. Target 16:9 widescreen template WITH a sample slide
    w_tpl = Presentation()
    w_tpl.slide_width = Inches(13.333)
    w_tpl.slide_height = Inches(7.5)
    ws0 = w_tpl.slides.add_slide(w_tpl.slide_layouts[0])
    ws0.shapes.title.text = "Widescreen Sample Slide"
    w_tpl.save(str(work / "target_widescreen_template.pptx"))

    # 3. Minimal fixture PNG (non-blank labeled diagram)
    im = Image.new("RGB", (420, 240), (242, 246, 252))
    draw = ImageDraw.Draw(im)
    draw.rectangle([10, 10, 409, 229], outline=(35, 75, 130), width=4)
    draw.rectangle([45, 70, 185, 175], fill=(60, 120, 200))
    draw.rectangle([235, 110, 375, 175], fill=(140, 175, 220))
    draw.text((28, 25), "Minimal Pilot Figure (12 samples)", fill=(20, 40, 80))
    im.save(str(work / "fig1_minimal.png"))


def main():
    if len(sys.argv) != 2:
        print("Usage: python examples/repro_minimal.py <work_dir>", file=sys.stderr)
        raise SystemExit(2)

    examples_dir = Path(__file__).resolve().parent
    deck_py = examples_dir.parent / "deck.py"
    work = Path(sys.argv[1]).resolve()
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    for fname in (
        "source_minimal.txt",
        "case_minimal.json",
        "plan_create.json",
        "plan_edit.json",
        "plan_adapt.json",
    ):
        shutil.copy2(examples_dir / fname, work / fname)

    make_fixtures(work)

    # 1. Inspect template
    run_cli([sys.executable, str(deck_py), "inspect", str(work / "template_with_sample.pptx"), "--out", str(work / "inspect.json")])

    # 2. Create from template with sample slide cleared
    run_cli([sys.executable, str(deck_py), "build", str(work / "plan_create.json"), str(work / "v1_create"), "--case", str(work / "case_minimal.json")])

    # Add a native table onto slide 2 of a copy (simulating an existing deck with an original table)
    v1_tbl_dir = work / "v1_with_table"
    v1_tbl_dir.mkdir()
    pr = Presentation(str(work / "v1_create" / "deck.pptx"))
    tbl_shape = pr.slides[1].shapes.add_table(3, 2, Inches(5.1), Inches(2.0), Inches(4.3), Inches(1.8))
    rows_data = [["Method", "Accuracy"], ["Baseline", "66.7%"], ["Pilot (10/12)", "83.3%"]]
    for r_i, row in enumerate(rows_data):
        for c_i, val in enumerate(row):
            tbl_shape.table.cell(r_i, c_i).text = val
    pr.save(str(v1_tbl_dir / "deck.pptx"))

    # 3. Local edit (keep slide 1 untouched, edit slide 2 only)
    run_cli([sys.executable, str(deck_py), "build", str(work / "plan_edit.json"), str(work / "v2_edit"), "--case", str(work / "case_minimal.json")])
    diff_v2 = json.loads((work / "v2_edit" / "diff.json").read_text(encoding="utf8"))
    assert diff_v2[0]["changed"] is False and diff_v2[1]["changed"] is True

    # 4. Cross-template adapt (preserve original picture on slide 1 & original table on slide 2)
    run_cli([sys.executable, str(deck_py), "build", str(work / "plan_adapt.json"), str(work / "v3_adapt"), "--case", str(work / "case_minimal.json")])

    # 5. Standalone diff between v2 and v3
    run_cli([sys.executable, str(deck_py), "diff", str(work / "v2_edit" / "deck.pptx"), str(work / "v3_adapt" / "deck.pptx"), "--out", str(work / "v2_vs_v3.json")])

    # 6. Finalize blocked before contract values are filled
    run_cli(
        [
            sys.executable,
            str(deck_py),
            "finalize",
            str(work / "v3_adapt"),
            "--case",
            str(work / "case_minimal.json"),
            "--status",
            "ok",
            "--review-note",
            "Attempt before contract fields supplied",
        ],
        expect_codes=(2,),
    )

    # 7. Finalize succeeds once contract values are supplied (if soffice rendered PDF/PNGs)
    res_v3 = json.loads((work / "v3_adapt" / "result.json").read_text(encoding="utf8"))
    values = {
        "deliverables": {"pptx": "deck.pptx", "pdf": "deck.pdf", "diff": "diff.json"},
        "evidence_summary": [
            "Slide 1: Section 1 (Method), Section 3 (Figure 1)",
            "Slide 2: Section 2 (Result), Section 4 (Limitation)",
        ],
    }
    (work / "contract_values.json").write_text(json.dumps(values, indent=2), encoding="utf8")
    expected_fin_code = (0,) if res_v3.get("render", {}).get("status") == "ok" else (2,)
    run_cli(
        [
            sys.executable,
            str(deck_py),
            "finalize",
            str(work / "v3_adapt"),
            "--case",
            str(work / "case_minimal.json"),
            "--values",
            str(work / "contract_values.json"),
            "--status",
            "ok",
            "--reviewed-pages",
            "1,2",
            "--review-note",
            "Minimal reproducible example verified.",
        ],
        expect_codes=expected_fin_code,
    )

    # 8. Negative test: bad quote blocked before deck.pptx creation
    bad_plan = json.loads((work / "plan_create.json").read_text(encoding="utf8"))
    bad_plan["pages"][0]["sources"][0]["quote"] = "fabricated quote not in source"
    (work / "plan_bad_quote.json").write_text(json.dumps(bad_plan, indent=2), encoding="utf8")
    run_cli(
        [sys.executable, str(deck_py), "build", str(work / "plan_bad_quote.json"), str(work / "v_bad_quote"), "--case", str(work / "case_minimal.json")],
        expect_codes=(1,),
    )
    assert not (work / "v_bad_quote" / "deck.pptx").exists()

    print("REPRO_MINIMAL_OK", str(work))


if __name__ == "__main__":
    main()
