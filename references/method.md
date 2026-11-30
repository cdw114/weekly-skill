# 方法：布局优先的 PDF 解析

目标：把 PDF 页面上的 glyph 流还原为**有结构、有顺序、可定位**的文档对象。所有判断只用几何 + 字体 + 文本特征，不依赖训练模型，保证可复现。

页面宽高和 `bbox = [x0, y0, x1, y1]` 使用未应用 PDF 页面旋转的坐标，以左上为原点，单位为 pt。页面记录保留原始 `rotation`。在按原始旋转显示的页面上绘制证据框时，用 PyMuPDF 的 `page.rotation_matrix` 转换。OCR 使用原始显示方向渲染，识别框转换回统一坐标系。纯文本 OCR 使用 `bbox: null`。

---

## 1. 行提取（`extract_lines`）
- `page.get_text("dict")` → block → line → span。每个 span 有 `text, size, font, flags, bbox`。
- 同一行内相邻 span 若字号比 < 0.80 且基线上移 ≥ 15% → 上标；下移 → 下标；映射到 Unicode（`⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾`、`₀-₉` 等），否则保留 `_{}`/`^{}`。
- `font` 含 `Symbol`/`CMMI` 且字符为私用区/非法码点 → 通过码点表映射（α β γ … Σ ∑ ∈ ≠）。
- 字体/字号采用"最长文本 span"的属性作为行属性：`size, bold, italic, font`。
- `Line` 字段：`text, bbox, size, font, bold, italic, page, block_no, meta`；属性 `x0,y0,x1,y1,cx,cy,width`。

## 2. 页面文字层判定与 OCR
- 无原生文字时尝试整页 OCR。若页面文字较少且大幅图像内部缺少原生文字，只识别图像区域，合并可选页眉、页脚和新识别出的正文。对疑似扫描页，OCR 未取得更多内容时保留已有文字并列出未完整读取的页。
- 自动模式按 rapidocr → paddleocr → tesseract CLI → `ocr-tool` CLI 逐页回退。引擎报错、超时、无文字或返回低置信文字都会触发下一次尝试。全部候选都低置信时保留质量最高的结果和实际来源。
- 每个 OCR 行带 `meta.ocr_conf ∈ [0,1]`；`< OCR_LOW_CONF (0.80)` → `meta.uncertain=True`，块的 `flags` 加 `uncertain`。
- 无几何信息的结果按返回顺序排版，输出坐标留空，整页块标 `uncertain`。每次 OCR 用独立进程，超时受剩余预算约束。预算保留版面分析和产物写出时间，尚未处理的页写入 `not_done`。

## 3. 正文字号（`body_font_size`）
所有行字号的加权众数（按字符数加权，排除页眉页脚区）。用于计算 `size_ratio = size / body_size`。

## 4. 页眉页脚（`detect_header_footer`）
- 对每页 `cy < 0.12H` 与 `cy > 0.88H` 的行：`normalize_running(text)` = 小写、数字→`#`、去空白。
- 同一归一文本出现在 ≥ 2 页（或 ≥ 50% 页）→ `top_texts / bottom_texts`；`page_number_line`：纯数字/罗马数字/`n / m` 在底部或侧边。
- `running_kind(line)`：
  - `FOOTNOTE_RE` 匹配且字号 < 9.5 → 永不判页眉（`*Corresponding author`、`†`、`1 footnote`）
  - 字母数 < 3 的行（纯数字、符号）→ 不按重复文本判定，只按 `page_number_line`
  - 顶部 10% 且在 `top_texts` → `header`；底部 10% 且在 `bottom_texts` → `footer`；页码 → `page_number`
- `top_limit / bottom_limit` 只取自已分类 running lines 的边界。

## 5. 栏检测与阅读顺序
### 5.1 原生块聚类（`_native_blocks`）
按 `block_no` 把行分组（OCR 行 `block_no=-1` 各自成组），用于 `same_paragraph` 的"同块"判断。

### 5.2 带与栏（`_column_regions`）
输入：去掉 running lines 与表格内行、并暂去掉"脚注样行"（`y0 > 0.80H` 且 `size < 0.92·body`）的行。
1. 按基线把行聚成"行组"（y 重叠 ≥ 50%）。
2. **全宽组**：组内行的 x 覆盖 `[min_x0, max_x1]` 且左右两侧没有别的行（左右 ≥ 0.5 cm 空白）→ 作为带分隔符；单独成带，`cut=None`。
3. 其余相邻行组合成一个带；对每个带调 `_line_column_cut`：
   - 0.5 pt 竖条覆盖率 `cover[k]`；`cover ≤ 2` 的连续空带为候选 gutter。
   - 候选宽 ≥ 12 pt，且 `x1 ≤ gutter_left` 的行数 ≥ max(2, ⌈0.25·n⌉)，`x0 ≥ gutter_right` 同样 → 取最宽者为 `cut_x`。
   - 不满足 → 单栏 `cut=None`。
   - 常规栏缝没有命中且正文行数不少于 24 时，再试宽度 ≥ 3 pt 的窄栏缝；两侧各需至少 30% 正文行支持，避免把单栏词间空隙当栏缝。
