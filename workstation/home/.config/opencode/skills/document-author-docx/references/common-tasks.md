# docx 常用任务参考

相对本文件所在目录（base directory）用 read 工具读取本参考；
辅助脚本在 document_author 脚本内 import（路径 /skills/...，见 SKILL.md）。

## 键值表（参数表/清单）
```python
import sys; sys.path.insert(0, "/skills/document-author-docx/scripts")
import docx_helpers as dh
dh.add_kv_table(d, [("试件", "P-001"), ("厚度", "12.5 mm")])
```

## 图片（经 inputs 传入）
inputs: ["/path/图.png"] → 沙箱内 /in/图.png
```python
dh.add_picture_centered(d, "/in/图.png", width_inches=5.0)
```

## 编辑已有表格的单元格
```python
dh.set_cell(d, table_index=0, row=1, col=1, text="新值")
```

## 文档元数据
```python
dh.set_core_properties(d, title="检测报告", author="QA 组")
```

## 页面与样式补充
```python
from docx.shared import Pt, Cm
sec = d.sections[0]
sec.left_margin = sec.right_margin = Cm(2.5)      # 页边距
st = d.styles["Normal"]; st.font.size = Pt(11)    # 正文字号
st.font.name = "Noto Serif CJK SC"                # 中文字体（查看端需已装）
```

## 编号/项目符号
```python
d.add_paragraph("第一项", style="List Number")
d.add_paragraph("要点", style="List Bullet")
```

## 注意
- 页面预览：document_read {path, view:"image"}（需要 LibreOffice；未安装时返回 OFFICE_RENDER_UNAVAILABLE）。
- 改已有段落文字保留样式：改 run，不要整段重写——
  `d.paragraphs[i].runs[0].text = "新文字"`。
