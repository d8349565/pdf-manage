"""Reread unusually wide, incomplete text lines without changing their coordinates."""
from collections import Counter
from dataclasses import replace
from math import ceil
import re

from PIL import Image

from app.output import check_cancel

_MAX_REVIEWS = 8
_VALUE = re.compile(r'\(?[+\-−]?[£$¥￥€]?\d+(?:[.,，]\d+)*[%％]?\)?')


def _line_tiles(image, aspect):
    """Split at visible whitespace; a cut through ink is never an acceptable fallback."""
    width, height = image.size
    gray = image.convert('L')
    low, high = gray.getextrema()
    if high-low < 80:
        return []
    mask = gray.point(lambda v: 255 if v < low+.55*(high-low) else 0)
    # Exclude ascenders and descenders intruding from the adjacent rows.
    density = mask.resize((1,height), Image.Resampling.BOX).tobytes()
    top = min(range(round(height*.34)), key=lambda y:(density[y],-y))
    end = min(range(round(height*.66),height), key=lambda y:(density[y],y))+1
    band = mask.crop((0,top,width,end))
    ink = band.getbbox()
    if not ink or ink[3]-ink[1] < 8:
        return []
    start, stop = top+ink[1], top+ink[3]
    pitch = stop-start
    count = ceil(width/(pitch*aspect))
    if count > 9:
        return []
    occupied = bytes(band.crop((0,ink[1],width,ink[3])).getprojection()[0])
    gaps = [(m.start()+m.end())//2 for m in re.finditer(b'\x00+', occupied) if m.end()-m.start() >= pitch*.18]
    cuts = [0]
    for part in range(1,count):
        ideal = part*width/count
        choices = [x for x in gaps if abs(x-ideal) < width/(2.6*count)]
        if not choices:
            return []
        cuts.append(min(choices,key=lambda x:abs(x-ideal)))
    cuts.append(width)
    return [image.crop((left,start,right,stop)) for left,right in zip(cuts,cuts[1:])]


def _consensus(original, candidates):
    """Require agreement on every non-space character, including signs and digits."""
    groups = {}
    for value, confidence in candidates:
        text = ' '.join(value.split())
        key = ''.join(text.split())
        if key and .95 <= confidence <= 1:
            groups.setdefault(key,[]).append((text,confidence))
    winners = [v for v in groups.values() if len(v) >= 2]
    if len(winners) != 1:
        return original
    match = winners[0]
    counts = Counter(v for v,_ in match)
    value, score = max(match,key=lambda pair:(counts[pair[0]],pair[1]))
    old = ''.join(original.text.split())
    new = ''.join(value.split())
    if len(new) < len(old)*1.2 or sum(c.isalpha() for c in new) < sum(c.isalpha() for c in old)+5:
        return original
    if any(c.isdigit() for c in old) and _VALUE.findall(old) != _VALUE.findall(new):
        return original
    return replace(original,text=value,confidence=score)


def _review(line, image, path, engine, cancel):
    patches = []
    for view, (scale, aspect) in enumerate(((1.3,14), (1.7,18), (1.,22))):
        for tile in _line_tiles(image,aspect):
            size = (round(tile.width*scale),round(tile.height*scale))
            patches.append((view,tile.resize(size,Image.Resampling.LANCZOS)))
    if len({v for v,_ in patches}) < 2:
        return line
    gap = max(20,max(t.height for _,t in patches)//2)
    width = max(t.width for _,t in patches)+2*gap
    height = sum(t.height+gap for _,t in patches)+gap
    if width*height > 3_000_000:
        return line
    sheet = Image.new('RGB',(width,height),'white')
    bands = []
    y = gap
    for view,tile in patches:
        sheet.paste(tile,(gap,y))
        bands.append((y,y+tile.height,view))
        y += tile.height+gap
    check_cancel(cancel)
    sheet.save(path)
    lines = engine.recognize(path,line.page_index,word_boxes=False)
    check_cancel(cancel)
    readings = {}
    for top,bottom,view in bands:
        hits = sorted((r for r in lines if top < (r.bbox[1]+r.bbox[3])/2 < bottom),key=lambda x:x.bbox[0])
        readings.setdefault(view,[]).append((' '.join(h.text for h in hits), min((h.confidence for h in hits), default=0)))
    return _consensus(line, [(' '.join(text for text,_ in parts),min(score for _,score in parts))
                             for parts in readings.values()])


def review_wide_lines(engine, image_path, lines, cancel=None):
    """Bound the extra work and leave short fields, identifiers and prices alone."""
    candidates = []
    for i,line in enumerate(lines):
        if (line.word_box or not 0 < line.confidence < .85
                or sum(c.isalpha() for c in line.text)<10):
            continue
        x,y,r,b = line.bbox
        if (12 <= b-y <= 128 and (b-y)*10 <= r-x <= 4096
                and len(line.polygon)==8 and abs(line.polygon[1]-line.polygon[3]) <= (b-y)*.25):
            candidates.append((line.confidence,i))
    if not candidates:
        return lines
    result = list(lines)
    with Image.open(image_path) as image:
        for _,index in sorted(candidates)[:_MAX_REVIEWS]:
            check_cancel(cancel)
            line = lines[index]
            rect = tuple(round(v) for v in line.bbox)
            result[index] = _review(line,image.crop(rect),image_path.with_name('line-review.png'),engine,cancel)
    return result
