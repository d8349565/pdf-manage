"""Numbered balloon artwork: geometry, numbering and vector appearances.

A balloon is one square annotation whose appearance stream holds the circle,
the number and the optional leader line. The editable state lives in the
annotation's ``ZhiXuBalloon`` key, so the artwork can be rebuilt after a move,
a page resize or an undo without re-deriving it from the drawing itself.
"""
from __future__ import annotations

import json
import math

BALLOON_DATA = "ZhiXuBalloon"
LEADER_STYLES = ("straight", "dot", "arrow", "elbow", "elbow-arrow", "elbow-cad")
NUMBER_FORMATS = ("arabic", "letter-upper", "letter-lower")
PRESET_COLORS = ("#E74C3C", "#E67E22", "#F1C40F", "#2ECC71", "#1ABC9C",
                 "#3498DB", "#9B59B6", "#34495E", "#000000")
FONT_NAME = "hebo"  # Helvetica-Bold; numbers and Latin letters need no embedding
LEADER_WIDTH = 1.5
ARROW_SIZE = 6.0
DOT_RADIUS = 2.5
ELBOW_RATIO = 0.7
MIN_SIZE, MAX_SIZE = 2.0, 60.0
MAX_NUMBER, MAX_SUB_NUMBER = 9999, 99
MAX_NOTE = 2000
MAX_METADATA_CHARS = 16384
MAX_ABS_COORD = 1_000_000


