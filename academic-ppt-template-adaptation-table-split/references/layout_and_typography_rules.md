# Academic Presentation Layout, Typography, Chart, and Consistency Rules

This reference documents the deterministic rules implemented by `scripts/build_academic_deck.py` and audited by `scripts/verify_pptx.py`.

## 1. Template Inheritance & Layout Mapping

- **Never rebuild from a blank presentation**: Start from the target template ZIP archive so `ppt/slideMasters/*`, `ppt/slideLayouts/*`, `ppt/theme/*`, `ppt/tableStyles.xml`, `ppt/presProps.xml`, and `ppt/viewProps.xml` remain byte-identical to the organizer's template.
- **Canonical Layout Role Classification** (`inspect_template.py`):
  - `title_cover`: OOXML layout `type="title"`, or contains `ctrTitle`, or `title + subTitle` with no body/picture placeholders.
  - `section_header`: OOXML `type="secHdr"` or name matches `section` / `章节` / `过渡`.
  - `two_column`: OOXML `twoObj` / `twoTxTwoTx` / `objTx`, or `>= 2` content (`body`/`obj`) placeholders.
  - `figure_focus`: Contains a `pic` placeholder, or name matches `figure` / `picture` / `chart` / `图表` / `图文`.
  - `title_and_content`: Contains `title` + exactly 1 `body`/`obj` placeholder.
  - `title_only`: Contains `title` and zero content/picture placeholders.
  - `blank`: No title/body/picture placeholders.
- **Placeholder Geometry Resolution**:
  - Read `<a:xfrm>` from the layout placeholder first; if omitted (common in PowerPoint templates), inherit `<a:xfrm>` from the matching placeholder on the linked `slideMaster`.
  - On generated slides, leave `<p:spPr/>` empty on bound placeholders whenever geometry matches the layout so position, margins, fills, and theme styling inherit natively.
- **Fallback Safe Content Area (`版心`)**:
  - When a requested layout or placeholder is missing: left/right margin = `6%` of slide width; top `y` = `max(20% * slide_h, title_bottom + 3% * slide_h)`; bottom margin = `10%` of slide height (reserving space for footer & page number).
  - Multi-column or text+figure splits insert a `0.25 in` (`228600 EMU`) gutter and never overlap title or footer.

## 2. Typography Ladder & Overflow Protection

- **Theme Font Preservation**: Do not hardcode arbitrary fonts on runs; let runs inherit `+mj-lt`/`+mj-ea` (headings) and `+mn-lt`/`+mn-ea` (body) from the template's `theme1.xml`.
- **CJK + Latin Width Estimation** (`ooxml_common.py`):
  - CJK / full-width glyphs (`code >= 0x2E80`): `1.02 em`
  - Wide Latin (`m, w, M, W, @, #, %, &`): `0.80 em`
  - Uppercase Latin: `0.64 em`, lowercase/digits: `0.54 em`, narrow punctuation/space: `0.28-0.32 em`
  - Line height: `1.25x` body (`1.18x` title), paragraph after-spacing `6pt`.
- **Interpretable Font-Size Ladder (Readable Floors)**:
  - Cover Title: `36 -> 32 -> 28 -> 24 pt` (floor `24 pt`)
  - Content Title: `28 -> 24 -> 20 -> 18 pt` (floor `18 pt`)
  - Subtitle: `20 -> 18 -> 16 -> 14 pt` (floor `14 pt`)
  - Body / Bullets: `18 -> 16 -> 14 -> 12 pt` (floor `12 pt`)
  - Quantitative Table Cells: `13 -> 12 -> 11 -> 10 pt` (floor `10 pt`)
  - Captions / Footer / Page Number: `9.5 - 10.5 pt`
- **Overflow Policy**:
  - Never compress body text below `12 pt` to force fit.
  - If content overflows at `12 pt`, either split bullets across continuation slides (`--auto-split` when slide count is flexible) or keep full editable text at `12 pt` and emit explicit `TEXT_OVERFLOW` diagnostic with `required_lines`, `max_lines`, and `overflow_ratio`.

## 3. Color & Contrast Policy

- Extract `accent1`, `dk1`, `dk2`, `lt1` directly from the template's `theme1.xml` (`clrScheme`).
- Table headers use `accent1` fill with `#FFFFFF` bold text; alternating body rows use `#FFFFFF` and `#F4F6FA` with `#1F2937` text for print and projector legibility.
- Error callouts (missing/corrupted figures) use high-contrast `#FEF2F2` background, `#DC2626` border, and `#991B1B` bold text so reviewers cannot miss an unresolved asset defect.

## 4. Chart & Figure Adaptation

- Pre-embed validation checks file existence, magic bytes (`PNG`, `JPEG`, `GIF`, `BMP`, `SVG`), header completeness (e.g., PNG `IHDR` + `IEND`, JPEG `SOF`), and positive pixel dimensions.
- Strict `contain` scaling inside the target container guarantees `aspect_distortion_ratio <= 0.015` (target `0.000`).
- Effective DPI (`min(px_w / placed_in_w, px_h / placed_in_h)`) below `96 DPI` emits `LOW_RES_FIGURE`.
- Slide body text references (`Fig. N`, `Figure N`, `图 N`) are cross-checked against attached figure IDs; mismatches emit `FIGURE_REF_MISMATCH`.

## 5. Batch Consistency & Export Verification

- Consistent footer (`<deck_footer> | Source: <primary_locator>`) and slide number (`k / N`) applied uniformly to all non-cover slides, binding to `ftr`/`sldNum` placeholders if present on the layout.
- Every slide has a real `notesSlideN.xml` linked via `slideN.xml.rels` carrying speaker script + `[Source Evidence]` locators.
- Export verification checks `soffice` PDF generation, `pdfinfo` page count parity (`pdf_pages == slide_count`), `pdffonts` substitution inspection, and `pdftoppm` per-slide PNG integrity. Missing renderers are reported honestly rather than fabricated.
