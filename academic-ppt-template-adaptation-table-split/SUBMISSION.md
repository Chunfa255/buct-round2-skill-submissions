# 学术 PPT 模板与格式适配（ppt-710fbc72）作品说明

## 一、好任务：解决什么真实科研问题，为什么值得做

科研人员在将论文、实验结果或旧版组会演示稿适配到指定学术模板（如高校答辩模板、期刊会议 16:9 / 4:3 模板）时，核心痛点并不是“生成几页带配色的幻灯片”，而是以下五类频繁导致返工与学术失真的工程失效：

1. **假套模板**：直接新建默认空白演示稿或用整页截图冒充幻灯片，目标模板的 `slideMaster`、`slideLayout`、`theme` 与占位符（`<p:ph>`）继承关系并未真正发生，拿到 PowerPoint / LibreOffice 中无法按母版继续编辑。
2. **溢出版心与可读性崩坏**：论文原文或长要点塞入固定容器后超出边界，或靠强行把字号压到 6–8 pt 勉强塞下，导致投影与印刷不可读。
3. **图表变形与原生图表静默丢失**：位图按容器硬拉伸失真、图号（`Fig. X` / `图 X`）与正文引用错位、损坏/缺失图表导致崩溃或造假；在“旧版 `.pptx` 迁新模板”场景下，起始稿中的**原生 OOXML 图表（`ppt/charts/chart*.xml`）及内嵌 Excel 工作簿（`ppt/embeddings/*.xlsx`）**极易在重建过程中静默丢失且无任何告警。
4. **整册不一致与溯源断裂**：页脚与页码缺失或错位、原演讲者备注被改写覆盖；页面主张、数字与原论文定位（章节/页码/图表）脱离，评审与合作者无法逐页核查事实。
5. **导出黑盒**：`.pptx` 与实际导出 PDF / PNG 渲染结果脱节，字体缺失回退或渲染器不可用时缺乏如实记录，难以复跑复核。

本题将“真实母版/版式/占位符继承 + 原生图表与工作簿无损迁移 + 逐页源证据映射 + 异常显式反馈 + 可核验导出渲染”固化为可复核流程，直击学术汇报进入真实科研工作流的最后一公里。

---

## 二、好作品：Skill 架构、关键流程、输入输出与适用条件

### 1. 作品定位与零依赖核心

本作品提供可被 Agent 直接调用的 `academic-ppt-template-adaptation` Skill（位于提交包根目录 `SKILL.md` 及配套脚本、规范与最小纯文本示例）。核心脚本全部基于 **Python 3.9+ 标准库**（`zipfile`、`xml.etree.ElementTree`、`struct`、`json`、`hashlib`、`re`）实现，**零强制第三方 pip 依赖**；当宿主机安装了可选系统工具（LibreOffice `soffice`、Poppler `pdftoppm`/`pdfinfo`/`pdffonts`、fontconfig `fc-list`）时自动完成真实 PDF/PNG 导出与字体审计，缺失时诚实降级报告而不伪造产物。

### 2. 核心组件（纯文本交付包，共 13 个 UTF-8 文件）

