"""Page numbering is an output option; input pages stay untouched."""
from __future__ import annotations

from dataclasses import dataclass

from app.i18n import tr


_ALIGN = {"left": 0, "center": 1, "right": 2}


@dataclass(frozen=True)
class PageNumberOptions:
    mode: str = "visible"
    skip: int = 0
    start: int = 1
    format: str = "number"
    position: str = "bottom-center"
    mirror: bool = False
    font_size: float = 10
    margin_mm: float = 10
    label_style: str = "D"
    font_family: str = ""
    color: tuple[float, float, float] = (0, 0, 0)
    header: str = ""
    footer: str = ""
    header_align: str = "left"
    footer_align: str = "left"

    def validate(self, count):
        if self.mode not in ("visible", "labels") or not 0 <= self.skip < count or self.start < 1:
            raise ValueError("请至少保留一页用于编号，起始编号须大于零。")
        if self.format not in ("number", "fraction", "chinese_page", "chinese", "english", "dash", "none"):
            raise ValueError("不支持的页码格式。")
        if self.position not in {f"{v}-{h}" for v in ("top", "bottom") for h in ("left", "center", "right")}:
            raise ValueError("不支持的页码位置。")
        if not 5 <= self.font_size <= 36 or not 2 <= self.margin_mm <= 40:
            raise ValueError("页码字号须为 5～36 pt，距边距离须为 2～40 mm。")
        if self.label_style not in ("D", "r", "R", "a", "A"):
            raise ValueError("不支持的阅读器页码标签。")
        if self.mode == "labels":
            return
        if self.format == "none" and not (self.header.strip() or self.footer.strip()):
            raise ValueError(tr('请填写页眉或页脚，或选择页码格式。'))
        if self.header_align not in _ALIGN or self.footer_align not in _ALIGN:
            raise ValueError("不支持的页眉或页脚对齐方式。")
        if len(self.color) != 3 or not all(0 <= value <= 1 for value in self.color):
            raise ValueError("页码颜色无效。")
        if any(len(value.splitlines()) > 1 for value in (self.header, self.footer)):
            raise ValueError("页眉和页脚各限一行。")

    def text(self, number, total):
        return {
            "number": str(number), "fraction": f"{number} / {total}",
            "chinese_page": f"第 {number} 页",
            "chinese": f"第 {number} 页，共 {total} 页",
            "english": f"Page {number} of {total}", "dash": f"- {number} -", "none": "",
        }[self.format]


def _number_font(options):
    import pymupdf as p
    if options.font_family:
        from app.systemfonts import installed_font_buffer
        buffer = installed_font_buffer(options.font_family)
        if buffer:
            try:
                return p.Font(fontbuffer=buffer), buffer
            except (RuntimeError, ValueError):
                pass
        raise ValueError(tr('无法嵌入所选字体，请改用“自动”或其他字体。'))
    if not (options.header + options.footer + options.text(1, 1)).isascii():
        from app.pdfedits import cjk_font_buffer
        return p.Font("cjk"), cjk_font_buffer()
    return p.Font("helv"), None


def _page_lines(options, text, index):
    lines = {}
    for edge, align, value in (("top", options.header_align, options.header),
                               ("bottom", options.footer_align, options.footer)):
        if value.strip():
            lines[edge, align] = value.strip().expandtabs()
    if text:
        edge, align = options.position.split("-")
        if options.mirror:
            align = "right" if index % 2 == 0 else "left"
        prefix = lines.get((edge, align))
        lines[edge, align] = f"{prefix}  {text}" if prefix else text
    return lines


def stamp_number(page, text, options, index, *, typeface=None):
    import pymupdf as p
    margin = options.margin_mm * 72 / 25.4
    width, height = page.rect.width, page.rect.height
    box_height = options.font_size * 2
    lines = _page_lines(options, text, index)
    edges = {edge for edge, _ in lines}
    if width <= 2 * margin or height <= 2 * margin + box_height * len(edges):
        raise ValueError(f"第 {index + 1} 页太小，无法在指定边距内添加页码。")
    face, buffer = typeface or _number_font(options)
    font = "helv"
    if buffer:
        # A previously numbered PDF may already contain a subset with this name.
        resources = {item[4] for item in page.get_fonts()}
        font = "ZhiXuNumber"
        while font in resources:
            font += "_"
        page.insert_font(fontname=font, fontbuffer=buffer)
    # page.rect includes UserUnit scaling; text insertion uses unscaled PDF units.
    media = page.mediabox
    crop = page.cropbox & p.Rect(media.x0, 0, media.x1, media.height)
    unit = width / (crop.height if page.rotation % 180 else crop.width)
    occupied = {}
    for (edge, align), value in lines.items():
        if not all(face.has_glyph(ord(char)) for char in value):
            raise ValueError(tr('字体不支持部分文字，请更换字体或修改文字。'))
        length = face.text_length(value, fontsize=options.font_size)
        available = width - 2 * margin
        left = (available - length) * _ALIGN[align] / 2
        right = left + length
        if edge in occupied:
            start, end = occupied[edge]
            if min(end, right) + options.font_size / 2 > max(start, left):
                raise ValueError(tr('第 {p0} 页的文字与页码重叠，请调整对齐方式或缩短文字。', p0=index + 1))
        occupied[edge] = left, right
        y = margin if edge == "top" else height - margin - box_height
        visible = p.Rect(margin, y, width - margin, y + box_height)
        if length > available or page.insert_textbox(visible / unit * page.derotation_matrix, value,
                fontname=font, fontsize=options.font_size / unit, color=options.color,
                align=_ALIGN[align], rotate=page.rotation) < 0:
            raise ValueError(tr('第 {p0} 页放不下文字，请缩短文字或减小字号、边距。', p0=index + 1))
    return bool(buffer)


def apply_page_numbers(doc, options, progress_callback=None, cancel=None):
    from app.output import check_cancel
    options.validate(doc.page_count)
    if options.mode == "labels":
        rules = [{"startpage": 0, "prefix": "", "style": ""}] if options.skip else []
        rules.append({"startpage": options.skip, "prefix": "", "style": options.label_style,
                      "firstpagenum": options.start})
        doc.set_page_labels(rules)
        return False
    subset = False
    total = doc.page_count - options.skip
    typeface = _number_font(options)
    for index in range(options.skip, doc.page_count):
        check_cancel(cancel)
        subset |= stamp_number(doc[index], options.text(options.start + index - options.skip, total), options,
                               index, typeface=typeface)
        if progress_callback:
            progress_callback(index - options.skip + 1, total, "正在添加页码")
    return subset
