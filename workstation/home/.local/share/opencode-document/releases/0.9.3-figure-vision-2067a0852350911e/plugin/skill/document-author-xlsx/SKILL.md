---
name: document-author-xlsx
description: 生成或修改 Excel (xlsx) 工作簿。当用户要求创建 xlsx、或修改已有 xlsx 的工作表/单元格/公式时使用。流程：document_author 生成 → document_inspect 校验（工作表数与区域）→ 修正。
metadata:
  opencode/capabilities: [document.authoring]
---

# document-author-xlsx（Excel 生成/修改）

## 资源路径（两条，必须分清）
- **参考文档**：`references/edit-existing.md`、`references/formulas-and-sheets.md`——
  相对本技能的 base directory（见 skill 工具返回的 "Base directory"），
  用宿主 read 工具直接读取。
- **辅助脚本**：在 document_author 的 python 脚本内 import，路径固定为
  `/skills/document-author-xlsx/scripts/xlsx_helpers.py`：
  ```python
  import sys; sys.path.insert(0, "/skills/document-author-xlsx/scripts")
  import xlsx_helpers as xh
  ```

## 执行流程（新建）
1. 起草 python 脚本（lang: "python"），用 openpyxl。
2. 调 `document_author`：`{lang: "python", script: <代码>, outputs: [{path, format: "xlsx"}]}`。
   脚本里输出到 `/out/文件名.xlsx`。
3. 工具自动跑 document_inspect——核对工作表名与数据区域。

## 新建模板（起点）
```python
import sys; sys.path.insert(0, "/skills/document-author-xlsx/scripts")
import xlsx_helpers as xh
import openpyxl

wb = openpyxl.Workbook()
ws = wb.active; ws.title = "数据"
ws.append(["试件", "厚度", "结论"])
ws.append(["P-001", 12.5, "合格"])
xh.set_column_widths(ws, {"A": 16, "B": 12})
xh.set_number_formats(ws, {"B": "0.00"})
ws2 = xh.add_sheet_with_widths(wb, "汇总",
    [["合格数", '=COUNTIF(数据!C:C,"合格")']], freeze="A2")
wb.save("/out/文件名.xlsx")
```

## 编辑已有文件
1. `inputs: ["/path/to/原文件.xlsx"]`（沙箱内 `/in/原文件.xlsx`）。
2. 脚本：`wb = openpyxl.load_workbook("/in/原文件.xlsx")` → 修改 →
   `wb.save("/out/文件名.xlsx")`。细节见 references/edit-existing.md。
3. outputs 指向新位置；覆盖原路径需显式 `overwrite: true`（自动备份）。

## 辅助函数（xh.*，每个都有冒烟测试）
- `xh.add_sheet_with_widths(wb, name, rows, widths, freeze)` — 建表+列宽+冻结
- `xh.set_column_widths(ws, {"A": 16})` — 列宽
- `xh.freeze_header(ws, header_row=1)` — 冻结表头
- `xh.set_number_formats(ws, {"B": "0.00"})` — 数字格式
- `xh.set_formula(ws, "B1", "=SUM(...)")` — 写公式
- `xh.append_rows(ws, rows)` — 追加行
- `xh.style_header(ws, row=1)` — 表头深底白字 + 冻结 · `xh.autofit_columns(ws)` — 按内容估列宽（中文按双宽）
- `xh.add_table(ws, "A1:D20", "Sales")` — Excel 表（筛选、条纹行）· `xh.border_all(ws, "A1:D20")`
- `xh.add_chart(ws, "column"|"bar"|"line"|"pie", "B1:C13", "A2:A13", "F2", title=)` — 原生图表（随数据更新）
- `xh.mark_inputs(ws, ["B3:B9"])` — 硬编码输入蓝字（财务模型约定：输入蓝、公式黑、跨表链接绿 `xh.LINK_FONT`、待填黄底 `xh.KEY_FILL`）

## 硬性规则
- 公式以 = 开头写入；openpyxl 本身不计算公式。每个 xlsx 输出都会做**公式检查**（LibreOffice 在沙箱内计算）：结果里的 `formula_check` 给出公式数、**错误单元格**（#DIV/0! / #REF! / #NAME? 等）和部分计算值。
  - 有错误单元格时先修正公式再交付；
  - 需要把计算结果存进文件（让 pandas 或其他不重算的程序也读得到值）时，加 `recalculate: true`；
  - `formula_check.unavailable` 表示没装 LibreOffice：这时向用户报告公式值前先声明"公式未重算"。
- **公式能验算才交付**：
  - 用公式，不要在 python 里算好再写死数值（改输入时表格要能重算）；
  - 2007 以后的新函数必须带前缀写入：`_xlfn.TEXTJOIN`、`_xlfn.CONCAT`、`_xlfn.IFS`、`_xlfn.SWITCH`、`_xlfn.MAXIFS`、`_xlfn.MINIFS`、
    `_xlfn.STDEV.S` 等（openpyxl 原样写入公式文本，不带前缀 Excel 显示 #NAME?；质检会点名）；
  - 不要用 XLOOKUP / XMATCH / FILTER / SORT / UNIQUE / SEQUENCE / LET / LAMBDA 等动态数组函数：这里的 LibreOffice 算不了（无法校验），
    openpyxl 也写不出溢出元数据；查找用 INDEX/MATCH，排序去重筛选在 python 里做好再写入；
  - 先写 2–3 个公式确认取到的值对，再铺满整列（没有错误值 ≠ 引用正确）；
  - 引用带空格的工作表名要加引号：`='输入 参数'!$B$5`；
  - 编辑已有文件：找到它的输入单元格（颜色/底纹标记），只改那里，不动已有公式；`.xlsm` 用 `load_workbook(path, keep_vba=True)`；
    含外部链接（`[1]Sheet!A1`）的文件，openpyxl 保存会丢掉缓存值 → 先把这些值复制出来，质检和防丢失检查都会提示。
- 读工作簿：`document_read` 每个工作表一页，公式单元格显示为 `值 [=公式]`（没有缓存值的由 LibreOffice 现算并注明）；
  `document_extract {kind:"sheet", format:"csv"}` 取值，`format:"formulas"` 取公式。
- 多工作表用 create_sheet；列宽/冻结/格式细节见
  references/formulas-and-sheets.md。
- 输出路径必须以 .xlsx 结尾；禁止访问网络；只写 /out。
- 编辑已有文件：用 `openpyxl.load_workbook("/in/x.xlsx")` 改后 save（openpyxl 3.1.5 实测保留图表与图片），不要把内容提取出来再新建文件。工具会比较图片、图表、嵌入对象、批注、备注、页眉页脚、幻灯片/工作表数量，覆盖原文件时这些部件变少会报 `LOSS_DETECTED` 并拒绝写入（原文件不动），确属有意删除才加 `allow_loss: true` 并告诉用户删了什么；另存为新文件时只给 ⚠ 警告（做摘要/拆分是正常的，若本意是编辑副本则说明丢了内容）。
