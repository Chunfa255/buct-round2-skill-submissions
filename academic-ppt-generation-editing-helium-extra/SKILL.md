---
name: weekly-skill
description: Evidence-bound academic PPTX generation, non-destructive editing (keep/edit/add/delete/reorder, in-place chart/picture editing), and lossless cross-template adaptation (charts with style/color/xlsx, cropped/rotated pics, merged tables, OMML equations including placeholders, external hyperlinks, SVGs, lines/groups), declarative academic tables/charts/text boxes/shapes/captions, multi-format evidence (.pdf/.xlsx/.docx/.pptx), booktabs PDF table extraction & figure crop suggestions, semantic diffing, z-order-aware WCAG contrast/divider-collision/DPI/axis/notes-echo audits, LibreOffice PDF/PNG previews, rollback, and dynamic output_contract finalization.
---

Work under `/app/work` and place final verified deliverables under `/app/output`. First read `/input/case.json`, `task.md`, and all input materials to record `case_id`, `output_contract` (required fields, nested types, enums, nullability), audience, talk duration (`minutes`), slide count/order, language, edit scope, and locked/forbidden items. Report missing files as `missing_material`, unverified claims/gaps as `uncertainty`, and runtime errors as `failed`. Never invent numbers, curves, tables, or conclusions. Here `S=/skills/weekly-skill`.

### 1. Inspect Templates, Source Decks, Data Files & PDF Papers

1. Inspect PPTX (masters, polarity, safe zone, placeholders, native charts incl. `x_values`, tables/merges, pictures + crop/rotation/flip, OMML equations, grouped children, unsupported objects) — also supports `.xlsx`/`.xlsm` and `.docx` source previews:
   ```bash
   python "$S/deck.py" inspect <file.pptx|.xlsx|.docx> --out /app/work/inspect.json
   ```
   - 0-slide template: `mode="create"`.
   - Template with sample slides: use `mode="edit"` to edit in place, or set `"drop_sample_slides": true` with `mode="create"` to clear sample slides while keeping masters intact.
   - Cross-template adaptation (`source_deck` → target `deck`): use `mode="adapt"`.

2. Extract PDF text, **booktabs + grid structured tables** (`tables.json`), strict captions + **`suggested_crop_box_norm`** (`pages.json`), and embedded images:
   ```bash
   python "$S/deck.py" extract-pdf <paper.pdf> /app/work/pdf_extract --render-pages
   ```
   - Crop vector/composite figures cleanly (use `suggested_crop_box_norm` from `pages.json` + `--auto-trim` to remove outer whitespace without clipping captions):
     ```bash
     python "$S/deck.py" crop-pdf <paper.pdf> <page> <x0,y0,x1,y1> /app/work/fig1.png --dpi 200 --auto-trim
     ```
   - If `scanned_pages` is non-empty, inspect rendered page PNGs or OCR into UTF-8 text with page markers before citing.

### 2. Plan Slides (`plan.json`)

