---
name: paper-evidence-slides
description: 从实际论文、科研材料和指定母版或起始稿制作可编辑学术汇报，逐页核对引句、图表、讲稿、字体、渲染与输出契约。用于论文转 PPT 和学术演示改稿。
---

## 从材料到演示

1. **审阅输入与契约**：先读 `/input/case.json`、`task.md`、`output_contract` 和实际附件。列出受众、语言、分钟、页数上下限、固定页、禁改对象、模板与起始稿、交付路径和证据范围。全篇审阅含附录、图例、表头脚注、补充材料。区分作者结果、引用基线、推论和未知。标签不作事实依据。尽早保存部分成果。
2. **环境与检查 (`inspect`)**：运行环境 Python 3.9+，依赖见同目录 `requirements.txt`（`python-pptx`、`PyMuPDF`；若无 PyMuPDF 且系统具备 Poppler `pdfinfo`/`pdftotext`/`pdftoppm`/`pdffonts` 则自动回退，也可用 `--pdf-backend poppler` 指定）。确保 `soffice` 或 `libreoffice` 在 PATH。`--paper` 支持 PDF、非 PDF 文本/表格/文档（`.md`/`.txt`/`.tex`/`.rst`/`.html`/`.csv`/`.tsv`/`.json`/`.docx`）或材料目录，可用 `--extra-source` 追加补充材料。若同时提供独立目标母版和起始稿，传 `--template "$T" --deck "$D"` 检查是否同源。每个案例独用工作和输出目录。
~~~bash
S=/skills/weekly-skill
P=/input/paper.pdf
D=/input/template.pptx
python "$S/paper.py" inspect --paper "$P" --deck "$D"
# 异源母版+起始稿示例：
# python "$S/paper.py" inspect --paper "$P" --deck /input/starting.pptx --template /input/template.pptx
# 补充非 PDF 材料示例：
# python "$S/paper.py" inspect --paper "$P" --extra-source /input/tables.csv --deck "$D"
~~~
3. **阅读盘点产物**：阅读 `/app/work/pages.json`（从 1 起算逻辑页）、`sources.json`（每页对应的真实源文件、原始页码或行号范围）、`inventory.json`（目标母版与布局从 0 起算、占位符 `idx`、已有页形状 `id`/表格/图片、边界；含 `--template` 时附 `origin_check` 同源判定与布局映射建议）及 `contract.json` / `contract_summary.json`。对照 PDF 页面图像检查双栏、上下标和单位。PDF 无文字层时先 OCR 并回查原图，记录转换路径与误差。加密、材料缺失或版式不足须明报，不能擅自用默认模板替代。
4. **编写 `/app/work/plan.json`**：先确定研究问题、关键做法、与基线同条件比较的结果、适用限制，再按时长取舍。每页一个可验证判断，正文短句，数字附对象、条件和单位，图旁标原编号与性质。备注解释如何读图、过渡或追问。保留阴性结果和不确定性。每个判断和数值均给 `page`、`locator`、`quote` 原文连续引句。脚本仅核对引句在指定页存在（错页时给出命中页提示并报错），语义、表头和归属由你复核。

以下是单页接口示意（**仅作接口示意，运行时必须按实际输入重写**，假设示例第 1 页确有该句，模板布局 1 有槽 0、1）：
~~~json
{
  "mode": "new",
  "audience": "组会",
  "seconds": 60,
  "max_slides": 1,
  "slides": [
    {
      "layout": 1,
      "seconds": 45,
      "claim": "研究只纳入成人",
      "fields": {"0": "研究只纳入成人", "1": "纳入条件见方法节"},
      "notes": "讨论结果能否外推至儿童，明确材料没有提供直接证据。",
      "evidence": [{"page": 1, "locator": "Methods", "quote": "Only adults were enrolled."}]
    }
  ]
}
~~~
- **模式说明**：
  - `new`：清除模板样张保留母版；固定页数加 `exact_slides`。
  - `edit`：同源起始稿为 `--deck`，按原序逐页保留未指定对象（文本、图片、表格、页脚、锁定项）并可追加页。`fields` 键为占位符 `idx` 或已有形状 `"#数字id"`，换行分段，勿改页脚和锁定项。
  - `adapt`：异源母版（`--template`）+ 起始稿（`--deck`）跨模板迁移。每页可用 `"source_slide": k` 与 `"carry_over": {"text_map": {...}, "preserve_pictures": true, "preserve_tables": true, "keep_notes": true}` 显式映射并迁移文本、图片、原生表格和备注；未映射的源页实质对象会写入 `uncertainty`，不静默丢弃。
