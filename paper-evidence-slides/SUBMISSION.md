# 作品提交说明：论文转学术 PPT（`paper-evidence-slides`）

> 本提交包仅包含纯 UTF-8 文本文件（Skill 指令、Python 执行脚本、依赖清单、使用文档与可复用文本模板），不含任何二进制文件、示例 PDF/PPTX 或凭据。GitHub 公开链接将在仓库公开后由维护者单独填写 `GITHUB_URL.txt`（此处不虚构链接，亦不虚构评测分数）。

## 一、好任务：解决什么真实科研问题，为什么值得做

在日常组会、答辩与学术会议汇报中，研究者经常需要在严格的时间、页数与会议/单位母版约束下，把一篇连续叙述的论文或科研材料改写为“一页一个核心判断、图数可回溯、备注能指导讲解、打开即可编辑放映”的学术 PPT。

通用 Agent 或一键生成工具在这一环节上最常见的失败不是“做不出幻灯片”，而是交付**无法进入真实科研流程的不可靠产物**：
1. **主线断裂与段落搬运**：按论文章节顺序机械截段，丢失“研究问题—关键方法—同条件基线对比—适用限制”的讲解逻辑；
2. **证据错位与数值漂移**：图表编号张冠李戴、把示意图当实验结果、把相邻列指标或他文基线误作本文结论、引用错页甚至编造原句；
3. **版式崩坏与模板破坏**：覆盖母版页脚/占位符、长句溢出文本框、字体跨机静默替换导致排版错位，或仅导出位图而丧失可编辑性；
4. **工程交付不可复核**：重跑失败时残留旧版预览图、无渲染器时直接丢失可编辑 PPTX、最终 `result.json` 与题目动态 `output_contract` 字段或路径不一致。

将“语义规划（由调用 Agent 读论文完成）”与“确定性证据校验、模板约束装配、渲染审计及契约写回（由 Skill 工具链完成）”分离，能够把科研演示制作从易错的一次性生成变为可追溯、可复跑、可独立复核的工程流程。

## 二、好作品：Skill 架构、关键流程、输入输出与适用条件

### 1. 文件组成（纯文本、无二进制）
- `SKILL.md`：Agent 主操作规程与最小接口示意。
- `paper.py`：核心命令行入口，提供 `inspect`、`build`、`finalize` 三个子命令。
- `sources.py`：多源材料加载与渲染后备层（PyMuPDF 主路径 + Poppler `pdfinfo`/`pdftotext`/`pdftoppm`/`pdffonts` 后备 + 非 PDF 材料 `.md`/`.txt`/`.tex`/`.rst`/`.html`/`.csv`/`.tsv`/`.json`/`.docx` 及目录适配 + 独立图片插图）。
- `deck_adapt.py`：同源/异源母版与起始稿判定、跨模板迁移（`adapt` 模式保留文本映射、图片、原生表格与备注，并诚实记录未映射对象）、主题/显式字体替换审计、文本密度/纵向溢出/画布越界/重叠检测。
- `contract.py`：动态 `output_contract` 解析与递归校验（支持 JSON Schema、Harbor `required_fields`/`required_files`、扁平类型映射、字段列表与空契约），校验相对路径与磁盘真实文件存在性，原子写回 `result.json` 且不覆盖 `audit.json`。
- `requirements.txt`：Python 依赖与系统可选后备工具说明。
- `USAGE.md`：完整依赖安装、命令参数、异常分类与排查手册。
- `templates/`：可复用的纯文本页级计划模板（`plan_template.json`）、证据映射表模板（`evidence_map_template.md`）与视觉/科学自查清单（`review_checklist.md`）。

### 2. 三段式核心流程
1. **`inspect`（盘点输入）**：读取论文/非 PDF 材料、目标母版（及可选起始稿）和 `case.json`，生成 `pages.json`、`sources.json`、`inventory.json`（含 `origin_check` 与布局映射建议）、`contract.json` 与 `contract_summary.json`。
2. **Agent 编写 `plan.json` 并运行 `build`（装配与审计）**：
   - 自动将输出目录中遗留的旧产物（`deck.pptx`、`deck.pdf`、`evidence.json`、`page-*.png`）归档至 `work/archive/<run_id>/`，隔离失败运行与过时预览；
   - 严格校对页数上下限/固定页数、总时长、页内核心主张、备注不复读页面、每页引句精确匹配指定页原文（错页时给出命中页提示并中止）；
   - 按 `new`（新稿）、`edit`（同源改稿保留未指定对象与历史备注记录）、`adapt`（异源母版+起始稿显式迁移）生成可编辑 `deck.pptx`，执行重新打开回环验证后导出 `evidence.json`；
   - 调用 LibreOffice 渲染 `deck.pdf` 并生成 `page-XX.png` 预览，执行缺字槽检测、请求字体与 PDF 实渲染字体对比（区分 `Calibri -> Carlito` 等度量兼容替换与非兼容缺失字体告警）以及非阻塞 `output_contract` 预检。
