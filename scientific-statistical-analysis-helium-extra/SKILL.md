---
name: traceable-group-statistics
description: 面向 CSV 与只读 SQLite 快照的可追溯科研统计分析与结果解读工具。支持独立组、配对样本、描述统计、相关性、OLS 回归（含连续与分类哑变量、真实秩共线性可识别性保护、HC3/HC1 稳健 SE）及列联表（χ²/Yates/Fisher/置换精确检验、Cramér's V 及 95% CI、2×2 OR/RD），内置 Holm/Bonferroni/BH-FDR 多重校正、精确 Hedges' g 非中心 t CI、Cliff's δ 95% CI、精确 HL 位移反演 CI、参数/非参数分歧与大样本微效应提示、删失/嵌入/混合单位审计、全设计 SVG 诊断图、只读 SQLite typeof/rowid 粒度保护及三类 SHA-256 摘要溯源。
---

# 使用流程（预算纪律：64 请求 / 900s）

先读 `/input/case.json`、`task.md`、数据字典和原始材料，核对 `case_id`、`output_contract`、分析单位、数据版本、缺失码与研究设计（`independent`、`paired`、`descriptive`、`correlation`、`regression`、`contingency`）。禁止凭列名猜测单位、配对方向或把技术重复当独立样本。

在 `/app/work` 编写 `rules.json` 并调用确定性 CLI；**尽早**把包含 `case_id` 与全部 `output_contract` 字段的有效 `/app/output/result.json` 落盘，再迭代完善图表与解读，避免预算耗尽时无产出。输入为 UTF-8（或显式 `encoding`/`delimiter`，自动跳过完全空白尾行并留痕）带表头表格文件，或已关闭写入的 SQLite 快照（`-wal`/`-journal` 不存在）。

## 1. 独立组比较规则示例

    {"case_id":"synthetic-hardness","id":"specimen","group":"batch","value":"hardness","unit":"HV","missing":["NA"],"design":"independent","multiple_correction":"holm"}

- `multiple_correction` 默认 `"holm"`（Holm-Bonferroni 步降），亦支持 `"bonferroni"` 与 `"fdr_bh"`，同时输出三种校正 p 值。
- 3 组及以上默认 `omnibus_method: "welch_anova"`（全 IEEE-754 动态范围对数空间计算 F，输出经典平方和描述性 η²/ω²），附 **Games-Howell 事后检验**（自动标识极端 q 下 `studentized_range.sf` 下溢）与 **Kruskal-Wallis H（ε²/η²_H）+ 结值校正 Dunn 事后检验**；工单要求等方差经典 ANOVA 时可设 `"classical_anova"`。
- 每对比较同时输出：原始真实 `p`、三种校正 p、均值差、精确 `Hedges' g` / `Cohen's d` 及 **非中心 t 95% CI**（极端数值回退 Hedges-Olkin 并标注）、单对 95% CI 与保守 Bonferroni 同时区间、**Mann-Whitney U + Cliff's δ（含精确 Cliff 1996 非对称 95% CI）+ Hodges-Lehmann 位移与精确秩和反演 95% CI**。
- 自动护栏：检出 1.5×IQR 离群时主结果全量保留并附 `sensitivity_analysis`；当 Welch 与 Mann-Whitney 在**方向或显著性上出现分歧**、等方差 `Hedges' g` CI 与 Welch 均值差 CI 对跨 0 判断不同、或 `p_adj < 0.05` 但 `|g| < 0.2`（大样本微效应）时自动给出警告，禁止挑拣较小的 p 值或混淆统计显著与实际意义。
- 极端尺度（`1e-300` 至 `1e308`）与大偏移数据（如 `1e12 + 0.1`）均采用居中缩放计算，无方差溢出或误判零方差。

## 2. 小样本保护与显式预定保留策略

- **默认保护**：任一组（或配对差值）`n < 30` 且存在 1.5×IQR 离群或 Shapiro-Wilk `p < 0.05` 时，暂停参数均值推断（`status="undetermined"`，`results=[]`），同时提供非参数参考 `nonparametric_reference`。
- **显式预定保留**：仅当工单明确预定参数检验且数据字典证实标记观测合法有效时，方可配置 `small_sample_policy`（`mode: "retain_prespecified"`、`prespecified_method`、`confirmed_valid_observations: true`、`retain_all_values: true`、`allow_iqr_extremes`、`allow_shapiro_deviation`、`justification`、`dictionary_ref`）。
- **硬守卫不可覆盖**：`n < 3` 或零方差（`sd == 0`）无论是否配置策略均暂停推断。
- `n >= 30` 时输出偏度/超额峰度与正态性诊断（`n <= 5000` 用 Shapiro-Wilk，`n > 5000` 回退 D'Agostino-Pearson）；`n > 300` 时提示 Shapiro 对微小偏离敏感。

