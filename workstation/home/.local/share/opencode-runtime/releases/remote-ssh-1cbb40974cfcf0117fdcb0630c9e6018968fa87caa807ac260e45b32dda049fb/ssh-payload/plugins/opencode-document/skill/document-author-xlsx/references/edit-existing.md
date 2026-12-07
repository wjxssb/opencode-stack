# 编辑已有 xlsx

相对本文件所在目录（base directory）用 read 工具读取本参考。

1. `document_author` 的 inputs 带上原文件：`inputs: ["/path/to/原.xlsx"]`
   （沙箱内出现在 `/in/原.xlsx`，只读）。
2. 脚本骨架（lang: "python"）：

```python
import openpyxl
wb = openpyxl.load_workbook("/in/原.xlsx")
ws = wb["数据"]
ws.append(["P-003", 10.0, "合格"])          # 追加行
ws["E1"] = "备注"                            # 新列
wb.save("/out/修改后.xlsx")
```

3. outputs: `[{path: "<新位置>", format: "xlsx"}]`；覆盖原路径需显式
   `overwrite: true`（自动备份到 ~/backups/controlled-writes）。
4. 生成后工具自动跑 document_inspect——核对工作表名与数据区域
   （如 A1:C3 → A1:E4）。

## 公式的重要限制（必读）
- openpyxl **只写入公式字符串，不计算**；单元格里存的是 `=COUNTIF(...)` 文本。
- 保存后 document_author 自动做公式检查（`formula_check`：错误单元格 + 计算值样例）；
  需要文件里带计算结果时加 `recalculate: true`。
- `formula_check.unavailable`（未装 LibreOffice）时，向用户报告公式结果前先声明"公式未重算"。
- 读已有公式的字符串：`ws["B1"].value` 得到 `=...` 文本（非结果）。
