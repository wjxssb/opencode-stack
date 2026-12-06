# xlsx 公式与工作表参考

相对本文件所在目录（base directory）用 read 工具读取本参考；
辅助脚本在 document_author 脚本内 import（路径 /skills/...，见 SKILL.md）。

## 公式
```python
xh.set_formula(ws2, "B1", '=COUNTIF(数据!C:C,"合格")')
xh.set_formula(ws2, "B2", "=SUM(数据!B:B)")
```
- **openpyxl 不计算公式**：单元格只存公式文本。
- document_author 对每个 xlsx 输出做公式检查（LibreOffice 计算）：看 `formula_check.errors` 与 `sample`；
  `recalculate: true` 把计算结果写进文件。未安装 LibreOffice 时（`formula_check.unavailable`）结果以 Excel 打开为准。

## 数字格式
```python
xh.set_number_formats(ws, {"B": "0.00", "C": "0.0%", "D": "yyyy-mm-dd"})
```

## 列宽
```python
xh.set_column_widths(ws, {"A": 16, "B": 12, "C": 10})
```

## 冻结窗格
```python
xh.freeze_header(ws, header_row=1)   # 等价于 ws.freeze_panes = "A2"
ws2.freeze_panes = "B2"              # 冻结首行+首列
```

## 多个工作表
```python
ws2 = wb.create_sheet("汇总")        # 新表（追加到末尾）
wb.move_sheet("汇总", offset=-1)     # 调整顺序
names = wb.sheetnames                # ["数据", "汇总"]
```
- 跨表引用公式：`=COUNTIF(数据!C:C,"合格")`（中文表名直接写）。

## 编辑已有工作表
```python
xh.append_rows(ws, [["P-003", 10.0, "合格"]])
```

## 注意
- 新建工作簿时 `wb.active` 是默认表，先 `ws.title = "数据"` 再写入。
- 数值直接写数字（12.5），不要写字符串（"12.5"）。