- `SKILL.md`：包含合法 YAML frontmatter（`name`、`description`），明确 Harbor 运行时约定（`/input/case.json`、`/input/task.md`、`/app/work`、`/app/output/result.json`）、原生图表迁移入口、可选后端与字体审计边界、异常处理清单与零伪造红线。
- `scripts/ooxml_common.py`：OOXML 命名空间（含 DrawingML Chart `c`，并严格仅将 `[Content_Types].xml` 的 `ct` 注册为默认命名空间 `""` 以兼容 LibreOffice）、`<p:spPr>/<a:xfrm>` 与 `<p:graphicFrame>/<p:xfrm>` 坐标提取、纯标准库图像头与像素尺寸校验（PNG/JPEG/GIF/BMP/SVG）、中英混排换行估算、字号阶梯决策与等比 `contain` 缩放数学引擎。
- `scripts/inspect_template.py`：解析任意目标 `.pptx` 模板的尺寸、主题配色/字体、`slideMaster -> slideLayout -> placeholder` 层级（沿母版解析继承 `bbox`）与版式角色分类；支持可选 `fc-list` 宿主字体审计；对起始演示稿（starting deck）提取文字、表格、备注、内嵌图片以及**原生 OOXML 图表**（`existing_slides[*].charts`，含 `chart_part`、`bbox`、`chart_types`、`series_count` 及关联 `ppt/embeddings/*.xlsx` 等部件）。
- `scripts/build_academic_deck.py`：
  - 以目标模板 ZIP 为基底构建可编辑 `.pptx`，保留全部 `slideMasters`/`slideLayouts`/`theme`，剔除示例页并绑定真实 `<p:ph>` 占位符。
  - 执行可读字号阶梯（标题下限 `18 pt`、正文下限 `12 pt`、表格下限 `10 pt`）与可选 `--auto-split` 自动续页；位图以 `0%` 比例失真嵌入，坏图/缺图插入可编辑红色告示框并报 `CORRUPTED_OR_MISSING_FIGURE`。
  - **通用原生图表迁移与防静默丢失**：支持 `--starting-deck`（或 `spec["starting_deck"]`）与逐页 `native_chart` / `native_charts` 声明，递归字节级迁移图表 XML、`.rels`、内嵌 `.xlsx` 工作簿及样式/配色等全部传递依赖（遇重名自动无冲突重命名并重写 `.rels`，同步补齐 `[Content_Types].xml` 的 `Default`/`Override`），按原图纵横比居中适配目标画布安全区；若起始稿中存在任何未迁移的原生图表，显式发出 `UNMIGRATED_NATIVE_CHART`（`error`），杜绝静默丢失。
  - 支持可选 `preserve_notes_verbatim: true`（默认 `false`），在要求保留逐字原备注的迁移任务中避免向备注正文追加 `[Slide Claim]`/`[Source Evidence]`（证据仍完整保留于 `evidence_map.json`）。
- `scripts/verify_pptx.py`：独立 OOXML 校验器，逐项检查 ZIP/XML 合法性、逐页 `slide -> slideLayout -> slideMaster -> theme` 引用链、与目标模板的 **SHA-256 母版/版式/主题指纹一致**、文本可编辑性、媒体完整性与纵横比失真率（`<= 1.5%`）、`<p:graphicFrame>` 越界与字号下限、演讲备注、源证据覆盖率，以及**原生图表与内嵌 `.xlsx` 完整性校验**；传入 `--starting-deck` 时自动核对起始稿与产物的原生图表/工作簿数量，若发生丢失直接判 `fail`（非零退出码）。
- `scripts/render_preview.py`：诚实渲染器，调用 `soffice --headless --norestore --convert-to pdf`（隔离临时 `UserInstallation`）+ `pdfinfo` + `pdffonts` + `pdftoppm -png -r 150` 生成真实 PDF 与逐页 PNG 并校对页数与字体；缺少 LibreOffice 时如实返回 `render_status: "unavailable"` 并给出复现命令，绝不伪造文件；可选 `--allow-quicklook`（macOS 单缩略图，默认关闭）显式标为 `partial_thumbnail_only`。
- `scripts/run_pipeline.py`：一键串联 `inspect -> build -> verify -> render`，支持 `--starting-deck`（未传时自动读取 `spec["starting_deck"]`），输出 `pipeline_summary.json`。
- `references/layout_and_typography_rules.md` 与 `references/output_contract_schema.json`：学术排版规则与 `deck_spec.json` / `result.json` 契约参考。
- `examples/`：最小纯文本输入、调用命令与示意输出（明确标注非正式案例结果）。

### 3. 调用流程

1. 检查目标模板（若为旧稿迁移，同步检查起始 `.pptx` 发现文字/表格/图片/原生图表）：
   ```bash
   python3 scripts/inspect_template.py --pptx <target_template.pptx> --out /app/work/template_profile.json
   python3 scripts/inspect_template.py --pptx <starting_deck.pptx> --out /app/work/starting_profile.json --extract-deck-dir /app/work/starting_extract
   ```
