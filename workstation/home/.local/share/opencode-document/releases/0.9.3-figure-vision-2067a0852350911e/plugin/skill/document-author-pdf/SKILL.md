---
name: document-author-pdf
description: 生成或修改 PDF 文档（报告、说明、带公式的技术文档）。当用户要求创建 PDF、合并/拆分/旋转/加水印/填表单/加密解密 PDF、或修改已有 PDF 时使用。流程：document_author 生成 → document_inspect 校验 → document_read(view=image) 预览 → 修正。
metadata:
  opencode/capabilities: [document.authoring]
---

# document-author-pdf（PDF 生成/修改）

## 资源路径（两条，必须分清）
- **参考文档**：`references/typst-basics.md`、`references/typst-common-tasks.md`、
  `references/edit-existing.md`——相对本技能的 base directory（见 skill 工具
  返回的 "Base directory"），用宿主 read 工具直接读取。
- **辅助脚本/模板**：typst 编译根是 /work，**不能 import /skills**——把
  `scripts/report-helpers.typ`（kv-table / note-box / eq-block /
  page-header-footer）或 `scripts/qa-template.typ` 的内容**复制进脚本开头**
  再使用（read 一下拿源码）。
  题库/学习笔记可用 `scripts/study-notes.typ`：封面、来源表、参考表、整题分页、正确项文字与颜色双重标记。
  将抓取文字作为字符串数据传入，勿直接拼成 typst 标记；未验证答案不标为正确。

## 执行流程
1. 起草 typst 脚本（lang: "typst"）。
2. 调 `document_author`：`{lang: "typst", script: <typst 文本>, outputs: [{path, format: "pdf"}]}`。
3. 调 `document_inspect` 校验页数/结构（工具会自动做一次，检查其结果）。
4. 预览：document_author 已自动渲染检查（文字出页/压盖），能看图的模型会按页序拿到全部页面（每次合计 7.5 MiB 以内）；放不下的页在结果里列出，并给出 `document_read {path, view: "image", range: "…"}` 调用，逐一看完。
5. 有误 → 修改脚本重跑（overwrite: true，旧文件自动备份）。

抓取题库时先核对每套题的应有数量、题号连续性、完整选项和答案依据。未收齐须在封面及相关章节显式标记
PARTIAL 和缺题号；生成成功不代表完整抓取，也不代表答案在本轮重新核验。自动 inspect 报错必须处理或保留
PARTIAL 边界；几何检查不能代替逐页看图，题干和所有选项须与原记录逐项核对。

## typst 模板（起点）
```typst
#set page(paper: "a4", margin: 2cm)
#set text(font: "Noto Serif CJK SC", size: 11pt)

= 标题 Title
== 一、概述 Overview
正文段落 Paragraph。中文与 English 混排。
$ integral_0^1 x^2 dif x = 1/3 $
#table(columns: 2, table.header([A], [B]), [1], [2])
```

## 硬性规则
- **必须显式 `#set text(font: "Noto Serif CJK SC", ...)`**：默认字体回退是
  IPAGothic/UKai，不是 Noto；不设置则中文以日文库优先渲染。
- 公式只用 $...$ 行内与 $ $...$ $ 块级两种；typst math 是常用子集
  （见 references/typst-common-tasks.md）。
- 图片：`#image("in/名字.png")`；图片文件通过 inputs 传入（沙箱内 /in）。
- 禁止 `#import "@preview/..."`（包网络被禁，会失败）；不能 import /skills。
- 输出路径必须以 .pdf 结尾，且与 outputs[].format: "pdf" 一致。

## 表单与页面操作（`pdf_tools.py`，python 脚本内 import）
```python
import sys; sys.path.insert(0, "/skills/document-author-pdf/scripts")
import pdf_tools as pt
```
坐标一律 pt、页面左上角为原点（和页面图、pdfplumber 一致）。
- **可填写表单**：`pt.list_fields("/in/f.pdf")` → `pt.fill_fields("/in/f.pdf", "/out/f.pdf", {"name": "张三", "agree": True})`
  （返回找不到的字段名；中文值会在字段位置直接写字并嵌入中文字体，任何阅读器都显示正确）。
- **不可填写的表单/打印稿**：
  1. `pt.label_boxes(src, 页, ["姓名", "日期"])` 找标签位置（或 `pt.words(src, 页)` 看全部文字坐标）；
  2. 按标签右侧/下方算写入位置，`pt.text_width(文字, 字号)` 核对放得下；
  3. `pt.check_overlay(src, items)` 必须返回空列表（不出页、不压字、互不重叠）；
  4. `pt.overlay_text(src, "/out/x.pdf", items)`，items = `[{page, x, y, text, size}]`；
  5. `document_read {path, view: "image"}` 看结果。位置拿不准时在 document_analyze 里
     `pt.grid_image("/in/f.pdf", 1, "/out/grid.png")`，返回带坐标网格的页面图。
- 其他：`pt.merge([...], dst)` · `pt.extract_pages(src, dst, [1,3])` · `pt.rotate(src, dst, 90, pages=[2])` ·
  `pt.watermark(src, dst, "内部资料")` · `pt.encrypt(src, dst, "密码")`（AES-256）· `pt.decrypt` ·
  `pt.repair(src, dst)`（qpdf 重写损坏的结构）· `pt.linearize` · `pt.extract_images(src, "/tmp/imgs")`。
- Markdown → PDF：`pandoc x.md -t typst -o x.typ` 后用 typst 编译（CJK 字体见上），或直接写 typst。

## 编辑已有 PDF
- **结构性操作**（合并、拆分、删页、旋转、加水印、填表单、加密/解密、改元数据、压缩）：
  用 pypdf 在原 PDF 上做，代码见 `references/pdf-operations.md`。
- **改正文内容**：PDF 是最终格式，不能原位改字。先提取内容，再重新生成新 PDF
  （流程见 references/edit-existing.md），或如实告知用户。
- 加密 PDF：document_read 会报 ENCRYPTED；用户提供密码后，
  用 pypdf 解密出一个副本再读（见 pdf-operations.md）。
