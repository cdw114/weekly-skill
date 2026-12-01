---
name: weekly-skill
description: 阅读01｜解析科学 PDF，按 case.json 和 task.md 交付带页码与证据位置的文本、结构、表格或问答。支持常见横排双栏、三栏和扫描页 OCR 回退。
---

# 阅读01｜文献文档解析

## 1. 读题并解析

多篇任务在一次任务内逐篇完成，每篇独立 case、work 和 output，最后逐篇汇总完成状态与遗留项。某篇需复核时继续处理其余篇。

令 `SKILL_DIR` 为本文件所在目录，读取题目和材料，确定必交字段、文件和范围。平台默认输入为 `/input`，实际路径不同则使用对应的 `--case`、`--pdf`、`--out` 和 `--work`。运行：

```bash
python3 "$SKILL_DIR/scripts/run_case.py"
```

脚本会选正文、检测依赖、按需 OCR，并输出 `/app/output/result.json` 和简短待办。提示多份 PDF 有歧义时，只检查题目和材料列表，再加 `--pdf 实际路径` 重跑。依赖缺失时按报错处理。

首次运行核对终端报告的入口、版本与 `result.json` 的 `runtime`。当前本地版本为 1.3.2。

## 2. 按待办核对原文

优先处理与题目相关的 `Check` 和 `Required output`。按页码和块 ID 回原 PDF。需要更多上下文时读对应的 `pages/page_NNN.txt`、表格 `files` 指向的导出文件或 `uncertainty.content_review`。整份 JSON 按需读取。

- 核对原句、单位和实验条件。表格题先看 `table_context`，再回原页确认行列。确认后在 `result.questions` 填写 `answer`、`answer_block` 和 `status: verified`。跨块确认时，把其他已核对块 ID 填入 `supporting_blocks` 数组。证据坐标使用未旋转的 PDF 点坐标。
- 补齐 `output_contract` 的必交字段和文件。图片表格的 OCR 文本在 `uncertainty.image_table_evidence`，对照原页重建网格后关联 `caption_block`。用 `changes` 记录修改、理由和来源块。无法确认时保留部分结果和原因。按题目提供可编辑文件及预览。
- 公式需核对根号范围、分数及上下标。几何重组的公式保留 `raw_fragments` 和 `source_crop`，回看裁图后确认。原文未标号时按页码定位。引文字面命中后，还要核对它是否支持答案的数值、条件和结论范围。

## 3. 收尾并校验

```bash
python3 "$SKILL_DIR/scripts/run_case.py" --finalize
```

脚本更新已确认答案的证据和自动投影字段，检查输出约定、页数、文件和结构。根据 `content_review` 回原页处理疑点。`valid` 表示契约检查状态，`state` 表示任务完成程度。`--validate-result` 只检查现有结果。

直接处理 PDF 时，收尾用同一个 `--out`。若解析时用了实际存在的 `--case` 文件，收尾时也传入该文件。

开发说明见 `README.md`，复杂公式、面板对照或临床统计的复核方法见 `references/method.md`，适用边界见 `references/limitations.md`，合成测试见 `examples/`。

收尾将修订后的章节、公式和图表同步到文档与表格导出，首轮文档另存为 initial-document.json/md。编辑后再次收尾，校验会报告未同步结果或定稿后被修改的文档。

题目指定编号时，在 case 中填写 required_equations、required_figures、required_tables 数组。公式逐式核对文本、编号和裁图，再标 status 为 verified。修改表格时更新 grid、cells 和跨度。原表以加粗表示分类或入选条件时，在核对过的单元格填写 `bold_ranges`，用从 0 起算、左闭右开的字符区间表示。Markdown 与 HTML 导出会保留这些加粗。多面板图按面板记录方法、日期、分辨率、色标。人群、剂量、终点和统计分母逐条绑定来源。

校正公式写入 latex，收尾自动将其作为 text 的权威内容，原提取保留为 source_text。不要仅修改 verified 标记。复核章节树并删除公式、页眉伪标题，不得只在报告中绕过它。

含数值的 verified 答案填写 numeric_checks：每项含 statement（答案中的精确短句）、source_blocks、source_quote（源块中的原文）。图像读数改用 source_crop、observed、review_note。重点逐项检查科学计数法的指数、单位、分母及对应人群；跨页续句要读前页。报告使用同一条已确认 statement，不另抄一份数值。校验只检查这些已声明核对项，不能替代科学语义复核。
