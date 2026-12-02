---
name: weekly-skill
description: 阅读01｜当任务要求从科学 PDF 提取带页码与证据坐标的文本、阅读顺序、结构、表格、公式或问答时使用。支持 case.json 和 task.md，也支持直接指定 PDF。
---

# 阅读01｜文献文档解析

1. **解析**。读题，确定 PDF、页范围和必交文件。平台默认读 `/input`、写 `/app/output`。令 `SKILL_DIR` 为本文件所在目录，运行：

   ```bash
   python3 "$SKILL_DIR/scripts/run_case.py"
   ```

   路径不同时用 `--case`、`--task`、`--pdf`、`--work`、`--out`，限定物理页用 `--pages`。只给 PDF 可直接用 `--pdf` 和独立的 `--work`、`--out`。多篇分开运行，先查看终端待办。
2. **复核**。按页码与块 ID 回原页，只读相关 `Check`、`Required output` 及 `result.json` 所指证据。表格按原页核对行、列、组标题、单位和空格位。公式逐式核对编号、数学结构、单位和适用条件，包括紧邻公式的续行。写入可编辑公式后核对条件仍在其中，再标 `verified`。公式条件可用 [定稿核对项](references/method.md#12-定稿一致性) 绑定原文与可编辑片段。问答确认后填写 `answer`、`answer_block`、`status: verified`，跨块补 `supporting_blocks`。题目要求连续引文时，逐条核对所引文字能否支持对应陈述，并保留引文内部的引注编号。无法确认时保留定位及原因。
   回答分布问题时，在答文中抄出定义抽样的等式，再分别说明等式中的随机变量、抽样分布及其参数。定义跨页时，两处都列入证据。
   题目要求逐字引文时，把每个原文块所引的部分单列在该问题的 `source_quotes` 中，例如 `[{"page": 3, "quote": "原文完整片段"}]`。跨物理页的句子按页拆开，两处块 ID 都列为答案来源。定稿会核对块正文及原 PDF 同一位置的文本层。若字体编码使符号无法辨认，`source_quote_review` 会列出应对照原页的块。
   问答若依赖公式或不等式来界定适用范围，用 `--pages <所引物理页> --page-images` 把条件所在的原页交给复核者，核对关系符、幂次与脚注。若与抽取文字冲突，在答文说明原页所见并保留原引文；原图仍辨不清时记录待核。
   题目涉及图形时，可在解析命令加 `--pages 2,5 --page-images`（改成所需物理页）。将 result.json 的 `evidence.page_images` 所列彩色 PNG 实际交给读图者。从图例或标签沿到柱、线或点，核对标数与刻度。每项图形证据单列在问题的 `visual_evidence` 中，填写 `page, object, mark, value, location, statement, status`；已对原图复核填 `reviewed`，归属不清填 `uncertain` 并写 `reason`。正文逐字引文仍写 `source_quotes`。含数字的答案照常绑定 `numeric_checks`。定稿检查图像来源和记录完整性，数值归属由读图者确认。
3. **交付**。运行同一入口的 `--finalize` 同步文档和表格，再用 `--validate-result` 只读校验。沿用原 `--out` 和已使用的 `--case`。核对案例编号、必交文件和内容待办，分别查看 `valid` 与 `state`。

[本地命令、结构化修订与中断恢复](docs/operations.md) · [维护入口](AGENTS.md) · [交接模板](docs/state/HANDOFF.md)
