---
name: academic-ppt-template-adaptation
description: Adapt academic papers, research materials, or starting slide decks onto a real PPTX template while preserving slideMaster/slideLayout/placeholder inheritance, native OOXML charts and embedded workbooks, per-slide source evidence, readable typography, aspect-preserving figure embedding, explicit exception diagnostics, and honest PDF/PNG rendering checks.
---

# Academic PPT Template & Format Adaptation Skill

This skill converts academic papers, research materials, or existing starting slide decks into an **editable, template-inheriting `.pptx`** plus **per-slide source evidence map**, **OOXML structural verification report**, and **real rendered PDF/PNG previews** (when optional system renderers are available).

All bundled scripts use **Python 3.9+ standard library only** (`zipfile`, `xml.etree.ElementTree`, `struct`, `json`, `hashlib`, `re`), with **zero mandatory third-party pip installs**.

## When to Use

Use this skill whenever a task requires:
- Organizing a paper, PDF, dataset, or notes into an academic presentation using a **provided target `.pptx` template**.
- Migrating or adapting an **existing starting `.pptx` deck** onto a new target template without breaking master/layout/placeholder inheritance, distorting figures, or silently dropping native OOXML charts and their embedded `.xlsx` workbooks.
- Preserving **slide-by-slide source traceability** (section, page, figure, table, exact metrics), speaker notes (optionally verbatim), and honest exception/rendering records.

## Non-Negotiable Rules

1. **Real files only — zero fabrication**: Read actual `/input/case.json`, `/input/task.md`, source PDFs/materials, target template `.pptx`, and starting deck `.pptx` (if provided). Never invent numbers, figure IDs, software state, or fake PDF/PNG previews.
2. **True template inheritance**: Never recreate a blank default deck or overwrite the template's `slideMaster` / `slideLayout` / `theme`. Every generated slide must link via OOXML relationships `slideN.xml -> slideLayoutK.xml -> slideMasterM.xml -> themeT.xml` and bind content to real `<p:ph>` placeholders wherever available.
3. **Never silently drop native OOXML charts or embedded workbooks**: When migrating a starting `.pptx` deck (`--starting-deck` or `spec["starting_deck"]`), discover native charts via `inspect_template.py`, declare them via `native_chart` / `native_charts` in `deck_spec.json`, and verify preservation with `verify_pptx.py --starting-deck`. Never replace a native chart with a screenshot or silently omit it.
4. **Never crush text to unreadable sizes**: Follow the readable font-size ladder (`references/layout_and_typography_rules.md`: title floor `18pt`, body floor `12pt`, table floor `10pt`). When content still overflows, either condense/split slides (`--auto-split`) or explicitly report `TEXT_OVERFLOW` in diagnostics and `uncertainty`.
5. **Never distort or silently drop figures**: Validate image magic bytes and pixel dimensions before embedding, place with strict aspect-preserving `contain` scaling (`distortion <= 1.5%`), and emit explicit `CORRUPTED_OR_MISSING_FIGURE` callouts + diagnostics if any figure file is missing or damaged.
6. **Save honest partial deliverables early**: Under execution budgets (e.g., Harbor 64 requests / 900s), produce a valid first build + verification + render early in `/app/work`, then refine iteratively and copy final deliverables to `/app/output`.

## Optional Backends & Font Audit Boundaries

