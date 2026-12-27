---
name: weekly-skill
description: Evidence-bound academic PPTX generation, non-destructive local editing, and cross-template adaptation with lossless native OOXML object preservation (charts with style/color/xlsx parts, cropped/rotated pictures, merged tables, OMML equations, lines/groups), declarative native chart/table creation, semantic slide-by-slide diffing, WCAG contrast/layout/axis/font/pacing/notes-echo audits, PDF table/caption/figure extraction, LibreOffice PDF/PNG previews, rollback, and dynamic output_contract finalization.
---

Work under `/app/work` and place final verified deliverables under `/app/output`. First read `/input/case.json`, `task.md`, and all input materials to record `case_id`, `output_contract` (all required fields, nested types, enums), audience, talk duration (`minutes`), slide count/order, language, edit scope, and locked/forbidden items. Report missing files as `missing_material`, unverified claims/gaps as `uncertainty`, and runtime errors as `failed`. Never invent numbers, curves, tables, or conclusions. Here `S=/skills/weekly-skill`.

### 1. Inspect Templates, Source Decks & PDF Papers

1. Inspect PPTX masters, polarity, safe zone, placeholders, native charts, tables/merges, pictures (crop/rotation/flip), OMML equations, and unsupported objects:
   ```bash
   python "$S/deck.py" inspect <template_or_source.pptx> --out /app/work/inspect.json
   ```
   Record slide dimensions, master SHA-256s, layout indices/names, `bg_polarity` (`dark`/`light`), `safe_content_box_in`, text slots (`p<idx>` / `s<id>`), table keys + merge origins, chart keys + embedded `.xlsx`/external link flags, picture keys + transforms, and `equations` / `unsupported_objects`.
   - 0-slide template: `mode="create"`.
   - Template with sample slides: use `mode="edit"` to update in place, or set `"drop_sample_slides": true` with `mode="create"` when clearing sample slides while keeping masters/layouts intact.
   - Cross-template adaptation (both `source_deck` and target `deck`): use `mode="adapt"`.

2. Extract PDF text, structured tables, caption bounding boxes, and embedded raster images:
   ```bash
   python "$S/deck.py" extract-pdf <paper.pdf> /app/work/pdf_extract --render-pages
   ```
   - Inspect `manifest.json`, `text.txt` (`=== PAGE N ===`), `tables.json` (structured rows with `bbox_norm`), `pages.json` (caption `bbox_norm` + `likely_scanned`), and `images/`.
   - For vector/composite figures (e.g., LaTeX architecture diagrams or plots), crop cleanly at high DPI with SHA-256 provenance:
     ```bash
     python "$S/deck.py" crop-pdf <paper.pdf> <page> <x0,y0,x1,y1> /app/work/fig1.png --dpi 200
     ```
   - If `scanned_pages` is non-empty, inspect rendered page PNGs or OCR into UTF-8 text with page markers before citing; never guess unread text.

### 2. Plan Slides (`plan.json`)

Write `/app/work/plan.json` (paths relative to `plan.json`, unknown page keys are rejected loudly so typos cannot be silently ignored):
- **Core fields**: `case_id`, `audience`, `minutes`, `mode` (`create`/`edit`/`adapt`), `deck`, `count`, and `pages` (each with `role`, `claim`, `sources`, `reason` or `keep: true`).
- **Evidence binding**: Every source entry specifies `file`, `locator`, and verbatim `quote` (plus 1-based integer `page` for PDFs; optional `sheet` for XLSX/XLSM, or `slide` for PPTX). DOCX and spreadsheet cell evidence are read directly without conversion; `inspect` can preview XLSX/XLSM and DOCX too. Dehyphenation and NFKC normalization handle PDF wraps/ligatures. Numbers across visible text, native tables, **native charts** (including explicit axis titles, never automatic ticks), grouped shape text, OMML equations, and notes are checked against quotes (hyphenated words like `at-most-20-ms` are NOT misread as `-20`; scientific notation, leading decimal fractions and CJK punctuation are recognized; explicit calculated quantities may be documented in `derived_numbers` only when clearly explained in notes). Use `--strict-numbers` (or `"strict_numbers": true`) for hard enforcement.
- **Declarative native creation (`create`/`edit`/`adapt`)**:
  - `tables`: list of `{box: [l,t,w,h], rows: [[...]], merges: [[r,c,span_h,span_w]], col_widths, font_pt, header_fill, header_text_color, row_alt_fill}`. Cell values may be strings or rich run lists (`[{"text":"Pressure ","bold":true},{"text":"(kPa)","italic":true}]`).
  - `charts`: list of `{type: "column"|"bar"|"line"|"scatter"|"pie"|..., box: [l,t,w,h], title, categories, series: [{name, values}], y_min, y_max, show_data_labels}`. Creates real native editable PPTX charts with embedded `.xlsx` workbooks; bar/column charts default `y_min=0` when all values are non-negative.
