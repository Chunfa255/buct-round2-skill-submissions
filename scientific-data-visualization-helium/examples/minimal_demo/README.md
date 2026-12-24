# Minimal Reproducible Demo (Illustrative Example)

> **Notice**: This directory contains a minimal synthetic pure-text example (`sample_input.csv` + `case.json`) solely to demonstrate the Skill CLI interface and closed-loop verification workflow. It is **not** an official platform test case or pre-baked answer.

## 1. Read-Only Inspect

```bash
python3 scripts/viz_pipeline.py inspect \
  --source examples/minimal_demo/sample_input.csv
```

## 2. Render Traceable SVG + Artifacts

```bash
python3 scripts/viz_pipeline.py render \
  --source examples/minimal_demo/sample_input.csv \
  --x membrane_type \
  --y water_flux_lmh \
  --group feed_condition \
  --intent comparison \
  --error-bar sd \
  --preset single_column \
  --title "Membrane Pure vs Saline Water Flux (Illustrative Example)" \
  --case-json examples/minimal_demo/case.json \
  --output-dir /tmp/viz_minimal_demo_out
```

## 3. Independent Read-Back Verification

```bash
python3 scripts/viz_pipeline.py verify \
  --svg /tmp/viz_minimal_demo_out/figure.svg \
  --evidence-map /tmp/viz_minimal_demo_out/evidence_map.json \
  --result-json /tmp/viz_minimal_demo_out/result.json \
  --source examples/minimal_demo/sample_input.csv \
  --out /tmp/viz_minimal_demo_out/verify_result.json
```

## 4. Illustrative Output Excerpt (示例输出)

Expected `render` summary (illustrative):

```json
{
  "case_id": "illustrative-demo-membrane-flux",
  "status": "ok",
  "summary": "Generated verifiable grouped_comparison SVG from sample_input.csv (valid n=12/12, 20 traceable elements, 0 recorded anomaly/warning item(s)).",
  "anomalies_count": 0
}
```

Expected `verify` summary (illustrative):

```json
{
  "passed": true,
  "checked_elements": 20,
  "max_svg_coord_error_pt": 0.001,
  "failures": []
}
```
