---
name: weekly-skill
description: 按实际数据字典和清洗工单对科研汇总表与实验表进行只读快照、编码与乱码审计、精确有理/十进制单位换算（含仿射温标、mean ± SD、区间及删失值）、顺序无关去重、字段级审计与独立回读核验，产出可复算清洗表及交付报告。
---

# 科研数据清洗与可复算审计

全程仅依赖 Python 3.9+ 标准库（支持 CSV/TSV/JSON/JSONL/XLSX/XLSM），零统计插补、只读快照、逐行分账。

## 不可违背原则

1. **只读原件**：绝不修改 `/input/`，全部操作基于 `/app/work/snapshots/`。不探测凭据或未列出的隐藏路径。
2. **零统计插补与语义分离**：禁止用均值/中位数/众数/回归/插值填补缺失、`<LOD`/`>ULOQ`/`ND`/`-999` 或 Excel 错误码（`#N/A`/`#REF!`/`#VALUE!`/`#DIV/0!`/`#SPILL!` 等）。保留真零（`0`/`0.00`）与领域易混淆词（元素 `Na`、对照组 `None`、合法负读数）。
3. **单位双重核对（配置前 + 交付前）**：
   - 有可靠换算依据才配置 `units`。只在原文**明确判定该单位非法/无效或允许最终排除**时才写入 `invalid_units`（隔离且计为已解决）。仅要求“禁止猜测/隔离/缺少系数/待补证”时，严禁放入 `invalid_units`，必须保留 `unresolved=true` 并说明缺何证据。
   - **区分大小写 SI 单位**（`mM`/`mm`、`MPa`/`mPa`、`mS`/`ms`、`M`/`m`），勿在含大小写敏感 SI 单位的 `unit_field` 上设 `casefold: true`（脚本会自动拦截碰撞及 `M`/`mM`/`MPa`/`mS` 等敏感量纲）；`µ`（U+00B5）与 `μ`（U+03BC）仅在明确启用 `micro_alias: true` 时统一。
   - 缺失或非法数值行若单位非空且未知/无效，仍记入 `unit_decisions` 并隔离（不覆盖原数值列的 `missing:*` / `invalid_number`）。
4. **仿射与误差安全**：温标等仿射换算（`°C`/`K`/`°F`）使用 `clean.py` 的精确 `Fraction`/`Decimal` 机制；`mean ± SD` 的误差项**仅乘 `|factor|`**，绝不叠加偏移量。删失值（`<0.05`/`≥10`）仅换算界值并保留限定符，绝不替换为点估计。
5. **如实状态判定**：`exit 0` 和 `execution_succeeded` 仅代表脚本成功；`pending_contract` 不是最终答案。交付状态严格服从 `/input/case.json` 的 `output_contract`；存在未决项时必须选对应的部分完成枚举（禁止仅因隔离成功就报全部完成）。

## 三步工作流

### 第 1 步：只读发现、快照与解码后审计
```bash
SKILL_DIR="${SKILL_DIR:-/skills/weekly-skill}"
python3 -B "$SKILL_DIR/inspect_inputs.py" --input-dir /input --work-dir /app/work
```
读完 `/app/work/case_brief.md`、`case_profile.json`、完整 `/input/case.json` 与 `task.md`/字典/工单。重点核对：
- `case_id`、`output_contract` 结构与合法 `status` 枚举；
- 编码检测（UTF-8/BOM、UTF-16 LE/BE 含或无 BOM、GB18030）与解码后审计（NUL/`U+FFFD`/控制符/不可见符/乱码指纹）；
- XLSX 多表名、`date1904`、无缓存公式、错误单元格（`.xls` 需先转 `.xlsx`/CSV）；
- 题注行、多行表头、独立单位行、空行、尾注/合计行、锯齿行、`Na`/`None`/`-999`/Excel 错误与真零计数。

### 第 2 步：规则清洗（`clean.py`）或混合扩展（`import clean`）
按真实字典与 [rules_schema.json](./resources/rules_schema.json)、[README.md](./README.md) 编写 `/app/work/rules.json`，在快照上执行：
```bash
python3 -B "$SKILL_DIR/clean.py" --input /app/work/snapshots/<TABLE> --rules /app/work/rules.json --case /input/case.json --out /app/work/pass1
```
- 默认严格模式与 v0.3 完全兼容（未知表结构/冲突键均拦截隔离）。
- 仅按工单证据按需启用可选键：`encoding: "auto"`、`input_options`（`header_row`/`combine_header_rows`/`units_row`/`column_renames`/`extra_columns`/`skip_blank_rows`/`footer_patterns`/`sheet_name`/`json_records_path`）、`value_mode: "scientific"`（删失/`mean ± SD`/区间/内联单位/仿射与有理系数）、`normalize_minus`、`strip_invisible`、`thousands_comma`、`parse_scientific_unicode`、`excel_errors`、`precision_digits`、`input_formats`、`qc_action`（`flag_only`/`nullify_with_audit`）、`distribution_qc`（仅提示不删除）、`duplicate_policy`（顺序无关去重与 `sort_output`）。
- 跨表连接、复杂拆分或定制转换时，在 `/app/work` 写可复跑脚本 `import clean` 复用 `convert_value_text`、`parse_date_value`、`deduplicate_rows`、`load_xlsx_sheet`、`detect_encoding` 等函数，输出到 `/app/output/<target>.csv`，不得丢弃异常与来源定位。

### 第 3 步：独立回读核验、报告与契约交付
```bash
python3 -B "$SKILL_DIR/verify_and_emit.py" --work-dir /app/work --clean-dir /app/work/pass1 --out-dir /app/output --case /input/case.json
```
（混合脚本改用 `--cleaned-csv /app/output/<target>.csv --keys <k1,k2>`，省略 `--clean-dir` 并如实注明仅回读核验；若同时提供两者则成品必须与审计的 clean.csv 字节一致。）默认 Advisory（`exit 0`），加 `--strict` 在 `passed=false` 时退出 `2`。传入 `--clean-dir` 时强制校验 `run.json` 全部声明产物的 SHA-256 并逐行对账 `clean.csv`/`review.csv`/`audit.jsonl`/`report.json`/`result.json`（含状态枚举一致性）；显式传入的 `--case` 若缺失、损坏或非对象直接判失败；省略 `--case` 或 `--clean-dir` 时明确标记 `limited_mode=true` 及 `verification_mode`。XLSX 序列日期默认自动传播各输入工作簿实际历元（`date1904`），支持字段级 `excel_epoch` 显式覆盖。直接从磁盘严格回读最终 CSV，重算 SHA-256、行守恒（`accounting_ok`）、逐列空值/真零/删失/`±`/Excel 错误残留、公式风险提示与 `output_contract` 校验，生成 `data_quality_report.md`、`reproducibility_log.md`、`contract_audit.json` 与按契约映射的 `result.json`。交付前逐条清零 `errors` 并核查 `unit_decisions`、`unresolved` 与全部引用路径；若仍有未决项，明确列出文件行号、原值、缺失依据、影响与所需确认。

## 适用边界

- **范围内**：确定性清洗、编码/乱码审计、真零与缺失分离、精确仿射/有理换算（标量/删失/`mean ± SD`/区间）、顺序无关去重、QC 标记、独立回读与审计报告。
- **范围外**：统计建模、缺失值插补、总体推断、无密度/分子量依据的跨量纲摩尔换算、旧式二进制 `.xls` 直读、概率去重。
