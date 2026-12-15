# Scientific Schematic Editor Skill

Source-bound scientific schematic generation, editing, geometric verification, and publication-grade PNG/PDF export.

## Directory Layout

```text
skill/
├── SKILL.md                              # Agent skill entrypoint (YAML frontmatter + runbook)
├── README.md                             # Usage, dependencies, CLI, and self-check guide
├── scripts/
│   ├── schematic.py                      # Preserved original linear-procedure core (SHA-256 unchanged)
│   ├── diagram_engine.py                 # Extended editable relationship schematic engine
│   ├── export_check.py                   # Editable SVG preflight, PNG/PDF/EPS export & font/text check
│   └── build_result.py                   # Structured result.json contract assembler & validator
├── references/
│   └── contracts-and-rubric.md           # Public Harbor contract, JSON schema, glyph & journal rules
└── examples/
    ├── minimal_optics_example.json       # Synthetic demo for preserved linear core (NOT a formal case)
    └── minimal_pathway_example.json      # Synthetic demo for relationship schematic (NOT a formal case)
```

## Requirements & Tool Discovery

- **Python**: Python 3.9+ standard library only (zero third-party Python packages required; no `pip install`).
- **Rendering & Preflight CLIs** (used by `scripts/export_check.py`, auto-discovered from `--tools-dir`, `$PATH`, and `~/.local/sci-deps/env/bin`):
  - `rsvg-convert` (librsvg ≥ 2.50, tested with 2.62.4): SVG → PNG (300 DPI via `--zoom`), vector PDF, and EPS.
  - `pdfinfo`, `pdffonts`, `pdftotext` (Poppler, tested with 26.12.0): PDF metadata, embedded font verification (`emb == yes`), and selectable text round-trip check.
  - `fc-match` (Fontconfig, optional): resolves declared font families and CJK fallback fonts.
- If `rsvg-convert` is unavailable in a restricted environment, `schematic.py` and `diagram_engine.py` still produce and geometrically audit editable SVGs, while `export_check.py` and `build_result.py` honestly report missing renderers rather than fabricating export checks.

## First-Run Quickstart (30 Seconds)

Run from inside the skill directory (`SKILL_DIR=.`) or from any working directory by pointing `SKILL_DIR` at the mounted skill path (e.g., `/skills/weekly-skill`):

```sh
SKILL_DIR=.
mkdir -p work
# 1. Check renderer, Poppler, and CJK font availability before drawing
python3 -B "$SKILL_DIR/scripts/export_check.py" --check-env
```

> **Note**: Both files under `examples/` are synthetic examples illustrating the interface and workflow. They are NOT formal evaluation cases or prepared answers. Output commands refuse to overwrite existing files by default (pass `--overwrite` on `diagram_engine.py`, `export_check.py`, `build_result.py`, or pick a new filename).

### 1. Preserved Linear Core (`scripts/schematic.py`)

```sh
mkdir -p work
python3 -B "$SKILL_DIR/scripts/schematic.py" draw "$SKILL_DIR/examples/minimal_optics_example.json" work/optics.svg > work/optics.audit.json
python3 -B "$SKILL_DIR/scripts/schematic.py" verify "$SKILL_DIR/examples/minimal_optics_example.json" work/optics.svg
python3 -B "$SKILL_DIR/scripts/schematic.py" edit "$SKILL_DIR/examples/minimal_optics_example.json" work/revised.json --label ref 测量参考光强
python3 -B "$SKILL_DIR/scripts/schematic.py" draw work/revised.json work/revised.svg > work/revised.audit.json
python3 -B "$SKILL_DIR/scripts/export_check.py" work/revised.svg --png work/revised.png --pdf work/revised.pdf --dpi 300 --out-json work/revised.export.json
python3 -B "$SKILL_DIR/scripts/build_result.py" --graph work/revised.json --svg work/revised.svg --audit work/revised.audit.json --export work/revised.export.json --out work/result.json
```

