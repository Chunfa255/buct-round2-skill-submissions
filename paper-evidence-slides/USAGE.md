# 使用、依赖与可复用说明 (`USAGE.md`)

本文档面向调用本 Skill 的 Agent 与复用者，提供依赖安装、完整 CLI 接口、异常分类与排查方法。

## 1. 运行依赖与环境要求

| 组件 | 角色 | 版本/安装方式 | 缺失时行为 |
|---|---|---|---|
| Python | 运行环境 | Python 3.9+ | 必需 |
| `python-pptx` | 读取母版/起始稿、生成与回环校验 `.pptx` | `pip install -r requirements.txt`（参考 `1.0.2`） | 必需 |
| `Pillow` | 图片处理、独立插图及 Poppler 裁切 | 随 `python-pptx` 自动安装 | 必需 |
| `PyMuPDF` (`fitz`) | PDF 文本提取、图表裁切、PDF->PNG 预览、逐页字体检查 | `pip install -r requirements.txt`（参考 `1.24.14`） | 自动回退至 Poppler |
| Poppler (`pdfinfo`, `pdftotext`, `pdftoppm`, `pdffonts`) | 无 PyMuPDF 时的系统级 PDF 后备工具 | 系统包管理器安装（如 `apt install poppler-utils` / `brew install poppler`） | 若仅缺 `pdftotext`/`pdffonts`，`render` 仍可用 `pdfinfo`+`pdftoppm` 出图，并在 `uncertainty` 诚实记录跳过的检查项 |
| LibreOffice (`soffice` / `libreoffice`) | 将 `deck.pptx` 无头渲染为 `deck.pdf` | 系统安装并加入 `PATH` | `build` 保留已生成的 `deck.pptx` 与 `evidence.json`，标注 `status: "partial"` 与 `failure_kind: "renderer_unavailable"` |

> 安装原则：优先复用运行环境中已安装的兼容版本；仅在缺失且环境允许联网/有本地 wheel 时执行 `python -m pip install -r requirements.txt`。

## 2. 命令参考

### 2.1 `inspect`：盘点材料、模板与契约
```bash
python paper.py inspect \
  --paper /input/paper.pdf \
  --deck /input/template.pptx \
  --case /input/case.json \
  --work /app/work \
  --out /app/output
```
可选参数：
- `--template /input/target_template.pptx`：当 `--deck` 是起始稿而 `--template` 是独立目标母版时同时盘点，并在 `work/inventory.json` 输出 `origin_check`（同源/异源判定与布局映射建议）。
- `--extra-source /input/supplement.csv`：可多次传入，将补充 PDF 或非 PDF 材料（`.md`/`.txt`/`.tex`/`.rst`/`.html`/`.csv`/`.tsv`/`.json`/`.docx` 或目录）按顺序追加索引。
- `--pdf-backend {auto,pymupdf,poppler}`：控制 PDF 解析后端（默认 `auto`，也可通过环境变量 `PAPER_PDF_BACKEND` 设置）。

产出文件（写入 `--work`）：
- `pages.json`：按 1 起算逻辑页排列的纯文本数组。
- `sources.json`：每个逻辑页对应的源文件、类型、原始页码或起止行号、`rect_pt` 页面尺寸。
- `inventory.json`：目标模板所有母版/布局/占位符、起始稿全部已有页形状（含 `shape_type`、`table_shape`、`is_picture`）与可选 `origin_check`。
- `contract.json` 与 `contract_summary.json`：原始 `output_contract` 及归一化必填字段/文件清单骨架。