3. **`finalize`（契约校验与最终写回）**：按实际 `output_contract` 对最终结果执行字段/类型/枚举/文件存在性校验，通过后原子写回 `out/result.json`（保留 `out/audit.json` 原始审计记录）；若确因材料或环境限制只能部分交付，可通过 `--allow-partial` 显式标 `partial` 并记录缺口。

### 3. 输入、输出与适用条件
- **输入**：`--paper`（PDF、非 PDF 文本/表格/docx 或材料目录）、可选 `--extra-source`、`--deck`（目标母版或起始稿）、可选 `--template`（异源目标母版）、`--case`（`case.json`）。
- **输出**：`/app/output` 下可编辑 `deck.pptx`、`evidence.json`、渲染件 `deck.pdf` 与 `page-XX.png`、完整审计日志 `audit.json` 及通过契约校验的最终 `result.json`。
- **适用条件与边界**：
  - 适用：有文本层 PDF 或非 PDF 科研材料、可编辑 `.pptx` 母版/起始稿、需严格证据溯源与版式合规的学术汇报任务。
  - 限制：脚本不替代 Agent 做科学语义判断与图表读数；纯扫描无文字层 PDF 需先 OCR 并回查原图；加密 PDF、缺材料或模板占位符不足会明确报错而非静默降级；`rendered_pending_review` 仅表示技术装配与渲染完成，需结合 PNG 视觉复核确认最终版面。

## 三、好效果：可验证工程增益与本地回归情况

- **平台评测说明**：正式 3 个固定案例与基础 Agent 白板对照由评测平台在统一条件下自动运行和计分，本提交不预制正式案例答案，也不虚构对比分数。
- **相对基础 Agent 与原始最小脚本的可验证能力增益**：
  1. **确定性证据防错**：在写盘前强制校验引句在声明页存在、阻止备注复读正文、约束页数与总时长，把常见“错页引用、张冠李戴、超时超页”在构建阶段直接拦截；
  2. **模板保真与改稿/跨稿安全**：`edit` 模式原位保留未指定文本框、图片、页脚与样式并记录修改前后 diff；`adapt` 模式显式识别异源模板尺寸/版式差异、迁移图片与原生表格并诚实报告未映射对象；
  3. **故障隔离与部分成果保留**：失败重跑不污染旧产物；缺少 LibreOffice 渲染器时自动降级为 `partial` 并保留已通过回环校验的 `deck.pptx` 与 `evidence.json`；缺少 PyMuPDF 时可通过 Poppler 完成渲染与裁切后备；
  4. **输出契约闭环**：通过 `contract_summary.json` 与 `finalize` 自动校验动态 `output_contract` 字段和磁盘文件引用，避免交付缺字段或断链的 `result.json`。
- **真实公开样例本地回归**：已使用公开论文 *Attention Is All You Need*（arXiv:1706.03762）与 `python-pptx` 默认母版完成端到端真实回归，覆盖正常构建、同源 `edit` 对象保留、异源 `adapt` 跨模板迁移、非 PDF 材料（Markdown/CSV/DOCX/独立图片）、Poppler 后备渲染与裁切、引句错页拦截、页数与时长超限拦截、缺渲染器降级与旧产物隔离、缺失字体替换告警、纵向溢出与画布越界告警、以及多形态 `output_contract` 动态校验与写回。详细命令与实测记录见本地工程验证报告。


## 最终定向补丁（2026-12-27）
契约检查跟随显式路径类型与嵌套数组的 items schema，覆盖不带扩展名的文件路径、空路径和相对路径约束，补上 v5 的假通过。保持论文生成、证据检查及渲染算法不变。
本地验证：补丁先用六个独立路径正反例，后用真实 finalize CLI 复现并拦截旧版误收无后缀缺失路径。冻结 A/B/C 使用已有已验证计划重新执行 inspect、build、finalize，全部结构检查通过，10 个重新渲染页面与 v5 像素一致，原生表格与备注不变；C 复用扫描转录并保持 partial，不是新一轮三题盲测。
