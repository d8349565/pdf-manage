"""Prepare deterministic build resources for both packaging and verification."""
from io import BytesIO
import json

from PIL import Image


def compact_catalogue(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def packed_png(source):
    """Only accept a smaller encoding with identical pixels and metadata."""
    best = source.read_bytes()
    with Image.open(source) as image:
        for options in ({}, {"compress_type": 0}):
            blob = BytesIO()
            image.save(blob, format="PNG", optimize=True, **options, **image.info)
            if blob.tell() >= len(best):
                continue
            with Image.open(blob) as packed:
                if (packed.mode == image.mode and packed.size == image.size
                        and packed.tobytes() == image.tobytes() and packed.info == image.info
                        and packed.getpalette() == image.getpalette()):
                    best = blob.getvalue()
    return best
