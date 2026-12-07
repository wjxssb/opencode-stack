"""Fixed document_create schema renderer; executed only in its bwrap workspace."""
import json
from pathlib import Path
import sys


def docx(spec, output):
    from docx import Document
    document = Document()
    if spec.get("title"):
        document.add_heading(str(spec["title"]), 0)
    for block in spec.get("blocks", []):
        kind = block["type"]
        if kind == "heading":
            document.add_heading(str(block.get("text", "")), max(0, min(9, int(block.get("level", 1)))))
        elif kind == "para":
            document.add_paragraph(str(block.get("text", "")))
        elif kind == "bullets":
            for text in block.get("items", []):
                document.add_paragraph(str(text), style="List Bullet")
        elif kind == "table":
            rows = block.get("rows", [])
            if rows:
                table = document.add_table(rows=len(rows), cols=max(map(len, rows)))
                table.style = "Table Grid"
                for row, cells in zip(table.rows, rows):
                    for cell, value in zip(row.cells, cells):
                        cell.text = str(value)
        else:
            raise ValueError("unsupported docx block")
    document.save(output)


def pptx(spec, output):
    from pptx import Presentation
    from pptx.util import Inches
    presentation = Presentation()
    for record in spec.get("slides", []):
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = str(record.get("title", ""))
        text = slide.placeholders[1].text_frame
        text.clear()
        for index, bullet in enumerate(record.get("bullets", [])):
            paragraph = text.paragraphs[0] if index == 0 else text.add_paragraph()
            paragraph.text = str(bullet)
        if record.get("image"):
            image = Path(record["image"])
            if image.is_absolute() or len(image.parts) != 1 or image.suffix.lower() not in (".png", ".jpg", ".jpeg"):
                raise ValueError("image must be a validated staged basename")
            slide.shapes.add_picture(str(image), Inches(7), Inches(1.5), width=Inches(2.5))
        if record.get("notes"):
            slide.notes_slide.notes_text_frame.text = str(record["notes"])
    presentation.save(output)


def xlsx(spec, output):
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    workbook = Workbook()
    workbook.remove(workbook.active)
    for record in spec.get("sheets", []):
        sheet = workbook.create_sheet(str(record.get("name", "Sheet")))
        for row in record.get("rows", []):
            sheet.append(row)
        widths = record.get("col_widths", [])
        for index, width in enumerate(widths, 1):
            if width is not None:
                sheet.column_dimensions[get_column_letter(index)].width = float(width)
        freeze = record.get("freeze")
        if freeze:
            sheet.freeze_panes = freeze
    if not workbook.worksheets:
        workbook.create_sheet("Sheet")
    workbook.save(output)


if __name__ == "__main__":
    spec = json.loads(Path(sys.argv[1]).read_text())
    output = Path(sys.argv[2])
    if output.parent != Path(".") or output.suffix != "." + spec["format"]:
        raise ValueError("output must be the declared workspace basename")
    {"docx": docx, "pptx": pptx, "xlsx": xlsx}[spec["format"]](spec, str(output))