Paths are relative to `plan.json`. Unknown page keys AND unknown nested keys in `tables`/`charts`/`edit_charts`/`text_boxes`/`shapes`/`picture` are rejected loudly.
- **Core fields**: `case_id`, `audience`, `minutes`, `mode` (`create`/`edit`/`adapt`), `deck`, `count`, `pages` (each with `role`, `claim`, `sources`, `reason` or `keep: true`).
- **Evidence binding**: Each source specifies `file`, `locator`, and verbatim `quote` (plus 1-based `page` for PDFs, optional `sheet` for `.xlsx`/`.xlsm`, optional `slide` for `.pptx`). Supports `.pdf`, `.xlsx`/`.xlsm`, `.docx`, `.pptx`, `.csv`, `.tsv`, `.json`, `.md`, `.txt`. Numbers are checked across visible text (including **grouped shapes**), tables, **native charts** (`xVal`/`yVal`/`val`/`bubbleSize` caches + axis titles, never auto ticks), OMML equations, and notes. Handles quotes, CJK punctuation, leading decimals, superscript exponents (`10⁻⁵`), scientific notation (`1.2×10^-5 == 1.2e-5 != 1.2×10^5`), and hyphenated words (`at-most-20-ms` → `20`). Use `derived_numbers` only for verified calculations explained in notes. Pass `--strict-numbers` (or `"strict_numbers": true`) for hard enforcement.
- **Rich text in `slots`**: each slot value may be a plain `str` OR a rich list of paragraphs/runs (`[{"runs":[{"text":"Finding: ","bold":true},{"text":"p < 10⁻⁵","italic":true}],"space_after_pt":6,"bullet":true}]`; runs support `text`, `bold`, `italic`, `underline`, `color`, `size_pt`, `font_name`, `baseline` for sub/superscript).
- **Declarative native creation (`create`/`edit`/`adapt`)**:
  - `tables`: `{box, rows, merges, col_widths, row_heights, col_aligns, font_pt, font_name, header_fill, header_text_color, body_fill, row_alt_fill, body_text_color, border_style: "academic"|"grid"|"none", border_color, header_border_color, valign, margin_lr_in, margin_tb_in}`. Defaults adapt automatically to dark/light templates and strip conflicting `tableStyleId` overrides.
  - `charts`: `{type: "column"|"column_stacked"|"column_stacked_100"|"bar"|"bar_stacked"|"bar_stacked_100"|"line"|"line_plain"|"line_markers"|"scatter"|"scatter_markers"|"scatter_straight"|"area"|"area_stacked"|"pie"|"doughnut"|"bubble", box, title, categories, series: [{name, values}] or [{name, points}], x_title, y_title, x_min, x_max, y_min, y_max, major_unit, number_format, colors, legend_position, data_label_position, gap_width, show_data_labels, show_legend, show_gridlines, font_name, font_pt}`. Bar/column non-100% charts default `y_min=0` when all values ≥ 0. Uses academic colorblind-safe palette by default.
  - `text_boxes`: `{box, text|runs|paragraphs, font_name, font_pt, color, bold, italic, align, valign, fill, border_color, border_pt, accent_bar_color, accent_bar_width_in, margin_in, line_spacing, space_after_pt, shape: "rect"|"round_rect", bullet}` — ideal for callout cards, takeaway banners, structured bullets, and explicit captions (no need to fake captions as 1×1 tables).
  - `shapes`: `{kind: "line"|"rect"|"round_rect"|"oval"|"arrow", box (or from/to for line), fill, border_color, border_pt, text, font_pt, color, bold, align, valign}`.
  - `picture` / `pictures`: `{file, caption, slot|box, auto_caption: true, caption_box: [l,t,w,h], caption_font_pt, caption_color, caption_align, caption_italic, border_color, border_pt, replace_source}`. Preserves aspect ratio; `auto_caption: true` places a clean borderless italic caption directly below the rendered image.
- **Local editing (`mode="edit"`)**:
  - Supports **keep, edit, add, delete, and reorder**: omit `source_slide` for same-length in-place edits, or set `source_slide` (1-based) on pages to reorder/delete omitted slides, and `"source_slide": null` + `"layout"` to add a new slide using the deck's real master.
  - `keep: true` slides remain XML/media/notes/chart byte-identical (even if an original kept slide had no speaker notes — logged as advisory).
  - `edit_charts`: `[{key, title, categories, series|points, x_min, x_max, y_min, y_max, x_title, y_title, colors, number_format, show_data_labels, show_legend}]` — updates XML caches AND embedded `.xlsx` via `replace_data()` when data changes, or leaves `.xlsx` untouched byte-for-byte for style/axis-only edits.
  - `picture.replace_source: "<key>"` replaces an existing picture in place preserving z-order and box (if `box`/`slot` omitted).
  - `remove_shapes: ["<key>"]` explicitly removes outdated shapes/charts (logged in `diff.json`).
  - Trailing paragraphs containing hyperlinks (`a:hlinkClick`), fields (`a:fld`), or OMML equations are protected against accidental deletion.
