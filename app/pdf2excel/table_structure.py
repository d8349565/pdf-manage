"""Infer record structure from typed cells, independent of document or field names."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class TableStructure:
    header_rows: int
    columns: tuple[str, ...]
    last_record: int
    filterable: bool
    total_row: int | None

    def alignment(self, cell):
        if cell.row < self.header_rows:
            return 'center'
        role = self.columns[cell.col]
        if role in ('sequence', 'date'):
            return 'center'
        if role == 'number' or isinstance(cell.value, (int, float)):
            return 'right'
        return 'left'


def table_structure(table, cells):
    first = [c for c in cells if c.row == 0 and c.text.strip()]
    later = [c for c in cells if c.row > 0 and c.text.strip()]
    # An unstyled all-text first record is ambiguous. Require source styling
    # or a consistent change from column labels to typed records below them.
    typed_columns = defaultdict(list)
    for c in later:
        typed_columns[c.col].append(isinstance(c.value, (int, float, date)))
    styled = (any(c.style.bold for c in first) and any(not c.style.bold for c in later)
              or bool(first and first[0].style.fill_color) and
              any(c.style.fill_color != first[0].style.fill_color for c in later))
    typed = any(all(values) for values in typed_columns.values())
    header_rows = int(bool(first and later and all(isinstance(c.value, (str, type(None))) for c in first)
                          and (styled or typed) and (len(first) >= 2 or first[0].col_span > 1)))
    second = [c for c in later if c.row == 1]
    if (header_rows and any(c.col_span > 1 for c in first) and table.row_count > 2
            and len(second) == table.col_count and all(isinstance(c.value, (str, type(None))) for c in second)):
        header_fill = first[0].style.fill_color
        if ((header_fill and all(c.style.fill_color == header_fill for c in second))
                or all(c.style.bold for c in [*first, *second])):
            header_rows = 2
    records = [c for c in [*first, *later] if c.row >= header_rows]
    total_row = None
    if header_rows:
        end = [c for c in records if c.row == table.row_count - 1]
        if any(isinstance(c.value, (int, float)) for c in end) and any(
                c.col <= 1 and ''.join(c.text.casefold().split()).split('(')[0].split('（')[0].rstrip(':：')
                in {'合计', '合計', '总计', '總計', '小计', '小計', 'total', 'subtotal', 'grandtotal'} for c in end):
            total_row = table.row_count - 1
            records = [c for c in records if c.row != total_row]
    columns = defaultdict(list)
    for cell in records:
        columns[cell.col].append(cell)
    roles = []
    for col in range(table.col_count):
        values = [c.value for c in sorted(columns[col], key=lambda c: c.row)]
        if not values:
            role = 'empty'
        elif col == 0 and len(values) >= 3 and values == list(range(1, len(values) + 1)):
            role = 'sequence'
        elif all(isinstance(v, (int, float)) for v in values):
            role = 'number'
        elif all(isinstance(v, date) for v in values):
            role = 'date'
        else:
            role = 'text'
        roles.append(role)
    # Preprinted numbers can extend below the last filled record. Keep every
    # row on the sheet, but end the filter at the last row with business data.
    index_label = next((c.text.strip().casefold().rstrip('.') for c in first if c.col == 0), '')
    numbered_rows = header_rows == 1 and roles[0] == 'sequence' and index_label in {
        '序号', '序號', '行号', '行號', 'no', 'row', 'index', '#', '№'}
    last = max((c.row for c in records if not numbered_rows or c.col != 0), default=0)
    filterable = (header_rows == 1 and last > 0 and len({c.text.strip().casefold() for c in first}) == table.col_count
                  and all(c.col_span == c.row_span == 1 for c in cells))
    return TableStructure(header_rows, tuple(roles), last, filterable, total_row)
