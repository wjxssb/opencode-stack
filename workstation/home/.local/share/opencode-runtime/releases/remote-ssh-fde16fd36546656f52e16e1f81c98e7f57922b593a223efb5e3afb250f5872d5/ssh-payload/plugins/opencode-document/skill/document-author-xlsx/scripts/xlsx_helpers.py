"""自写受审辅助：xlsx 列宽/冻结/格式/公式/追加。沙箱内
/skills/document-author-xlsx/scripts/xlsx_helpers.py。

用法（在 document_author 的 python 脚本内）：
    import sys
    sys.path.insert(0, "/skills/document-author-xlsx/scripts")
    import xlsx_helpers as xh

注意：openpyxl 只写入公式字符串，不计算公式值；读取端（Excel/WPS/LibreOffice）
打开时才重算。不要在脚本里读公式的"计算结果"。
"""
import openpyxl


def add_sheet_with_widths(wb, name, rows, widths=None, freeze=None):
    ws = wb.create_sheet(name)
    for row in rows:
        ws.append(row)
    for col, w in (widths or {}).items():
        ws.column_dimensions[col].width = w
    if freeze:
        ws.freeze_panes = freeze
    return ws


def set_column_widths(ws, widths):
    """widths: {"A": 16, "B": 12, ...}（按字符数）。"""
    for col, w in widths.items():
        ws.column_dimensions[col].width = float(w)
    return ws


def freeze_header(ws, header_row=1):
    """冻结表头（滚动时首行/首列固定）。"""
    from openpyxl.utils import get_column_letter
    ws.freeze_panes = f"A{header_row + 1}"
    return ws


def set_number_formats(ws, formats):
    """数字格式：formats: {"B": "0.00", "C": "0%", "D": "yyyy-mm-dd"}。"""
    for col_letter, fmt in formats.items():
        for cell in ws[col_letter]:
            cell.number_format = fmt
    return ws


def set_formula(ws, cell, formula):
    """写公式（以 = 开头）。openpyxl 不计算——读取端打开时重算。"""
    ws[cell] = formula if str(formula).startswith("=") else f"={formula}"
    return ws[cell]


def append_rows(ws, rows):
    """编辑已有工作表：在数据区末尾追加行。"""
    for row in rows:
        ws.append(row)
    return ws


# ---------------------------------------------------------------------------
# v3: native charts, header / table styling, widths, input-cell convention
# ---------------------------------------------------------------------------
from openpyxl.chart import BarChart, LineChart, PieChart, Reference
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

INPUT_FONT = Font(color="0000FF")          # hard-coded inputs / assumptions
LINK_FONT = Font(color="008000")           # links to other sheets
KEY_FILL = PatternFill("solid", fgColor="FFFF00")  # cells the user should review / fill


def style_header(ws, row=1, fill="1F2A44", color="FFFFFF", bold=True, freeze=True):
    """表头行：深色底白字加粗，冻结在表头下方。"""
    for c in ws[row]:
        if c.value is None:
            continue
        c.font = Font(bold=bold, color=color)
        c.fill = PatternFill("solid", fgColor=fill)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    if freeze:
        ws.freeze_panes = ws.cell(row=row + 1, column=1)


def autofit_columns(ws, min_width=6, max_width=60):
    """按内容估算列宽（CJK 字符按 2 个宽度计）。公式列按公式文本估算，偏宽属正常。"""
    widths = {}
    for row in ws.iter_rows():
        for c in row:
            if c.value is None:
                continue
            s = str(c.value)
            w = sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)
            widths[c.column_letter] = max(widths.get(c.column_letter, 0), w)
    for col, w in widths.items():
        ws.column_dimensions[col].width = max(min_width, min(max_width, w + 2))


def add_table(ws, ref, name, style="TableStyleMedium2"):
    """把区域变成 Excel 表（筛选按钮、条纹行、结构化引用）。name 不能有空格。"""
    t = Table(displayName=name, ref=ref)
    t.tableStyleInfo = TableStyleInfo(name=style, showRowStripes=True)
    ws.add_table(t)
    return t


def mark_inputs(ws, cells):
    """财务模型约定：硬编码输入用蓝字（公式保持黑字）。cells: ["B3", "B4:B9"]"""
    for ref in cells:
        rng = ws[ref]
        rows = rng if isinstance(rng, tuple) else ((rng,),)
        for r in rows:
            for c in (r if isinstance(r, tuple) else (r,)):
                c.font = INPUT_FONT


def add_chart(ws, kind, data_ref, cats_ref, anchor, title=None, y_title=None, x_title=None,
              width=18, height=9, titles_from_data=True, style=10):
    """原生图表（随数据更新）。kind: bar | column | line | pie。
    data_ref / cats_ref 如 "B1:C13" / "A2:A13"（data 含表头行时 titles_from_data=True）。"""
    from openpyxl.utils.cell import range_boundaries
    def ref(r):
        c1, r1, c2, r2 = range_boundaries(r)
        return Reference(ws, min_col=c1, min_row=r1, max_col=c2, max_row=r2)
    if kind in ("bar", "column"):
        ch = BarChart()
        ch.type = "bar" if kind == "bar" else "col"
    elif kind == "line":
        ch = LineChart()
    elif kind == "pie":
        ch = PieChart()
    else:
        raise ValueError("kind must be bar|column|line|pie")
    ch.add_data(ref(data_ref), titles_from_data=titles_from_data)
    ch.set_categories(ref(cats_ref))
    if title:
        ch.title = title
    if kind != "pie":
        if y_title:
            ch.y_axis.title = y_title
        if x_title:
            ch.x_axis.title = x_title
    ch.width, ch.height, ch.style = width, height, style
    ws.add_chart(ch, anchor)
    return ch


def border_all(ws, ref, color="C5CBD3"):
    side = Side(style="thin", color=color)
    for row in ws[ref]:
        for c in row:
            c.border = Border(left=side, right=side, top=side, bottom=side)
