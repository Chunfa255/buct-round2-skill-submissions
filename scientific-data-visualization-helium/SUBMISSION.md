# 作品提交说明（challenge-9562cc8d：科研数据可视化 — v2 候选版）

## 1. 好任务

科研数据可视化真正的难点不是“生成一张图”，而是确保图件满足**科学口径正确、元素可追溯、期刊可读与跨环境真实导出**四重标准。基于前一轮审计与合成验收暴露的典型高风险缺口，本版本重点攻坚四类真实科研痛点：

1. **分层比例与分母加权失真**：若仅按 SQL 查询结果行计数 `n=1` 或对各层百分比做简单平均，会触发辛普森悖论/样本量失真；必须保留真实分母 `n` 并按 `SUM(events)/SUM(n)` 计算分母加权 `Pooled`。
2. **明确契约下的单位混用与域违规**：当数据表含合法多单位（如 `mg/L` 与 `µg/L`）、非检出标记（`ND`）及明确不允许负值的指标（`allow_negative: false`）时，仅靠通用绘图管线会导致均值算错几个数量级且自检仍“形式通过”。
3. **紧凑期刊栏宽下的长标签越界**：在 `85 × 60 mm` 单栏画布上展示多语言（中/英/法）长类别名、含负值及接近/并列分组误差线时，常规竖直旋转柱图必然越界压字。
4. **真实发表级多格式导出**：期刊投稿要求同时交付可编辑 SVG、矢量 PDF 与 >=300 DPI PNG，且不能将 SVG 改后缀冒充。

---

## 2. 好作品

### 2.1 零第三方 Python 依赖 + 用户级渲染库自动协同

提交包 `skill-v2/` 全部为 UTF-8 纯文本文件，核心引擎 `scripts/viz_pipeline.py` 仍保持 **Python 3.9+ 标准库零依赖**，同时扩展自动探测逻辑（扫描 `PATH`、`$SCI_DEPS_BIN`、`~/.local/sci-deps/env/bin`、`~/.local/bin` 中的 `rsvg-convert` / `cairosvg` / `inkscape`）：

- `SKILL.md`：完整定义 Harbor 运行契约（`/input/case.json`、`task.md`、`/app/work`、`/app/output/result.json`）、四项原生能力调用规范与独立回读核验步骤。
- `scripts/chart_rules.json`：机器可读的图型选型规则、SI 物理量纲单位换算表（质量浓度、摩尔浓度、质量、体积、时间、长度、压强、电压、百分比）、Okabe-Ito 色盲友好 + 非颜色冗余编码（实心/空心形状、实线/虚线、纹理填充）与期刊预设。
- `scripts/viz_pipeline.py`：原生支持四项核心升级：
  1. **分母加权比例模式（`--numerator` / `--denominator` / `--pooled-mode`）**：按 `rate_scale × SUM(numerator) / SUM(denominator)` 计算每层与分母加权 `Pooled`，柱上与图例显式保留真实分母 `n` 与 `events/n`，检查层配对并记录未采用的简单平均参照值。
  2. **明确契约驱动的单位换算与逐行审计（`audit_table.csv` + `audit_rows`）**：仅当 CLI 或 `case.json` 明确声明 `canonical_unit` / `allowed_units` / `allow_negative` / `duplicate_policy` 时执行 SI 换算、负值排除（不截断为 0）、重复行排除（保留首行）与 `ND`/`BDL` 非检出排除（`zero_filled=false, imputed=false`），绝不静默猜测。
  3. **长标签自动横向点区间布局（`--orientation auto`）**：基于 CJK/拉丁字符宽度估算，在紧凑期刊栏宽遇长标签时自动切换横向布局与双行智能折行；含负值或紧凑多组误差线时采用横向错位点区间图（实心圆+实线 vs 空心方块+虚线），灰度打印与并列均值均清晰可辨。
  4. **真实导出与独立回读核验（`verify`）**：调用 `rsvg-convert` 生成真实矢量 PDF 1.7（嵌入字体、文本可检索）与 300 DPI PNG（注入标准 `pHYs` DPI 块）；`verify` 独立重读原始 CSV/SQLite、独立重算换算/排除/分母加权、仅凭 SVG 渲染刻度几何重建坐标轴、核查文本画布边界与 PNG/PDF 魔数及物理尺寸。
