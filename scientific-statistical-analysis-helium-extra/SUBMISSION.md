# 好任务
面向带脏数据（缺失哨兵、检出限删失值、嵌入/混合单位、混合 SQLite 存储类型、重复记录、离群值、完全/近似共线性、偏态与异方差）的连续与分类科研测量值，提供可复现、可核验的统计分析与解读，避免伪重复、单位/类型误用、秩亏伪推断与裸 p 值过声明。

# 好作品
通过 `SKILL.md` 指导 Agent 按数据字典配置 `rules.json`，调用仅依赖 `numpy==1.26.4` 与 `scipy==1.13.1` 的确定性 CLI `analyze.py` 与纯标准库校验器 `digest_manifest.py`。支持 `independent`、`paired`、`descriptive`、`correlation`、`regression`（含连续与分类哑变量编码）与 `contingency` 6 类显式设计，覆盖只读 SQLite 词法校验（支持 `"`/`` ` ``/`[]` 引用）、authorizer、自动 `typeof()` 画像与含 `rowid` 的键粒度保护，统一类型安全 `where` 筛选，删失/嵌入/混合单位审计，精确 `Hedges' g` 非中心 t CI、Cliff's δ 95% CI、Cramér's V 非中心 χ² CI、任意样本规模精确 HL 位移反演 CI，参数/非参数分歧与大样本微效应自动护栏，全设计确定性 SVG 图表、完整 Markdown 报告与强制完整性校验的三类 SHA-256 摘要溯源。

# 好效果
以正式最佳基线 `#180308=74.33`（`release-20261224`，commit `341dc5907c48f3a9be0b4747057b10379903ac3d`）为唯一只读基线，真实 CLI 复现并修复了 14 类实质硬伤及 2 项独立复测追加硬伤：大偏移/极小比例完全共线 OLS 伪推断（`x+z=5e8`、`z=1e-9*x`）、OLS 极端尺度崩溃/下溢（`1e160`、`1e-200`）与常量 `y` 假 `R²=1.0`、OLS 缺失/脏值漏标与报告缺系数表、OLS 不支持分类预测变量、相关分析部分跳过仍报 `ok` 与重复行伪重复漏检、列联表硬编码 `issues=[]` 与稀疏解释缺 `p_exact`/OR 口径、2×2 风险差 Wald CI 在稀疏/完全分离下越界或给出 `[1, 1]` 虚假确定性（已改为 Newcombe 1998 Method 10 混合 Wilson score CI）、SQLite 隐式 `rowid` 被误拦与 `[...]` 标识符误杀及无 `base_table` 时跳过 `typeof()`、Welch ANOVA 极端方差比溢出与下溢失真、极值 `[-1e308, 1e308]` 统计/绘图溢出、非 `independent/paired` 缺图表与报告表格缺失、单位正则漏检 `m²/g` 与删失值 `<0.1`、`digest_manifest.py` 允许删去 `result.json` 条目并移走实际文件及删去 `size_bytes`（已升级 schema `1.1` `analyzer_run`/`generic` profile 强制契约与 `result.json.files` 交叉核验）、大样本微效应与参数/非参数反向分歧缺解读提示，以及真实 CSV 尾空行崩溃与 `where` 空白失配。通过全部 17 项旧回归、70 项前轮同口径回归、35 项深度与 6 个真实公共数据集泛化验证及 21 项 RD/manifest 严格负例专项验证（本地合成与公共数据集验证，不冒充平台隐藏案例或官方评分成绩）。
