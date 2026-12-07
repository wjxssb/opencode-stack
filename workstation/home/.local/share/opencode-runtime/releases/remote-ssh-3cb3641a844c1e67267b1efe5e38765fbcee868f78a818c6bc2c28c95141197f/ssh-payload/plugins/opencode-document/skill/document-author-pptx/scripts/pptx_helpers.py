"""自写受审辅助：pptx 版式/要点/表格/备注。沙箱内
/skills/document-author-pptx/scripts/pptx_helpers.py。

用法（在 document_author 的 python 脚本内）：
    import sys
    sys.path.insert(0, "/skills/document-author-pptx/scripts")
    import pptx_helpers as ph
"""
from pptx.util import Inches, Pt


def add_bullet_slide(prs, title, bullets):
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = title
    tf = s.placeholders[1].text_frame
    tf.text = bullets[0] if bullets else ""
    for b in bullets[1:]:
        tf.add_paragraph().text = b
    return s


def set_16x9(prs):
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)


def add_title_slide(prs, title, subtitle=""):
    """封面页（版式 0：标题+副标题）。"""
    s = prs.slides.add_slide(prs.slide_layouts[0])
    s.shapes.title.text = title
    if subtitle and len(s.placeholders) > 1:
        s.placeholders[1].text = subtitle
    return s


def add_table_slide(prs, title, headers, rows, col_width_inches=None):
    """带表格的页：标题 + 表头 + 数据行。"""
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = title
    nrows, ncols = 1 + len(rows), len(headers)
    left, top = Inches(0.8), Inches(1.8)
    width = Inches(13.333 - 1.6)
    height = Inches(0.4 + 0.35 * (nrows - 1))
    shape = s.shapes.add_table(nrows, ncols, left, top, width, height)
    tbl = shape.table
    if col_width_inches:
        for c, w in enumerate(col_width_inches):
            tbl.columns[c].width = Inches(w)
    for c, h in enumerate(headers):
        tbl.cell(0, c).text = str(h)
    for r, row in enumerate(rows, start=1):
        for c, v in enumerate(row):
            tbl.cell(r, c).text = str(v)
    return s


def add_picture_slide(prs, title, image_path, width_inches=8.0):
    """图片页：标题 + 居中图片（图片经 inputs 传入，/in/名字.png）。"""
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = title
    left = Inches((13.333 - width_inches) / 2)
    s.shapes.add_picture(image_path, left, Inches(1.8), width=Inches(width_inches))
    return s


def set_notes(slide, text):
    """演讲者备注。"""
    slide.notes_slide.notes_text_frame.text = str(text)
    return slide


# ---------------------------------------------------------------------------
# v3: slide structure (duplicate / delete / move), native charts, designed
# building blocks. Coordinates in inches on the 13.333 × 7.5 (16:9) canvas.
# ---------------------------------------------------------------------------
import copy as _copy

from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION, XL_LABEL_POSITION
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.oxml.ns import qn

_R_ATTRS = ("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed",
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id",
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}link")


def duplicate_slide(prs, index, to=None):
    """复制第 index 张（0 起）幻灯片，放到 to（默认紧随其后）。返回新幻灯片。
    图片共用同一媒体；图表 / SmartArt / 嵌入对象也共用原部件（改一个会影响另一个），
    需要独立图表时在新页上重新 add_chart。"""
    src = prs.slides[index]
    new = prs.slides.add_slide(src.slide_layout)
    for shp in list(new.shapes):
        shp._element.getparent().remove(shp._element)
    rid_map = {}
    for rid, rel in src.part.rels.items():
        if rel.reltype.endswith("/slideLayout") or rel.reltype.endswith("/notesSlide"):
            continue
        if rel.is_external:
            rid_map[rid] = new.part.rels.get_or_add_ext_rel(rel.reltype, rel.target_ref)
        else:
            rid_map[rid] = new.part.rels.get_or_add(rel.reltype, rel.target_part)
    tree = new.shapes._spTree
    for el in src.shapes._spTree:
        if el.tag in (qn("p:nvGrpSpPr"), qn("p:grpSpPr")):
            continue
        c = _copy.deepcopy(el)
        for node in c.iter():
            for a in _R_ATTRS:
                v = node.get(a)
                if v in rid_map:
                    node.set(a, rid_map[v])
        tree.append(c)
    bg = src._element.cSld.find(qn("p:bg"))
    if bg is not None:
        new._element.cSld.insert(0, _copy.deepcopy(bg))
    if src.has_notes_slide and src.notes_slide.notes_text_frame.text:
        new.notes_slide.notes_text_frame.text = src.notes_slide.notes_text_frame.text
    move_slide(prs, len(prs.slides) - 1, index + 1 if to is None else to)
    return new


