# 好任务

科研汇总表与实验表清洗常遇到多编码与乱码（UTF-16 含/无 BOM、GB18030、不可见字符、乱码指纹）、非规整版面（题注/单位行/空行/尾注/多表 XLSX）、字面 `0`/`0.00` 与领域词（`Na`/`None`）误作缺失、删失值（`<LOD`）与 Excel 错误码混淆、区分大小写单位（`mM`/`mm`、`MPa`/`mPa`）、温标仿射换算（`mean ± SD` 误加偏移量）及顺序依赖的去重冲突。本任务要求零统计插补、只读快照、精确运算、逐行分账与表-报告严格一致。

# 好作品

提交包精简为 3 个 Python 3.9+ 纯标准库脚本，兼顾声明式执行与混合 Python 扩展（`import clean`）：

- `inspect_inputs.py`：只读发现 `/input/`、SHA-256 快照、编码检测与解码后健康审计、版面/单位行/尾注/XLSX 多表检查与领域易混淆词预警，产出 `case_profile.json` 与 `case_brief.md`。
- `clean.py`：100% 向后兼容 0.3 严格默认行为并修复 5 项语义缺陷；按需支持 CSV/TSV/JSON/JSONL/XLSX（标准库 XML）、题注/单位行/尾注/重命名、精确 `Fraction`/`Decimal` 仿射及有理换算（标量/删失/`mean ± SD`/区间）、多格式日期与 Excel 序列日、QC 标记模式与顺序无关去重。
- `verify_and_emit.py`：独立从磁盘严格回读最终 CSV，重算 SHA-256、列统计、行守恒与 `output_contract` 校验，生成 `data_quality_report.md`、`reproducibility_log.md`、`contract_audit.json` 与映射后的 `result.json`。

边界：不支持旧式 `.xls` 二进制直读、自动猜测千分位、无证据的跨量纲摩尔换算或统计插补。

# 好效果

本机真实 CLI 对照验证与兼容回归见工作证据目录；本文档不包含未经平台实测的官方成绩声明，提交前仍须按实际评测结果复核。


最终小修：独立回读验证拒绝缺失/非对象 result.json、复核 review.csv 的原值和问题而非只对行号与状态、将交付 CSV 与完整审计的 clean.csv 哈希绑定（混合产出使用明确的有限验证模式）；修正含 Unicode 行分隔符的合法文本 CSV 回读并明确报告解析错误。
