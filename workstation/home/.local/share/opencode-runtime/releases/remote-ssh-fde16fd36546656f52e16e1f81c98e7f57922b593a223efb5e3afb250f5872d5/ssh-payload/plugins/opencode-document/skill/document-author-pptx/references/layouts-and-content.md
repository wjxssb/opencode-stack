# pptx 版式与内容参考

相对本文件所在目录（base directory）用 read 工具读取本参考；
辅助脚本在 document_author 脚本内 import（路径 /skills/...，见 SKILL.md）。

## 版式与占位符
- 常用版式：`prs.slide_layouts[0]` 标题+副标题（封面）；
  `[1]` 标题+内容（要点页）；`[5]` 标题+空白（表格/图片页）。
- 占位符：`s.shapes.title` 是标题；`s.placeholders[1]` 是内容框。
- 空文本框：`s.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))`。

## 图片（经 inputs 传入）
inputs: ["/path/图.png"] → 沙箱内 /in/图.png
```python
ph.add_picture_slide(prs, "结果图", "/in/图.png", width_inches=8.0)
```

## 表格
```python
ph.add_table_slide(prs, "结果", ["试件", "结论"],
                   [["P-001", "合格"], ["P-002", "返修"]])
```

## 备注（演讲者备注）
```python
ph.set_notes(prs.slides[0], "本页讲 30 秒，强调合格率。")
```
备注不进入 document_inspect 的 outline——校验时以幻灯片标题为准。

## 字号/加粗
```python
from pptx.util import Pt
p = s.placeholders[1].text_frame.paragraphs[0]
p.font.size = Pt(20); p.font.bold = True
```

## 注意
- 幻灯片预览：document_read {path, view:"image"}（需要 LibreOffice）；生成后看图检查文字是否溢出文本框。
- 尺寸用 Inches/Pt，不要直接赋数字。