def delete_slide(prs, index):
    """删除第 index 张幻灯片（连同它的关系；孤立的部件保存时不写出）。"""
    lst = prs.slides._sldIdLst
    sid = lst[index]
    prs.part.drop_rel(sid.get(qn("r:id")))
    lst.remove(sid)


def move_slide(prs, old, new):
    """把第 old 张移动到位置 new（0 起）。"""
    lst = prs.slides._sldIdLst
    el = lst[old]
    lst.remove(el)
    lst.insert(new, el)


def rgb(hexstr):
    return RGBColor.from_string(hexstr.lstrip("#").upper())


# a few restrained palettes (primary, secondary, accent, text, background);
# pick one that suits the topic, or build one from the user's brand colours
PALETTES = {
    "ink": ("1F2A44", "5B6B8C", "E4572E", "1F2A44", "FFFFFF"),
    "forest": ("234B3A", "7FA58B", "E0A526", "1E2B24", "FFFFFF"),
    "clay": ("8C3B2E", "D9A48F", "2E5E7E", "2B2220", "FFFFFF"),
    "slate": ("2F3B45", "8A99A6", "13A89E", "22292F", "FFFFFF"),
    "plum": ("4B2E57", "A68BB0", "F2A541", "2A1F30", "FFFFFF"),
}