| Capability | Core / Optional | System Tool(s) | Behavior When Present | Behavior When Absent |
|---|---|---|---|---|
| OOXML inspect, build, chart migration, verify | **Core (always available)** | Python 3.9+ stdlib only | Full template profiling, editable `.pptx` generation, native chart+workbook migration, and OOXML/SHA-256 verification | N/A |
| Host font availability audit | **Optional** | `fc-list` (fontconfig) | `inspect_template.py` sets `font_audit.checked = true`; missing theme fonts emit `FONT_FALLBACK_RISK` (`warning`) + `uncertainty`. Note: LibreOffice bundles some fonts (e.g., Liberation family) internally even if absent from OS font directories; check `pdffonts` on the exported PDF to confirm actual substitution | Sets `font_audit.checked = false` and records an explicit `uncertainty` note; never guesses host font availability |
| Multi-page PDF export | **Optional** | `soffice` / `libreoffice` | `render_preview.py` discovers OS system font directories via a temporary Fontconfig config, runs `soffice --headless --norestore --convert-to pdf` in an isolated temp profile, checks non-empty PDF output, and audits CJK `ToUnicode`/glyph coverage (`degraded_missing_cjk_glyphs` if CJK glyphs are missing or blank) | Reports `render_status: "unavailable"` with `cloud_repro_command`; never fabricates PDF |
| PDF inspection & per-slide PNG rasterization | **Optional** | Poppler (`pdfinfo`, `pdffonts`, `pdftoppm`) | Verifies `pdf_page_count == expected_slides`, lists embedded/substituted PDF fonts, and renders validated `slide-*.png` at `--dpi` (default 150) -> `render_status: "ok"` | If PDF succeeded without `pdftoppm`, reports `render_status: "pdf_only"`; page count/font audit skipped honestly |
| QuickLook single-thumbnail fallback | **Optional (macOS only, off by default)** | `qlmanage` (`--allow-quicklook`) | Emits single thumbnail labeled `render_mode: "macos_quicklook_thumbnail_only"` / `render_status: "partial_thumbnail_only"` (NOT full slide-by-slide verification) | May fail in headless/sandboxed shells (e.g., exit code 255); logged honestly without fabricating previews |

## End-to-End Workflow

Assume `<SKILL_DIR>` is the directory containing this `SKILL.md` (e.g., `/skills/weekly-skill` in Harbor runtime).

### Step 1: Read Inputs & Inspect Target Template (and Starting Deck if Present)

1. Read `/input/case.json` and `/input/task.md` (or user-provided paths). Note exact constraints: `case_id`, target audience, talk duration, required slide count/structure, target template path, optional starting deck path, figure files, and `output_contract` fields required in `/app/output/result.json`.
2. Inspect the target template's real masters, layouts, placeholders, theme colors/fonts, and host font availability:
   ```bash
   python3 <SKILL_DIR>/scripts/inspect_template.py \
     --pptx <target_template.pptx> \
     --out /app/work/template_profile.json
   ```
3. If the case provides a **starting `.pptx` deck** to adapt/migrate, inspect it to extract existing slides, notes, tables, embedded images, and **native OOXML charts** (`existing_slides[*].charts`, including `chart_part`, `bbox`, `chart_types`, `series_count`, and `related_parts` such as `ppt/embeddings/*.xlsx`):
   ```bash
   python3 <SKILL_DIR>/scripts/inspect_template.py \
     --pptx <starting_deck.pptx> \
     --out /app/work/starting_profile.json \
     --extract-deck-dir /app/work/starting_extract
   ```
4. Read the actual paper/material files (e.g., with `pdftotext`, `pypdf`/`fitz`, or plain text readers) without assuming content from filenames or labels.

### Step 2: Author Structured Deck Specification (`deck_spec.json`)

