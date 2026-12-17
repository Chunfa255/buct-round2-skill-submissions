---
name: weekly-skill
description: Generate, locally edit, or cross-template adapt academic PPTX decks with supplied slide masters, verbatim page-level evidence binding, speaker notes, slide-by-slide XML/media diffs, layout/font/time checks, rendered PDF/PNG previews, and dynamic output_contract finalization.
---

在 `/app/work` 工作，最终成果写到 `/app/output`。先读 `/input/case.json`、`task.md` 及全部输入材料，记录 `case_id`、`output_contract` 全部原字段与类型/嵌套要求、受众、时长、页序、页数限制、语言、修改范围、保留项与禁改项。缺材料写 `missing_material`，无法核实写 `uncertainty`，运行报错写 `failed`，不得按标签或印象补造数字或结论。确认 Python 3.9+ 与 `requirements.txt` 依赖，渲染需 `soffice`/`libreoffice`。以下 `S=/skills/weekly-skill`。

### 1. 检查模板、原稿与 PDF 素材

1. 检查 PPTX 母版、版式、槽位、表格与原图：
   ```bash
   python "$S/deck.py" inspect <模板或原稿.pptx> --out /app/work/inspect.json
   ```
   （兼容简写：`python "$S/deck.py" <输入.pptx>`）
   记录所有母版的版式序号（0 起）或版式名、页尺寸、文本槽 `p编号`/`s编号`、原表格及原图信息，切勿重建母版或修改页脚/日期/页码占位符。
   - 零页模板直接用 `mode="create"`。
   - **模板含样例页**时：先核对任务授权与页数要求；若可直接逐页套改用 `mode="edit"`；若确认需要清空样例页并保留母版/版式，在 `mode="create"` 的计划中显式写 `"drop_sample_slides": true`（脚本会通过 OOXML 安全移除样例页并在结果中记录 `dropped_sample_slides`）。
   - **跨模板迁移/适配**（同时有原稿 `source_deck` 与目标模板 `deck`）用 `mode="adapt"`，保留目标模板母版与版式，并默认保留原表格（`preserve_tables: true`）和原图原始字节（`preserve_pictures: true`）。

2. 提取 PDF 文本、图表标题与原图（不伪造曲线或占位图）：
   ```bash
   python "$S/deck.py" extract-pdf <paper.pdf> /app/work/pdf_extract --render-pages
   ```
   - 若 PDF 损坏/0 页，脚本输出 `status="failed"` 并记录错误，不得静默忽略。
   - 若 `manifest.json` 标记 `scanned_pages`（无文本层的扫描页），必须逐页核对渲染图或 OCR 后转录为带页码的 UTF-8 文本，并注明人工复核与不确定性。
   - 对 PDF 中的矢量原图（如 LaTeX 架构图/折线图），用高分辨率裁剪命令保留真实原图及 SHA-256 溯源记录：
     ```bash
     python "$S/deck.py" crop-pdf <paper.pdf> <页码> <x0,y0,x1,y1> /app/work/fig1.png --dpi 200
     ```

### 2. 规划页面与编写 `plan.json`

在 `/app/work` 编写 `plan.json`（所有文件路径相对 `plan.json` 所在目录，参照 `$S/examples/` 中的纯文本最小示例，**示例仅用于说明接口，不得冒充正式结果**）：
- 规划研究问题、方法、结果、限制与过渡；每页一个明确可见主张（`claim`），与受众、时长（`minutes`）和页数（`count`）匹配。
- `sources` 支持 UTF-8 文本或 PDF（PDF 须写 1 起整数 `page`）；`quote` 须可逐字核验（自动兼容 PDF 连字如 `ﬁ` 与换行断词），`locator` 精确到章节/图表/页码。
- 逐项核对数字、单位、分母、显著性与因果边界；开启 `--strict-numbers`（或 `"strict_numbers": true`）可将未出现在引文中的数字升级为硬拦截。
- **局部编辑（`mode="edit"`）**：按顺序列全全部页面；未改页去掉 `slots`/`notes`/`picture`/`cells`/`reason`，写 `"keep": true`，脚本将严格校验未改页 XML、备注及图片 SHA-256 零变动。改动页仅写目标槽位，`cells` 用 `[形状键, 零基行, 零基列, 文字]` 局部改表，原表其余单元格及未改图片原样保留。
- **插图（`picture`）**：支持空图片占位符（`slot`）、已有图片原位替换（`slot`）、空内容占位符（`slot`）或显式坐标框（`box: [left_in, top_in, width_in, height_in]`），强制保持原始宽高比，且必须包含非空 `caption` 并在当页可见文字中出现。
- **跨模板适配（`mode="adapt"`）**：指定 `deck`（目标模板）、`source_deck`（原稿）、每页 `layout`（序号或版式名）与 `source_slide`（1 起原页号）；可用 `preserved_table_box` / `preserved_picture_box` 精确定位迁入的原表/原图避免遮挡，必要时用 `cells` 局部修改迁入表格。

