---
name: scientific-data-viz-closed-loop
description: Verifiable, read-only scientific data visualization workflow (v2) for CSV and SQLite datasets. Audits data quality (missing/ND, NaN, Inf, exact duplicates, explicit-contract SI unit conversion, non-negative bounds, denominator-weighted proportions & true n), selects publication-grade charts with horizontal long-label auto-layout and non-color series encoding, generates deterministic element-traceable SVG plus real vector PDF and 300+ dpi PNG via installed converters, emits per-row audit tables, captions, reproducible scripts, output_contract-compliant result.json, and runs independent read-back verification.
---

# Scientific Data Visualization Closed-Loop Skill (v2)

## 1. Purpose & Scope

This skill turns raw scientific tabular data (**CSV** or **SQLite**) into **publication-ready, element-level traceable figures** together with per-row audit tables, reproducible code, standalone figure captions, explicit anomaly/uncertainty logs, and independent read-back verification.

**In scope**:
- Read-only ingestion of CSV files and SQLite databases (`mode=ro`, `PRAGMA query_only = ON`, `SELECT`/`WITH` only).
- **Denominator-weighted proportions & true `n`** (`--numerator`, `--denominator`): computes `rate_scale * SUM(numerator) / SUM(denominator)` per stratum and across pooled strata (`--pooled-mode auto|on|off`), preserving true denominator `n` rather than query row count, flagging unpaired strata, and rejecting unweighted averages of stratum percentages.
- **Explicit-contract data auditing (`audit_table.csv` + `audit_rows`)**:
  - Explicit-contract SI unit normalization (`--unit-col`, `--canonical-unit`, `--allowed-units`, or `case.json.canonical_unit` / `allowed_units`) via `scripts/chart_rules.json` dimensional factors; excludes incompatible/disallowed units without guessing.
  - Explicit non-negative domain enforcement (`--allow-negative false` or `case.json.allow_negative: false`) without clipping to zero; legal negative values remain intact when `allow_negative` is not `false`.
  - Explicit non-detect (`ND`, `BDL`, `BLQ`, `<LOD`), missing, `NaN`, `Inf`, non-numeric, and exact duplicate exclusions (`--deduplicate auto|keep|exact` honoring `case.json.duplicate_policy`), with `zero_filled=false, imputed=false`.
- **Rule-based chart selection & compact journal readability**:
  - Supports `grouped_comparison`, `dot_interval`, `boxplot`, `histogram`, `trend`, `scatter` with documented rationale and rejected anti-patterns.
  - Automatic horizontal layout (`--orientation auto`) with CJK/Latin-aware 2-line label wrapping and non-color redundant series encoding (solid circle + solid error bar vs hollow square + dashed error bar) when long multilingual category labels would overflow a compact journal canvas (e.g., `85 × 60 mm`).
- **Deterministic SVG + Real Vector PDF / 300+ DPI PNG Export**:
  - Generates deterministic pure-Python stdlib **SVG** with element-to-row traceability (`data-source-rows` + `evidence_map.json`).
  - Auto-detects `rsvg-convert`, `cairosvg`, or `inkscape` in `PATH`, `$SCI_DEPS_BIN`, `~/.local/sci-deps/env/bin`, and `~/.local/bin` to export real **vector PDF** (exact physical mm page size, embedded fonts) and **300+ dpi PNG** (with `pHYs` DPI metadata); honestly reports `missing_export_backend` and `status: "partial"` if absent without fabricating binaries.
- **Independent read-back verification (`verify`)**: re-reads raw CSV/SQLite, re-applies explicit unit/domain/proportion contracts, reconstructs axis transforms directly from rendered SVG ticks, validates every visual mark's SVG geometry, checks text canvas containment, validates exported PNG/PDF headers & physical dimensions, and confirms zero fabricated significance markers.

**Out of scope / Hard boundaries**:
- Does **not** perform experimental design, novel statistical modeling, manuscript writing, or artistic post-processing.
- **Never** fabricates significance markers (`*`, `**`, `***`, `p < 0.05`), missing units, unverified conversions, or fake binary exports.
- **Never** mutates original input files or databases, and **never** hardcodes dataset-specific answers.

## 2. Bundled Resources

All resources are UTF-8 text files relative to the installed skill directory (e.g. `/skills/weekly-skill`):

| Path | Role | Runtime Requirement |
|------|------|---------------------|
| `scripts/viz_pipeline.py` | End-to-end CLI (`inspect`, `render`, `verify`) | Python 3.9+ stdlib only (no pip install required) |
| `scripts/chart_rules.json` | Chart selection rules, Okabe-Ito non-color palette, journal presets, SI unit conversion factors, thresholds | Read by `viz_pipeline.py` |
| `examples/minimal_demo/` | Pure-text minimal synthetic input (`sample_input.csv`, `case.json`, `README.md`) | Illustrative demo only (not an official test case) |