- `examples/minimal_demo/`：最小纯文本可复现示例（非正式测试案例）。

### 2.2 适用条件与边界

- **适用**：CSV 与只读 SQLite 科研数据的常见分组比较、分层比例加权汇总、多单位审计清洗、分布、趋势、双变量相关出图及独立回读复核。
- **边界**：严格禁止编造显著性星号、缺失单位或未声明的领域规则；若环境无任何矢量/位图转换器，SVG 仍完整产出并如实标记 `missing_export_backend` 与 `status: "partial"`。

---

## 3. 好效果

正式 3 个隐藏测试案例及基础 Agent 对照分由 Harbor 平台统一评测，本说明**不编造任何平台分数**。在本地仅用 `Python 3.9.6` 标准库与用户级 `~/.local/sci-deps/env/bin/rsvg-convert`（无 `matplotlib`/`numpy`/`pandas`）环境下，直接调用**原生 `skill-v2/scripts/viz_pipeline.py`（零定制适配脚本）** 对 DSH 暴露问题的 3 组独立合成用例与原有 3 组合集完成全量实跑与独立脚本（不 import Skill 代码）核验：

| 测试集 | 用例 | v1 原生结论 | v2 原生实跑（无适配） | 独立核验结论 |
|---|---|---|---|---|
| DSH 合成 | V1 SQLite（分层比例与加权 pooled） | 不满足（缺 pooled、n=1） | `status=ok`，产出 4 层 + 分母加权 Pooled（A `83.333%` `10/12 n=12`、B `89.109%` `90/101 n=101`） | **9/9 通过**（最大误差 `0.0004 pt`，DB SHA 不变） |
| DSH 合成 | V2 CSV（单位换算 + 负值/ND/重复审计） | 不满足（均值 5504.5 / 6.0、保留 -2） | `status=ok`，逐行 `audit_table.csv`（8 行：纳入 4、排除 4），A/B 均值均 `10.0`（`n=2`） | **13/13 通过**（最大误差 `0.0003 pt`，无填零/无泄露） |
| DSH 合成 | V3 期刊导出（85×60 mm 六长标签、负值、SVG/PNG/PDF） | 部分满足（长标签越界、缺 PNG/PDF） | `status=ok`，自动横向点区间图 + 双行折行 + 实心圆/实线 vs 空心方块/虚线 + 真实矢量 PDF & 300 DPI PNG | **11/11 通过**（点误差 `0.00052 pt`，PNG `85.01×60.03 mm @ 300 DPI`，PDF 1 页 `85.0×60.0 mm` 嵌入字体且中/法/`µmol` 可检索） |
| 原合成回归 | V1 CSV / V2 SQLite / V3 异常压力 | 通过（V3 缺 PNG/PDF） | 全部 `verify=True`（误差 `<= 0.001 pt`）；V3 仍诚实拦截 13 项异常（含缺单位/模糊误差线/禁显著性/`log10` 回退）并实导 PNG/PDF | **全部通过** |

三组 DSH 原生输出均通过 `repro_plot.py` 逐比特复现校验（`SVG SHA-256` 完全一致）。


## 最终小修（2026-12-27）

以正式历史最佳 #180310（78 分）的公开版本为唯一基线。旧版实跑证明：非正的 x 值触发线性回退后仍保留 “log10 x-axis” 标题与 [log10] 标签，旧 verify 错误放行；直方图非正 x 分箱边界在请求对数轴时会崩溃。现保留所有有效数据并明确标注线性回退，两根数值轴独立检查；显式 case x_scale/y_scale、DPI 与格式在未指定 CLI 对应参数时生效。正值对照的 log10 x 轴与实际 450 DPI PNG 通过回读；显式 CLI linear/300 DPI 正确覆盖 case。历史 T1–T9 的所有 render/verify 退出码、篡改拒绝结果和 SVG 逐比特重现结果一致，未新增回归。新测试均为本地合成输入，不是官方隐题，正式分数尚未知。
