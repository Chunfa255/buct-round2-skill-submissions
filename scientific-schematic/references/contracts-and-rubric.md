# Public Contracts, Schemas, and Verification Reference

## 1. Harbor Runtime & Submission Contract

- **Skill package rules**:
  - Entry file: `SKILL.md` with valid `name` and `description` YAML frontmatter.
  - Resources: UTF-8 text files only, at most 50 files, ≤ 500 KB per file, ≤ 2 MB total, no symlinks, no pre-baked formal test answers or hidden test fixtures.
- **Execution layout**:
  - Read-only inputs: `/input/case.json`, `/input/task.md`, and case-specific source documents/data.
  - Scratch/intermediate work: `/app/work/`.
  - Deliverables: `/app/output/`, including editable `.svg`, rendered `.png` & `.pdf` previews, and `/app/output/result.json`.
  - Budget: 64 model requests, 900 seconds wall time, 16384 tokens/response. Persist honest partial deliverables early and refine.

## 2. Scientific Glyph, Category Non-Color Encoding, and Physical Width (`diagram_engine.py`)

| Scientific Relation / Feature | Schema Field | SVG Primitive / Attribute | Readback Assertion |
| :--- | :--- | :--- | :--- |
| Activation / Sequence / Flow | `relation`: `activate`/`next`/`flow`/`transform` | Pointed `<polygon id="<id>.tip" data-glyph="arrow">` | 3-vertex polygon touching `to` box border |
| Inhibition / Repression / Block | `relation`: `inhibit`/`repress`/`block` | Perpendicular blunt `<line id="<id>.tbar" data-glyph="tbar">` | `<line>` present and `<polygon tip>` forbidden |
| Catalysis / Modulation | `relation`: `catalyze`/`modulate` | Open `<circle id="<id>.marker" data-glyph="catalyze">` | Circle center near `to` box border |
| Binding / Interaction | `relation`: `bind`/`interact` | Open `<polygon id="<id>.diamond" data-glyph="bind">` | 4-vertex diamond touching `to` box border |
| Containment / Compartment | `groups[]` | `<rect id="<gid>.frame">` in `#layer-groups` | Every member node bbox lies strictly inside frame bbox |
| Uncertain Claim / Relation | `status: "uncertain"` | `stroke-dasharray="6 4"`, `#984713`, `待确认 · ` prefix | Must equal `facts[source].status`; upgrade rejected |
| Category Non-Color Encoding (independent of relation & confidence) | `categories[id].marker` (`circle`/`square`/`triangle`/`diamond`), `line_style` (`solid`/`dashed`/`dotted`) | Node `<g id="<nid>.cat_glyph">` (`<line>` + `<circle>`/`<rect>`/`<polygon>`) + matching Legend `<line>` & marker; `supported` box uses category dash (`none`/`5 3`/`2 2`), while `uncertain` retains `6 4` | Node & legend marker tags and dasharrays match `categories` 1-to-1 without affecting `data-status` or `data-glyph` |
| Explicit Physical Width | `layout.width_mm` or CLI `--width-mm 85` | `<svg width="85mm" height="...mm" viewBox="0 0 321.26 ...">` (1:1 CSS px, print fonts ≥ 6 pt, multi-row wrapped legend) | `export_check.py --expected-width-mm 85 --dpi 300` verifies SVG/PDF 85 mm & PNG `1004 ± 1 px` without clipping or crushing text |

## 3. Graph JSON Schema Summary (`diagram_engine.py`)

```json
{
  "case_id": "string",
  "title": "optional string",
  "subtitle": "optional string",
  "categories": {
    "<cat_id>": { "label": "string", "fill": "#hex", "stroke": "#hex", "source": "optional fact_id" }
  },
  "data_table": [
    { "category": "<cat_id>", "value": "number|string", "unit": "optional string", "source": "<fact_id>" }
  ],
  "legend": {
    "title": "optional string",
    "items": [
      { "category": "<cat_id>", "label": "must match categories", "fill": "#hex", "stroke": "#hex", "value": "optional" }
    ]
  },
  "groups": [
    { "id": "grp_id", "label": "string", "members": ["node_id"], "source": "<fact_id>", "status": "supported|uncertain" }
  ],
  "nodes": [
    {
      "id": "node_id",
      "label": "string",
      "sublabel": "optional string",
      "value": "optional number|string",
      "unit": "optional string",
      "kind": "entity|step|process|state|data_node",
      "category": "optional <cat_id>",
      "row": 0,
      "col": 0,
      "source": "<fact_id>",
      "status": "supported|uncertain"
    }
  ],
  "edges": [
    {
      "id": "edge_id",
      "from": "node_id",
      "to": "node_id",
      "relation": "activate|inhibit|repress|block|bind|interact|catalyze|modulate|next|flow|transform",
      "label": "optional string",
      "source": "<fact_id>",
      "status": "supported|uncertain"
    }
  ],
  "facts": {
    "<fact_id>": {
      "kind": "entity|step|group|relation|next|data",
      "status": "supported|uncertain",
      "locator": "exact source location",
      "quote": "verbatim excerpt from source material"
    }
  }
}
```

## 4. Export & Journal Preflight Criteria (`export_check.py`)

1. **Editability**: Well-formed `<svg>`, `editable_text_count > 0`, no raster-only `<image>` wrapper, named `<g id="...">` layers.
2. **Line weight**: Warns when any element's `stroke-width` falls below `--min-stroke-width` (default `0.5`).
3. **Raster PNG**: Rendered at target `--dpi` (default `300`, zoom `dpi / 96`), opaque white background, non-blank ink coverage (`non_white_ratio > 0.002`).
4. **Vector PDF**: Every font listed by `pdffonts` must report `emb == yes`; every non-empty `<text>` string in the SVG must round-trip via `pdftotext`.

## 5. Structured `result.json` Contract (`build_result.py`)

Required top-level fields:
- `case_id`: matches input case and graph
- `status`: `"completed"` (requires passed SVG audit + verified rendered exports), `"partial"` (honest caveats in `limits`), or `"failed"`
- `editable_sources`: `{svg: {path, sha256, audit_status, ...}, graph_json: {path, sha256}}`
- `exports`: `{compliance_status, tool_versions, font_resolution, artifacts: {png, pdf, ...}, warnings, errors}`
- `provenance`: `{sources, elements, geometry_checks, legend_and_data_mapping}`
- `uncertainty`: `{count, items: [{element_id, source, locator, quote, rendered_text, requires_human_confirmation}]}`
- `change_records`: list of `{target/id, field?, before, after, reason?, parent_sha256}`
- `limits`: list of honest caveats, missing dependencies, or unresolved ambiguities
- `output_contract_check`: present whenever `--case-json` declares `output_contract`