2. 基于实际阅读的源材料编写 `deck_spec.json`（旧稿含原生图表时设置 `starting_deck`、逐页 `native_chart` 与可选 `preserve_notes_verbatim: true`）。
3. 一键构建、校验并渲染：
   ```bash
   python3 scripts/run_pipeline.py \
     --template <target_template.pptx> \
     --spec /app/work/deck_spec.json \
     --assets-dir <figures_or_extract_dir> \
     --starting-deck <starting_deck.pptx> \
     --out-dir /app/work/build_v1 \
     --pptx-name presentation.pptx
   ```
4. 依据 `build_report.json`、`verify_report.json` 与 `render_report.json`（及逐页 PNG）修正溢出、版式回退、图表缺失或字体回退影响，将真实输入局限写入 `uncertainty`，交付至 `/app/output/`。

### 4. 适用条件、字体与可选后端边界

- **适用**：任何符合 ECMA-376 OOXML 标准的 `.pptx` 目标模板与科研论文转汇报 / 旧稿跨比例（如 4:3 → 16:9）无损迁移任务。
- **可选后端边界**：
  - 核心建构与 OOXML 校验**不依赖** LibreOffice、Poppler 或 fontconfig；
  - 真实多页 PDF/PNG 导出依赖 `soffice` + `pdftoppm`/`pdfinfo`/`pdffonts`，缺工具时诚实标 `unavailable` 或 `pdf_only`；
  - 宿主字体审计依赖 `fc-list`，缺 `fc-list` 时诚实标 `font_audit.checked = false`；即使宿主机 OS 字体目录缺少 `Liberation Sans`（`fc-list` 报 `FONT_FALLBACK_RISK`），LibreOffice 自身可能内置该字体，应以 `pdffonts` 实测 PDF 嵌入字体和逐页 PNG 视觉回读为准。
- **已知边界（诚实披露）**：
  - 不替代对源论文 PDF/数据的事实阅读；源图缺失时诚实插入红色可编辑缺失框并报 `error`，不造假图。
  - 按 `layout_role` 自动选版式时优先选首个匹配角色，若模板同类版式存在更优占位符配置（如 `Comparison` 含 2 个内容占位符而 `Two Content` 仅 1 个），需在 `deck_spec.json` 中使用 `layout_name` 显式指定。
  - 页码当前为静态文本（`i / N`），非 `<a:fld type="slidenum">` 动态字段。
  - `FIGURE_REF_MISMATCH` 基于正则抽取图号，未做否定语境语义解析（如“不以图 3 冒充图 4”可能产生提示性告警）。

---

## 三、好效果：实测验证与演进对照（本地合成集，非官方评分）

> 说明：官方 3 个固定科研案例及“基础 Agent vs 加载 Skill Agent”对照由 Harbor 平台统一评测，本提交**不猜测或编造任何官方分数**。以下均为本地真实构造模板与三组独立合成任务（`A-migrate` / `B-reflow` / `C-render`）的端到端实跑与真实 LibreOffice + Poppler + fontconfig 导出核验结果（所有二进制测试产物与日志均留在本地验证目录，未放入本纯文本提交包）。

### 1. 基础模板与异常拦截套件（2 套模板 + 负例 + 伪造模板拦截）

| 测试场景 | 目标模板 | 生成页数 | Build / Verify | 核验事实 |
|---|---|---:|---|---|
| **正例 A（富版式 16:9）** | `template_buct_16x9.pptx`（5 版式） | 6 | `ok` / `pass` | 清理示例页，6 页全链条继承且母版/版式/主题 SHA-256 100% 匹配；2 张 PNG 比例失真 `0.0%`；46 部件 `xmllint` 0 错。 |
| **正例 B（稀疏 4:3 迁移）** | `template_journal_4x3.pptx`（3 版式） | 6 | `partial_with_warnings` / `pass` | 显式报出 `MISSING_LAYOUT_FALLBACK` 与 `MISSING_PLACEHOLDER_FALLBACK`，安全版心内排布无越界；42 部件 `xmllint` 0 错。 |
| **多故障负例 & `--auto-split`** | `template_journal_4x3.pptx` | 4 → 5 | `partial_with_errors` / `pass_with_warnings` | 捕获超长文本溢出 `TEXT_OVERFLOW`（死守 `12.0 pt` 下限，`--auto-split` 后清零）、损坏/缺失 PNG 触发 `CORRUPTED_OR_MISSING_FIGURE` 红色告警框、图号错位 `FIGURE_REF_MISMATCH`、缺源证据 `MISSING_SOURCE_EVIDENCE`。 |
| **错误模板冒充拦截** | 用 4:3 模板校验 16:9 产物 | 6 | `verify: fail` | 立即检出母版/版式/主题 SHA-256 不一致并返回非零退出码。 |

