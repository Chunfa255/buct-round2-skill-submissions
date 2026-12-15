# 聚合表清洗工具 0.2

Python 3.9+ 标准库，无需安装或联网。在本目录运行，示例为自行构造的长度记录。

    python3 clean.py --input example/table.csv --rules example/rules.json --out demo

示例预期为 6 行输入，清洗表 3 行，值依次为 1.2、空、0。另有等价重复、越界、未知单位各一行。示例的未知单位产生一项未决，未提供契约时不填 status。不要覆盖旧目录。传入 --case case.json 可保留案例标识和原始契约，需由 Agent 继续完成最终映射。退出 0 表示已写出并自检，包括部分结果。失败退出 2，读标准错误，检查规则、权限和编码，未完整写出的目录不可交付。

## 配置

以 example/rules.json 为模板。--input 可重复，同结构文件依次堆叠，首行为唯一列名，须和 fields 完全对应。默认 UTF-8 兼容 BOM，.tsv 用制表符，否则逗号。顶层 encoding、delimiter 可显式覆盖。source 写依据。keys 是非空业务键列名数组，不应漏掉时间、分层或指标等粒度字段。工具不推断主键。按文本导入输出 CSV，避免电子表格自动转型或执行公式。

每列 type 选 id、text、date、datetime、number。默认 trim 去首尾空白，可设 false。按顺序识别空串与 missing 字符串到原因的映射，执行 map 精确替换，再可选 casefold。required 为 true 时缺失转复核。日期按 format 使用 Python strptime，给完整年月日，含时区的 datetime 转 UTC，无时区不猜时区。数值接受十进制和科学计数，decimal_comma 只用于明确的小数逗号。精确常量推荐 JSON 字符串。数值限 256 字符、十进制指数绝对值不超过 1000。

number 可用 by 指定已规范化的指标列，metrics 按指标覆盖规则。单位换算须配独立文本列 unit_field、目标 target 和 units 原单位到正乘数的字典。目标值等于原值乘系数，在目标单位按包含端点的 min、max 判断。缺失测量不换算单位。不支持偏移换算、自动猜测千分位或概率去重。单元格按首个阻断问题计数，范围外候选值见 actions。全部数据驻留内存，适合中小表。

## 复核

clean.csv 保留合法键且无阻断问题的记录，允许可选字段留空。相同规范键仅在值、问题及问题字段原文一致时取首条，其余标 duplicate。键冲突整组隔离。review.csv 包含所有未进入清洗表的行，包括重复行。audit.jsonl 每条对应输入文件快照及记录末行号，含原文、候选值、动作、问题和去向。report.json 分别按全部输入与保留行统计，分母为各自行数，空表比率为 null。missing 是语义缺失，blank 包含因无效被置空的候选值。changed 按字符串变化计。run.json 保存版本、校验和和复跑参数。在输出目录运行 replay 数组所列命令，在新 repeat 目录对比清洗表、旁表、审计和报告。固定输入顺序，无随机步骤。维护规则时同步更新字段依据与合成回归。

## 运行与交付判定

退出 0 对应 execution_succeeded=true。has_unresolved 仅反映当前规则下的清洗未决项。report.json 和 result.json 的 unresolved 记录来源及原因。空输入表、冲突键、未知指标或单位默认待核实。已按规则隔离的非法格式、无效键、越界等仍保留审计。数字字段或单个指标的 invalid_units 可列出字典或工单明确判为无效或可最终排除的单位字符串，按规范化后精确匹配，不得与换算表或目标重叠。仅要求隔离或换算证据不足时保持待核实，不要配置为无效。report.json 与 result.json 的 unit_decisions 逐条记录单位隔离动作 action、是否待补证 unresolved、依据 basis 与规则来源 source。未决列表按重复组代表记录计数。若具体工单还要求追查被隔离行，Agent 必须在最终交付中补记未决事项。

可选 --case 读取 output_contract.properties.status.enum、output_contract.status.enum 或 output_contract.status 数组。仅当能唯一匹配对应语义时沿用枚举原文。特殊枚举可按工单在规则顶层写 status_values，例如 {"complete":"accepted","partial":"hold"}，所选值必须在契约枚举内。无枚举、语义不清或自由文本约定由 Agent 按 SKILL.md 判读，脚本省略 status。即使有枚举，脚本也无法验收其他案例要求，交付前须再核对。运行失败退出 2，标准错误记录原因。