Create `/app/work/deck_spec.json` covering all six academic presentation elements:
1. **Paper Narrative (论文主线)**: Research problem -> gap -> method -> key results -> ablation/analysis -> limitations & conclusion.
2. **Slide Structure (页结构)**: Match target slide count and `template_profile.json` layout roles (`title_cover`, `section_header`, `title_and_content`, `two_column`, `figure_focus`, `title_only`, `blank`) or explicit `layout_name` (use `layout_name` if a template's default role layout has fewer placeholders than another layout, e.g., selecting `Comparison` instead of a 1-placeholder `Two Content`).
3. **Figure, Table & Native Chart References (图表与原生图表引用)**:
   - Reference verified image files via `figure` / `figures` with exact figure IDs (`Fig. 1`, `图 1`).
   - Put quantitative comparisons in editable `table` objects rather than dense prose.
   - **Native OOXML chart migration**: When migrating charts from a starting `.pptx`, set top-level `"starting_deck": "<path>"` (and/or pass `--starting-deck`) and attach per-slide `"native_chart"` (or `"native_charts"` list):
     ```json
     "native_chart": {
       "id": "Fig. 2",
       "source_slide_index": 4,
       "chart_index": 0,
       "source_ref": "Sec. 2, Fig. 2"
     }
     ```
     You may alternatively locate a chart by explicit `"chart_part": "ppt/charts/chart1.xml"` or override `"source_pptx"` per chart, and optionally add `"caption"`. `build_academic_deck.py` recursively migrates the chart XML, `.rels`, embedded `.xlsx` workbook(s), style/color parts, and `[Content_Types].xml` registrations with collision-free naming, and places the chart centered in the target safe content box while preserving its original aspect ratio (scaling down proportionally only if larger than the target safe area).
4. **Speaking Logic (讲解逻辑)**: Supply concise `claim` (1-sentence slide takeaway) and `speaker_notes` (oral transition & pacing) for every slide. If the task requires **verbatim** preservation of original speaker notes without appended `[Slide Claim]` / `[Source Evidence]` lines, set `"preserve_notes_verbatim": true` at the top level or per slide (source evidence is still written to `evidence_map.json`).
5. **Template Constraints (模板约束)**: Keep bullets concise (typically 3-5 bullets, <= 18-24 words or <= 35 CJK chars per bullet) so text fits cleanly above the `12pt` floor; keep consistent `footer_text`.
6. **Per-Slide Source Evidence (逐页溯源)**: Populate `source_evidence` on every content slide (`[{"locator": "Sec. 3.2, p. 5, Fig. 2", "fact": "..."}]`) without altering source facts or metrics.

See `examples/minimal_deck_spec.json` and `references/output_contract_schema.json` for the exact JSON schema.

### Step 3: Build, Verify, and Render in One Pipeline

Run the single-command pipeline (add `--starting-deck <starting_deck.pptx>` whenever migrating an existing deck so build-time and verification-time anti-silent-loss guards are active):
```bash
python3 <SKILL_DIR>/scripts/run_pipeline.py \
  --template <target_template.pptx> \
  --spec /app/work/deck_spec.json \
  --assets-dir <figures_or_extract_dir> \
  --starting-deck <starting_deck.pptx> \
  --out-dir /app/work/build_v1 \
  --pptx-name presentation.pptx
```
Omit `--starting-deck` when creating a deck purely from papers/assets without a starting `.pptx`.

Use `--auto-split` only when the task allows extra slides. It handles bullet-only slides and standalone tables or tables with one body block. Continuations retain the same layout, source, notes, body, caption and header. Do not use this flag with fixed page counts or locked layouts. Encode constraints in the spec with `fixed_slide_count`, `max_slides`, `layout_locked: true` or `allow_split: false`. A slide can also set `allow_split: false`. If a row cannot fit or a complex table overflows, keep the diagnostic PPTX for data recovery only. The pipeline skips cropped previews. Use a fresh output folder and check the status before delivery.

What the pipeline produces:
- `presentation.pptx`: Editable OOXML deck inheriting the target template's exact masters/layouts/theme (with valid default-namespace `[Content_Types].xml` compatible with both PowerPoint and LibreOffice).
- `evidence_map.json`: Per-slide claim, layout/master binding, figure status, migrated native chart/workbook records, and source locators.
- `build_report.json`: Explicit diagnostics (`MISSING_LAYOUT_FALLBACK`, `MISSING_PLACEHOLDER_FALLBACK`, `TEXT_OVERFLOW`, `CORRUPTED_OR_MISSING_FIGURE`, `UNMIGRATED_NATIVE_CHART`, `MISSING_NATIVE_CHART`, `FIGURE_REF_MISMATCH`, `LOW_RES_FIGURE`, `FONT_FALLBACK_RISK`, `MISSING_SOURCE_EVIDENCE`).
- `verify_report.json`: Independent OOXML integrity check confirming ZIP/XML well-formedness, `slide -> slideLayout -> slideMaster -> theme` reference chain, SHA-256 template master/layout/theme match, editable `<p:txBody>` runs, media integrity, aspect-ratio distortion (`<= 1.5%`), `<p:graphicFrame>` bounds, native chart & embedded `.xlsx` workbook integrity (plus starting-deck chart/workbook count preservation when `--starting-deck` is supplied), font floor, speaker notes, and evidence coverage.
- `render_report.json` + `rendered/`: Real PDF (`soffice --headless --convert-to pdf` with automatic OS system Fontconfig discovery) and per-slide PNGs (`pdftoppm -png -r 150`), plus `pdfinfo` page-count parity, `pdffonts`/PDF embedded font list, and `cjk_audit` (`ToUnicode` coverage + TrueType glyph outline verification). If `soffice` is absent, reports `render_status: "unavailable"` honestly without fabricating files; if CJK glyphs are missing or blank, degrades to `render_status: "degraded_missing_cjk_glyphs"`.

### Step 4: Inspect Diagnostics & Rendered Previews, Then Refine

1. Inspect `build_report.json` and `verify_report.json`:
   - Resolve `UNMIGRATED_NATIVE_CHART` / `MISSING_NATIVE_CHART` by declaring the exact source chart in `deck_spec.json` and passing `--starting-deck`; if a source chart is genuinely damaged/absent, retain the explicit error diagnostic and document it in `uncertainty`.
   - Resolve `TEXT_OVERFLOW` by tightening wording or moving secondary details to `speaker_notes` (never by shrinking body text below `12pt`).
   - Resolve `MISSING_LAYOUT_FALLBACK` / `MISSING_PLACEHOLDER_FALLBACK` by checking `template_profile.json` for a closer real layout (using explicit `layout_name` if appropriate) or confirming safe-box geometry looks clean.
   - Review `FIGURE_REF_MISMATCH` (note: regex-based extraction may flag negation statements like "do not substitute Fig. 3 for missing Fig. 4"; verify semantically and document if benign).
   - If a source figure file is genuinely missing or corrupted, **do not fabricate a figure**: retain the explicit `CORRUPTED_OR_MISSING_FIGURE` callout and document it in `uncertainty`.
2. Inspect rendered PNGs visually (if vision/image reading is available) and verify `render_report.json` (`pdf_page_count == slide_count`, `pdffonts` fallback check, no clipped text/footers or blank slides).
3. Re-run `run_pipeline.py` into `/app/work/build_v2` until `verify_report.json` is `pass` (or all residual warnings/errors are genuine input limits honestly documented).

### Step 5: Assemble Final `/app/output` Deliverables

1. Copy final verified artifacts (`presentation.pptx`, rendered `.pdf` and `slide-*.png` if generated, `evidence_map.json`, `build_report.json`, `verify_report.json`, `render_report.json`) to `/app/output/`.
2. Write `/app/output/result.json` including **all fields required by `/input/case.json`'s `output_contract`** plus:
   - `case_id`
   - Honest `status` (`completed` / `partial_with_warnings` / `partial_with_errors`)
   - Paths to editable `.pptx`, rendered `.pdf`/`.png`, and `evidence_map.json`
   - `sources` / `evidence_map`
   - `uncertainty` (font substitutions, overflow limits, missing/corrupted source assets, unavailable renderer)
   - `change_records` (template adaptation decisions, layout fallbacks, chart migrations, edits from starting deck)

## Exception Handling Quick Reference

| Diagnostic Code | Severity | Meaning | Required Action |
|---|---|---|---|
| `UNMIGRATED_NATIVE_CHART` | `error` | Starting deck contains native chart(s) not declared/migrated into output deck | Add `native_chart` / `native_charts` to `deck_spec.json` and rebuild; `verify_pptx.py --starting-deck` also fails until preserved |
| `MISSING_NATIVE_CHART` | `error` | Declared `native_chart` or its `source_pptx` was not found | Fix `source_slide_index`/`chart_index`/`chart_part` or keep explicit red error callout and report in `uncertainty` |
| `MISSING_LAYOUT_FALLBACK` | `warning` | Requested layout role/name absent in template | Fell back to closest real template layout + safe content box; log in `change_records` |
| `MISSING_PLACEHOLDER_FALLBACK` | `warning` | Layout lacks expected title/second-column placeholder | Consider explicit `layout_name` from `template_profile.json` or keep bounded safe-box columns |
| `TEXT_OVERFLOW` | `warning` | Content exceeds box even at readable font floor (`12pt` body / `18pt` title) | Condense text, move detail to notes, or use `--auto-split`; never shrink below floor |
| `CORRUPTED_OR_MISSING_FIGURE` | `error` | Figure image missing, empty, truncated, or invalid header | Replaced with explicit editable error callout box; report in `uncertainty`, never fabricate |
| `FIGURE_REF_MISMATCH` | `warning` | Slide cites `Fig. X` / `图 X` not matching attached figure/chart ID | Align numbering with source paper (or verify if benign negation mention) |
| `LOW_RES_FIGURE` | `warning` | Placed figure effective DPI < 96 | Check for higher-res source asset or report legibility limitation |
| `FONT_FALLBACK_RISK` | `warning` | Template theme font missing on host (`fc-list`) | Inspect exported PDF (`pdffonts` + PNGs) for actual substitution/wrap drift and record in `uncertainty` |
| `CJK_RENDER_GLYPHS_MISSING` | `warning` | Exported PDF/PNG is missing CJK glyphs or has empty/`.notdef` TrueType CJK outlines (`render_status: "degraded_missing_cjk_glyphs"`) | Install/provide system CJK fonts (`--font-dir` / `ACADEMIC_PPT_FONT_DIRS`) or retain `partial_with_warnings` status and report in `uncertainty` |
| `EXIF_ORIENTATION_RISK` | `warning` | JPEG figure carries non-default EXIF orientation tag (`!= 1`) | Placed using display dimensions; bake rotation into pixels to avoid renderer mismatch |
| `CHARTEX_RENDERER_NOTE` | `info` | Migrated Office 2016+ `cx:chart` (`chartEx`) natively | Verify visually in Microsoft PowerPoint (LibreOffice may show unsupported-chart text) |
| `LOCKED_SLIDE_SHIFTED` | `info` | Slide with `layout_locked: true` moved due to earlier `--auto-split` | Use `lock_position: true` / `fixed_slide_index` if slide index must also stay fixed |
| `POTX_CONVERTED_TO_PPTX` | `info` | Input template used `.potx` main content type | Converted output `[Content_Types].xml` main override to `.pptx` |
| `MISSING_SOURCE_EVIDENCE` | `warning` | Content slide lacks `source_evidence` | Add exact section/page/figure/table locator from actual source files |

- **True template & `.potx` fidelity**: Converts `.potx` template main content type to `.pptx`, cleans dangling `p:custShowLst` and `p14:sectionLst` references to stripped sample slides, and preserves original XML namespace prefixes referenced by `mc:Ignorable` (preventing LibreOffice crashes and PowerPoint repair prompts).
- **Per-layout polarity, WCAG contrast & decor safety**: Resolves `<p:bg>` + `p:clrMap` / `p:clrMapOvr` + `lumMod`/`lumOff`/`tint`/`shade` per master/layout (supporting multi-master templates), derives decor-safe `safe_content_box` avoiding non-full-bleed master/layout logos/headers/sidebars/footer bands, places footers cleanly inside bottom bands when present, and picks WCAG-readable colors (e.g. dark text on bright yellow/gold table headers and light text on dark covers/sections).
- **Complex chart & media integrity**: Unwraps `<p:grpSp>` with full `chOff/chExt -> off/ext` group coordinate transforms and `<mc:AlternateContent>`, discovers and migrates both `c:chart` and Office 2016+ `cx:chart` (`chartEx`) with independent workbook cloning when duplicated, validates PNG (CRC/chunk/zlib/Adam7/bomb guard), JPEG (SOF+SOS+EOI + EXIF orientation), GIF (image descriptor + trailer), BMP (buffer length), WebP, and SVG.
- **Language & hierarchy fidelity**: Detects `en-US` vs `zh-CN` per run, supplies `<a:ea typeface="Noto Sans CJK SC"/>` only on CJK runs when a template theme leaves `<a:ea>` empty (without modifying `theme1.xml`), supports structured bullets (`{"bold_prefix", "text", "level"}`), stacks wide tables (`>= 4` cols) full-width below short bullets, and shares wrapped caption height reservation across tables, figures, and native charts.
- **Richer verification & evidence**: `verify_pptx.py` unwraps `grpSp`/`mc:AlternateContent`, checks `mc:Ignorable`, dangling rels/`custShowLst`/`sectionLst`, `.potx` content type, orphaned charts/embeddings, chart types/errorBars/trendlines/axes, optional `--spec` constraints, plus advisory checks for shape overlaps, master decor occlusion, WCAG 2.1 contrast, table font floor, placeholder token leaks, and verbatim notes echo. `evidence_map.json` includes `chart_sha256`, `source_chart_part`, `template_rule_map`, and `font_color_layout_mapping`.

## Supporting Files

- `scripts/ooxml_common.py`: Shared OOXML namespaces (including DrawingML Chart `c` and LibreOffice-safe default `ct` namespace), `<p:spPr>/<a:xfrm>` and `<p:graphicFrame>/<p:xfrm>` extraction, image header validator, CJK/Latin text-fit estimator, aspect-ratio math.
- `scripts/inspect_template.py`: Template master/layout/placeholder/theme inspector, optional `fc-list` font audit, and starting-deck extractor (text, tables, images, notes, and native OOXML charts + related parts).
- `scripts/build_academic_deck.py`: Template-inheriting OOXML PPTX generator with overflow guard, figure validator, recursive native OOXML chart + embedded workbook migration, anti-silent-loss check, and optional verbatim speaker notes.
- `scripts/verify_pptx.py`: Independent OOXML structural, inheritance SHA-256, editability, media, bounds, native chart/workbook integrity, starting-deck chart-loss guard, and evidence verifier.
- `scripts/render_preview.py`: Honest multi-backend PDF/PNG renderer (`soffice` + Poppler `pdfinfo`/`pdffonts`/`pdftoppm`, optional macOS QuickLook single-thumbnail fallback).
- `scripts/run_pipeline.py`: Single-command end-to-end orchestrator supporting `--starting-deck`.
- `references/layout_and_typography_rules.md`: Detailed academic typography, layout, color, chart, and batch consistency specification.
- `references/output_contract_schema.json`: Schema reference for `deck_spec.json` (including `starting_deck`, `native_chart`, `preserve_notes_verbatim`) and `/app/output/result.json`.
- `examples/`: Plain-text minimal invocation examples (illustrative only, not formal test outputs).

## CLI exit codes
Read the saved reports even on nonzero exit. Verification failure (including out-of-slide shapes) returns 1 from verify and pipeline. Build errors return 2 from build. Pipeline returns 2 for build errors without verification failure or incomplete rendering. Render alone returns 2 for any non-ok preview, including missing CJK glyphs. A zero pipeline exit can still carry warnings. Review each PNG, as character coverage alone cannot confirm layout or readability.
