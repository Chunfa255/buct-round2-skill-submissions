# Academic PPTX Evidence-Bound Skill (`weekly-skill`)

Pure-text Skill package for evidence-bound academic presentation generation, non-destructive local editing, lossless cross-template adaptation, declarative native chart/table creation, semantic slide-by-slide diffing, comprehensive layout/WCAG-contrast/font/axis/pacing/notes-echo auditing, PDF text/table/caption/figure extraction, rollback, and dynamic `output_contract` finalization.

## Requirements

- Python 3.9+
- Python packages (`requirements.txt`):
  - `python-pptx==1.0.2`
  - `PyMuPDF==1.26.5`
  - `pillow==11.3.0`
  - `lxml==6.2.1`
- Optional for PDF/PNG preview rendering: LibreOffice (`soffice` or `libreoffice` on `PATH`). When unavailable, `deck.py` degrades honestly to `status="partial"` while preserving the valid `deck.pptx` and all structural audits.

## CLI Subcommands

All commands run via `python deck.py <subcommand> ...` (legacy positional shorthands `deck.py input.pptx` and `deck.py plan.json out_dir --case case.json` remain supported):

1. `inspect <pptx> [--out inspect.json]` — reports dimensions, masters/theme fonts/colors, layout `bg_polarity` (`dark`/`light`), `safe_content_box_in`, placeholders, tables with merge origins, native charts (type, series, axes, `.xlsx` & external link flags), pictures (SHA-256, crop, rotation, flip), OMML equations, and unsupported objects.
2. `extract-pdf <pdf> <out_dir> [--render-pages] [--dpi 150]` — outputs `text.txt`, `pages.json` (caption `bbox_norm`, `likely_scanned`), `tables.json` (structured rows from `find_tables()`), `images/`, and `manifest.json`.
3. `crop-pdf <pdf> <page> <x0,y0,x1,y1> <out_png> [--dpi 200]` — crops vector/composite PDF figures with SHA-256 `.provenance.json`.
4. `build <plan.json> <out_dir> [--case case.json] [--dpi 150] [--no-render] [--strict-numbers]` — builds into an empty version directory in `create`, `edit`, or `adapt` mode.
   - Losslessly adapts native charts (`.xlsx` + `chartStyle` + `colors` + nested rels), cropped/flipped/rotated pictures, merged tables, OMML equations, lines/connectors, auto-shapes, and safe groups.
   - Supports declarative `tables` (with merges, colors, rich runs) and `charts` (column/bar/line/scatter/pie with embedded `.xlsx` and default zero baseline).
   - Supports `preserved_table_box` / `preserved_table_boxes`, `preserved_picture_box` / `preserved_picture_boxes`, `picture.replace_source`, and `native_boxes` (for charts/equations/shapes; rejects table keys with a clear hint).
5. `diff <before.pptx> <after.pptx> [--out diff.json]` — slide-by-slide semantic table/chart/equation/picture/notes diff (matches migrated tables by content fingerprint instead of emitting bogus diffs on shape-ID changes).
6. `check <pptx> [--plan plan.json] [--pdf deck.pdf] [--case case.json] [--out checks.json]` — master integrity, pacing, notes-echo, bounds/overlap (including charts, pictures, OMML equations, and groups), crop-aware picture distortion, overflow, density, small fonts, WCAG 2.1 contrast, truncated bar/column axis warnings, native-object loss, and declared vs rendered PDF font checks.
7. `rollback <snapshot_dir> <empty_target_dir>` — verifies `build_files` SHA-256 integrity of a previous version and restores it cleanly into a new empty directory with `rollback.json`.
8. `finalize <out_dir> [--case case.json] [--values extra.json] [--status ok] [--reviewed-pages 1,2,...] [--review-note "..."] [--acknowledge-warnings]` — verifies real files, SHA-256 bindings, master integrity, `kept` slide immutability, PDF/PNG pixel correspondence at the recorded `render.dpi`, native-object retention, review attestation, and recursive `output_contract` schema rules.

## Key Reliability & Honesty Guarantees

- Unknown keys inside `plan.json` pages are rejected immediately so typos (e.g., `table` instead of `tables`) cannot be silently ignored.
- Number verification handles Unicode minus, thousands commas, scientific notation, and hyphenated English words (e.g., `at-most-20-ms` extracts `20`, not `-20`), while verifying numbers across visible text, tables, native charts, OMML equations, and notes.
- Genuinely untransferable objects (SmartArt, OLE, video/audio, externally linked media/workbooks) fail explicitly instead of silently disappearing or being rasterized; harmless slide transitions/timings emit an advisory warning rather than aborting builds.
- Technical checks do not certify scientific validity or aesthetics; visual inspection of every `page-*.png` remains mandatory before promoting status to `ok`.