4. 返回 `bands = [(y0, y1, lines, cut_x)]`，`ncols = max(2 if any cut else 1, …)`。

### 5.3 带内排序（`_order_band_lines`）
- 有 `cut`：左栏（`cx < cut`）按 `(y0, x0)`，然后右栏。跨越 `cut` 的行（图注、通栏句）归左栏但保持 y 序。
- 无 `cut`：全部 `(y0, x0)`。

### 5.4 后处理
- `_promote_labels`：粗体短标签（ABSTRACT / Keywords: / 摘要）若比其正文首行低 ≤ 6 pt 且同 x 起点 → 提到正文前。
- `_merge_same_baseline`：同基线（dy ≤ 2.5）、x 相邻（≤ 60 pt）、字号接近（< 2）、非"两段都粗" → 合并为一行（`Article history: Received …`）。`merged_fragments` 记在 meta。
- 脚注样行按最后一个双栏带的 `cut` 归到各栏末尾。

### 5.5 分类（`classify_line`，按阅读顺序）
顺序：running → reference（在 refs 区或 `[n]`/`n.` 开头）→ footnote（`FOOTNOTE_RE` 且小字）→ caption（`Fig./Figure/Table/图/表` + 编号）→ heading：
- `SECTION_RE` 命中（`1.`/`1.1`/`III.`/`A.`/`一、第1章`）且 < 120 字，且（粗或 `r ≥ 1.05`），且**非纯数字**
- `r ≥ 1.15` 且 < 90 字，非纯数字
- `r ≥ 1.35` 且在顶部 25%，非纯数字 → `title`
- `r ≤ 0.80`：底部 55% 或含 corresponding/e-mail 或数字/符号开头 → `footnote`；否则 `small_text`
- 列表标记（`- • · – —`、`1.`、`a)`、`(i)`）→ `list`
- 具有数学特征且独立排版，或同时有行尾公式编号的短行归为 `equation`。含数学符号的完整语句保留在相应正文块。
- 其余 `body`；段首粗体 run-in（`**Limitations.** text`）保留在段落内。

### 5.6 建块
- `body` 行：与前行 `same_paragraph`（行距 ≤ 0.6·行高、左对齐或居中对齐、字号接近、上一行不以句末标点结尾或 x 变化小）且同原生块或同带 → 合并为 `paragraph`。
- `caption`：后续小字行（≤ 0.95 body，间距 < 3）并入。
- `merge_adjacent`：同类块按类型允许的垂直间隙合并（heading gap=0 且并排不合并）。
- 给每个块 `order = k`（构造顺序）。

### 5.7 首页 front matter（`label_front_matter`，仅第 1 页）
- 在摘要或正文之前挑选首页正文区域的大字号水平文本。排除旋转侧栏、页眉和文献编号，合并位置和字号相近的换行标题。
- 其后按位置：`AFFIL_RE`（University/Institute/大学/研究所…）或 ≤ 25 词含 `*†‡`/小写 → `affiliation`；≤ 20 词、不以句号结尾、含逗号/and/标记 → `authors`；`ABSTRACT_LABEL_RE` → `abstract_label`，之后的正常字号段落 → `abstract`；`KEYWORDS_RE` → `keywords`；遇到章节标题停止。
- 摘要标签独立判定，支持同行及多段正文。保留标签证据位置，汇总正文时去掉标签。

### 5.8 最终顺序（`_final_order`）
top running blocks → 各带：按 `order` 排序的文本块（双栏：左后右）→ 表格插到其所在栏中位于其下方第一个文本块之前 → bottom running blocks。

