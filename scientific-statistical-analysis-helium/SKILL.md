---
name: traceable-group-statistics
description: 面向 CSV 与只读 SQLite 快照的可追溯科研统计分析与结果解读工具。支持独立组与配对样本清洗/推断（Welch ANOVA/t、Games-Howell、配对 t、Mann-Whitney U、Kruskal-Wallis + Dunn、Wilcoxon 符号秩）、相关性（Pearson/Spearman/Kendall）、OLS 回归（HC3/HC1 稳健 SE、VIF、BP、DW、Cook's D）、列联表（χ²/Fisher/置换精确检验、Cramér's V、OR）、Holm/Bonferroni/BH-FDR 多重校正、精确 Hedges' g 与非中心 t 95% CI、异常值敏感性对照、只读 SQLite typeof/粒度保护、嵌入/混合单位审计及三类 SHA-256 摘要溯源。
---

# 使用流程

先读 `/input/case.json`、`task.md`、数据字典和原始材料，核对分析单位、任务、数据版本、缺失码、研究设计（`independent`、`paired`、`correlation`、`regression`、`contingency`）和 `output_contract`。禁止凭列名猜测单位、配对方向或把技术重复当独立样本。

在 `/app/work` 编写 `rules.json`，保留字段与字典出处。输入是 UTF-8（或可选 `encoding`/`delimiter`）带表头表格文件，或已关闭写入的 SQLite 快照（`-wal`/`-journal` 不存在）。

## 1. 独立组比较规则示例

    {"case_id":"synthetic-hardness","id":"specimen","group":"batch","value":"hardness","unit":"HV","missing":["NA"],"design":"independent","multiple_correction":"holm"}

- `multiple_correction` 默认 `"holm"`（Holm-Bonferroni 步降校正），亦支持 `"bonferroni"` 与 `"fdr_bh"`（Benjamini-Hochberg FDR），同时输出三种校正 p 值。
- 3 组及以上默认 `omnibus_method: "welch_anova"`（输出 Welch ANOVA 的 F、df、p 及经典平方和描述性 η²/ω²），并附 **Games-Howell 事后检验**与**非参数交叉核验**（Kruskal-Wallis H、ε²/η²_H、结值校正 Dunn 事后检验）。工单要求经典等方差 ANOVA 时可设 `"classical_anova"`。
- 每对比较同时输出：原始真实 `p`、`p_adjusted`（`p_holm`/`p_bonferroni`/`p_bh_fdr`）、原单位均值差、精确无偏 `Hedges' g`（`lgamma` 计算 `J(df)`）与 `Cohen's d` 及 **95% 非中心 t 置信区间**（极端数值回退至 Hedges-Olkin 渐近区间并明确标注方法）、单对 95% CI 与保守 Bonferroni 族同时置信区间（并自动解释步降 Holm 显著而单步 Bonferroni 区间跨 0 的情形）、Mann-Whitney U + Cliff's δ + Hodges-Lehmann 位移及 95% CI。
- 存在 1.5×IQR 离群标记时，主结果全量保留所有有效观测，同时自动生成 `sensitivity_analysis`（剔除 1.5×IQR 极端值的方向与显著性一致性核验）。
- 全量值域数值稳定：居中缩放计算覆盖 IEEE-754 极小/极大尺度（如 `1e-300` 至 `1e160`）与大偏移数据，避免方差溢出或误判零方差。

## 2. 小样本合法极端值的显式预定保留策略

- **默认保护**：当任一组（或配对差值）`n < 30` 且存在 1.5×IQR 离群标记或 Shapiro-Wilk `p < 0.05` 时，默认暂停参数均值推断（`status = "undetermined"`，`results = []`），同时提供非参数参考 `nonparametric_reference`。
- **显式带依据预定保留**：仅当工单明确预定参数检验且数据字典证实标记观测合法有效、预定全量保留时，方可配置 `small_sample_policy`（`mode: "retain_prespecified"`，`prespecified_method`，`confirmed_valid_observations: true`，`retain_all_values: true`，`allow_iqr_extremes`，`allow_shapiro_deviation`，`justification`，`dictionary_ref`）。
- **硬守卫不可覆盖**：`n < 3` 或零方差（`sd == 0`）无论是否配置策略均强制暂停。
- `n >= 30` 时输出偏度/超额峰度与正态性诊断（`n <= 5000` 用 Shapiro-Wilk，`n > 5000` 回退至 D'Agostino-Pearson）；`n > 300` 时提示 Shapiro 对微小偏离敏感。

## 3. 配对推断规则示例（先验粒度与差值方向，未知不猜）

长表配对：

    {"case_id":"paired-anneal","pair_id":"wafer_id","id":"read_id","group":"stage","value":"area","pair_order":["before","after"],"difference_direction":"second_minus_first","technical_replicates":"mean","unit":"m2/g","missing":["NA"],"design":"paired"}

宽表配对：

    {"case_id":"paired-wide","pair_id":"wafer_id","pair_columns":["before_val","after_val"],"difference_direction":"second_minus_first","technical_replicates":"mean","unit":"m2/g","missing":["NA"],"design":"paired"}

- 宽表不跨行拼接互补残缺记录；`paired_audit.unmatched_pairs` 准确记录每条未配对 ID 实际观测到的 `present_conditions`、`missing_conditions` 及原因（如 `complementary_incomplete_wide_rows_not_stitched`）。
- 配对差值的 1.5×IQR 异常标记会同步写入 `audit.json`（`iqr_review_retained`）。
- 同步输出精确 `Hedges' g_z` / `Cohen's d_z`（含 95% 非中心 t CI）与 **Wilcoxon 符号秩检验**（含配对秩双列相关 `r`、Hodges-Lehmann 伪中位数位移及 95% CI）。

