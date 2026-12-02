# 运行与验收

便携运行只需携带本 Skill 目录。安装 [依赖](../requirements.txt)，扫描件按 [README](../README.md) 准备适用的 OCR 引擎。下列命令从 Skill 根目录执行，`RUN` 代表操作者指定的独立路径。平台仍可使用 [默认入口](../SKILL.md)。

## 本地自检

从 Skill 根目录执行以下命令之一，给每次自检指定一个尚不存在的目录，且该目录位于 Skill 目录之外。

```bash
python3 -B scripts/check_sample.py "/path/to/run"
```

```powershell
python -B scripts/check_sample.py "D:\path\to\run"
```

自检用 PyMuPDF 生成一页合成 PDF，调用正常入口并运行 `--validate-result`。断言结果完成一页解析，合成句有页码和坐标，逐页文本与文档导出存在。运行目录内的 `commands.json` 保存解析与校验的命令参数、执行目录和退出码，`01-parse.log`、`02-validate.log` 与 `sample-check.log` 保存对应输出。查看 `sample-check.exit` 获取自检退出码，0 表示该合成样本通过。

## 中断恢复

每篇材料使用独立运行目录，存放 PDF 或其路径、case、题目、`work/`、`output/` 和交接记录。用 [case 示例](../examples/case.example.json) 创建输入时，按题目更新 PDF、问答和契约字段。真实运行的命令示例：

```bash
python3 -B scripts/run_case.py --case "$RUN/case.json" --task "$RUN/task.md" --pdf "$RUN/paper.pdf" --work "$RUN/work" --out "$RUN/output"
```

恢复前读取运行目录的交接和 `output/result.json`。如果已有可复核结果，继续查看 `uncertainty`、证据块、逐页文本与原 PDF，保留已核对的修改。如果只留有启动占位或没有结果，用相同输入和参数重新解析。需要从头解析且已有人工修订时，保留原运行目录，在新目录运行。修改后按题目记录证据和 `changes`，再定稿。

## 本次交付

复核后的定稿与只读校验使用同一份 case 和输出路径。直接解析而未使用 case 时，省略 `--case`。

```bash
for mode in finalize validate-result; do
  exit_code=0
  python3 -B scripts/run_case.py --case "$RUN/case.json" --out "$RUN/output" "--$mode" >"$RUN/$mode.log" 2>&1 || exit_code=$?
  printf '%s\n' "$exit_code" >"$RUN/$mode.exit"
done
```

把实际命令记入运行交接记录。核对 `valid`、`status.state`、范围、必交文件及内容复核待办。抽查原 PDF 的页码和坐标，逐项核对题目要求的答案、数值、公式和图表。将仍需复核的内容、证据和原因记入交接。契约校验与合成样本结果只能证明各自覆盖的检查项。

## 结构化修订

- 首次解析可核对终端报告的入口、版本与 `result.json` 的 `runtime`。按需读取 `pages/page_NNN.txt`、表格 `files` 所指产物与 `uncertainty.content_review`。多份 PDF 选择有歧义时，按题目加 `--pdf`。
- 图片表格从 `uncertainty.image_table_evidence` 取得 OCR 证据，再对照原页重建网格并关联 `caption_block`。修改表格时同步 `grid`、`cells` 与跨度。原表以加粗表示分类或入选条件时，为核对过的单元格填写从 0 起算、左闭右开的 `bold_ranges`，Markdown 与 HTML 导出会保留加粗。
- 公式修订写入 `latex`，保留 `raw_fragments` 和 `source_crop`。原文未标号时按页码定位。复核章节树并删除误入的公式和页眉。在 `changes` 记录修订、理由与证据块。
- 含数值的已确认答案填写 `numeric_checks`。每项给出答案中的原句 `statement`、`source_blocks` 和 `source_quote`，图像读数改填 `source_crop`、`observed` 与 `review_note`，保留 `statement` 和 `source_blocks`。报告复用已核对的 `statement`。
- 两个百分数相减所得的百分点差，可在该项附 `calculation`。填写 `operation: difference`、按减法顺序排列的 `operands` 和含“个百分点”或“percentage points”的 `result`。每个操作数分别记录带 % 的 `value`、`source_block` 和逐字 `quote`，核验器将独立重算。
- 公制长度换算使用 `operation: unit_conversion`、原单位 `from_unit`、目标单位 `to_unit`、数值字符串 `result` 以及一个带原数值与引文的操作数。支持 m、cm、mm、µm、nm，并核对原文和最终答案中的单位。

按需查看[复杂论文复核](../references/method.md#11-复杂论文的定向复核)、[适用边界](../references/limitations.md)和[开发说明](../README.md)。
