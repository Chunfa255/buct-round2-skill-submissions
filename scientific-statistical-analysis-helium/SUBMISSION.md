# 好任务
面向带脏数据（缺失哨兵、混合单位、混合 SQLite 存储类型、重复记录、异常值）的连续与分类科研测量值，提供可复现、可核验的统计分析与解读。核心目标是避免伪重复、类型/单位误用与裸 p 值过声明，并把统计显著性、效应量精度与实际工程意义分开。

# 好作品
通过 `SKILL.md` 指导 Agent 按数据字典构建 `rules.json`，调用仅依赖 `numpy`/`scipy` 的确定性 CLI `analyze.py` 与纯标准库校验器 `digest_manifest.py`。支持独立组、配对（宽表/长表）、相关性、OLS 回归与列联表分析，覆盖只读 SQLite 词法校验/authorizer/`typeof()` 画像/粒度防扇出、统一类型安全 `where` 筛选、嵌入与混合单位检测、精确 `Hedges' g` 及非中心 t 95% CI、Games-Howell 与 Mann-Whitney/Kruskal-Wallis/Dunn/Wilcoxon 非参数交叉核验、自动 1.5×IQR 异常值敏感性对照、Holm/Bonferroni/BH-FDR 多重校正、自适应 SVG 分布图以及三类 SHA-256 摘要溯源。

# 好效果
本地复现并修复了上一版（`stat-candidate-v2`）的 10 项实质缺陷（CSV/SQLite 脏值 `where` 崩溃与 `TEXT > REAL` 陷阱、`1e160` 溢出崩溃与 `1e-300` 误判零方差、宽表未配对条件审计错误、配对 `audit.json` 缺离群标记、SQL 词法误杀字符串字面量、配对 `sql_query` 绕过粒度校验、SQLite `typeof()` 与嵌入/混合单位审计缺失、CSV/SQLite `!=` 空值口径不一致、`digest_manifest.py` 接受布尔 `size_bytes` 与忽略 `status` 失配、SVG 14 字符截断标签），并补齐了面向真实异方差/偏态/多变量科研数据的非参数检验、效应量区间、异常值敏感性对照、相关性、HC3/HC1 回归与列联表精确/置换检验能力。所有修复与统计量均通过独立 CLI 执行、SciPy/NumPy 参考复算与原有 17 项回归测试核验（合成与本地验证，不冒充平台隐藏案例或官方榜单成绩）。