## 3. Execution Protocol (Harbor & Local Runtime)

Always execute against actual runtime inputs (`/input/case.json`, `/input/task.md`, and source CSV/SQLite files). Work under `/app/work` and place final deliverables under `/app/output`.

### Step 1: Read Case Contract & Data Dictionary First
1. Read `/input/case.json` and `/input/task.md` completely.
2. Identify:
   - `case_id` and exact `output_contract` fields required in `/app/output/result.json`.
   - Whether the task has numerator/denominator count columns (requires `--numerator` and `--denominator` for denominator-weighted rates and true `n`).
   - Explicit data contracts in `case.json` (`canonical_unit`, `allowed_units`, `allow_negative`, `duplicate_policy`, `error_bar_semantics`, `figure_spec`).
   - Never assume units or negative-value rules when not stated in the case contract.

### Step 2: Read-Only Data Inspection (`inspect`)
```bash
python3 /skills/weekly-skill/scripts/viz_pipeline.py inspect \
  --source /input/<data_file> \
  [--table <table_name> | --query "SELECT ..."] \
  --out /app/work/inspect_profile.json
```

### Step 3: Render Traceable Figure & Deliverables (`render`)

- **Standard grouped / distribution / trend / scatter**:
```bash
python3 /skills/weekly-skill/scripts/viz_pipeline.py render \
  --source /input/<data_file> \
  --x "<x_col>" --y "<y_col>" [--group "<group_col>"] \
  --intent "<comparison|distribution|trend|correlation|histogram|dot_interval>" \
  --case-json /input/case.json \
  --output-dir /app/output
```

- **Stratified proportion / rate with denominator-weighted pooled summary**:
```bash
python3 /skills/weekly-skill/scripts/viz_pipeline.py render \
  --source /input/<db_or_csv> [--table <table> | --query "SELECT rowid AS _source_rowid, ..."] \
  --x "<stratum_col>" --group "<arm_col>" \
  --numerator "<events_col>" --denominator "<n_col>" \
  --rate-scale 100 --pooled-mode auto \
  --case-json /input/case.json \
  --output-dir /app/output
```

- **Explicit-contract unit conversion & non-negative domain audit**:
  Pass `--case-json /input/case.json` (which auto-applies explicit `canonical_unit`, `allowed_units`, `allow_negative`, and `duplicate_policy`) or pass `--unit-col unit --canonical-unit "mg/L" --allow-negative false --deduplicate exact`.

- **Journal single-column long-label export (SVG + vector PDF + 300 DPI PNG)**:
  Pass `--case-json /input/case.json` (honoring `figure_spec.width_mm`, `height_mm`, `requested_formats`, `error_bar_semantics`) or `--width-mm 85 --height-mm 60 --orientation auto --error-bar sd --formats svg,png,pdf --dpi 300`.

For explicit case metadata, `figure_spec.x_scale`, `y_scale` (`linear` or `log10`), `dpi`/`png_dpi`, and `requested_formats` (list or comma-separated string) are honored when corresponding CLI flags are omitted. CLI flags override metadata. If non-positive scatter/trend x values or histogram bin boundaries make log10 impossible, preserve all valid data and disclose the linear fallback in the axis text and audit; verify both numeric axes and figure title. A date axis represents elapsed time and does not use logarithmic epoch offsets.

### Step 4: Mandatory Independent Read-Back Verification (`verify`)
```bash
python3 /skills/weekly-skill/scripts/viz_pipeline.py verify \
  --svg /app/output/figure.svg \
  --evidence-map /app/output/evidence_map.json \
  --result-json /app/output/result.json \
  --source /input/<data_file> \
  [--table <table_name> | --query "SELECT ..."] \
  --out /app/output/verify_result.json
```

Verification asserts:
1. Source SHA-256 unchanged (read-only).
2. Rendered SVG tick transform linearity & exact element-to-source coordinate agreement (`<= 0.35 pt`) after independently re-applying explicit unit conversion, exclusions, or denominator-weighted proportion math.
3. Zero excluded rows leaked into any visual element.
4. Zero text overflow outside the SVG canvas bounds.
5. Zero fabricated significance markers.
6. Real PNG/PDF magic headers and physical mm dimensions matching `width_mm × height_mm` whenever exported.
7. All `output_contract` fields present in `result.json`.