### 2. Extended Relationship Schematic (`scripts/diagram_engine.py`)

Supports optional physical journal width (`layout.width_mm` or `--width-mm 85` for 85 mm SVG/PDF and `1004±1 px` 300 DPI PNG) and independent non-color category encoding (`categories.<id>.marker`: `circle`/`square`/`triangle`/`diamond`; `categories.<id>.line_style`: `solid`/`dashed`/`dotted`, mirrored in `legend.items` without affecting relation glyphs or `uncertain` status).

```sh
mkdir -p work
python3 -B "$SKILL_DIR/scripts/diagram_engine.py" draw "$SKILL_DIR/examples/minimal_pathway_example.json" work/pathway.svg > work/pathway.audit.json
python3 -B "$SKILL_DIR/scripts/diagram_engine.py" verify "$SKILL_DIR/examples/minimal_pathway_example.json" work/pathway.svg
python3 -B "$SKILL_DIR/scripts/diagram_engine.py" edit "$SKILL_DIR/examples/minimal_pathway_example.json" work/pathway_v2.json \
  --value inhib_b 2.5 --data-value inhibitor 2.5 --reason "sync concentration update from source"
python3 -B "$SKILL_DIR/scripts/diagram_engine.py" draw work/pathway_v2.json work/pathway_v2.svg > work/pathway_v2.audit.json
python3 -B "$SKILL_DIR/scripts/export_check.py" work/pathway_v2.svg --png work/pathway_v2.png --pdf work/pathway_v2.pdf --dpi 300 --out-json work/pathway_v2.export.json
python3 -B "$SKILL_DIR/scripts/build_result.py" --graph work/pathway_v2.json --svg work/pathway_v2.svg --audit work/pathway_v2.audit.json --export work/pathway_v2.export.json --out work/result.json
```

### 3. Graceful Degradation When `rsvg-convert` Is Unavailable

If `export_check.py --check-env` reports `"ready_for_export": false`, keep the audited editable SVG and emit an honest `partial` result instead of fabricating export checks:

```sh
python3 -B "$SKILL_DIR/scripts/build_result.py" \
  --graph work/pathway_v2.json --svg work/pathway_v2.svg --audit work/pathway_v2.audit.json \
  --status partial --limit "rsvg-convert unavailable; PNG/PDF export skipped" \
  --out work/result.json
```

## Self-Check Checklist

1. **Core integrity**: `scripts/schematic.py` passes all original linear-chain draw/edit/verify and negative checks without modifying existing files.
2. **Semantic fidelity**: `inhibit` renders as `<line id="<id>.tbar" data-glyph="tbar">`, never as `<polygon id="<id>.tip">`; compartments enclose all member bounding boxes; uncertain items keep `stroke-dasharray="6 4"` and `待确认`.
3. **Editability & compliance**: `export_check.py` returns exit `0` with `editable_text_count > 0`, `is_non_blank == true`, `all_fonts_embedded == true`, and `missing_texts == []`.
4. **Contract validity**: `build_result.py` exits `0` and verifies every artifact's on-disk SHA-256 matches `audit.json` and `export_check.json`.

## Known Limits & Boundaries

- Automatic layout uses deterministic grid/DAG placement with right-corridor routing for upward feedback edges; very dense graphs (>20 nodes or complex multi-crossing webs) benefit from explicit `row`/`col` hints and visual review of the exported PNG.
- Readback geometry checks inspect SVG element coordinates directly and do not evaluate arbitrary CSS stylesheets or SVG `transform` matrices added by external editors.
- Scientific truth of quotes and semantic interpretation still depends on reading the actual source paper/data accurately; automated scripts verify structural binding, numerical/unit grounding, legend alignment, and export compliance, not deep domain judgment.
- Not for statistical analysis/model selection, cover/poster graphic design, or manuscript drafting.
