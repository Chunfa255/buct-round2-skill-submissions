---
name: traceable-group-statistics
description: 对独立样本或配对样本的连续测量值做可追溯清洗、描述统计、Welch/配对 t 检验、Holm 多重比较校正、只读 SQLite 粒度保护、显式带依据小样本保留策略及三类 SHA-256 摘要溯源。支持 CSV 与只读 SQLite 单表/多表联接。
---

# 使用流程

先读 `/input/case.json`、`task.md`、数据字典和原始材料，核对分析单位、任务、数据版本、缺失码、研究设计（独立组或配对）和 `output_contract`。禁止凭列名猜测单位、配对方向或把技术重复当独立样本。仅用于同单位的单一连续终点；回归、分类列联表或指定其他检验时不套用本工具。

在 `/app/work` 编写 `rules.json`，保留字段与字典出处。输入是 UTF-8 带表头逗号分隔文件，或已关闭写入的 SQLite 快照（`-wal`/`-journal` 不存在）。

## 1. 独立组比较规则示例（保持向后兼容）

    {"case_id":"synthetic-hardness","id":"specimen","group":"batch","value":"hardness","unit":"HV","missing":["NA"],"design":"independent","multiple_correction":"holm"}

- `multiple_correction` 默认 `"holm"`（Holm-Bonferroni 步降校正），亦支持 `"bonferroni"`。
- 3 组及以上默认 `omnibus_method: "welch_anova"`，输出总体 Welch ANOVA 的 F、自由度与 p，并保留两两双侧 Welch 检验。工单明确要求经典等方差 ANOVA 时可设 `"classical_anova"`；方差诊断不决定方法。在 Welch 总体检验下，经典平方和 η²、ω² 仅作为描述性指标。
- 每对比较同时保留**原始真实 `p`**、`p_adjusted`（Holm 或 Bonferroni）、原单位均值差、标准化效应量（`Hedges' g` 与 `Cohen's d`）、单对 95% CI（`ci_95`）与保守族同时置信区间（`1 - 0.05/m`）。

## 2. 小样本合法极端值的显式预定保留策略（默认暂停，按依据放行）

- **默认保护（不可静默放宽）**：当任一组（或配对差值）`n < 30` 且存在 1.5×IQR 离群标记或 Shapiro-Wilk `p < 0.05` 时，默认暂停参数均值推断（`status = "undetermined"`，`results = []`）。
- **显式带依据预定保留**：仅当工单明确预定参数检验（如 `Welch+Holm` 或 `paired_t`）且数据字典证实被 1.5×IQR 标记的观测合法有效、预定全量保留时，方可在 `rules.json` 中显式配置 `small_sample_policy`：

    {"small_sample_policy":{"mode":"retain_prespecified","prespecified_method":"welch_holm","confirmed_valid_observations":true,"retain_all_values":true,"allow_iqr_extremes":true,"allow_shapiro_deviation":false,"justification":"工单明确预定 Welch+Holm 均值比较，数据字典证实 1.5*IQR 标记值为有效仪器观测且预定全量保留。","dictionary_ref":"data_dictionary.json#range"}}

- 约束：
  1. **不调整任何阈值**（`n < 30`、`1.5×IQR`、`Shapiro α = 0.05` 保持不变），且全量保留所有有效值（不删点、不截尾）。
  2. **硬守卫不可覆盖**：`n < 3`（有效样本不足）或零方差（`sd == 0`）无论是否配置 `small_sample_policy` 均**强制暂停**，绝不输出伪推断。
  3. **不硬套**：若同时出现 Shapiro-Wilk `p < 0.05`，须单独显式设置 `allow_shapiro_deviation: true` 并在 `justification` 说明依据；否则仍按保护策略暂停。
  4. 启用后在 `result.json`（`small_sample_diagnostics`、`small_sample_policy_applied`）与 `report.md` 完整报告诊断与尾部敏感性局限。此时分析器内部可能标 `partial`，它是诊断状态，不是交付状态。

## 3. 可配置配对推断规则示例（先验粒度与差值方向，未知不猜）

长表配对示例（必须显式提供 `pair_id` 与先验顺序 `pair_order`）：

    {"case_id":"paired-anneal","pair_id":"wafer_id","id":"read_id","group":"stage","value":"area","pair_order":["before","after"],"difference_direction":"second_minus_first","technical_replicates":"mean","unit":"m2/g","missing":["NA"],"design":"paired"}

宽表配对示例（使用 `pair_columns` 声明两列）：

    {"case_id":"paired-wide","pair_id":"wafer_id","pair_columns":["before_val","after_val"],"difference_direction":"second_minus_first","technical_replicates":"mean","unit":"m2/g","missing":["NA"],"design":"paired"}

- 宽表每个用于分析的记录须同时包含两侧有效值；不会拿同一 ID 的两条残缺宽表记录跨行拼接。需要跨行按明确 ID 和条件配对时，应按长表格式申报。
- 差值方向默认 `second_minus_first`（如 `after - before`），绝不按字母序猜测。
- 同一 `(pair_id, condition)` 存在技术重复时须显式声明 `technical_replicates`（`mean` / `median` / `isolate`），未声明则暂停；技术重复与缺对完整记录在 `paired_audit` 与 `audit.json`。

