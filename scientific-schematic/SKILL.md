---
name: scientific-schematic-editor
description: >-
  Generate, edit, verify, and export source-bound scientific schematics,
  mechanism diagrams, and experimental flowcharts with layered editable SVG,
  real PNG/PDF rendering checks, strict entity/relation/legend provenance, and
  structured result.json delivery. Use when creating or revising scientific
  diagrams from papers, protocols, or data tables.
---

# Scientific Schematic Editor (科研示意图生成与编辑)

Turn source scientific materials (papers, protocols, methods text, tables, or existing figures) into **source-bound, layered editable SVG schematics** plus **verified PNG/PDF exports** and a complete provenance/audit `result.json`.

## Hard Invariants (Never Violate)

1. **Source-first truth**: Read actual input files (`/input/case.json`, `/input/task.md`, source PDFs/CSVs/JSONs under `/input/`). Never infer scientific facts from domain labels, filenames, or prior memory.
2. **Zero fabrication**: Every node, compartment/group, directed relation, numeric value, unit, and legend category MUST map to an explicit `facts` entry with `locator`, verbatim `quote`, and `status` (`supported` or `uncertain`).
3. **Never upgrade uncertainty**: Evidence marked `uncertain` (or ambiguous in source text) MUST remain `uncertain` with dashed stroke (`stroke-dasharray="6 4"`) and `待确认` prefix. Never silently promote it to `supported`.
4. **Scientific relation fidelity**: Never draw inhibition (`inhibit`/`repress`/`block`) as a pointed activation arrow (`activate`/`flow`/`next`); inhibition MUST render as a blunt perpendicular T-bar and pass geometric glyph readback. Containment MUST be rendered as enclosing group containers, not flat parallel boxes.
5. **Editable sources + real rendered exports**: Always deliver editable layered SVG (real `<text>`, stable IDs, `data-source`/`data-status` metadata) AND real rendered PNG + PDF previews checked via `scripts/export_check.py`. Never deliver raster-only images without editable vector source.
6. **No prepared answers or fake metrics**: Never invent benchmark scores, missing software state, or unverified source claims. If blocked or partial, emit honest `status: "partial"` or `"failed"` with explicit `limits`.

## Runtime Contract & Budget Discipline

- **Inputs**: `/input/case.json`, `/input/task.md`, and raw materials in `/input/`. If a PDF is provided, extract text/figures directly from the PDF (e.g., `pdftotext`, `pdfimages`, `pdftoppm`) rather than assuming pre-extracted text.
- **Working directory**: `/app/work` (for intermediate JSON graphs, audit logs, draft SVGs).
- **Final outputs**: `/app/output/` containing:
  - Editable source SVG (`*.svg`) and source-bound graph JSON (`*.json`)
  - Verified rendered previews (`*.png` at 300 DPI and vector `*.pdf`)
  - Structured `/app/output/result.json` carrying `case_id`, all declared `output_contract` fields, `status`, `editable_sources`, `exports`, `provenance`, `uncertainty`, `change_records`, and `limits`.
- **Incremental delivery**: Save an honest working draft + `result.json` early inside the 64-request / 900s execution budget, then refine layout, edits, and visual inspection iteratively.

## Choosing the Right Core Script

Both engines live under `scripts/` and use **Python 3.9+ standard library only** (no pip install):

| Scenario | Script | Capabilities |
| :--- | :--- | :--- |
| Strict single-chain linear procedure (`step` + `next`, short verbatim ≤20-char labels) | [schematic.py](./scripts/schematic.py) | Preserved original linear core (`draw`, `verify`, `edit`), exact verbatim span check, strict vertical chain arrow readback. |
| General scientific relationship schematic (branching, compartments/groups, activation vs. inhibition T-bar vs. binding/catalysis, legend & data-table mapping, non-color category markers/line styles, explicit journal physical width `width_mm`, feedback loops) | [diagram_engine.py](./scripts/diagram_engine.py) | Layered editable SVG, compartment containment check, non-overlap & text-fit check, relation glyph readback, independent non-color category encoding (`marker` + `line_style`), explicit `width_mm` (e.g., 85 mm single-column) with wrapped legend, source-preserving edits. |

