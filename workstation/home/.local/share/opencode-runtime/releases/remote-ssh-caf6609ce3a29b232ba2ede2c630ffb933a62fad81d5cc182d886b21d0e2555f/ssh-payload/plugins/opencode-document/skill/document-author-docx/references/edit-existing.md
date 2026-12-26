# 编辑已有 docx

1. `document_author` 的 inputs 带上原文件：`inputs: ["/path/to/原文件.docx"]`
   （沙箱内出现在 `/in/原文件.docx`，只读）。
2. 脚本骨架（lang: "python"）：

```python
import docx
d = docx.Document("/in/原文件.docx")
# 改标题：d.paragraphs[0].text = "新标题"（保留样式用 run 级修改）
# 改表格：d.tables[0].rows[1].cells[1].text = "新值"
# 追加段落：d.add_paragraph("新段落")
d.save("/out/修改后.docx")
```

3. outputs: `[{path: "<新位置>", format: "docx"}]`，overwrite 默认 false；
   需要覆盖原路径时显式 `overwrite: true`（旧文件自动备份到
   ~/backups/controlled-writes）。
4. 生成后工具会自动跑 document_inspect——核对段落/表格数。