- **Pictures (`picture` or `pictures`)**: specify `file`, non-empty `caption` (must appear visibly on the slide), and either `slot` or `box: [l,t,w,h]`. Original aspect ratio is strictly preserved.
- **Local editing (`mode="edit"`)**: list all slides in order. Unchanged slides set `"keep": true` (no `slots`/`notes`/`picture`/`cells`/`tables`/`charts`/`reason`) and are verified XML/media/notes/chart byte-identical. Omit `notes` on edited slides to keep existing speaker notes intact; update `notes` only when authorized or when existing notes are empty/conflicting. Use `cells: [[table_key, row, col, text_or_runs]]` to edit native table cells (merged cells only at their origin). Paragraphs containing OMML equations or inline hyperlinks/fields are protected.
- **Cross-template adaptation (`mode="adapt"`)**:
  - **By default preserves**: native charts with **all internal parts** (`.xlsx` workbook, `chartStyle`, `colors`, etc.), native tables with merges/styles, OMML equations (`m:oMath`/`a14:m`), pictures **including crop (`srcRect`), flip, and rotation**, and lines/connectors/auto-shapes/groups (when free of SmartArt/OLE/video/audio/external links).
  - **Placement keys (do not mix them up)**:
    - Tables: `preserved_table_box: [l,t,w,h]` (first table) or `preserved_table_boxes: {"<src_key>": [l,t,w,h]}`. Never put table keys in `native_boxes`.
    - Pictures: `preserved_picture_box: [l,t,w,h]` (first picture) or `preserved_picture_boxes: {"<src_key>": [l,t,w,h]}`. To replace only one original picture while keeping the rest, set `picture.replace_source: "<src_key>"`.
    - Charts / OMML equations / shapes: `native_boxes: {"<src_key>": [l,t,w,h]}`.
  - Harmless slide transitions/timings emit an advisory warning instead of crashing. Genuinely untransferable objects (SmartArt, OLE, video/audio, externally linked media/workbooks) fail explicitly with slide & object name; prefer `mode="edit"` on the original deck when authorized rather than rasterizing.
- **Spoken notes**: write concise spoken commentary with transitions (do not repeat bullets verbatim — `notes_echo_warnings` flags high similarity).

### 3. Build, Audit, Diff & Rollback

```bash
python "$S/deck.py" build /app/work/plan.json /app/work/v1 --case /input/case.json [--dpi 150] [--strict-numbers]
```
- Always use an **empty output directory** per iteration (`v1`, `v2`, ...) to preserve history.
- Outputs: `deck.pptx`, `deck.pdf`, `page-*.png`, `diff.json` (semantic table/chart/equation matching + unified diffs), `evidence.json`, `checks.json` (master hash, bounds/overlap including charts/pics/equations/groups, picture distortion respecting crop, overflow, density, small fonts, **WCAG 2.1 contrast**, **truncated bar/column axis**, **notes echo**, native-object loss), `fonts.json`, `plan.json`, `result.json`.
- Standalone tools:
  ```bash
  python "$S/deck.py" diff /app/work/v1/deck.pptx /app/work/v2/deck.pptx --out /app/work/v1_vs_v2.json
  python "$S/deck.py" check /app/work/v2/deck.pptx --plan /app/work/plan.json --pdf /app/work/v2/deck.pdf --case /input/case.json
  python "$S/deck.py" rollback /app/work/v1 /app/work/v3_restored
  ```

### 4. Visual Review & Dynamic `output_contract` Finalization

- Open every `page-*.png` and `deck.pdf` to inspect claims, readability, contrast, charts/axes, tables/merges, equations, captions, overlaps, footer, fonts, and speaker notes. Fix issues in a new version directory (`v2`, `v3`, ...).
- If `soffice` is unavailable or fails, `deck.py` degrades honestly to `status="partial"` keeping the valid `deck.pptx` and audit JSONs; never fabricate previews or claim visual verification succeeded.
- Copy the full chosen version directory to `/app/output` (do not drop or tamper with audit files), then finalize using the **same** `--case`:
  ```bash
  python "$S/deck.py" finalize /app/output \
    --case /input/case.json \
    --values /app/work/contract_values.json \
    --status ok \
    --reviewed-pages 1,2,3 \
    --review-note "Inspected all rendered PNGs, PDF page count, contrast, charts/tables/equations, notes, citations, and diffs."
  ```
- `finalize` verifies file hashes, master integrity, `kept` slides unchanged, PDF/PNG pixel correspondence at the recorded `render.dpi`, native-object retention (charts/equations/merges), review attestation, and recursive `output_contract` schema rules (`required`, `properties`, `items`, `type`, `enum`, `minLength`/`maxLength`, `minItems`/`maxItems`, `minimum`/`maximum`, `pattern`, `anyOf`). Audit fields cannot be overwritten via `--values`. Any blocker keeps `status="partial"` and exits `2`.
