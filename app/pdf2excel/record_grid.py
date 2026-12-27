"""Infer local numeric records from aligned fields, including incomplete rows."""
from bisect import bisect_right
from dataclasses import dataclass
import re
from statistics import median

from app.pdf2excel.alignment_grid import _rows, _wrapped_ranges


# Geometry only. A space-separated digit group is not permission to change
# the cell type, remove its spaces or turn a code into a number.
_NUMBER = re.compile(r'\(?[+\-−]?[¥￥£$€]?\s*\d+(?:[ ,，\u00a0\u202f]\d{3})*(?:\.\d+)?[%％]?\)?')


@dataclass
class RecordGrid:
    bbox: tuple
    cells: list
    row_count: int
    col_count: int
    data_centers: list


def _center(row):
    return median((c['bbox'][1] + c['bbox'][3]) / 2 for c in row)


def _columns(row):
    return [c['bbox'][2] for c in row if _NUMBER.fullmatch(c['text'].strip())]


def _shared_label(first, second, size):
    # A vertically centered number between two lines of a wrapped row
    # label belongs to a single record. Leave detached headings alone.
    for data, extra in ((first, second), (second, first)):
        if len(extra) != 1 or _columns(extra) or len(_columns(data)) < 3:
            continue
        if abs(extra[0]['bbox'][0] - data[0]['bbox'][0]) > size*.5 or _columns(data[:1]):
            continue
        a, b = _center(data[:1]), _center(extra)
        middle = _center(data[-3:])
        if abs((a+b)/2-middle) <= size*.20 and abs(a-b) < size*1.3:
            return True
    return False


def _fits(row, cuts, size):
    """Every field fits between adjacent cuts. Empty cells are allowed."""
    last = -1
    last_numeric = False
    for c in row:
        x, _, r, _ = c['bbox']
        col = bisect_right(cuts, (x+r)/2)
        numeric = bool(_NUMBER.fullmatch(c['text'].strip()))
        # Two short labels (for example different languages) may occupy a
        # stub column, but never put two values in one output cell.
        if col < last or (col == last and (col or numeric or last_numeric)):
            return False
        if (col and x < cuts[col-1] - size*.08) or (col < len(cuts) and r > cuts[col] + size*.08):
            return False
        last = col
        last_numeric = numeric
    return True


def _grid(rows, indices, size, width, height):
    start, end = indices[0], indices[-1]
    # Derive gutters from all populated records. A field that straddles
    # another row's gap is counterevidence, not grounds to split the field.
    boxes = sorted(c['bbox'] for i in indices for c in rows[i])
    bands = []
    for left, _, right, _ in boxes:
        if not bands or left - bands[-1][1] > size * .34:
            bands.append([left, right])
        else:
            bands[-1][1] = max(bands[-1][1], right)
    if not 3 <= len(bands) <= 16:
        return None
    # A multiline stub can be wider than any of the labels on data rows.
    # It may consume unused label space, never any occupied numeric track.
    def stub(row):
        return (len(row) == 1 and not _columns(row)
                and row[0]['bbox'][2] + size*.4 < bands[1][0])

    label_header = (len(rows[start]) == len(bands)-1 and bool(_columns(rows[start][:1]))
                    and rows[start][0]['bbox'][0] >= bands[1][0])
    if label_header and start and stub(rows[start-1]) and _center(rows[start])-_center(rows[start-1]) < size*.75:
        start -= 1
    if end+1 < len(rows) and stub(rows[end+1]) and _shared_label(rows[end], rows[end+1], size):
        end += 1
    for row in rows[start:end+1]:
        if stub(row):
            bands[0][1] = max(bands[0][1], row[0]['bbox'][2])
    cuts = [(a[1]+b[0])/2 for a,b in zip(bands,bands[1:])]
    if not all(_fits(row, cuts, size) and all(len(c['text']) <= 80 for c in row)
               for row in rows[start:end+1]):
        return None
    if not any(len(rows[i]) == len(bands) for i in indices):
        return None
    # Admit an adjacent header only if its fields follow the same tracks.
    wrapped = False
    if (start and len(rows[start-1]) >= max(3, len(bands)-1)
            and _center(rows[start])-_center(rows[start-1]) < size*1.65
            and _fits(rows[start-1], cuts, size)):
        wrapped = _wrapped_ranges(rows[start-1], rows[start])
        start -= 1
    used = rows[start:end+1]
    centers = [_center(row) for row in used]
    first = centers[0] - size*.8
    last = centers[-1] + size*.8
    if start:
        first = max(first, (_center(rows[start-1])+centers[0])/2)
    if end+1 < len(rows):
        last = min(last, (_center(rows[end+1])+centers[-1])/2)
    ys = [max(0,first)]
    for i, (a,b) in enumerate(zip(centers,centers[1:])):
        stub_header = (label_header and indices[0] in (start+i, start+i+1)
                       and b-a < size*.75 and (stub(used[i]) or stub(used[i+1])))
        if stub_header or (not i and wrapped) or _shared_label(used[i], used[i+1], size):
            continue
        ys.append((a+b)/2)
    ys.append(min(last,height))
    if any(b-a < 3 for a,b in zip(ys,ys[1:])):
        return None
    xs = [max(0, min(c['bbox'][0] for row in used for c in row) - size*.35), *cuts,
          min(width, max(c['bbox'][2] for row in used for c in row) + size*.35)]
    cells = [(x,y,r,b) for y,b in zip(ys,ys[1:]) for x,r in zip(xs,xs[1:])]
    return RecordGrid((xs[0], ys[0], xs[-1], ys[-1]), cells, len(ys)-1, len(xs)-1,
                      [_center(rows[i]) for i in indices])