### 3. 执行构建、渲染与自动检查

```bash
python "$S/deck.py" build /app/work/plan.json /app/work/v1 --case /input/case.json
```
（兼容简写：`python "$S/deck.py" /app/work/plan.json /app/work/v1 --case /input/case.json`）

- 每次运行必须使用**空输出目录**（如 `v1`、`v2`），保留历史版本便于对比与回退。
- 构建自动产出：`deck.pptx`、`diff.json`（逐页哈希、槽位/表格/图片/备注差异与 unified diff）、`evidence.json`、`checks.json`（母版完整性、时长与讲稿节奏、越界/遮挡/溢出/密度/小字号、数字核对）、`fonts.json`（PPTX 声明字体与 PDF 渲染字体对比、度量兼容替换与替换字符 `` 扫描）、`deck.pdf`、`page-*.png`、`result.json`。
- 可随时独立比对任意两版 PPTX 或重跑检查：
  ```bash
  python "$S/deck.py" diff /app/work/v1/deck.pptx /app/work/v2/deck.pptx --out /app/work/v1_vs_v2.json
  python "$S/deck.py" check /app/work/v2/deck.pptx --plan /app/work/plan.json --pdf /app/work/v2/deck.pdf --case /input/case.json
  ```

### 4. 逐页视觉复核与动态 `output_contract` 定稿（`finalize`）

- 逐页打开 `page-*.png` 和 `deck.pdf`，核对页数、标题主张、图注、裁切、遮挡、表格清晰度、页脚、字体及备注讲稿；查看 `diff.json` 确认未改页零改动、`checks.json` 与 `fonts.json` 无未处理硬伤。必要时缩句/调位后输出新版本目录重跑。
- 若环境缺少 `soffice` 或导出失败，脚本会优雅降级为 `status="partial"` 并保留有效 `deck.pptx` 及原因说明，不得声称渲染已通过。
- 构建默认输出 `status="partial"`。核对无误后，将需要补充的 `output_contract` 字段写入 JSON（如 `/app/work/contract_values.json`），把最终选定版本完整复制到 `/app/output`，再运行 `finalize` 校验真实磁盘文件与动态 `output_contract`：
  ```bash
  python "$S/deck.py" finalize /app/output \
    --case /input/case.json \
    --values /app/work/contract_values.json \
    --status ok \
    --reviewed-pages 1,2,3 \
    --review-note "Verified all PNGs, PDF page count, speaker notes, citations, and untouched slides."
  ```
- `finalize` 会实查磁盘上的 `deck.pptx`、`deck.pdf`、全部 `page-*.png`、`diff.json`、`evidence.json`、`checks.json` 以及 `output_contract` 全部必填字段与嵌套类型；任何门禁未通过将拒绝标记 `ok`（保持 `partial`、写入 `blockers` 并返回退出码 `2`）。仅在全部真实核验通过后才据实更新状态。

## 原生对象、局部改稿与交付复核

- edit 只改文本或单元格时省略 notes，已有备注和引用页脚会原样保留。若原备注为空，按任务补充讲稿。已有讲稿与新正文冲突时必须报告或按授权显式更新。
- adapt 默认迁移原生表格 XML、合并与格式，按目标框等比例分配各行和列。仅在合并起始格改值。普通内嵌单个 XLSX 的原生图表及简单自选图形自动复制。需要定位时，页内 native_boxes 按原形状键指定英寸坐标，例如 {"s3":[1,2,8,4]}。普通文本请通过 slots 明确安排，目标主题会影响显示。
- 新增 picture 默认保留全部原图。只替换某张时用 picture.replace_source 指定原图键，另给目标 box 或空 slot、file 与可见 caption。不要为了加图关闭 preserve_pictures。原图以未经裁剪的普通位图为限。
- 遇到不支持的组合图、SmartArt、OLE、动画、外链或复杂图表依赖，停止跨模板迁移，报告原页与对象。若允许可在原稿上 edit。不要转成图片来冒充可编辑对象。
- build 与 finalize 使用同一 --case。完整复制构建目录，保留原始审计 JSON、计划、PPTX、PDF 和逐页 PNG。finalize --status ok 必须列全 --reviewed-pages 并填写 --review-note。只用 --values 补契约元数据，不能重写审计字段。fields 的 required 列表表示对象必填属性，数组 items 和 enum 递归检查。检查报告、构建摘要、PDF/PNG 像素关联或嵌套字段异常时，恢复正确版本或重新构建。人工复核不可豁免文件完整性。