## 6. 表格（`extract_tables`）
- `page.find_tables()`；每个表 `t.rows[i].cells` 给出每格 bbox，相同 bbox 合并 → `colspan/rowspan`。
- 与任一 running line 面积重叠 > 30% 的行剔除（`rows_dropped_margin`）。
- `detect_header_rows(grid)`：从首行起，若该行所有非空格在下方行中作为子串出现，或字号/粗体与下方不同，或首行全空 → 计为表头；最多 3 行。
- `table_to_markdown`：多级表头展平为 `H1 / H2`；合并单元格用 `colspan` 重复填充并标注。
- 同栏题注关联 `caption_block`。线条候选需通过网格密度和图形重叠检查。漏表时在题注上下搜索稳定的行组和列边界。遇到有横线分隔的双层表头，可按词坐标恢复组标题、指标列和空单元格。相邻页列数兼容、编号或续表标记提供证据时写入相互引用。

## 7. 图与图注（`find_figure_region`）
从同栏题注附近的图像和矢量绘图区识别 `figure_region`。区域内原生图例和刻度单独标为 `figure_text`。没有足够区域证据时仍保留图注及其坐标。

## 8. 文档级
- `stitch_cross_page`：第 N 页最后一段（不以句末结尾）与第 N+1 页首段（小写/逗号开头、同宽）合并，第二块 `meta.continued_from`。
- `build_section_tree`：按标题层级（`1.` level 1，`1.1` level 2，…）建树；`p{page}-b{nn}` id。
- `extract_doc_metadata`：title / authors / affiliations / abstract / keywords（`Keywords:`/`Index Terms`/`关键词`）/ doi / reference_count。

## 9. 问答（`answer_questions`）
- 检索正文块和带表头、单元格坐标的表格行。中文按字，英文和模型名按词，`BERT_LARGE` 与 `BERT LARGE` 可匹配。问题指明单个表号且已提取该表时，优先检索对应表格行。
- 打分：TF-IDF（块内 tf，文档 df）+ **bigram 短语命中 ×2**。
- 句级选择：top-3 块内按句切分，`命中词占比 + 0.3·bigram + 数字问题含数字句 +0.15 − 长度惩罚` → `answer`；记录 `answer_block`。
- 保存选中句子或表格行所属的真实块。较强的结果仍是 `candidate`。弱匹配、缺坐标和低置信 OCR 结果标 `uncertain`。无命中保留 `not_found`，由 Agent 依据原页确认数值、单位、表头和适用条件后更新结论。

## 10. 复杂度
耗时取决于行数、表格复杂度和 OCR 模型启动时间。用 `status.elapsed_s` 记录实际运行时间。

## 11. 复杂论文的定向复核

只读取题目相关页面、章节和裁图，逐篇完成；不把整份解析结果或重复日志塞入上下文。

- **论证与公式**：把每一步的输入、推导或假设、得到的结论及适用条件分别绑定原句。明确区分计算结果、推论、猜想和本文未解决的问题。编号公式的低置信重组保留裁图与原片段，核对分数、幂、根号、求和范围及脚注不等号。规范化编号不表示公式内容已恢复；逐式确认后标 `status: verified`。
- **多面板图**：对所选图逐个列出面板位置、方法、输入数据或日期、分辨率或平滑核、色标及可支持的观察。先确认比较条件一致，再比较稳定特征与方法依赖特征。裁图不足以判断亮度或细节时，扩大到带完整坐标及色标的原图；没有做定量测量就不报告测量精度。
- **实验和临床统计**：逐个终点记录分析人群、分母、事件数、比例、效应量名称、区间及随访时间。给药分配与实际用药分开；不能把相邻句里的其他药物配给对照组。不同人群、不同终点和不同效应量分开列，表格换行不能合并为一个结果。
- **提取质量与回答质量**：答案经过原页复核，不等于章节、公式或表格已完整修复。修改结构化结果后运行收尾，检查文档正文、目录和表格导出。保留提取缺陷及修正记录；未完成或未确认的内容留为 partial。

题目指定公式或图表编号时，可在 case 中加入 `required_equations`、`required_figures`、`required_tables`（编号字符串数组）；问题中明确写出的公式范围也会检查。不要为通过检查而删掉题目要求或复核条目。仅 `valid: true` 不能证明所有题已完成。

收尾将修订结果同步到文档 JSON、Markdown、分页文本和表格导出，首次文档保留为 `initial-document.*`。生成的文件与修订结构都有摘要；后续检查会发现改动未重新收尾。原页、裁图与源块证据不随文字转写而改写。

## 12. 定稿一致性
verified 公式以 latex 为准回写 text，source_text 保留原始提取；Markdown 用数学块渲染。数值核对项以原文短引或实际检查过的裁图为来源。程序会检查已声明数值与短引的数字、指数是否一致，但不能自动证明语义、单位或分母的人群相同，必须回看相邻段落及跨页续句。报告应复用确认后的 statement。