## 3. 配对推断规则示例（先验粒度与差值方向）

长表配对：

    {"case_id":"paired-anneal","pair_id":"wafer_id","id":"read_id","group":"stage","value":"area","pair_order":["before","after"],"difference_direction":"second_minus_first","technical_replicates":"mean","unit":"m2/g","missing":["NA"],"design":"paired"}

宽表配对：

    {"case_id":"paired-wide","pair_id":"wafer_id","pair_columns":["before_val","after_val"],"difference_direction":"second_minus_first","technical_replicates":"mean","unit":"m2/g","missing":["NA"],"design":"paired"}

- 宽表不跨行拼接互补残缺行；`paired_audit.unmatched_pairs` 准确记录 `present_conditions`、`missing_conditions` 及原因；差值 1.5×IQR 异常同步写入 `audit.json`。
- 同步输出精确 `Hedges' g_z` / `Cohen's d_z`（含非中心 t 95% CI）、**Wilcoxon 符号秩检验**（含配对秩双列相关 `r`、HL 伪中位数位移及精确反演 95% CI，并注明零差处理口径）、参数/非参数分歧提示与微效应提示。

## 4. 扩展设计（描述统计、相关性、OLS 回归、列联表）

- **描述统计**（`design: "descriptive"`，提供 `value`、可选 `group`/`id`）：完整输出 `n`、`mean`、`sd`、`se`、均值 95% CI、`median`、Q1/Q3/IQR、范围、偏度/超额峰度、正态性、真零值、IQR 离群标记与 SVG 分布图。
- **相关性**（`design: "correlation"`，提供 `pairs: [["x", "y"], ...]` 或 `x`/`y`，可选 `id`）：居中缩放计算 Pearson `r` + Fisher-`z` 95% CI（`n < 4` 或 `|r|=1` 诚实返回 `null`）、Spearman `ρ`、Kendall `τ`、多重校正；逐行与逐对如实审计（`included`/`excluded`/`pair_audit`）；检出部分变量对跳过时标 `partial_pair_skipped`；自动标识 `|r - ρ| > 0.15`（非线性/极端值偏离）、联合 IQR 离群敏感性与完全重复行敏感性（`sensitivity_dedup_exact`，主结果非破坏全量保留）。
- **OLS 回归**（`design: "regression"`，提供 `target`、`predictors`，可选 `categorical_predictors`、`reference_levels`、`id`）：
  - **支持分类预测变量**：显式声明 `categorical_predictors`（适用于数字编码分类如品种 `1/2/3`）或纯文本低基数类别自动参照水平哑变量编码（`drop_first=True`，可配 `reference_levels`）。
  - **尺度无关薄 SVD 求解**：全过程不构造 `XᵀX`，支持 `1e-300` 至 `1e160` 量纲；基于**坐标不变子空间夹角判据**判定原始物理坐标参数可识别性，完全/近似共线（含大偏移常量和如 `x+z=5e8`、极小比例 `z=1e-9*x`）严格修正自由度、标 `partial` 与 `rank_deficient_collinearity` 并置不可识别项为 `null`。
  - **护栏与诊断**：常量 `y` 诚实返回 `undetermined`（不输出假 `R²=1.0`）；输出经典与 **HC3 稳健 SE**（`h_ii >= 1 - 1e-10` 回退 HC1 并单列 Cook's D 未定义计数）、`R²`/调整 `R²`/`RMSE`/`MAE`/条件数/`β*`/`VIF`/Breusch-Pagan/Durbin-Watson（附横截面无序提醒）/残差正态性（`n > 5000` 回退 D'Agostino-Pearson）与偏峰度；细粒度审计缺失/单位/删失/重复行；信息性异常与保留的自然离群点不等于分析未完成，实际数据问题仍报告，并附去重（`sensitivity_dedup_exact`）与去高影响点（`sensitivity_no_influential`）敏感性对照。
- **列联表**（`design: "contingency"`，提供 `row`、`col`，可选 `id`）：输出 χ²、期望频数、2×2 Yates χ² / Fisher 精确检验 / 明确口径的 OR（零单元格 Haldane-Anscombe 0.5 校正）与风险差 RD（**Newcombe 1998 Method 10 混合 Wilson score 95% CI**，天然严格落于 `[-1, 1]` 且完全分离下保留真实不确定性，绝不使用 Wald 钳制）及各自 95% CI；稀疏 `r×c` 执行固定种子（`seed=42`）Monte Carlo 置换精确检验（`n <= 50000`），稀疏时解读优先引用 `p_exact`；附 Cramér's V（**非中心 χ² 反演 95% CI**）与偏倚校正 V；缺失、稀疏期望频数、数字格式差异（如 `'1'` vs `'1.0'`）及 SQLite 混合类型均记入 `issues`。
- **Hodges-Lehmann 位移与 CI**：任意样本规模均采用精确秩和/符号秩反演（超过 `250,000` 对时使用 `O(n log R)` 居中缩放二分阶统计量），绝不用观测差值分位冒充估计量 CI。

