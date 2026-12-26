"""Allocate space for indivisible values in an editable, flowing Word table."""
import math
import re


_AMOUNT = re.compile(r'[\s\d,.，:：%％$¥￥€£+\-−()（）/]+\Z')


def plan_scan_columns(table, widths, padding, header_rows, body_size, header_size):
    """Borrow slack from nearby columns without changing the table's total width."""
    import pymupdf as p

    normal, bold = p.Font('helv'), p.Font('hebo')
    minimum = [w*.65 for w in widths]
    required = list(widths)
    # Text on the PDF was fitted to a different font. Re-evaluate the
    # space at Word's standard editable font size, keeping numeric strings
    # together even in narrow columns next to a wide percentage column.
    allowances = {}
    for cell in table.cells:
        if not cell.text or cell.col_span != 1:
            continue
        col = cell.col
        header = cell.row < header_rows
        font = bold if header or cell.style.bold else normal
        size = header_size if header else body_size
        # An ideographic character usually occupies a full em. The Latin
        # style uses Arial, with metrics close to Helvetica.
        def length(text):
            latin = text if text.isascii() else ''.join(c for c in text if c.isascii())
            return font.text_length(latin, fontsize=size) + (len(text)-len(latin))*size

        lines = [s.strip() for s in cell.text.splitlines() if s.strip()]
        if not lines:
            continue
        extra = 2*padding + 1.5
        desired = max(length(s) for s in lines) + extra
        allowances[cell.row, col] = desired
        numeric = all(_AMOUNT.fullmatch(s) and any(c.isdigit() for c in s) for s in lines)
        # Keep short labels on one line. A longer heading already wraps,
        # so reserve its longest word and its estimated current line count.
        floor = desired
        if not numeric and desired > widths[col]:
            available = max(1, widths[col]-extra)
            lines_needed = math.ceil((desired-extra)/available)
            words = re.findall(r'[a-zA-Z0-9]+-?|[^\s]', cell.text)
            floor = max((desired-extra)/lines_needed, max(map(length,words), default=0)) + extra
        minimum[col] = max(minimum[col], min(widths[col],floor))
        if numeric:
            required[col] = max(required[col], desired)
    result = list(widths)
    for col in sorted(range(len(widths)), key=lambda c:required[c]-widths[c]):
        need = required[col]-widths[col]
        if need <= 0 or need > widths[col]*.65:
            continue
        donors = [i for i, w in enumerate(result) if w > minimum[i] and required[i] <= widths[i]]
        if sum(result[i]-minimum[i] for i in donors) < need:
            continue
        for i in sorted(donors, key=lambda i:(abs(i-col), minimum[i]-result[i])):
            transfer = min(need, result[i]-minimum[i])
            result[i] -= transfer
            result[col] += transfer
            need -= transfer
            if need <= 0:
                break
    return result, allowances
