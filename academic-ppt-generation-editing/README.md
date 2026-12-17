# Academic PPTX Evidence-Bound Skill (`weekly-skill`)

Pure-text Skill package for evidence-bound academic presentation generation, local editing, cross-template adaptation, slide-by-slide diffing, layout/font/pacing auditing, PDF figure extraction, and dynamic `output_contract` finalization.

## Requirements

- Python 3.9+
- Python packages (`requirements.txt`):
  - `python-pptx==1.0.2`
  - `PyMuPDF==1.26.5`
  - `pillow==11.3.0`
  - `lxml==6.2.1`
- Optional for PDF/PNG preview rendering: LibreOffice (`soffice` or `libreoffice` on `PATH`). When unavailable, `deck.py` degrades gracefully to `status="partial"` while keeping the valid `deck.pptx` and all structural audits.

## CLI Reference

All commands run via `python deck.py <subcommand> ...`. Legacy positional forms (`python deck.py input.pptx` and `python deck.py plan.json out_dir --case case.json`) remain supported.

1. **Inspect template or starting deck**:
   ```bash
   python deck.py inspect template.pptx --out inspect.json
   ```
   Outputs slide dimensions, slide masters (with XML SHA-256 and theme fonts), layouts (0-based index & name), placeholders (`p<idx>`), non-placeholder shapes (`s<id>`), existing tables, embedded pictures (with blob SHA-256), and speaker notes previews.

2. **Extract text & figures from a PDF paper**:
   ```bash
   python deck.py extract-pdf paper.pdf pdf_extract --render-pages --dpi 150
   python deck.py crop-pdf paper.pdf 3 0.08,0.06,0.92,0.36 fig1.png --dpi 200
   ```
   - `extract-pdf` creates `text.txt` (with `=== PAGE N ===` markers), `pages.json`, `manifest.json`, detects likely scanned/image-only pages, and extracts embedded raster images (`images/`).
   - `crop-pdf` crops vector or composite figures from a real PDF page using normalized `x0,y0,x1,y1` coordinates (`0..1`) and emits a `.provenance.json` sidecar with source PDF SHA-256 and output PNG SHA-256.

3. **Build (`create`, `edit`, or `adapt`)**:
   ```bash
   python deck.py build plan.json out_v1 --case case.json [--no-render] [--strict-numbers]
   ```
   - Output directory must be empty for each version (`v1`, `v2`, ...).
   - `mode="create"`: uses a 0-slide template, or a template with existing sample slides when `"drop_sample_slides": true` is explicitly set (masters and layouts are preserved intact).
   - `mode="edit"`: edits an existing deck in place. Pages with `"keep": true` are verified byte/XML/notes/media unchanged (`before == after`).
   - `mode="adapt"`: migrates content from `source_deck` into target template `deck` while preserving target masters/layouts and copying original tables (`preserve_tables: true`) and original picture bytes (`preserve_pictures: true`) with optional `preserved_table_box` / `preserved_picture_box` placement and `cells` edits.

4. **Slide-by-slide diff between any two PPTX versions**:
   ```bash
   python deck.py diff v1/deck.pptx v2/deck.pptx --out v1_vs_v2.json
   ```
   Reports master identity, changed vs unchanged page lists, per-slot text diffs, table cell diffs, added/removed/preserved picture SHA-256s, notes diffs, and unified text diffs.

5. **Standalone audit checks**:
   ```bash
   python deck.py check deck.pptx --plan plan.json --pdf deck.pdf --case case.json --out checks.json
   ```
   Checks master integrity, slide count & time/speaking-pace budget, shape out-of-bounds, pairwise shape overlaps, picture aspect-ratio distortion, estimated text overflow, dense slides, small fonts, and declared vs rendered PDF fonts (classifying metric-compatible LibreOffice substitutions such as `Calibri -> Carlito` and scanning for `\ufffd` replacement glyphs).

6. **Dynamic `output_contract` validation & real-result `finalize`**:
   ```bash
   python deck.py finalize out_v2 \
     --case case.json \
     --values extra_contract_values.json \
     --status ok \
     --reviewed-pages 1,2 \
     --review-note "Visually inspected all PNGs, notes, tables, figures, and citations."
   ```
   Verifies real on-disk files (`deck.pptx`, `deck.pdf`, `page-1..N.png`, `diff.json`, `evidence.json`, `checks.json`), validates `result.json` dynamically against `case.json`'s `output_contract` (JSON Schema nested objects/arrays/types/enums, flat dict specs, field lists, or `fields` lists), and refuses to promote `status` to a complete state (exiting with code `2` and writing exact `blockers`) if any gate fails.

