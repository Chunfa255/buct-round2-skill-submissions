# SVG 辅助脚本

脚本接受代理从案例整理出的内部计划。需要 Python 3.9+，PNG 读回用 Pillow，导出优先 Inkscape，缺少时尝试 CairoSVG。命令在工作目录运行，第二个参数必须是新目录。输入资源位于计划所在目录内。此例只示范语法，具体交付字段以当前案例为准。

```json
{
  "reference":"给定参考图的版本和来源",
  "styles":{"label":{"font-family":"DejaVu Sans","font-size":"16","fill":"#173952"}},
  "assets":{"unit":{"file":"unit.svg","source":"所给原件及版本"}},
  "figures":[{
    "source":"source.svg","name":"figure.svg","preview":"figure.png","width":1200,
    "orientation":"left-to-right","locked":["scale"],
    "slots":{"step-1":"unit","step-2":"unit"},
    "expected_assets":["unit","unit"],"roles":{"caption":"label"}
  }],
  "registry":"style.json","mapping":"map.json",
  "required":["case_id","figures","style","map"],
  "result":{"case_id":"示例ID","figures":["figure.svg","figure.png"],"style":"style.json","map":"map.json"}
}
```

- 在副本上通过现有 id 或新分配的稳定 id 定位。slots 的键为已有空 g 组 ID，transform 决定放置位置。如需替换，先单独存原图和原子树，核实允许替换的确切范围，再腾出指定组。不要动组外内容。expected_assets 须独立抄自案例所需数量，多次出现就重复列出。无须替换的原生对象不强行拆除，如需列入成品映射，在工作区补录已有实例。默认脚本仅统计所填槽位，不推断科学节点。
- 矢量母版使用自带 xmlns 的无 ID、非空 SVG g 片段，局部坐标以放置原点为基准，颜色及线宽写为展示属性。许可位图时素材可为 PNG，另加 box 数组，依次为局部 x、y、宽、高。嵌入保留原 PNG 字节。不要把绝对路径或临时路径当作复用来源。复用时保留同一资源目录，移除计划中的 styles 和 assets，指定上次 --reuse 配置；逐文件校验内容哈希。
- roles 指向可变的文本或形状叶节点，值为样式键。支持 fill、stroke、stroke-width、stroke-linejoin、stroke-linecap、font-family、font-weight、font-size、font-style。字号和线宽为正数字符串，可用 px、pt 或用户坐标单位。不修改 path、transform、坐标或文本。locked 保护指定子树。全部不改时 roles 和 slots 为空对象，expected_assets 为空列表，原 SVG 逐字节复制。省略 preview 可跳过 PNG。仅支持简单 SVG，不处理外链、CSS、脚本、注释、use 等复杂结构，先选择适当的原生工具，无损保留源稿。
- run1/output 含图、registry、mapping 和 result.json。registry 记录来源、样式、素材和哈希，mapping 保存每个槽位的图名、阶段、素材键、哈希和放置变换。run1/audit.json 保存输入输出哈希、角色、改动前后属性、去掉声明编辑后的结构哈希、渲染记录。方向由计划声明，几何一致性针对实际传给脚本的工作副本，不能证明上游准备无误。
- result 是根据实际合同填好的对象，脚本核对 case_id、计划列出的必填键和可识别的 output_contract.required 字符串列表，不自动解释任意嵌套合同。输出名限单层文件。最终按实际合同比对类型、嵌套内容、引用和路径，必要时转换后再交付。只在全批成功时生成目标目录。

## 跨图核对与独立复用

另存 ledger.json。先依据原稿和任务逐行登记，再写操作计划，禁止从待验证计划反向复制清单。figures 以预期输出 SVG 名为键，每行记录 source、工作副本的 source_sha256、orientation、slots、roles、locked、preview，与上例同义。无预览时双方均省略 preview。registry 和 mapping 为两个交付文件名。refs 仅登记实际结果中需要逐值核对的字段，含嵌套引用时写出该字段完整预期值。以下为局部示例，哈希须以工作副本真实 SHA-256 替换。

```json
{
  "figures":{"figure.svg":{"source":"source.svg","source_sha256":"<SHA-256>","orientation":"left-to-right","slots":{"step-1":"unit","step-2":"unit"},"roles":{"caption":"label"},"locked":["scale"],"preview":"figure.png"}},
  "registry":"style.json","mapping":"map.json",
  "refs":{"figures":["figure.svg","figure.png"],"style":"style.json","map":"map.json"}
}
```

命令加 --ledger ledger.json。增补或替换时按本次交付范围另编清单。若允许把素材随配置交付，在首次计划顶层设置 "portable": true，输出配置将内含素材原始字节及哈希，配合 --reuse 可在没有原素材目录时重用。此选项仅用于运行输出。若格式、大小或授权不允许，保持外部文件模式并一并核实资源路径。清单检查无法识别原始登记错误，也不会自行推断路径语义。

## 整套交付与嵌套结果

整套中有上次生成且未改动的同名图时，保留上次 output 目录和配置。把上次 SVG 原件复制到本次工作区，不重新序列化。该图计划内 roles、slots 为空对象，expected_assets 为空数组。在本次 ledger 顶层增加如下字段。示例的 L 有两个阶段，M 是无映射的锁定图。列全所有未编辑图。新增及替换的图不列入 carry，按实际要求重新填写 slots、roles 和数量。

```json
{"carry":{"L.svg":{"station1":"plate","station2":"disk"},"M.svg":{}}}
```

```sh
python3 /skills/weekly-skill/scripts/unify.py plan.json run2 --case /input/case.json --ledger ledger.json --reuse run1/output/style.json --previous-map run1/output/map.json
```

上轮映射与旧图须同目录。脚本核对阶段、素材哈希、变换、图元和整图字节。只交新增或替换图且不含未编辑图时省略 carry 与 --previous-map，仍可使用 --reuse。无上轮映射时另行逐图核对已有图元与素材，汇总全套映射。只要缺图、映射不全或存在重复，就不宣告交付成功。

有旧图却漏传继承材料时，脚本检查上次配置同目录、与计划同名的映射文件。若其中包含保留图，必须提供继承参数。若没有上次映射且旧图经核实本来没有应映射对象，可在 ledger 的 unmapped 数组明确登记其文件名。全新任务遇到与既有嵌套图元相似的锁定组也需确认。不能将本应继承的图标声明为无映射。若 case.stages 为图名到阶段键值表，核对输出中每个阶段及其素材。其他命名或结构须按实际案例独立核实。

支持仅含 required 字符串列表的简单合同，及明确声明标准 $schema URI 的 Draft-07、2019-09、2020-12 合同。后者依赖 jsonschema 4.18+ 与 referencing，离线执行。未知版本、无法判定的结构或缺少依赖会停止自动处理。此时改用等效工具按原合同核查，不能降低要求或宣称自动校验成功。模式本身不能证明路径存在或像素正确，须实际回读。