def text_box(slide, x, y, w, h, text, size=16, bold=False, color="1F2A44", align="left", font=None, anchor="top"):
    """文本框（英寸）。text 可为字符串或段落列表；内边距为 0，便于和形状对齐。"""
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = {"top": MSO_ANCHOR.TOP, "middle": MSO_ANCHOR.MIDDLE, "bottom": MSO_ANCHOR.BOTTOM}[anchor]
    paras = text if isinstance(text, (list, tuple)) else [text]
    for i, t in enumerate(paras):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = {"left": PP_ALIGN.LEFT, "center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT}[align]
        r = p.add_run()
        r.text = str(t)
        r.font.size = Pt(size)
        r.font.bold = bold
        r.font.color.rgb = rgb(color)
        if font:
            r.font.name = font
    return tb


def add_chart(slide, kind, categories, series, x=0.8, y=1.6, w=11.7, h=5.2, palette="ink",
              title=None, labels=True, legend=None, number_format=None, font_size=12):
    """原生图表（可在 PowerPoint 里编辑数据）。kind: bar | column | stacked_column |
    line | pie | doughnut | area | scatter。series: {名称: [数值, ...]}。"""
    kinds = {
        "bar": XL_CHART_TYPE.BAR_CLUSTERED, "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
        "stacked_column": XL_CHART_TYPE.COLUMN_STACKED, "stacked_bar": XL_CHART_TYPE.BAR_STACKED,
        "line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE, "doughnut": XL_CHART_TYPE.DOUGHNUT,
        "area": XL_CHART_TYPE.AREA, "scatter": XL_CHART_TYPE.XY_SCATTER,
    }
    cd = CategoryChartData()
    cd.categories = list(categories)
    for name, vals in series.items():
        cd.add_series(name, list(vals), number_format=number_format)
    gf = slide.shapes.add_chart(kinds[kind], Inches(x), Inches(y), Inches(w), Inches(h), cd)
    ch = gf.chart
    colors = PALETTES.get(palette, PALETTES["ink"])
    ch.font.size = Pt(font_size)
    ch.font.color.rgb = rgb(colors[3])
    if title:
        ch.has_title = True
        ch.chart_title.text_frame.text = title
    else:
        ch.has_title = False
    multi = len(series) > 1 or kind in ("pie", "doughnut")
    ch.has_legend = multi if legend is None else legend
    if ch.has_legend:
        ch.legend.position = XL_LEGEND_POSITION.BOTTOM
        ch.legend.include_in_layout = False
    plot = ch.plots[0]
    seq = [colors[0], colors[2], colors[1], "9AA5B1", "C9B79C", "6C8EAD"]
    if kind in ("pie", "doughnut"):
        for i, pt in enumerate(plot.series[0].points):
            pt.format.fill.solid()
            pt.format.fill.fore_color.rgb = rgb(seq[i % len(seq)])
    else:
        for i, s in enumerate(plot.series):
            fmt = s.format
            if kind == "line":
                fmt.line.color.rgb = rgb(seq[i % len(seq)])
                fmt.line.width = Pt(2.25)
            else:
                fmt.fill.solid()
                fmt.fill.fore_color.rgb = rgb(seq[i % len(seq)])
        try:
            ch.value_axis.has_major_gridlines = True
            ch.value_axis.major_gridlines.format.line.color.rgb = rgb("E3E6EA")
            ch.value_axis.format.line.fill.background()
            ch.category_axis.format.line.color.rgb = rgb("C5CBD3")
        except (AttributeError, ValueError):
            pass
    if labels:
        plot.has_data_labels = True
        dl = plot.data_labels
        dl.font.size = Pt(font_size - 1)
        if number_format:
            dl.number_format = number_format
            dl.number_format_is_linked = False
        if kind in ("column", "bar"):
            dl.position = XL_LABEL_POSITION.OUTSIDE_END
        elif kind in ("stacked_column", "stacked_bar"):
            dl.position = XL_LABEL_POSITION.CENTER
    return gf


def add_chart_slide(prs, title, kind, categories, series, palette="ink", takeaway=None, **kw):
    """标题 + 原生图表 (+ 一句结论)。"""
    s = prs.slides.add_slide(prs.slide_layouts[6])
    colors = PALETTES.get(palette, PALETTES["ink"])
    text_box(s, 0.8, 0.5, 11.7, 0.8, title, size=30, bold=True, color=colors[3])
    top = 1.5
    if takeaway:
        text_box(s, 0.8, 1.25, 11.7, 0.5, takeaway, size=16, color=colors[1])
        top = 1.9
    add_chart(s, kind, categories, series, x=0.8, y=top, w=11.7, h=7.5 - top - 0.5, palette=palette, **kw)
    return s


def add_stat_slide(prs, title, stats, palette="ink"):
    """大数字页：stats = [(数值, 说明), ...]，2–4 个。"""
    s = prs.slides.add_slide(prs.slide_layouts[6])
    colors = PALETTES.get(palette, PALETTES["ink"])
    text_box(s, 0.8, 0.5, 11.7, 0.8, title, size=30, bold=True, color=colors[3])
    n = max(1, len(stats))
    gap = 0.4
    w = (11.7 - gap * (n - 1)) / n
    for i, (value, label) in enumerate(stats):
        x = 0.8 + i * (w + gap)
        card = s.shapes.add_shape(1, Inches(x), Inches(2.3), Inches(w), Inches(3.2))
        card.fill.solid()
        card.fill.fore_color.rgb = rgb("F4F6F8")
        card.line.fill.background()
        card.shadow.inherit = False
        text_box(s, x + 0.3, 2.7, w - 0.6, 1.4, str(value), size=54, bold=True, color=colors[2])
        text_box(s, x + 0.3, 4.2, w - 0.6, 1.0, str(label), size=16, color=colors[1])
    return s


def add_two_column_slide(prs, title, left, right, palette="ink", left_title=None, right_title=None):
    """左右两栏：left / right 为段落列表或 ("image", "/in/x.png")。"""
    s = prs.slides.add_slide(prs.slide_layouts[6])
    colors = PALETTES.get(palette, PALETTES["ink"])
    text_box(s, 0.8, 0.5, 11.7, 0.8, title, size=30, bold=True, color=colors[3])
    for (x, content, head) in ((0.8, left, left_title), (6.97, right, right_title)):
        y = 1.6
        if head:
            text_box(s, x, y, 5.53, 0.5, head, size=20, bold=True, color=colors[0])
            y += 0.7
        if isinstance(content, tuple) and content and content[0] == "image":
            pic = s.shapes.add_picture(content[1], Inches(x), Inches(y), width=Inches(5.53))
            if pic.height > Inches(7.0 - y):
                ratio = Inches(7.0 - y) / pic.height
                pic.height = int(pic.height * ratio)
                pic.width = int(pic.width * ratio)
        else:
            text_box(s, x, y, 5.53, 7.0 - y, content, size=16, color=colors[3])
    return s


def section_slide(prs, title, subtitle=None, palette="ink"):
    """章节过渡页：深色底 + 大标题。"""
    s = prs.slides.add_slide(prs.slide_layouts[6])
    colors = PALETTES.get(palette, PALETTES["ink"])
    bg = s.background.fill
    bg.solid()
    bg.fore_color.rgb = rgb(colors[0])
    text_box(s, 0.8, 2.6, 11.7, 1.2, title, size=40, bold=True, color="FFFFFF")
    if subtitle:
        text_box(s, 0.8, 3.9, 11.7, 0.8, subtitle, size=18, color="DDE3EA")
    return s


def new_deck(template=None, widescreen=True):
    """新演示文稿。默认模板是 4:3；只改 slide_width 不会移动版式里的占位符
    （封面标题会偏左）。这里同时按比例横向缩放母版与版式的形状。"""
    from pptx import Presentation
    prs = Presentation(template) if template else Presentation()
    if widescreen and prs.slide_width != Inches(13.333):
        fx = Inches(13.333) / prs.slide_width
        fy = Inches(7.5) / prs.slide_height
        for master in prs.slide_masters:
            for part in [master] + list(master.slide_layouts):
                for shp in part.shapes:
                    if shp.left is not None and shp.width is not None:
                        shp.left, shp.width = int(shp.left * fx), int(shp.width * fx)
                    if shp.top is not None and shp.height is not None:
                        shp.top, shp.height = int(shp.top * fy), int(shp.height * fy)
        prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    return prs
