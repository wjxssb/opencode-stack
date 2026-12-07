# 编辑已有 pptx

相对本文件所在目录（base directory）用 read 工具读取本参考。

1. `document_author` 的 inputs 带上原文件：`inputs: ["/path/to/原.pptx"]`
   （沙箱内出现在 `/in/原.pptx`，只读）。
2. 脚本骨架（lang: "python"）：

```python
from pptx import Presentation
prs = Presentation("/in/原.pptx")
for i, s in enumerate(prs.slides):
    title = s.shapes.title.text if s.shapes.title else "(无标题)"
# 改第 2 页标题
prs.slides[1].shapes.title.text = "新标题"
# 追加要点
tf = prs.slides[0].placeholders[1].text_frame
tf.add_paragraph().text = "新要点"
prs.save("/out/修改后.pptx")
```

3. outputs: `[{path: "<新位置>", format: "pptx"}]`；覆盖原路径需显式
   `overwrite: true`（自动备份到 ~/backups/controlled-writes）。
4. 生成后工具自动跑 document_inspect——核对幻灯片数与标题顺序。
5. 换页顺序/删页：操作 prs.slides 的 xml 替换列表（`xml_slides = prs.slides._sldIdLst`），
   属高级操作——优先整页重做。
