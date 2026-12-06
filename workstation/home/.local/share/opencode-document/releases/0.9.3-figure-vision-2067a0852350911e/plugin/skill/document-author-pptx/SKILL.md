---
name: document-author-pptx
description: 生成或修改 PowerPoint (pptx) 演示文稿。当用户要求创建 pptx、或修改已有 pptx 的幻灯片/要点时使用。流程：document_author 生成 → document_inspect 校验（幻灯片数）→ 修正。预览：document_read {path, view:"image"}（LibreOffice 渲染幻灯片）。
metadata:
  opencode/capabilities: [document.authoring]
---

# document-author-pptx（PowerPoint 生成/修改）

## 资源路径（两条，必须分清）
- **参考文档**：`references/edit-existing.md`、`references/layouts-and-content.md`——
  相对本技能的 base directory（见 skill 工具返回的 "Base directory"），
  用宿主 read 工具直接读取。
- **辅助脚本**：在 document_author 的 python 脚本内 import，路径固定为
  `/skills/document-author-pptx/scripts/pptx_helpers.py`：
  ```python
  import sys; sys.path.insert(0, "/skills/document-author-pptx/scripts")
  import pptx_helpers as ph
  ```

## 执行流程（新建）
1. 起草 python 脚本（lang: "python"），用 python-pptx。
2. 调 `document_author`：`{lang: "python", script: <代码>, outputs: [{path, format: "pptx"}]}`。
   脚本里输出到 `/out/文件名.pptx`。
3. 工具自动跑 document_inspect——核对幻灯片数与标题顺序。

## 新建模板（起点）
```python
import sys; sys.path.insert(0, "/skills/document-author-pptx/scripts")
import pptx_helpers as ph

prs = ph.new_deck()                      # 16:9，版式占位符同步缩放（不要只改 slide_width）
ph.add_title_slide(prs, "QA 汇报 Overview", "2026-09-25")
ph.section_slide(prs, "一、结果", palette="slate")
ph.add_chart_slide(prs, "合格率按月", "column", ["7月", "8月", "9月"], {"合格率": [0.91, 0.94, 0.89]},
                   takeaway="9 月下降 5 个百分点", number_format="0%", palette="slate")
ph.add_stat_slide(prs, "关键指标", [("92%", "合格率"), ("3.2 天", "平均交期")], palette="slate")
ph.add_table_slide(prs, "明细", ["试件", "结论"], [["P-001", "合格"]])
ph.set_notes(prs.slides[2], "强调 9 月下降原因")
prs.save("/out/文件名.pptx")
```
做正式汇报前先读 `references/design.md`（配色、版式、字号、常见"AI 味"问题）。

## 编辑已有文件
1. `inputs: ["/path/to/原文件.pptx"]`（沙箱内 `/in/原文件.pptx`）。
2. 脚本：`prs = Presentation("/in/原文件.pptx")` → 遍历 prs.slides 修改 →
   `prs.save("/out/文件名.pptx")`。细节见 references/edit-existing.md。
3. outputs 指向新位置；覆盖原路径需显式 `overwrite: true`（自动备份）。

## 辅助函数（ph.*，每个都有冒烟测试）
- `ph.new_deck(template=None)` — 新建 16:9（或基于模板 .pptx/.potx）；版式占位符同比缩放
- `ph.set_16x9(prs)` — 只改尺寸（旧接口；版式不缩放，封面会偏左 → 用 new_deck）
- 结构：`ph.duplicate_slide(prs, i, to=None)` 复制一页（图表/SmartArt 与原页共用部件）·
  `ph.delete_slide(prs, i)` · `ph.move_slide(prs, old, new)`；**先做完增删排序再改内容**
- 原生图表（PowerPoint 里可编辑数据）：`ph.add_chart(slide, kind, categories, {系列: 数值}, x, y, w, h, palette, title, labels, number_format)`，
  kind = bar / column / stacked_column / stacked_bar / line / pie / doughnut / area / scatter；
  `ph.add_chart_slide(prs, 标题, kind, categories, series, takeaway=一句结论)`。能画成原生图表的不要用图片。
- 设计积木：`ph.text_box(slide, x, y, w, h, 文字或段落列表, size, bold, color, align)`（内边距 0，便于对齐）·
  `ph.add_stat_slide` 大数字卡片 · `ph.add_two_column_slide` 左右两栏（文字或 ("image", "/in/x.png")）·
  `ph.section_slide` 深色章节页 · `ph.PALETTES`（ink / forest / clay / slate / plum）· `ph.rgb("1F2A44")`
- `ph.add_title_slide(prs, title, subtitle)` — 封面页
- `ph.add_bullet_slide(prs, title, bullets)` — 要点页
- `ph.add_table_slide(prs, title, headers, rows)` — 表格页
- `ph.add_picture_slide(prs, title, "/in/图.png")` — 图片页
- `ph.set_notes(slide, text)` — 演讲者备注

## 自动质检（document_author 每次都会做，结果在返回里）
- 包结构校验（部件/关系/内容类型/图表坐标轴 id —— PowerPoint 拒绝打开的问题）；
- LibreOffice 渲染后检查：**文字溢出文本框**、文字互相压盖、文字出页；
- 能看图的模型还会按页序拿到全部幻灯片预览图（每次合计 7.5 MiB 以内；放不下的页在结果里列出并给出 document_read 调用，逐一看完）。报告里有 **粗体** 问题时改生成脚本重跑，别交付。
- 预览渲染字体：用 Arial / Calibri / Cambria / Times New Roman 等 LibreOffice 有同宽替代的字体时，溢出检查可信；
  中文用思源黑体（Noto Sans CJK SC）/微软雅黑时，给文本框留约 10% 余量。

## 硬性规则
- 幻灯片尺寸 13.333×7.5 英寸（16:9）——用 new_deck()。
- 版式/占位符/图片/表格/备注细节见 references/layouts-and-content.md。
- 预览：`document_read {path, view: "image", range: "1-4"}` 看幻灯片图片，检查排版是否溢出/重叠（LibreOffice 渲染；OFFICE_RENDER_UNAVAILABLE 时如实告知）。
- 编辑已有文件：在原包上修改（加载 /in 里的原文件 → 改 → save），不要把内容提取出来再新建文件。工具会比较图片、图表、嵌入对象、批注、备注、页眉页脚、幻灯片/工作表数量，覆盖原文件时这些部件变少会报 `LOSS_DETECTED` 并拒绝写入（原文件不动），确属有意删除才加 `allow_loss: true` 并告诉用户删了什么；另存为新文件时只给 ⚠ 警告（做摘要/拆分是正常的，若本意是编辑副本则说明丢了内容）。
- 禁止在脚本内访问网络；只写 /out。