## 5. 只读 SQLite、单位与删失值审计

- SQLite 一律以 `mode=ro&immutable=1`、`PRAGMA trusted_schema=OFF`、`PRAGMA query_only=ON` 打开；`sql_query` 使用单遍词法器剥离注释与 `'...'`/`"..."`/`[...] `/`` `...` `` 标识符后校验只读单语句，并全程保持只读 authorizer 纵深防御。
- 独立组与配对 `sql_query` 强制核验基础表键粒度（隐式主键表请显式设置 `base_unit_key: "rowid"`；无 `base_table` 仍阻断）。
- 即使未显式指定 `base_table`/`audit_tables`，也会从 `sql_query` 自动解析引用表/视图执行 `typeof(col)` 画像，检出目标列混合存储类型时标 `sqlite_mixed_storage_types`。
- 自动检测嵌入单位（含 `m²/g`、`m2/g`、`μg/mL`、`mg/L`、`kg/m^3`、`°C`、`%` 等）并区分 `µ`/`μ`/`u` 仅微符号差异；自动识别左/右删失检出限标记（如 `<0.1`、`<LOD`、`>500`）并记入 `censored_value_detected`。均不静默剥离、换算或填 0。

## 6. 统一 `where` 筛选、可视化报告与 SHA-256 溯源

- CSV 与 SQLite 统一类型安全且 NULL 一致的 `where` 语义（文本比较自动去首尾空白，数值条件安全排除脏文本/非有限值，支持 `value: null` 的 `=`/`!=`）。
- 全 6 类设计均生成纯 XML 确定性 `distribution.svg`（独立/配对/描述：自适应标签 + IQR/中位数/均值 + 配对差值零线；相关：散点 + OLS 线 + 离群高亮；回归：残差 vs 拟合 + 标准化残差正态 Q-Q；列联表：100% 堆叠构成比条形图），极端尺度 `[-1e308, 1e308]` 下安全缩放无溢出。
- `report.md` 输出完整结构化 Markdown 表格（描述统计、Brown-Forsythe、ANOVA、两两对比、Games-Howell、KW/MW/Cliff's δ/HL、OLS 系数与诊断、列联表与 OR/RD、敏感性、不确定性及复现环境），并用 `< 1e-300` 替代误导性的字面 `p=0`。
- `run.json.sha256`（schema `1.1`，`profile: "analyzer_run"`）严格分离 `original_inputs`、`adapted_inputs`、`artifacts` 并声明 `required_artifacts`；`digest_manifest.py verify` 支持 `--profile auto|analyzer_run|generic`（默认 `auto` 检查声明与分析产物强特征；真正分析目录严禁降级冒充。无分析强特征的旧 schema 1.0 通用清单仍可核验），schema 1.1 与分析清单强制要求必填 `size_bytes`（非负整数、拒布尔）；旧 schema 1.0 通用清单仅缺大小时给警告，仍实核 SHA-256以及 `result.json`、`report.md`、`rules.json`、`analyze.py`、`source.csv`/`source.sqlite` 和 `ok`/`partial` 时的 `audit.json` 等契约产物全部声明且落盘哈希一致（即使同时删去条目并移走磁盘文件亦拦截），并与 `result.json` 的 `case_id`、`status` 和 `files` 哈希表交叉核验。通用 `digest_manifest.py build` 可用 `--profile generic`（及可选 `--require-artifact`）。

## 7. 命令与边界

    python3 /skills/weekly-skill/analyze.py data.csv rules.json /app/work/analysis [--original-input /input/raw.csv]
    python3 /skills/weekly-skill/digest_manifest.py verify /app/work/analysis/run.json

- 退出码 `2` 检查 `missing_material` 或 `failed`；退出码 `0` 仍须核查 `undetermined`、`partial` 与 `ok`。
- **解读护栏**：置信区间针对总体参数而非个体取值范围；绝不把 `p` 值写成因果证明、把未显著写成等效、或把通用 Cohen 量级当领域最小重要差异（MCID）。
- **交付映射**：按工单 `output_contract` 独立决定 `/app/output/result.json` 的状态，禁止把内部诊断 `partial` 直接冒充任务未完成。
