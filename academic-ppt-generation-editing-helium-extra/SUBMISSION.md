# 好任务

科研汇报（组会、开题、答辩、评审）需要将真实论文（含 booktabs 排版表与矢量图）、`.xlsx`/`.docx`/`.pptx` 实验材料或已有草稿生成、局部编辑或跨模板迁移为可编辑学术 PPT，并保证结论与数字可追溯、原生图表/表格/公式/图片/超链接不丢失、增删重排与局部改稿不误伤未改页，且导出后版面、对比度与视觉层级清晰可靠。

# 好作品

本候选（v4）在 `#180309`（v3，`73.33`）基线之上通过独立复现定位并修复了真正限制复杂场景得分的多项核心能力缺口，仍保持纯文本、零新增二进制依赖的 Python CLI 工具链：

1. **真实材料与数值来源闭环（修复盲区）**：
   - `verify_evidence` 与 `inspect` 原生支持 `.pdf`、`.xlsx`/`.xlsm`、`.docx`、`.pptx` 及 `.csv`/`.tsv`/`.json`/`.md`/`.txt`。
   - `extract-pdf` 新增面向 ACL/NeurIPS/IEEE 常见排版样式的 **booktabs 横线表提取器**，在真实 `N19-1423.pdf` 上由 `0/8`（全是架构图噪声）提升至 **`8/8`** 真实数据表提取；修复正文引用误判为图注的问题，并输出无图注裁剪框建议 `suggested_crop_box_norm` 与 `crop-pdf --auto-trim`。
   - 修复引号/中文标点/破折号/前导小数/上标指数（`10⁻⁵`）/科学计数法符号翻转（`1.2×10^5` vs `1.2×10^-5`）、图表坐标轴标题及 **`GROUP` 组合图形内部对象**的数值核验盲区，同时清理 Excel IEEE-754 浮点噪声。
2. **完整编辑性与局部不变性**：
   - `mode="edit"` 从“等页数原地改稿”升级为支持 **`keep` / `edit` / `add`（`source_slide: null`）/ `delete` / `reorder`**，保留未改页 XML 逐字节不变（兼容原稿本身无备注的保留页）；修复尾段超链接/域段落可能被静默删除的缺陷。
   - 新增原地编辑原生图表 **`edit_charts`**（数据变更时同步更新 XML 缓存与内嵌 `.xlsx`；仅改标题/坐标轴/配色时 `.xlsx` 字节不变）、原地保层级替图 `picture.replace_source` 及显式删对象 `remove_shapes`。
   - 修复 `adapt` 遇到外部 URL 超链接崩溃、占位符 OMML 公式丢失、`asvg:svgBlip` SVG 关系失败、目标标题折行压线、以及未知框键名静默忽略问题；显式记录 `dropped_text_boxes` 与深浅极性变化告警。
3. **学术视觉表达与精准体检**：
   - 新增声明式 **`text_boxes`**（提示卡片、左侧强调条、富文本项目符号）、**`shapes`**（分割线/箭头/徽章）与 **`picture.auto_caption`/`caption_box`**；升级 **`tables`**（booktabs 学术边框、去除默认 `tableStyleId` 干扰、垂直居中与对齐、深浅模板自适应）与 **`charts`**（17 类图表、学术配色、轴标题、`number_format`、默认零基线）。
   - `checks.json` 补齐组合图形递归检测、单元格对比度与字号体检、Z 序背景感知（消除深色卡片白字误报）、分割线穿字/压标题碰撞检测、低分辨率图 DPI 告警、草稿占位符告警与项目符号逐句复读检测；`finalize` 支持 nullable 必填字段、`const`/`oneOf`/`allOf`/`additionalProperties: false` 并阻断未核实 `unmatched_numbers`。

# 好效果

已在独立目录 `[local project]/buct-deep-20261224/ppt/` 完成相对于基线 `release-20261224` 的前后复现对照、真实 `N19-1423.pdf` 全流程与 `.xlsx`/`.docx`/`.pptx` 材料端到端测试、增删重排/图表编辑/跨模板迁移与 LibreOffice 实渲染逐页目检、负向门禁测试及旧版全量回归（详情与未验证项见 `DONE.md`）。本候选未在组织方 Harbor 正式测评平台运行，不包含正式隐藏用例得分。