- **插图说明**：可选 `figures` 数组元素支持 PDF 裁切 `{"slot":2,"kind":"示意图","evidence_index":0,"rect_pt":[72,100,480,320]}`（以对应 PDF 页左上角为原点，单位 pt），或非 PDF 独立图片 `{"slot":2,"kind":"实验图","evidence_index":0,"image_path":"fig1.png"}`（可选 `rect_px`），空槽等比放图。若要求可编辑数据图或表，用原始数值建立原生对象再重新导出，不要从曲线猜数。
- **原生表格**。可在 slides 每项加入 tables，例如 `[{"slot":1,"caption":"Table N","rows":[["Group","Value (unit)"],["Control","…"]],"font_pt":18}]`，按矩形二维数组填入表头与单元格。使用空内容占位符，若需替换已有文字，增加 replace_text 并逐字匹配原文，该槽不再写入 fields。表和 fields 不能共用槽，主张可用保留标题。必须对照源表回读最终表格、渲染、行列和单位。
- **逐页核查**。正文、原生表格和备注中的数字均需在本页 evidence 覆盖，用到别页的已知条件时重复给出该来源。涉及阈值决策时，明确列出观察值、界限、带符号的超出量或余量及单位、结论，同时引用阈值出处和实测出处。区分预先确定与已注册，勿添加未记载的研究流程。每一项推导写出算式并标明推导。图表编号和性质须读得清，避免长标题挤压正文。
- **最终核查**。按实际契约将 evidence 整理为所需记录，逐页检查每条原始引句与来源。不要将技术状态当作最终科学验收。保留原始 audit.json 不改写，后处理另记并基于最终产物重新核查。
- **事实边界检查**。构建前同步审阅标题、正文、表格和讲稿。只有原引句明确说明预注册时才能作此陈述。绝对增量与相对增幅须分成两式，前者为差值，后者为差值除以基线再化为百分数，不能将不同量纲直接画等号。讲稿重复另一页推导时补引同一组原始数据，去掉无关数字，确属独立推导时才在该页 quantity_review 写明算式、来源与单位。设计条件、时长和限制若在其他页的备注重现，同样要逐页添加原文依据。不能把无法估计变异写成没有变异。相同请求序列不代表序列内的请求彼此相同。每个项目符号只放一个完整意思，不要插入换行强行折行。检查每一项议题的限制，写明实际未测量或不可得的变量。工具仅筛查部分表达，逐页核对仍由 Agent 完成。
- **标题须能脱离正文独立成立**。严格区分未测与测得零、缺资料与不存在、证据不足与证明无效、不能推断因果与确定没有因果效应。标题精简时必须保留这些限定语。单独检查每页标题、图注、备注与结论的方向和确定程度是否一致。
5. **构建与渲染 (`build`)**：
~~~bash
python "$S/paper.py" build --paper "$P" --deck "$D"
~~~
- **旧产物隔离**：每次 `build` 启动时自动将输出目录中遗留的托管产物（`deck.pptx`、`deck.pdf`、`evidence.json`、`page-*.png`）归档到 `/app/work/archive/<run_id>/`，新产物全部原子写入，避免失败或缩减页数后残留过时预览。
- **核查要点**：检查 `/app/output` 下 `deck.pptx`、`deck.pdf`、`page-01.png`…、`evidence.json`、`audit.json`、`result.json` 草稿。逐张核对 PNG 的裁切、字号、字体替换（查看 `audit.json` 的 `font_audit`）、重叠/纵向溢出/画布越界告警、页脚、图例和留白。超限先精简措辞或换布局，不靠缩小字体。修改计划后重跑。
- **异常与状态分级**：缺输入标 `missing_input`；缺少 LibreOffice 渲染器时保留已验证的 `deck.pptx` 与 `evidence.json`，标 `partial` 并记录 `failure_kind: "renderer_unavailable"`；校验失败标 `failed` 且不留旧产物。
6. **契约校验与最终写回 (`finalize`)**：将结果按实际 `output_contract` 组织到 `/app/work/final_result.json`（或直接基于 `result.json`），执行动态契约校验并原子写回 `/app/output/result.json`（不覆盖原始 `audit.json`）：
~~~bash
python "$S/paper.py" finalize --case /input/case.json --work /app/work --out /app/output --input /app/work/final_result.json --merge-audit
~~~
如确因材料缺失或环境受限仅能交付部分结果，可显式传 `--allow-partial` 诚实标注 `partial` 与缺失项。不能将 `rendered_pending_review` 当作科学正确性认证。预算 900 秒、64 次请求，预留核查和写回时间。更多细节、故障排查与可复用模板见同目录 `USAGE.md`、`SUBMISSION.md` 与 `templates/`。