def _finite(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def to_letter(number, upper=True):
    """1 -> A, 26 -> Z, 27 -> AA; mirrors the spreadsheet column convention."""
    result, remaining = "", int(number)
    while remaining > 0:
        remaining, index = divmod(remaining - 1, 26)
        result = chr(65 + index) + result
    return result if upper else result.lower()


def format_number(number, number_format="arabic"):
    if number_format == "letter-upper":
        return to_letter(number, True)
    if number_format == "letter-lower":
        return to_letter(number, False)
    return str(int(number))


def display_text(number, sub_number=None, number_format="arabic"):
    main = format_number(number, number_format)
    return f"{main}-{int(sub_number)}" if sub_number is not None else main


def font_size_ratio(text):
    """Shrink long labels so the digits stay inside the circle."""
    length = len(text)
    if length <= 2:
        return 0.55
    if length == 3:
        return 0.42
    if length == 4:
        return 0.38
    if length == 5:
        return 0.32
    return 0.28


def is_elbow_style(style):
    return style in ("elbow", "elbow-arrow", "elbow-cad")


def has_elbow_arrow(style):
    return style in ("elbow-arrow", "elbow-cad")


def contrast_color(color):
    """Pick dark or light ink for a filled bubble from its perceived luminance."""
    red, green, blue = color
    luminance = (0.299 * red + 0.587 * green + 0.114 * blue)
    return (0.13, 0.13, 0.13) if luminance > 0.6 else (1.0, 1.0, 1.0)


def hex_to_rgb(value):
    text = str(value).strip().lstrip("#")
    if len(text) != 6:
        raise ValueError("颜色值无效。")
    try:
        return tuple(int(text[i:i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError as exc:
        raise ValueError("颜色值无效。") from exc


def normalize_settings(raw):
    """Validate stored or incoming balloon state; raise ValueError on anything unusable."""
    if not isinstance(raw, dict):
        raise ValueError("球标数据无效。")
    number = raw.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or not 1 <= number <= MAX_NUMBER:
        raise ValueError(f"球标编号须为 1～{MAX_NUMBER} 的整数。")
    sub_number = raw.get("sub_number")
    if sub_number is not None and (not isinstance(sub_number, int) or isinstance(sub_number, bool)
                                   or not 1 <= sub_number <= MAX_SUB_NUMBER):
        raise ValueError(f"球标子编号须为 1～{MAX_SUB_NUMBER} 的整数。")
    number_format = raw.get("number_format", "arabic")
    if number_format not in NUMBER_FORMATS:
        raise ValueError("球标编号格式无效。")
    size = raw.get("size")
    if not _finite(size) or not MIN_SIZE <= float(size) <= MAX_SIZE:
        raise ValueError(f"球标大小须在 {MIN_SIZE:g}～{MAX_SIZE:g} pt 之间。")
    color = raw.get("color")
    if (not isinstance(color, (list, tuple)) or len(color) != 3
            or not all(_finite(channel) and 0 <= channel <= 1 for channel in color)):
        raise ValueError("球标颜色无效。")
    for key in ("bubble", "target"):
        point = raw.get(key)
        if (not isinstance(point, (list, tuple)) or len(point) != 2
                or not all(_finite(value) and abs(value) <= MAX_ABS_COORD for value in point)):
            raise ValueError("球标位置无效。")
    leader_style = raw.get("leader_style")
    if leader_style is not None and leader_style not in LEADER_STYLES:
        raise ValueError("球标引线样式无效。")
    note = raw.get("note", "")
    if not isinstance(note, str) or len(note) > MAX_NOTE:
        raise ValueError(f"球标备注不能超过 {MAX_NOTE} 个字符。")
    return dict(number=int(number), sub_number=None if sub_number is None else int(sub_number),
                number_format=number_format, size=float(size),
                color=tuple(float(channel) for channel in color),
                filled=bool(raw.get("filled", True)), plain_number=bool(raw.get("plain_number", False)),
                leader_style=leader_style, note=note,
                bubble=(float(raw["bubble"][0]), float(raw["bubble"][1])),
                target=(float(raw["target"][0]), float(raw["target"][1])))


def decode_balloon_settings(kind, value):
    """Do not trust private annotation keys read from an external PDF."""
    if kind != "string" or not isinstance(value, str) or len(value) > MAX_METADATA_CHARS:
        return None
    try:
        return normalize_settings(json.loads(value))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None


def balloon_settings(page, annot):
    """Read the stored balloon state, or None when the annotation is not a balloon."""
    return decode_balloon_settings(*page.parent.xref_get_key(annot.xref, BALLOON_DATA))


def radius_of(settings):
    """A plain number has no circle, so its leader stops at a quarter of the box."""
    return settings["size"] * 0.25 if settings["plain_number"] else settings["size"] / 2


def leader_geometry(settings):
    """Return the leader as visible-page segments plus optional dot/arrow decoration.

    Each segment is ((x0, y0), (x1, y1)); the arrow barbs are two extra segments
    that meet at the target point.
    """
    style = settings["leader_style"]
    if style is None:
        return []
    (bx, by), (tx, ty) = settings["bubble"], settings["target"]
    radius = radius_of(settings)
    dx, dy = bx - tx, by - ty
    length = math.hypot(dx, dy)
    if length <= radius + 0.5:
        return []
    if is_elbow_style(style):
        edge_x = bx - radius if tx < bx else bx + radius
        knee_x = tx + (edge_x - tx) * ELBOW_RATIO
        segments = [((tx, ty), (knee_x, by)), ((knee_x, by), (edge_x, by))]
        if has_elbow_arrow(style):
            segments += _arrow_barbs((tx, ty), (knee_x, by))
        return segments
    unit_x, unit_y = dx / length, dy / length
    edge = (bx - unit_x * radius, by - unit_y * radius)
    segments = [((tx, ty), edge)]
    if style == "dot":
        segments.append(("dot", (tx, ty)))
    elif style == "arrow":
        segments += _arrow_barbs((tx, ty), edge)
    return segments


def _arrow_barbs(tip, towards):
    """Two barbs opening back along the leader, drawn from the target point."""
    angle = math.atan2(tip[1] - towards[1], tip[0] - towards[0])
    spread = math.pi / 7
    return [(tip, (tip[0] - ARROW_SIZE * math.cos(angle - spread),
                   tip[1] - ARROW_SIZE * math.sin(angle - spread))),
            (tip, (tip[0] - ARROW_SIZE * math.cos(angle + spread),
                   tip[1] - ARROW_SIZE * math.sin(angle + spread)))]


def bounds(settings, padding=3.0):
    """Visible-page rectangle covering the bubble, its label and the leader."""
    import pymupdf as p
    (bx, by), (tx, ty) = settings["bubble"], settings["target"]
    half = max(radius_of(settings), settings["size"] / 2)
    xs = [bx - half, bx + half, tx]
    ys = [by - half, by + half, ty]
    return p.Rect(min(xs) - padding, min(ys) - padding, max(xs) + padding, max(ys) + padding)


def _appearance_document(settings, area):
    """Draw the balloon on a scratch page laid out in visible-page coordinates."""
    import pymupdf as p
    color = settings["color"]
    offset_x, offset_y = area.x0, area.y0

    def local(point):
        return p.Point(point[0] - offset_x, point[1] - offset_y)

    document = p.open()
    try:
        page = document.new_page(width=area.width, height=area.height)
        shape = page.new_shape()
        if not settings["plain_number"]:
            shape.draw_circle(local(settings["bubble"]), radius_of(settings))
            if settings["filled"]:
                shape.finish(color=color, fill=color, width=LEADER_WIDTH)
            else:
                shape.finish(color=color, width=2.0)
        for segment in leader_geometry(settings):
            if segment[0] == "dot":
                shape.draw_circle(local(segment[1]), DOT_RADIUS)
                shape.finish(color=color, fill=color, width=0)
                continue
            shape.draw_line(local(segment[0]), local(segment[1]))
            shape.finish(color=color, width=LEADER_WIDTH)
        shape.commit()
        text = display_text(settings["number"], settings["sub_number"], settings["number_format"])
        font_size = settings["size"] * font_size_ratio(text)
        text_width = p.get_text_length(text, fontname=FONT_NAME, fontsize=font_size)
        if settings["plain_number"]:
            ink = color
        elif settings["filled"]:
            ink = contrast_color(color)
        else:
            ink = color
        page.insert_text(local((settings["bubble"][0] - text_width / 2,
                                settings["bubble"][1] + font_size * 0.35)),
                         text, fontname=FONT_NAME, fontsize=font_size, color=ink)
        return document
    except Exception:
        document.close()
        raise


def _store(page, annot, settings):
    import pymupdf as p
    page.parent.xref_set_key(annot.xref, BALLOON_DATA,
                             p.get_pdf_str(json.dumps(settings, ensure_ascii=False)))


def _paint(page, annot, settings):
    """Replace the annotation artwork and bounds with a freshly drawn balloon."""
    import pymupdf as p
    from app.pdfmarks import set_appearance
    from app.pdfstructure import page_pdf_matrix
    area = bounds(settings)
    annot.set_border(width=0)
    annot.set_colors(stroke=(), fill=())
    annot.set_flags(annot.flags | p.PDF_ANNOT_IS_PRINT)
    annot.update()
    # add_*_annot grows the rectangle by the default border width, and the Rect
    # key is stored in PDF space. Pin it so the artwork maps 1:1 onto the
    # visible-page area instead of being scaled into a slightly larger box.
    to_pdf = page.rotation_matrix * ~page_pdf_matrix(page)
    corners = [p.Point(x, y) * to_pdf for x in (area.x0, area.x1) for y in (area.y0, area.y1)]
    x0 = min(point.x for point in corners)
    x1 = max(point.x for point in corners)
    y0 = min(point.y for point in corners)
    y1 = max(point.y for point in corners)
    page.parent.xref_set_key(annot.xref, "Rect",
                             f"[{x0:.6f} {y0:.6f} {x1:.6f} {y1:.6f}]")
    with _appearance_document(settings, area) as scratch:
        if page.rotation:
            with p.open() as canonical:
                target = canonical.new_page(width=area.width, height=area.height)
                target.show_pdf_page(target.rect, scratch, 0, rotate=page.rotation)
                set_appearance(page, annot, canonical)
        else:
            set_appearance(page, annot, scratch)
    _store(page, annot, settings)


def _fit_page(page, settings):
    """Keep the bubble and its target inside the visible page."""
    import pymupdf as p
    visible = page.rect
    result = dict(settings)
    for key in ("bubble", "target"):
        x, y = result[key]
        result[key] = (min(max(x, visible.x0), visible.x1), min(max(y, visible.y0), visible.y1))
    return result


def add_balloon(page, edit):
    """Create a balloon from a PageEdit('balloon'); returns the annotation id."""
    import pymupdf as p
    from app.pdfedits import available_annotation_id
    settings = normalize_settings(dict(edit.details))
    settings = _fit_page(page, settings)
    identifier = edit.annotation_id
    annot = page.add_rect_annot(bounds(settings))
    if identifier:
        reserved = {name for _, _, name in page.annot_xrefs()}
        identifier = available_annotation_id(identifier, reserved)
        page.parent.xref_set_key(annot.xref, "NM", p.get_pdf_str(identifier))
    annot.set_info(content=settings["note"])
    _paint(page, annot, settings)
    return identifier


def update_balloon(page, edit):
    """Rewrite an existing balloon's state and artwork in place."""
    import pymupdf as p
    from app.pdfedits import iter_annotations
    annot = next((a for a in iter_annotations(page) if a.info.get("id") == edit.annotation_id), None)
    if annot is None:
        raise ValueError("要修改的球标已不存在。")
    if balloon_settings(page, annot) is None:
        raise ValueError("该批注不是球标，请使用对应的工具修改。")
    settings = normalize_settings(dict(edit.details))
    settings = _fit_page(page, settings)
    annot.set_info(content=settings["note"])
    _paint(page, annot, settings)
    return edit.annotation_id


def move_balloon(page, edit):
    """Reposition a balloon, keeping size, colour and numbering.

    ``details['bubble']`` and ``details['target']`` give the new visible-page
    positions; omitted entries keep their current value, so dragging the bubble
    alone leaves the leader anchored on its original target.
    """
    from app.pdfedits import iter_annotations
    annot = next((a for a in iter_annotations(page) if a.info.get("id") == edit.annotation_id), None)
    if annot is None:
        raise ValueError("要移动的球标已不存在。")
    settings = balloon_settings(page, annot)
    if settings is None:
        raise ValueError("该批注不是球标。")
    details = dict(edit.details)
    for key in ("bubble", "target"):
        point = details.get(key)
        if point is None:
            continue
        if (not isinstance(point, (list, tuple)) or len(point) != 2
                or not all(_finite(value) and abs(value) <= MAX_ABS_COORD for value in point)):
            raise ValueError("球标目标位置无效。")
        settings[key] = (float(point[0]), float(point[1]))
    _paint(page, annot, _fit_page(page, settings))
    return edit.annotation_id


def scale_settings(settings, matrix, scale):
    """Remap balloon state for a resized or rotated page (visible-page coordinates)."""
    import pymupdf as p
    result = dict(settings)
    result["size"] = max(MIN_SIZE, min(MAX_SIZE, settings["size"] * scale))
    for key in ("bubble", "target"):
        point = p.Point(*settings[key]) * matrix
        result[key] = (point.x, point.y)
    return result