Companion verification and contract scripts (apply to **either** engine's SVG):
- [export_check.py](./scripts/export_check.py): Editable SVG preflight, font resolution (`fc-match`), real PNG/PDF/EPS rendering (`rsvg-convert`), PNG ink-coverage check, PDF font embedding (`pdffonts`) and text extractability (`pdftotext`) check.
- [build_result.py](./scripts/build_result.py): Assembles and validates `/app/output/result.json` against file SHA-256 checksums, `audit.json`, `export_check.json`, and `/input/case.json`.

Detailed schemas, glyph grammar, and exception rules are in [contracts-and-rubric.md](./references/contracts-and-rubric.md).

## End-to-End Execution Workflow

> Set `SKILL_DIR` to this skill's directory (e.g. `SKILL_DIR=/skills/weekly-skill` at evaluation time, or `SKILL_DIR=.` when run locally), ensure output folders exist (`mkdir -p /app/work /app/output`), and run `python3 -B "$SKILL_DIR/scripts/export_check.py" --check-env` once upfront to verify `rsvg-convert`, Poppler, and CJK font availability.

### Step 1: Read Inputs & Extract Grounded Facts
1. Inspect `/input/case.json`, `/input/task.md`, and every referenced file under `/input/`.
2. For PDFs, extract actual text (`pdftotext`) or render pages (`pdftoppm`) to inspect figures/captions directly. For CSV/TSV/XLSX tables, read exact category names, numbers, and units.
3. Build a structured `facts` table where every entity, compartment/group, relation, and data value has:
   - `locator`: exact section/page/figure/table/row reference
   - `quote`: verbatim excerpt from the source material
   - `status`: `"supported"` if explicitly stated, `"uncertain"` if ambiguous, inferred, or conflicting
   - `kind`: `"entity"` / `"step"` / `"group"` / `"relation"` / `"next"` / `"data"` plus structural fields (`entity`/`step`, `group`, or `from`/`to`/`relation`).
4. If the source contains contradictions or missing links, do NOT fabricate missing edges — mark uncertain items explicitly or record them in `limits`.

### Step 2: Generate & Geometrically Audit Editable SVG
- **Linear procedure core** (preserved original):
  ```sh
  python3 -B "$SKILL_DIR/scripts/schematic.py" draw /app/work/graph.json /app/output/figure.svg > /app/work/audit.json
  python3 -B "$SKILL_DIR/scripts/schematic.py" verify /app/work/graph.json /app/output/figure.svg
  ```
- **General relationship schematic**:
  ```sh
  python3 -B "$SKILL_DIR/scripts/diagram_engine.py" draw /app/work/graph.json /app/output/figure.svg > /app/work/audit.json
  python3 -B "$SKILL_DIR/scripts/diagram_engine.py" verify /app/work/graph.json /app/output/figure.svg
  ```
- Confirm exit code `0` and `"status": "svg_checked"`. If exit code `2`, inspect stderr JSON (`error` and `hint`) and fix the violated source binding, relation glyph, overlap, overflow, or legend/data mismatch before proceeding.

### Step 3: Source-Preserving Revision (When Editing Existing Figures or Updating Data)
1. Never hand-edit labels without updating the source-bound graph and change log.
2. Run `edit` to create a new version with `parent_sha256` and preserved element IDs:
   - Linear core:
     ```sh
     python3 -B "$SKILL_DIR/scripts/schematic.py" edit /app/work/graph.json /app/work/graph_v2.json --label <NODE_ID> "<NEW_LABEL>"
     ```
   - Relationship engine (supports `--label`, `--sublabel`, `--value`, `--data-value`, `--reason`):
     ```sh
     python3 -B "$SKILL_DIR/scripts/diagram_engine.py" edit /app/work/graph.json /app/work/graph_v2.json \
       --label <NODE_ID> "<NEW_LABEL>" --reason "<WHY>"
     ```
3. Re-run `draw` + `verify` on `graph_v2.json` and confirm unchanged element IDs and updated `changes` array.

### Step 4: Real Export & Preflight Compliance Verification
Run `export_check.py` (automatically checks `$PATH` and `~/.local/sci-deps/env/bin`, or accepts `--tools-dir`):
```sh
python3 -B "$SKILL_DIR/scripts/export_check.py" /app/output/figure.svg \
  --png /app/output/figure.png --pdf /app/output/figure.pdf --dpi 300 \
  --out-json /app/work/export_check.json
```
Verify:
- Exit code `0`, `"status": "passed"`
- `svg_preflight.editable_text_count > 0` and `raster_image_count == 0`
- `exports.png.is_non_blank == true` with expected 300 DPI dimensions
- `exports.pdf.all_fonts_embedded == true` and `exports.pdf.missing_texts == []`
- Check `warnings` for CJK font gaps (`fc-list :lang=zh == 0`) or missing Poppler checkers (`pdffonts`/`pdftotext`).
- **Visual inspection**: Inspect the rendered `/app/output/figure.png` directly (when multimodal image viewing is available) to catch layout awkwardness, label crowding, edge crossings, or scientific readability issues not reducible to bounding-box checks.

### Step 5: Assemble & Validate `/app/output/result.json`
```sh
python3 -B "$SKILL_DIR/scripts/build_result.py" \
  --graph /app/work/graph.json \
  --svg /app/output/figure.svg \
  --audit /app/work/audit.json \
  --export /app/work/export_check.json \
  --case-json /input/case.json \
  --out /app/output/result.json
```
If `/input/case.json` declares additional `output_contract` fields beyond the default keys, inspect `output_contract_check.unmapped_fields` in `result.json` and populate them honestly from verified artifacts before finishing.

## Exception & Failure Handling

| Condition | Detection | Required Action |
| :--- | :--- | :--- |
| Missing/unknown source citation | `draw`/`verify` exits `2` | Stop and cite missing locator in `limits`; never fabricate facts. |
| Direction reversal or inhibition drawn as arrow | `verify` exits `2` (`direction mismatch` / `relation glyph mismatch`) | Fix edge `from`/`to` or `relation` to match source quote; re-draw and re-verify. |
| Uncertain evidence silently promoted | `draw`/`verify` exits `2` (`status mismatch` / `unsupported certainty`) | Keep `status: "uncertain"` in both `facts` and element. |
| Legend/data-table color or category mismatch | `draw`/`verify` exits `2` (`legend categories ... do not match`) | Sync `categories`, `data_table`, and `legend.items` from raw source table. |
| Missing renderer (`rsvg-convert`) or font failure | `export_check.py` exits `2` | Check `--tools-dir` / `~/.local/sci-deps/env/bin` / fallback renderer; if unavailable, deliver editable SVG + honest `status: "partial"` explaining exact missing tool. |
| Raster-only / non-editable SVG | `export_check.py` exits `2` | Re-author as layered vector SVG with editable `<text>`. |
| Source ambiguity or conflicting papers | Detected during Step 1 | Preserve both interpretations or mark element `uncertain` with exact `locator` + `quote`, and flag `requires_human_confirmation: true`. |

## Scope Boundaries

- **In scope**: Scientific process/flowchart, structural hierarchy, mechanism/signaling schematics, data-driven legend/color synchronization, source-preserving edits, editable SVG, PDF/PNG/EPS export & preflight compliance.
- **Out of scope**: Statistical hypothesis testing or numerical modeling choice, artistic poster/cover illustration, manuscript prose writing or literature review.