- **Cross-template adaptation (`mode="adapt"`)**:
  - Losslessly preserves native charts (`.xlsx`, `chartStyle`, `colors`, nested rels), cropped/flipped/rotated pictures, merged tables, OMML equations (including placeholder-hosted), external URL hyperlinks, SVG images (`asvg:svgBlip`), lines/connectors (clamped below taller target titles), auto-shapes, and safe groups.
  - Placement keys: `preserved_table_box` / `preserved_table_boxes` (tables only; rejected in `native_boxes`), `preserved_picture_box` / `preserved_picture_boxes` (pictures), `native_boxes` (charts/equations/shapes). Unknown source keys fail loudly.
  - Non-placeholder source text boxes omitted by default are explicitly listed in `dropped_text_boxes` (`diff.json` + `checks_summary`); set `preserve_text_boxes: true` to keep diagram labels.
  - SmartArt, OLE, video/audio, externally linked media/workbooks fail explicitly; harmless transitions/timings and polarity changes emit advisory warnings.

### 3. Build, Audit, Diff & Rollback

```bash
python "$S/deck.py" build /app/work/plan.json /app/work/v1 --case /input/case.json [--dpi 150] [--strict-numbers]
```
Always use an **empty directory** per iteration (`v1`, `v2`, ...). Outputs: `deck.pptx`, `deck.pdf`, `page-*.png`, `diff.json` (semantic table + style diff, `lost_charts`/`lost_tables`/`lost_equations`/`lost_merges`, `edited_charts`, `removed_shapes`, `dropped_text_boxes`), `evidence.json`, `checks.json` (master hash, recursive group bounds/DPI/distortion/small-fonts, **z-order-aware WCAG 2.1 contrast incl. table cells**, **divider-line collisions**, **truncated bar/column axes**, **placeholder/draft tokens**, **full + bullet-containment notes echo**, font audit), `fonts.json`, `plan.json`, `result.json`.

Standalone helpers:
```bash
python "$S/deck.py" diff /app/work/v1/deck.pptx /app/work/v2/deck.pptx --out /app/work/v1_vs_v2.json
python "$S/deck.py" check /app/work/v2/deck.pptx --plan /app/work/plan.json --pdf /app/work/v2/deck.pdf --case /input/case.json
python "$S/deck.py" rollback /app/work/v1 /app/work/v3_restored
```

### 4. Visual Review & Dynamic `output_contract` Finalization

Open every `page-*.png` and `deck.pdf` to check claims, readability, contrast, charts/axes, tables/merges, equations, captions, overlaps, footer, fonts, and speaker notes. If `soffice` is unavailable or fails, `deck.py` degrades honestly to `status="partial"` keeping the valid `deck.pptx`. Copy the chosen version directory intact to `/app/output`, then finalize with the **same** `--case`:
```bash
python "$S/deck.py" finalize /app/output \
  --case /input/case.json \
  --values /app/work/contract_values.json \
  --status ok \
  --reviewed-pages 1,2,3 \
  --review-note "Inspected all rendered PNGs, PDF page count, contrast, charts/tables/equations, notes, citations, and diffs."
```
`finalize` checks hashes, master integrity, kept-slide immutability, PDF/PNG pixel equality at `render.dpi`, native-object retention (respecting declared `edited_charts`/`removed_shapes`), **live re-verification of actual input decks, pictures, and evidence source SHA-256 + verbatim quotes** (via build-time `source_root` or explicit `--source-root <dir>` — blocks any modification/deletion; honestly reports `build_time_snapshot_only` and stays `partial` if inputs are unreachable after relocation), unmatched numbers, review attestation, and recursive `output_contract` schema rules (incl. nullable required fields, `const`, `oneOf`, `allOf`, `additionalProperties: false`). Audit fields (incl. `source_root`, `source_verification`) cannot be overwritten via `--values`. Any blocker keeps `status="partial"` and exits `2`.