### 2.2 `build`：根据 `work/plan.json` 装配并渲染
```bash
python paper.py build \
  --paper /input/paper.pdf \
  --deck /input/template.pptx \
  --case /input/case.json \
  --work /app/work \
  --out /app/output
```
关键保障机制：
- **旧产物隔离**：每次 `build` 启动时自动把 `--out` 中已有的 `deck.pptx`、`deck.pdf`、`evidence.json`、`page-*.png` 移入 `work/archive/<run_id>/`，并在 `audit.json["archived_previous"]` 中记录。任何失败重跑或页数缩减都不会留下旧版成果。
- **原子写入**：`deck.pptx`、`deck.pdf`、`page-*.png`、`evidence.json`、`audit.json`、`result.json` 均通过同目录临时文件 + `os.replace` 写入。
- **字体审计**：提取 PPTX 主题字体与显式 run 字体，对比渲染后 PDF 嵌入字体，区分度量兼容替换（如 `Calibri -> Carlito`、`Arial -> LiberationSans`）与非兼容字体缺失告警。
- **版面几何检查**：检查字符面积密度、折行后纵向高度溢出、画布越界（文本框/图片/表格/组合）及内容形状重叠。

### 2.3 `finalize`：动态契约校验与最终写回
```bash
python paper.py finalize \
  --case /input/case.json \
  --work /app/work \
  --out /app/output \
  --input /app/work/final_result.json \
  --merge-audit
```
行为说明：
- 动态识别 `output_contract` 形态：JSON Schema (`type`/`required`/`properties`/`items`/`enum`/`minItems`/`minLength`/`minimum`/`maximum`/`anyOf`/`oneOf`/`additionalProperties`)、Harbor 契约 (`required_fields`/`required_files`/`fields`/`schema`)、扁平字段类型映射、字段列表或空契约 `{}`。
- 校验 `case_id` 一致性，校验 `artifacts`、`required_files` 及所有路径型字段对应的磁盘文件真实存在且非空。
- 将详细校验报告写入 `work/contract_check.json`；校验通过时原子写回 `out/result.json`，绝不覆盖 `out/audit.json`。
- 校验未通过时默认拒绝写回并以非零退出码报错；若确需诚实交付部分结果，可显式传 `--allow-partial` 将状态置为 `partial` 并在 `uncertainty` 中记录契约缺口后写回。

## 3. 异常状态与排查清单

| `status` | `failure_kind` | 常见原因 | 处置方式 |
|---|---|---|---|
| `missing_input` | `missing_input` | `--paper`/`--deck`/`--template`/`--extra-source` 路径不存在 | 核对实际输入路径，明确报告缺失材料，不自行伪造 |
| `failed` | `validation_error` | 加密 PDF、无文字层 PDF、引句错页/无原文、页数或时长超限、备注复读、占槽冲突、`plan.json` 字段缺失 | 按 `audit.json["uncertainty"]` 提示修正（错页会提示命中页码；无文字层先 OCR 并记录误差） |
| `partial` | `renderer_unavailable` | 未找到 `soffice`/`libreoffice` | `deck.pptx` 与 `evidence.json` 已保留，补齐 LibreOffice PATH 后重跑，或诚实说明受限交付 |
| `partial` | 无（但 `uncertainty` 非空） | 字体非兼容替换、密度/纵向溢出/画布越界/重叠告警、`adapt` 未映射对象、`output_contract` 待 `finalize`、Poppler 缺 `pdftotext`/`pdffonts` | 逐项核查 PNG 与 `audit.json`，精简正文/调布局/补齐契约后重跑 |
| `rendered_pending_review` | 无 | 技术校验与渲染通过且 `uncertainty` 为空 | 仍须人工或 Agent 逐页查看 `page-XX.png` 核验科学准确性与视觉效果，不可视同科学正确性认证 |

## 4. 可复用纯文本资源

同目录 `templates/` 提供可直接复用的纯文本资源：
- `templates/plan_template.json`：`new` / `edit` / `adapt` 三种模式的最小字段示意（标明为示例，运行时须按真实材料重写）。
- `templates/evidence_map_template.md`：页级主张—证据—图表—备注映射表模板。
- `templates/review_checklist.md`：交付前视觉、科学证据与输出契约自查表。
