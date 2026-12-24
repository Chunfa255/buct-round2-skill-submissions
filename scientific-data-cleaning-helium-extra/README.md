# 科研数据清洗工具 0.4（Python 3.9+ 纯标准库）

无需安装第三方包或联网，全部由三个聚焦脚本组成，可单跑或串联：

1. `inspect_inputs.py`：只读发现 `/input/` 文件、SHA-256 快照到 `--work-dir/snapshots/`、编码检测与解码后健康审计、表头/题注/单位行/尾注/锯齿行识别、`Na`/`None`/`-999`/Excel 错误与真零预检、XLSX 多表检查，输出 `case_profile.json` 与 `case_brief.md`。
2. `clean.py`：自包含确定性清洗引擎（CLI + 可导入库 `import clean`），默认行为与 0.3 完全兼容，另提供按需启用的多格式/版面/科学表达式/仿射换算/顺序无关去重/QC 标记能力。
3. `verify_and_emit.py`：独立磁盘回读核验器（默认 Advisory 恒 `exit 0`，加 `--strict` 可在 `passed=false` 时退出 2）。传入 `--clean-dir` 时强制校验 `run.json` 中全部声明产物的 SHA-256（拒绝路径穿越/软链/篡改/缺失），并逐行交叉对账 `clean.csv`、`review.csv`、`audit.jsonl`、`report.json` 与 `result.json`（含计数、空值、真零及契约状态枚举）；显式传入 `--case` 时拒绝缺失、损坏或非对象 JSON；省略 `--case` 或 `--clean-dir` 时显式标记 `limited_mode=true`（不伪称完整核验），直接用 `csv.reader(strict=True)` 复算最终 CSV 指标与 SHA-256，生成 `data_quality_report.md`、`reproducibility_log.md`、`contract_audit.json` 与按 `output_contract` 映射的 `result.json`。

## 快速自检

```bash
python3 clean.py --input example/table.csv --rules example/rules.json --out demo
```

示例预期：6 行输入，清洗表 3 行（`1.2`、空、`0`），隔离等价重复/越界/未知单位各 1 行，未知单位产生 1 项未决。在 `demo/` 下执行 `run.json` 的 `replay` 数组可逐字节复跑并校验 `clean.csv`、`review.csv`、`audit.jsonl`、`report.json`、`run.json`。

## 核心配置（完整 Schema 见 `resources/rules_schema.json`）

- **默认严格模式（0.3 兼容）**：
  - 顶层必填 `keys`、`fields`；可选 `encoding`（默认 `utf-8-sig`，设为 `"auto"` 启用 BOM/无 BOM UTF-16/严格 UTF-8/GB18030 检测，绝不静默猜 Latin-1/CP1252）、`delimiter`、`source`、`status_values`、`output_column_order`。
  - 字段 `type` 取 `id`/`text`/`date`/`datetime`/`number`。支持 `trim`、`casefold`、`required`、`map`（替换后会重检 `missing`）、`missing`。`unit_field` 若包含大小写碰撞或敏感 SI 单位（如 `M`/`mM`/`MPa`/`mS`/`K` 等），禁止 `casefold: true`（避免误并 `mM`/`mm`、`MPa`/`mPa`、`mS`/`ms`）。`date` 格式必须含年份指示符（`%Y`/`%y`/`%G`/`%x`/`%c`）。
  - 数值字段支持 `by` + `metrics` 分指标覆盖（指标级 `missing` 与字段级 `missing` 合并并允许覆写）；缺失/非法数值行若单位非空且未知/无效，仍写入 `unit_decisions` 并隔离（不覆盖原 `missing:*`/`invalid_number`）。
  - `invalid_units` 仅用于字典/工单明确判定非法或允许最终排除的单位；未决单位留空并保留 `unresolved=true`。