### 2. 三组合成任务全链条渲染与原生图表通用修复实测（LibreOffice 26.2.7.3 + Poppler 26.12.0 + fontconfig 2.18.4）

| 测试场景 | 原未修复版本表现 | 通用修复版（本提交）实测 | 真实导出渲染与结构核验 |
|---|---|---|---|
| **A-migrate（4:3 含原生柱状图与内嵌 xlsx 迁至 16:9）** | 原生输出 **0 图表、0 工作簿且 0 告警**（静默丢失）；旧特例后处理脚本因 `[Content_Types].xml` 命名空间冲突导致 LibreOffice 拒绝加载（`Error: source file could not be loaded`） | `run_pipeline.py --starting-deck` 原生退出码 `0`，`verify=pass`（`charts=1`, `workbooks=1`），`render=ok` | `ppt/charts/chart1.xml`、`chart1.xml.rels`、`Microsoft_Excel_Sheet1.xlsx` 三部件 **SHA-256 与源逐字节一致**；工作簿单元格全部可读回；5 页演讲备注逐字一致（5/5）；`xmllint` 58 部件 0 错；实测导出 5 页 PDF + 5 张 PNG，视觉回读第 4 页原生柱状图（A/B 双系列、500/1000 Hz、图例）居中清晰无遮挡。 |
| **A-migrate 反向防静默丢失测试** | 省略图表声明时仍 `build=ok`、`verify=pass`（退出码 `0`） | 触发 `UNMIGRATED_NATIVE_CHART`（`error`），`verify=fail`（2 errors），CLI 退出码 **`1`** | 证明原生图表或工作簿静默丢失在构建与校验两阶段均被拦截。 |
| **B-reflow（4:3 中文双语组会、双栏对比、7×4 表 2）** | 无真实渲染验证 | `build=partial_with_warnings`（2 警），`verify=pass`，`render=ok` | `xmllint` 56 部件 0 错；实测导出 5 页 PDF + 5 张 PNG，视觉回读封面双语题名、双栏无重叠、表 2 六行带符号偏差与有效 n 均清晰完整（第 3 页页脚末尾存在轻微两行折行）。 |
| **C-render（16:9 图 3 保真、图 4 缺失、缺失主题字体 `AbsentLabFont978`）** | 无 `fc-list` 跳过字体审计、无真实渲染验证 | `build=partial_with_errors`（1 错 2 警），`verify=pass`，`render=ok` | `fc-list` 原生检出 `FONT_FALLBACK_RISK: AbsentLabFont978`；`pdffonts` 记录实际回退字体；`xmllint` 52 部件 0 错；实测导出 4 页 PDF + 4 张 PNG，视觉回读第 3 页图 3 坐标轴与 `Mean (n=3)` 图例完整无裁切，第 4 页显式呈现 `[MISSING FIGURE: 图 4]` 未以图 3 冒充。 |

## 2026-12-27 最小维护
保持已发布的 72.33 基线，不引入大范围版式策略变更。修复 POTX 输出主部件类型、模板样例页替换后的残留自定义放映/分节引用，以及 presentation.xml 中仅出现在扩展属性值中的命名空间声明。用既有 F1 复杂模板复现此前渲染崩溃，修复后 4 页 PPTX、PDF 和 PNG 实际渲染成功；独立核验主内容类型、过期引用移除、mc:Ignorable 声明和模板 XML 原样保留。普通原生图表、自动表格续页和中文原生图表三个回归通过。深浅母版配色等既有局限未在本次最小修订中全面处理；上述测试非正式得分。