## 4. 只读 SQLite 单表与多表联接粒度保护

SQLite 一律以 `mode=ro&immutable=1`、`PRAGMA trusted_schema=OFF`、`PRAGMA query_only=ON` 只读打开。声明式 `joins` 自动检测右表键重复度与未聚合联接行数；若存在一对多/多对多增行且未声明 `aggregate`，**自动阻断推断**（`status = "undetermined"`，`join_fanout_blocked`）并保留 `sql_evidence`。独立样本的自定义 `sql_query` 须声明可信的基础样本表 `base_table`；基础样本列和查询输出的 `id` 不同名时声明 `base_unit_key`。筛选与按样本聚合仍可使用，但不可返回未知样本键或让同一样本贡献多行。

## 5. `run.json.sha256` 原始输入摘要与防冒充校验工具

每次运行 `analyze.py` 均在输出目录写出 `run.json`，并在 `run.json.sha256` 中**严格区分三类真实磁盘字节 SHA-256 摘要**：
1. `original_inputs`：未改动的原始输入文件（如 `/input/...`）；
2. `adapted_inputs`：经格式整理/筛选生成的适配中间文件（直接读取原始输入时为空 `{}`）；
3. `artifacts`：运行产物目录内生成的文件（`result.json`、`report.md`、`clean.csv`、`audit.json`、内部快照 `source.*` 等）。

- **严禁冒充**：若传入 `analyze.py` 的 `data` 是适配后的中间文件，必须通过 CLI `--original-input /path/to/raw.csv` 或在 `rules.json` 中填写 `"original_inputs": ["/path/to/raw.csv"]`（及 `"input_role": "adapted"`）提供真实原始文件路径。若声明 `input_role = "adapted"` 却缺失 `original_inputs`，或原始文件不存在，工具直接失败拒绝，绝不用适配文件或产物快照冒充原始输入摘要。
- **可复用摘要生成与校验器**（`digest_manifest.py`，纯标准库零依赖）：

    # 校验任意 run.json 的三类摘要与防冒充规则（通过退出码 0，违规退出码 2）
    python3 /skills/weekly-skill/digest_manifest.py verify /app/work/analysis/run.json

    # 独立构建合规 run.json
    python3 /skills/weekly-skill/digest_manifest.py build --case-id my-case --status ok \
      --original /input/raw.csv --adapted /app/work/adapted.csv \
      --artifacts-dir /app/work/analysis --output /app/work/analysis/run.json

## 6. 命令与边界保护

在有 `numpy` 和 `scipy` 的 Python 环境执行（版本见 `requirements.txt`），末参数必须为新目录：

    python3 /skills/weekly-skill/analyze.py material.csv rules.json /app/work/analysis [--original-input /input/raw.csv]

- **真零与缺失**：空串及 `missing` 标记视为缺失不插补；真实 `0` / `0.0` 严格保留并计入 `true_zeros`。
- **零方差守卫**：采用尺度无关的浮点常量判据（避免 IEEE-754 浮点舍入噪点绕过校验）。任一组（或配对差值）零方差或有效样本/完整配对 `< 3` 时强制暂停，不输出伪推断。
- **严谨解读**：退出码 `2` 检查 `missing_material` 或 `failed`；退出码 `0` 仍须核查 `undetermined`、`partial` 与 `ok`。区间针对总体均值差而非个体范围，**绝不把 `p` 值写成因果证明或将未显著解释为等效**。

将可复算产物复制到 `/app/output` 下独立子目录，按实际合同另写 `/app/output/result.json` 与 `run.json` 映射，逐项保留证据路径，不得把本工具内部 JSON 直接冒充未知合同答案。

### 最终交付状态

按工单与 `output_contract` 独立决定最终 `/app/output/result.json` 的状态，禁止直接复制内部状态。若工单以完整性区分 `complete` 与 `partial`，所有请求且可定义的分析与产物已实际完成并核验时标 `complete`。已披露的 IQR/小样本诊断、合法极端值与精度限制仅是警告，不代表缺项。确有必需分析无法定义或产物未完成，才按工单标 `partial` 或相应状态，逐项说明缺失原因；不能为改变状态虚造分析。保留内部诊断状态与最终映射证据。

CSV 与 SQLite 表支持 where 数组，例如 [{"column":"keep","op":"=","value":1}]，各条件取交集。CSV 数字条件按十进制，文本按字面值。核对数据库列类型，勿把数字编码字段与文本混用。自定义 SQL 在查询内过滤。missing 中数值码对测量值按数值比较，编号和组名保持字符串口径。核查 csv_filter 或 sql_evidence 的筛选前后规模，再核查审计记录。若指定实验单位与行号不同，先按字典汇总至独立单位，并将 id 指向该单位。保留筛选前快照。
