# Minimal Invocation Example (Illustrative Only)

> Note: This document shows the minimal command flow using illustrative example files (`minimal_deck_spec.json` and `minimal_result_example.json`). It does **not** represent official benchmark outputs.

## 1. Inspect Target Template

```bash
python3 scripts/inspect_template.py \
  --pptx /path/to/target_template.pptx \
  --out /app/work/template_profile.json
```

If adapting an existing starting deck onto a new template, inspect it to extract content, media, and native OOXML charts (`existing_slides[*].charts`):

```bash
python3 scripts/inspect_template.py \
  --pptx /path/to/starting_deck.pptx \
  --out /app/work/starting_profile.json \
  --extract-deck-dir /app/work/starting_extract
```

## 2. Run Full Pipeline (Build + OOXML Verify + Render)

```bash
python3 scripts/run_pipeline.py \
  --template /path/to/target_template.pptx \
  --spec examples/minimal_deck_spec.json \
  --assets-dir /path/to/figures_dir \
  --out-dir /app/work/demo_run \
  --pptx-name presentation.pptx
```

When migrating a starting `.pptx` containing native OOXML charts, pass `--starting-deck` (and declare `native_chart` / `native_charts` in `deck_spec.json`) to migrate charts + embedded workbooks and enable build/verify anti-silent-loss checks:

```bash
python3 scripts/run_pipeline.py \
  --template /path/to/target_template.pptx \
  --spec /app/work/deck_spec.json \
  --assets-dir /path/to/input_dir \
  --starting-deck /path/to/starting_deck.pptx \
  --out-dir /app/work/migrate_run \
  --pptx-name presentation.pptx
```

## 3. Standalone Verification (Optional)

```bash
python3 scripts/verify_pptx.py \
  --pptx /app/work/demo_run/presentation.pptx \
  --template /path/to/target_template.pptx \
  --evidence /app/work/demo_run/evidence_map.json \
  --starting-deck /path/to/starting_deck.pptx \
  --out /app/work/demo_run/verify_report.json
```

## 4. Expected Outputs

- `/app/work/demo_run/presentation.pptx`: Editable PPTX inheriting `slideMaster -> slideLayout -> theme` from the target template.
- `/app/work/demo_run/evidence_map.json`: Per-slide claim and source-document locators.
- `/app/work/demo_run/build_report.json`: Explicit exception diagnostics (layout fallbacks, overflow, corrupted figures, font risks).
- `/app/work/demo_run/verify_report.json`: Independent OOXML structure, SHA-256 template inheritance, editability, media aspect ratio, and bounds verification.
- `/app/work/demo_run/render_report.json` + `/app/work/demo_run/rendered/`: Real PDF/PNG outputs when LibreOffice + `pdftoppm` are installed, or honest unavailability report.
