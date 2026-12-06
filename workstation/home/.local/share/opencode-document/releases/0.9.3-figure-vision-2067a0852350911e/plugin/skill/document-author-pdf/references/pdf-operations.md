# PDF 结构性操作（pypdf 6.19，document_author lang:"python"）

输入 PDF 通过 `inputs` 传入，沙箱内路径 `/in/<文件名>`；结果写 `/out/<文件名>.pdf`，
并在 `outputs` 里声明。覆盖原文件需 `overwrite: true`（旧文件自动备份）。

## 合并
```python
from pypdf import PdfWriter
w = PdfWriter()
for f in ["/in/a.pdf", "/in/b.pdf"]:
    w.append(f)                      # 整本追加；w.append(f, pages=(0, 3)) 只取前 3 页
w.write("/out/合并.pdf")
```

## 拆分 / 抽取 / 删除页（页号从 0 开始）
```python
from pypdf import PdfReader, PdfWriter
r = PdfReader("/in/src.pdf")
keep = [i for i in range(len(r.pages)) if i not in (1, 4)]   # 删除第 2、5 页
w = PdfWriter()
for i in keep:
    w.add_page(r.pages[i])
w.write("/out/删页后.pdf")
```
每页单独成一个文件时，outputs 必须逐个声明文件名。

## 旋转
```python
r = PdfReader("/in/src.pdf"); w = PdfWriter()
for i, p in enumerate(r.pages):
    if i == 0:
        p.rotate(90)                 # 顺时针，90 的倍数
    w.add_page(p)
w.write("/out/旋转.pdf")
```

## 水印 / 页眉章（先用 typst 生成印章页，再叠加）
```python
import subprocess
from pypdf import PdfReader, PdfWriter
open("/work/stamp.typ", "w").write(
    '#set page(width: 595pt, height: 842pt, margin: 0pt)\n'
    '#set text(font: "Noto Sans CJK SC", size: 48pt, fill: rgb(200, 0, 0, 60))\n'
    '#place(center + horizon, rotate(-30deg)[内部资料 INTERNAL])\n')
subprocess.run(["/author/typst", "compile", "--font-path", "/usr/share/fonts",
                "/work/stamp.typ", "/work/stamp.pdf"], check=True)
stamp = PdfReader("/work/stamp.pdf").pages[0]
r = PdfReader("/in/src.pdf"); w = PdfWriter()
for p in r.pages:
    p.merge_page(stamp)              # 页面尺寸不同时先调整 stamp.typ 的 width/height
    w.add_page(p)
w.write("/out/加水印.pdf")
```

## 填写表单
```python
from pypdf import PdfReader, PdfWriter
print(PdfReader("/in/form.pdf").get_fields().keys())   # 先列出字段名
w = PdfWriter(clone_from="/in/form.pdf")
w.update_page_form_field_values(w.pages[0], {"姓名": "张三", "date": "2026-09-25"}, auto_regenerate=False)
w.set_need_appearances_writer(True)
w.write("/out/已填写.pdf")
```
可以先用 document_analyze 打印字段名，再写入。

## 加密 / 解密
```python
from pypdf import PdfReader, PdfWriter
# 加密
w = PdfWriter(clone_from="/in/src.pdf")
w.encrypt(user_password="打开密码", owner_password="权限密码", algorithm="AES-256")
w.write("/out/加密.pdf")
# 解密（用户提供了密码时）；解密后的副本可以用 document_read 读取
r = PdfReader("/in/locked.pdf"); r.decrypt("用户给的密码")
w = PdfWriter(clone_from=r); w.write("/out/已解密.pdf")
```
密码只来自用户，不要猜，也不要写进回答以外的地方。

## 元数据 / 压缩
```python
w = PdfWriter(clone_from="/in/src.pdf")
w.add_metadata({"/Title": "报告", "/Author": "QA"})
w.compress_identical_objects(remove_identicals=True, remove_orphans=True)
for p in w.pages:
    p.compress_content_streams()
w.write("/out/压缩.pdf")
```

## 从有文本层的 PDF 抽表格（只读分析，用 document_analyze）
```python
import pdfplumber
with pdfplumber.open("/in/src.pdf") as pdf:
    for t in pdf.pages[2].extract_tables():   # 第 3 页
        for row in t:
            print(row)
```
扫描件没有文本层，pdfplumber 抽不到内容；这种情况看 document_read 返回的页面图片。
