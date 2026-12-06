---
name: document-author-docx
description: 生成或修改 Word (docx) 文档。当用户要求创建 docx、修改已有 docx 的标题/段落/表格、或带修订痕迹改稿/加批注时使用。流程：document_author 生成 → document_inspect 校验 → 修正。预览：document_read {path, view:"image"}（LibreOffice 渲染）。
metadata:
  opencode/capabilities: [document.authoring]
---

# document-author-docx（Word 生成/修改）

## 资源路径（两条，必须分清）
- **参考文档**：`references/edit-existing.md`、`references/common-tasks.md`——
  相对本技能的 base directory（见 skill 工具返回的 "Base directory"），
  用宿主 read 工具直接读取。
- **辅助脚本**：在 document_author 的 python 脚本内 import，路径固定为
  `/skills/document-author-docx/scripts/docx_helpers.py`（沙箱内只读挂载）：
  ```python
  import sys; sys.path.insert(0, "/skills/document-author-docx/scripts")
  import docx_helpers as dh
  ```

## 执行流程（新建）
1. 起草 python 脚本（lang: "python"），用 python-docx。
2. 调 `document_author`：`{lang: "python", script: <代码>, outputs: [{path, format: "docx"}]}`。
   脚本里输出到 `/out/文件名.docx`（沙箱内唯一可写目录）。
3. 工具自动跑 document_inspect——检查结果里的结构是否符合预期。
4. 有误 → 改脚本重跑（overwrite: true，旧文件自动备份）。

## 新建模板（起点）
```python
import docx
d = docx.Document()
d.add_heading("标题 Title", level=1)
d.add_heading("小节 Section", level=2)
d.add_paragraph("段落 Paragraph text.")
for item in ["要点一", "Point 2"]:
    d.add_paragraph(item, style="List Bullet")
t = d.add_table(rows=2, cols=2); t.style = "Table Grid"
t.rows[0].cells[0].text = "列A"; t.rows[0].cells[1].text = "列B"
d.save("/out/文件名.docx")
```

## 编辑已有文件
1. `inputs: ["/path/to/原文件.docx"]`（沙箱内出现在 `/in/原文件.docx`，只读）。
2. 脚本：`d = docx.Document("/in/原文件.docx")` → 修改 → `d.save("/out/文件名.docx")`。
   细节见 references/edit-existing.md；表格单元格/图片等见 references/common-tasks.md。
3. outputs: `[{path: "/path/to/新位置.docx", format: "docx"}]`；
   覆盖原路径需显式 `overwrite: true`（自动备份）。

## 辅助函数（dh.*，每个都有冒烟测试）
- `dh.add_titled_table(doc, headers, rows)` — 表头+数据表
- `dh.add_kv_table(doc, pairs)` — 两列键值表
- `dh.set_heading(doc, text, level)` — 标题（保留大纲层级）
- `dh.set_cell(doc, table_index, row, col, text)` — 改已有表格单元格
- `dh.add_picture_centered(doc, "/in/图.png", width_inches=5)` — 居中插图
- `dh.set_core_properties(doc, title=, author=)` — 文档元数据
- `dh.set_page(doc, "A4"|"Letter"|…, landscape=False, margins_cm=2.0)` — 纸张/方向/页边距
- `dh.add_page_numbers(doc, "第 {PAGE} 页 / 共 {NUMPAGES} 页")` — 页脚页码（域）
- `dh.add_toc(doc, "1-3")` — 目录域（Word 打开时自动更新；LibreOffice 预览里可能是占位文字）
- `dh.add_footnote(paragraph, "脚注文字", doc)` — 脚注
- `dh.merge_runs(doc)` — 合并格式相同的相邻 run（Word 把一句话拆成很多 run，合并后查找替换更可靠）
- 修订/批注：`rv.track_replace` / `rv.track_replace_all(doc, 旧, 新)`（整篇含表格）/ `track_delete_paragraph` /
  `track_insert_paragraph_after` / `add_comment` / `rv.reply_comment(doc, 父批注, 文字)`（同一讨论串）/
  `rv.resolve_comment(doc, 批注)` / `list_revisions` / `accept_all` / `reject_all`

## 审阅式修改（修订 + 批注，`docx_review.py`）
用户要"改合同/改稿并保留修改痕迹""加批注""接受/拒绝修订"时用：
```python
import sys; sys.path.insert(0, "/skills/document-author-docx/scripts")
import docx, docx_review as rv
d = docx.Document("/in/原文件.docx")
n = rv.track_replace(d.paragraphs[3], "三十日", "十五日", author="审阅人")  # 返回替换次数，0 = 没找到
rv.track_delete_paragraph(d.paragraphs[5], author="审阅人")
rv.track_insert_paragraph_after(d.paragraphs[6], "新增条款。", author="审阅人")
rv.add_comment(d, d.paragraphs[3], "付款期限缩短，请确认。", author="审阅人", initials="SY")
d.save("/out/原文件-修订.docx")
```
- 修订在 Word / WPS / LibreOffice 里显示为可逐条接受/拒绝的修改。
- `rv.list_revisions(d)` 列出已有修订；`rv.accept_all(d)` / `rv.reject_all(d)` 一次处理全部。
- `track_replace` 只改段落的直接文字；跨图片/域的文字不会匹配（返回 0），要如实说明。
- 修订稿存为新文件（如 `-修订.docx`），不要覆盖原稿，除非用户要求。
- **修订完整性自动校验**：inputs 里有同格式原稿时，document_author 会检查"拒绝全部修订 = 原稿"；
  结果里出现 **untracked edits** 说明有改动没包在修订里（例如直接改了 run.text），改脚本重跑。

## 自动质检（document_author 每次都会做）
- 包结构校验（批注/脚注/编号引用、关系、内容类型）；渲染后检查文字出页、文字压盖；
  能看图的模型按页序拿到全部页面预览（每次合计 7.5 MiB 以内；放不下的页在结果里列出并给出 document_read 调用，逐一看完）。粗体问题要修掉再交付。
- 读 Word 的修订与批注：`document_read` 已直接显示 `<del>…</del><ins>…</ins>` 和 `[comment …]`，无需脚本。

## 格式转换
- Markdown/HTML → docx：沙箱里有 pandoc：`subprocess.run(["pandoc", "/in/x.md", "-o", "/out/x.docx"], check=True)`；
  要沿用某个 docx 的样式加 `--reference-doc=/in/模板.docx`。
- .doc / .rtf → docx：`subprocess.run(["soffice", "--headless", "-env:UserInstallation=file:///tmp/lo", "--convert-to", "docx", "--outdir", "/out", "/in/x.doc"], check=True)`。

## 硬性规则
- 标题用 add_heading（大纲层级保留）；表格用 Table Grid 样式。
- 输出路径必须以 .docx 结尾。
- 预览：`document_read {path, view: "image", range: "1-2"}`（LibreOffice 渲染，版式可能与 Word 略有差异；返回 OFFICE_RENDER_UNAVAILABLE 时如实告知用户无法预览）。
- 编辑已有文件：在原包上修改（加载 /in 里的原文件 → 改 → save），不要把内容提取出来再新建文件。工具会比较图片、图表、嵌入对象、批注、备注、页眉页脚、幻灯片/工作表数量，覆盖原文件时这些部件变少会报 `LOSS_DETECTED` 并拒绝写入（原文件不动），确属有意删除才加 `allow_loss: true` 并告诉用户删了什么；另存为新文件时只给 ⚠ 警告（做摘要/拆分是正常的，若本意是编辑副本则说明丢了内容）。
- 禁止在脚本内访问网络或 /out、/in、/tmp 以外的可写路径。