## Minimal Reproducible Pure-Text Example

All files under `examples/` are plain UTF-8 text (no binary templates or images committed). Run the self-contained reproduction script from any working directory:

```bash
python examples/repro_minimal.py /tmp/ppt_repro_work
```

It generates a minimal template (including a sample-slide variant and a second widescreen target template) and a minimal fixture image inside the chosen working directory, then executes the full CLI workflow (`inspect`, `create`, `edit`, `adapt`, `diff`, `check`, `finalize`, plus negative tests for bad citation, missing image, and incomplete contract).

## Failure & Degradation Behavior

| Condition | Result Status | Behavior |
|---|---|---|
| Missing source/deck/image file | `missing_material` (exit 1) | No `deck.pptx` written; `result.json` + `error.log` record exact missing path |
| Corrupted / 0-page PDF or bad PDF page | `failed` (exit 1) | Clear diagnostic in `result.json` and `error.log`; no partial `deck.pptx` |
| Verbatim quote mismatch | `failed` (exit 1) | Blocked before saving `deck.pptx`; locator printed in error |
| Unmatched numbers in text/notes | `partial` (default) or `failed` (`--strict-numbers`) | Exact unmatched numeric tokens listed per page in `uncertainty` & `checks.json` |
| Missing `soffice` or render error | `partial` (exit 0) | Valid `deck.pptx`, `diff.json`, `evidence.json`, `checks.json` preserved; `render.status` & `uncertainty` explain gap; `finalize --status ok` blocks until previews exist |
| Incomplete `output_contract` on `finalize` | `partial` (exit 2) | Refuses false `ok`; lists `missing_fields`, `type_errors`, and `blockers` |

## Known Limitations & Boundaries

- Does not invent missing experimental data, reconstruct numeric tables from raster plots, or perform automatic OCR on scanned PDFs (flags scanned pages for manual/OCR transcription into UTF-8 text with page markers).
- Preserves template masters/layouts and run-level formatting on first runs; complex multi-run inline hyperlinks/fields inside an edited paragraph are deliberately blocked (`protected field/link`) to prevent silent link loss.
- Technical checks (bounds, overlap, font substitution, numeric matching) catch structural regressions but do not certify scientific validity or aesthetic polish; human or agent visual review of `page-*.png` remains mandatory before `finalize`.

## 原生对象、局部改稿与交付复核

- edit 只改文本或单元格时省略 notes，已有备注和引用页脚会原样保留。若原备注为空，按任务补充讲稿。已有讲稿与新正文冲突时必须报告或按授权显式更新。
- adapt 默认迁移原生表格 XML、合并与格式，按目标框等比例分配各行和列。仅在合并起始格改值。普通内嵌单个 XLSX 的原生图表及简单自选图形自动复制。需要定位时，页内 native_boxes 按原形状键指定英寸坐标，例如 {"s3":[1,2,8,4]}。普通文本请通过 slots 明确安排，目标主题会影响显示。
- 新增 picture 默认保留全部原图。只替换某张时用 picture.replace_source 指定原图键，另给目标 box 或空 slot、file 与可见 caption。不要为了加图关闭 preserve_pictures。原图以未经裁剪的普通位图为限。
- 遇到不支持的组合图、SmartArt、OLE、动画、外链或复杂图表依赖，停止跨模板迁移，报告原页与对象。若允许可在原稿上 edit。不要转成图片来冒充可编辑对象。
- build 与 finalize 使用同一 --case。完整复制构建目录，保留原始审计 JSON、计划、PPTX、PDF 和逐页 PNG。finalize --status ok 必须列全 --reviewed-pages 并填写 --review-note。只用 --values 补契约元数据，不能重写审计字段。fields 的 required 列表表示对象必填属性，数组 items 和 enum 递归检查。检查报告、构建摘要、PDF/PNG 像素关联或嵌套字段异常时，恢复正确版本或重新构建。人工复核不可豁免文件完整性。