## 4. 扩展设计（相关性、OLS 回归、列联表）

- **相关性**（`design: "correlation"`，提供 `pairs: [["x", "y"], ...]` 或 `x`/`y`）：Pearson `r` + Fisher-`z` 95% CI（`n < 4` 或 `|r|=1` 诚实返回 `null`）、Spearman `ρ`、Kendall `τ`、多重校正（Holm/Bonferroni/BH-FDR）、联合 IQR 异常值剔除敏感性核验；逐行与逐对如实统计纳入/排除（`included`/`excluded`/`included_any_pair`/`included_all_pairs`/`pair_audit` 与 `audit.json`）。
- **OLS 回归**（`design: "regression"`，提供 `target`、`predictors`）：基于 SVD 真实数值秩计算自由度（`df_model = rank - 1`、`df_resid = n - rank`）、经典 SE 与 **HC3 异方差稳健 SE**（高杠杆点 `h_ii >= 1 - 1e-10` 自动回退 HC1）、95% CI、R²/调整 R²、VIF、Breusch-Pagan、Durbin-Watson、Cook's D、残差 Shapiro-Wilk；完全/近似完全共线性（`rank < expected_rank`）时标 `status="partial"` 与 `rank_deficient_collinearity`，并将原始坐标下不可识别项的斜率/SE/t/p/CI 置为 `null`（禁止伪推断），自动剔除零方差常量预测变量。
- **列联表**（`design: "contingency"`，提供 `row`、`col`）：Pearson χ²、期望频数、2×2 Fisher 精确检验与 OR（零单元格自动 Haldane-Anscombe 0.5 校正）及 95% CI；稀疏 `r×c`（最小期望频数 `< 5`）自动执行固定种子（`seed=42`）Monte Carlo 置换精确检验，并输出 Cramér's V 与偏倚校正 V。
- **Hodges-Lehmann 位移与 CI**：两样本与配对 Walsh 平均在任意样本量下均采用精确秩和/符号秩反演（超过 `250,000` 对时使用 `O(n log R)` 精确二分阶统计量 `exact_bisection_rank_inversion`，绝不拿观测差值分位冒充估计量置信区间）。

## 5. 只读 SQLite 保护、`typeof()` 类型与单位审计

- SQLite 一律以 `mode=ro&immutable=1`、`PRAGMA trusted_schema=OFF`、`PRAGMA query_only=ON` 打开；自定义 `sql_query` 使用单遍 SQL 词法器剥离注释与字符串字面量后校验只读单语句（不误杀 `'update'`/`'delete'`/`'a--b'` 等合法字面量），并启用 `sqlite3` 只读 authorizer 纵深防御。
- 独立组与配对 `sql_query` 均执行基础表键粒度核查，拦截 `WHERE` 掩盖下的隐性增行扇出（`join_fanout_blocked`）。
- 自动执行 `typeof(col)` 存储类型画像并写入 `sql_evidence.column_types`；发现目标列混合存储类型（如 `real` 混杂 `text`）时记入 `sqlite_mixed_storage_types` 并告警。
- 自动检测测量值中的嵌入单位（如 `12.5 mg` vs `500 ug`），不静默剥离或换算；发现混合单位或与申报 `unit` 不一致时写入 `unit_audit` 及 `mixed_units_detected`/`unit_mismatch_detected`。

## 6. 统一 `where` 筛选、摘要溯源与复现

- CSV 与 SQLite 单表/联接模式统一使用类型安全且 NULL 一致的 `where` 语义：数值条件安全排除空白/非数字/非有限文本（不崩溃、不受 SQLite `TEXT > REAL` 排序陷阱误导）；文本条件将空白与 `NULL` 视作缺失；支持 `value: null` 的 `=`（`IS NULL`）与 `!=`（`IS NOT NULL`）。
- `run.json.sha256` 严格区分 `original_inputs`、`adapted_inputs`、`artifacts`；`digest_manifest.py verify` 同时校验 SHA-256、严格非负整数 `size_bytes`（拒绝布尔值）、防冒充规则以及与 `result.json` 的 `case_id` / `status` 一致性。
- `result.json.reproducibility` 记录执行命令、确定性标记、固定种子（`seed=42`）与 Python/NumPy/SciPy/SQLite 版本。
- `distribution.svg` 自适应标签宽度（不再 14 字符硬截断），叠加 IQR/中位数箱线与均值橙线，配对设计额外绘制差值行与零参考线。

## 7. 命令与边界

    python3 /skills/weekly-skill/analyze.py data.csv rules.json /app/work/analysis [--original-input /input/raw.csv]
    python3 /skills/weekly-skill/digest_manifest.py verify /app/work/analysis/run.json

- 退出码 `2` 检查 `missing_material` 或 `failed`；退出码 `0` 仍须核查 `undetermined`、`partial` 与 `ok`。
- **严谨解读**：置信区间针对总体参数而非个体取值范围；绝不把 `p` 值写成因果证明或将未显著解释为等效。
- **交付映射**：按工单 `output_contract` 独立决定最终 `/app/output/result.json` 的状态，禁止直接把内部 `partial` 诊断状态冒充任务未完成。