def record_grids(spans, width, height):
    """Find three or more nearby records with at least three shared numeric edges."""
    if not 9 <= len(spans) <= 8000 or any(s.get('alpha',255) or s.get('dir',(1,0))[0] < .98 for s in spans):
        return
    if sum(any(c.isdigit() for c in s['text']) for s in spans)<9:
        return
    rows = _rows(spans, scan_gap=.45)
    groups = []
    for i,row in enumerate(rows):
        edges = _columns(row)
        if not 3 <= len(edges) <= 16 or len(row)>16:
            continue
        size = median(c['bbox'][3]-c['bbox'][1] for c in row)
        if size <= 2 or edges[-1]-edges[0] < size*4:
            continue
        if groups:
            indices, reference, base_size = groups[-1]
            previous = indices[-1]
            tolerance = min(size,base_size)
            # Use the rightmost values since label columns can have blanks,
            # indentation or a repeating group identifier only on its first row.
            gap = _center(row)-_center(rows[previous])
            intermediate = rows[previous+1:i]
            bridge = (len(intermediate) <= 3 and gap < tolerance*4.2 and intermediate
                      and all(max(c['bbox'][2] for c in rr) < min(edges[-3], reference[-3])-tolerance
                              for rr in intermediate)
                      and all(_center(b)-_center(a) < tolerance*1.8
                              for a,b in zip(rows[previous:i], rows[previous+1:i+1])))
            if ((i-previous <= 3 and gap < tolerance*3.4 or bridge)
                    and all(abs(a-b) <= tolerance*.58 for a,b in zip(edges[-3:],reference[-3:]))):
                indices.append(i)
                continue
        groups.append(([i],edges,size))
    for indices,_,size in groups:
        if len(indices)>=3:
            grid = _grid(rows, indices, size, width, height)
            if grid:
                yield grid


def supplement_tables(tables, spans, width, height):
    """Keep previous grids unless all their fields remain in one larger record grid."""
    result = list(tables)
    for grid in record_grids(spans, width, height):
        def inside(box):
            x,y,r,b=box
            return {i for i,s in enumerate(spans)
                    if x <= sum(s['bbox'][::2])/2 < r and y <= sum(s['bbox'][1::2])/2 < b}
        x,y,r,b = grid.bbox
        overlap = [t for t in result if x < t.bbox[2] and r > t.bbox[0] and y < t.bbox[3] and b > t.bbox[1]]
        if overlap:
            overlap.sort(key=lambda t:t.bbox[1])
            previous = set().union(*(inside(old.bbox) for old in overlap))
            fresh = inside(grid.bbox)
            if not previous < fresh or len(fresh-previous)<3 or any(grid.col_count < t.col_count for t in overlap):
                continue
            if len(overlap) > 1:
                # Text-only fragments can be reconnected only when there is
                # an intervening data record on the same numeric tracks.
                pitch = median(b-a for a,b in zip(grid.data_centers, grid.data_centers[1:]))
                gaps = [(a.bbox[3], b.bbox[1]) for a,b in zip(overlap,overlap[1:])]
                bridged = [any(start < m < end for m in grid.data_centers) for start,end in gaps]
                if (not any(bridged) or any(t.col_count != grid.col_count for t in overlap)
                        or any(not ok and end-start > pitch*.75 for (start,end),ok in zip(gaps,bridged))):
                    continue
            for old in overlap:
                result.remove(old)
        result.append(grid)
    return sorted(result,key=lambda table:(table.bbox[1],table.bbox[0]))