- **按需启用的 0.4 扩展（默认关闭，不破坏严格测试）**：
  - `input_options`：`skip_rows` / `header_row` / `combine_header_rows`、`units_row`、`column_renames`、`extra_columns: "drop_with_audit"`、`skip_blank_rows`、`comment_prefix`、`footer_patterns`、`max_field_size`（默认已提升至 16 MiB）、`input_format`（`csv`/`tsv`/`json`/`jsonl`/`xlsx`）、`sheet_name` / `sheet_index`、`json_records_path`、`excel_epoch`（`auto`/`1900`/`1904`）。XLSX 仅用标准库 `zipfile`+`ElementTree` 解析，拒绝 DTD/ENTITY 并限制解压体积，记录无缓存公式与错误单元格。
  - 字段级规范化：`strip_invisible`、`excel_errors`（隔离 `#N/A`/`#REF!`/`#VALUE!`/`#DIV/0!`/`#NAME?`/`#NUM!`/`#NULL!`/`#SPILL!`/`#CALC!`）、`normalize_minus`（U+2212/U+FF0D）、`thousands_comma`（与 `decimal_comma` 互斥，严格校验三位分组）、`parse_scientific_unicode`（如 `1.2×10⁻³`）、`precision_digits` + `rounding`（`ROUND_HALF_UP`/`ROUND_HALF_EVEN`/`ROUND_DOWN`，`zero_values` 通过数值零判别同步计数 `"0.00"`）、`allow_zero`。
  - 科学表达式与仿射单位：`value_mode: "scientific"` 支持标量、删失（`<0.5`/`<=1`/`≥2`/`>50`）、不确定度（`25.0 ± 1.5`）、区间（`20–30`/`[20,30]`/`20-30`）；`extract_inline_unit: true` 遵循 `inline > unit_field > units_row > source_unit` 优先级，内联单位与单位列冲突时报 `unit_conflict`；`units` 值支持正乘数或 `{"factor": "5/9", "pre_offset": "-32", "offset": "273.15"}`，内部以精确 `Fraction` 计算，`± SD` 仅缩放 `|factor|` 不加偏移，非终结有理数未给 `precision_digits` 时显式报错。`micro_alias: true` 仅归一化 `µ`→`μ`、`℃`→`°C`、`℉`→`°F`、`Ω`→`Ω`、`Å`→`Å`。
  - 日期扩展：`input_formats` 多格式匹配、`target_format`、`parse_excel_serial` + `excel_epoch`（处理 1900 闰年偏移与 1904 历元；XLSX 序列日期默认逐工作簿自动传播实际 `date1904` 历元，优先顺序：`字段 excel_epoch > 工作簿 date1904 / input_options.excel_epoch > "1900"`）。
  - QC 模式与提示：`qc_action`（`quarantine` 默认 / `flag_only` / `nullify_with_audit`）、`emit_flag_column`（如 `<col>__qc_flag`）、`distribution_qc`（`iqr`/`mad`，仅输出统计提示不删改值）。
  - 顺序无关去重：`duplicate_policy`（`action`: `quarantine_conflicts` 默认 / `deduplicate` / `flag_only`；`tie_breaker`: `keep_most_complete` / `keep_latest_timestamp` / `keep_earliest_timestamp` / `keep_first` / `keep_last` / `flag_conflict`；`on_conflict`；`sort_output: true` 实现输入乱序下输出 CSV SHA-256 恒定）。

## 可导入库接口（`import clean`）

- `detect_encoding(data)` / `audit_decoded_text(text, encoding)`
- `load_xlsx_sheet(data, sheet_name=None, sheet_index=None, excel_epoch="auto")`
- `convert_value_text(text, target=None, units=None, unit_hint=None, precision_digits=None, ...)`
- `parse_date_value(text, input_formats=None, target_format=None, is_datetime=False, parse_excel_serial=False, excel_epoch="1900")`
- `deduplicate_rows(rows, keys, policy=None, fields=None)`
- `compute_distribution_outliers(values_with_refs, method="iqr", threshold=None)`

## 审计输出与退出码

- `clean.py` 输出：`clean.csv`、`review.csv`、`audit.jsonl`、`report.json`（含 `accounting_ok`、`conflict_groups`、`zero_values`、`formula_risk_cells`、`encoding_audit`、`source_hashes`、`unresolved`、`unit_decisions` 及按需的 `duplicate_conflicts`/`distribution_outliers`/`skipped_lines`/`dropped_columns`/`units_row_values`/`xlsx_audit`）、`run.json`、`result.json` 与输入快照。失败退出 `2` 并清理新建的半成品目录。
- `duplicate` 组在 `unresolved` 中仅计代表记录；`conflict` 组逐行保留未决项。`result.json` 中 `pending_contract` 须经 `verify_and_emit.py` 或 Agent 映射为最终契约。
- 局限：不支持旧式 `.xls` 二进制直读、自动猜测千分位、无证据的跨量纲摩尔换算、概率去重或全表流式外存（适合中小表）。
