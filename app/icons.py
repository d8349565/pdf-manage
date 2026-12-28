from __future__ import annotations

from functools import lru_cache

from PyQt6.QtCore import QByteArray, QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QApplication

from app.themes import ui_color

# Legacy 24×24 outline glyphs keep their original rendering inset.
_PATHS: dict[str, str] = {
    'field-date': ('<rect x="3" y="5" width="18" height="16" rx="2"/>'
                   '<path d="M7.5 3v4m9-4v4M3 10h18M7.5 14h2m3 0h2m-7 3h2"/>'),
    'field-entity': ('<path d="M3 21h18M5 21V4l10-1v18m0-12h4v12M9 21v-4h2v4"/>'
                     '<path d="M8.5 8h.2m3-.3h.2m-3.4 4.8h.2m3-.3h.2" stroke-width="2.3"/>'),
    'field-id': '<path d="M10 3 6 21m12-18-4 18M4 9h17M3 15h17"/>',
    'help': (
        '<circle cx="12" cy="12" r="6.5"/>'
        '<path d="M9.85 10.25a2.2 2.2 0 1 1 3.55 1.78c-.83.62-1.4.85-1.4 1.47"/>'
        '<path d="M12 15.9v.05" stroke-width="1.8"/>'
    ),
    'merge': '<path d="M5 3v5c0 4 7 4 7 8v5M19 3v5c0 4-7 4-7 8m-3 2 3 3 3-3"/>',
    'grip-vertical': '<path d="M9 5h.01M15 5h.01M9 12h.01M15 12h.01M9 19h.01M15 19h.01" stroke-width="3"/>',
    "search": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5"/>',
    "folder-open": (
        '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/>'
        '<path d="M14 3v5h5"/>'
    ),
    "cloud-download": (
        '<path d="M7 17H6a4 4 0 0 1-.8-7.9 7 7 0 0 1 13.6 0A4 4 0 0 1 18 17h-1"/>'
        '<path d="M12 12v9m-3-3 3 3 3-3"/>'
    ),
    "save-as": (
        '<rect width="13" height="13" x="8" y="8" rx="2"/>'
        '<path d="M4 16V6a2 2 0 0 1 2-2h10"/>'
    ),
    "copy": (
        '<rect width="13" height="13" x="8" y="8" rx="2"/>'
        '<path d="M4 16V6a2 2 0 0 1 2-2h10"/>'
    ),
    "workflow-run": '<path d="M6 5.5a1.5 1.5 0 0 1 2.3-1.27l11 6.5a1.5 1.5 0 0 1 0 2.54l-11 6.5A1.5 1.5 0 0 1 6 18.5z"/>',
    "layout-grid": (
        '<rect width="7" height="7" x="4" y="4" rx="1.5"/>'
        '<rect width="7" height="7" x="13" y="4" rx="1.5"/>'
        '<rect width="7" height="7" x="4" y="13" rx="1.5"/>'
        '<rect width="7" height="7" x="13" y="13" rx="1.5"/>'
    ),
    "page-single": '<rect x="6" y="3" width="12" height="18" rx="1.5"/>',
    "book-open": '<path d="M12 5c-3-2-6-2-9-1v15c3-1 6-1 9 1 3-2 6-2 9-1V4c-3-1-6-1-9 1zM12 5v15M6 8h3M6 11h3M15 8h3M15 11h3"/>',
    "reading-settings": (
        '<path d="M4 7v12a2 2 0 0 0 2 2h10" opacity=".45"/>'
        '<rect x="7" y="3" width="13" height="15" rx="2" fill="#F6FCF9"/>'
        '<path d="M13 3v6l2-1.5L17 9V3" fill="#DBF0E5"/>'
        '<path d="M10 12h5M10 15h3"/>'
    ),
    "page-spread": (
        '<rect x="3" y="4" width="8" height="16" rx="1.5"/>'
        '<rect x="13" y="4" width="8" height="16" rx="1.5"/>'
    ),
    "table": (
        '<path d="M12 3v18"/>'
        '<rect width="18" height="18" x="3" y="3" rx="2"/>'
        '<path d="M3 9h18"/>'
        '<path d="M3 15h18"/>'
    ),
    "zoom-out": (
        '<circle cx="10.25" cy="10.25" r="6.25"/>'
        '<path d="M14.8 14.8 20 20"/>'
        '<path d="M7.2 10.25h6.1"/>'
    ),
    "zoom-in": (
        '<circle cx="10.25" cy="10.25" r="6.25"/>'
        '<path d="M14.8 14.8 20 20"/>'
        '<path d="M10.25 7.6v5.3"/>'
        '<path d="M7.6 10.25h5.3"/>'
    ),
    "fit-width": (
        '<path d="M9 5H6.5A1.5 1.5 0 0 0 5 6.5V9"/>'
        '<path d="M15 5h2.5A1.5 1.5 0 0 1 19 6.5V9"/>'
        '<path d="M9 19H6.5A1.5 1.5 0 0 1 5 17.5V15"/>'
        '<path d="M15 19h2.5a1.5 1.5 0 0 0 1.5-1.5V15"/>'
    ),
    "rotate-ccw": (
        '<path d="M7.2 7.2a7.5 7.5 0 1 0 2.4-2.1"/>'
        '<path d="M4.5 4.5v5h5"/>'
    ),
    "trash": (
        '<path d="M5 8h14"/>'
        '<path d="M17.5 8v11.5a1.5 1.5 0 0 1-1.5 1.5h-8a1.5 1.5 0 0 1-1.5-1.5V8"/>'
        '<path d="M9.5 8V6a1.5 1.5 0 0 1 1.5-1.5h2A1.5 1.5 0 0 1 14.5 6v2"/>'
        '<path d="M10 12v4M14 12v4"/>'
    ),
    "select-all": (
        '<rect width="16" height="16" x="4" y="4" rx="2"/>'
        '<path d="m8 12.2 2.4 2.4 5.2-5.6"/>'
    ),
    "split": (
        '<rect width="6.5" height="16" x="4" y="4" rx="1.5"/>'
        '<rect width="6.5" height="16" x="13.5" y="4" rx="1.5"/>'
    ),
    "arrow-left": (
        '<path d="M19 12H6"/>'
        '<path d="m11 6-6 6 6 6"/>'
    ),
    "arrow-up": '<path d="M12 19V5m-6 6 6-6 6 6"/>',
    "arrow-down": '<path d="M12 5v14m-6-6 6 6 6-6"/>',
    "undo": '<path d="m9 4-5 5 5 5"/><path d="M4 9h9a7 7 0 0 1 0 14"/>',
    "redo": '<path d="m15 4 5 5-5 5"/><path d="M20 9h-9a7 7 0 0 0 0 14"/>',
    "chevron-left": '<path d="m15 18-6-6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    "skip-back": '<path d="M5 5v14m13-14-8 7 8 7"/>',
    "skip-forward": '<path d="M19 5v14M6 5l8 7-8 7"/>',
    "more-horizontal": '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    "panel-left": (
        '<rect width="18" height="18" x="3" y="3" rx="2"/>'
        '<path d="M9 3v18"/>'
    ),
    "panel-right": (
        '<rect width="18" height="18" x="3" y="3" rx="2"/>'
        '<path d="M15 3v18"/>'
    ),
    "pen": (
        '<path d="M12 20h9"/>'
        '<path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>'
    ),
    "eraser": '<path d="m9 20-6-6a2 2 0 0 1 0-3l9-9a2 2 0 0 1 3 0l6 6a2 2 0 0 1 0 3l-9 9zM7 7l10 10M9 20h12"/>',
    "eyedropper": '<path d="m16 3 5 5M15 4l-3 3 5 5 3-3M13 9l-9 9-1 4 4-1 9-9M6 16l3 3"/>',
    "sticky-note": (
        '<path d="M15 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
        '<path d="M15 3v5h5"/>'
    ),
    "type": (
        '<polyline points="4 7 4 4 20 4 20 7"/>'
        '<line x1="9" y1="20" x2="15" y2="20"/>'
        '<line x1="12" y1="4" x2="12" y2="20"/>'
    ),
    "text-box": (
        '<rect x="3" y="4" width="18" height="16" rx="1" stroke-dasharray="2 2"/>'
        '<path d="M8 9V8h8v1M12 8v9M10 17h4"/>'
    ),
    "annotation-select": (
        '<path d="M4 8V4h4M12 4h4M20 4v4M4 12v4M4 20h4M12 20h3"/>'
        '<path d="m13 10 2 10 2-4 4-2z"/>'
    ),
    "mouse-pointer": (
        '<path d="m3 3 7.07 16.97 2.51-7.39 7.39-2.51L3 3z"/>'
        '<path d="m13 13 6 6"/>'
    ),
    "hand": '<path d="M8 13V6a1.5 1.5 0 0 1 3 0v6-8a1.5 1.5 0 0 1 3 0v8-6a1.5 1.5 0 0 1 3 0v6-3a1.5 1.5 0 0 1 3 0v6c0 4-2.5 6-6 6h-2c-2 0-3-1-4-2L4 14c-1-2 1-3 2-2l2 1z"/>',
    "bookmark": (
        '<path d="m19 21-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/>'
    ),
    # Tabler Icons (MIT), see packaging/licenses/THIRD-PARTY.txt.
    "bookmark-plus": '<path d="M12 17l-6 4v-14a4 4 0 0 1 4 -4h4a4 4 0 0 1 4 4v5M16 19h6M19 16v6"/>',
    "subtask": (
        '<path d="M6 9l6 0M4 5l4 0M6 5v11a1 1 0 0 0 1 1h5"/>'
        '<path d="M12 8a1 1 0 0 1 1 -1h6a1 1 0 0 1 1 1v2a1 1 0 0 1 -1 1h-6a1 1 0 0 1 -1 -1l0 -2"/>'
        '<path d="M12 16a1 1 0 0 1 1 -1h6a1 1 0 0 1 1 1v2a1 1 0 0 1 -1 1h-6a1 1 0 0 1 -1 -1l0 -2"/>'
    ),
    "paperclip": (
        '<path d="M15 7l-6.5 6.5a1.5 1.5 0 0 0 3 3l6.5 -6.5a3 3 0 0 0 -6 -6l-6.5 6.5a4.5 4.5 0 0 0 9 9l6.5 -6.5"/>'
    ),
    "pinned": '<path d="M9 4v6l-2 4v2h10v-2l-2 -4v-6M12 16l0 5M8 4l8 0"/>',
    "pinned-filled": (
        '<path fill="currentColor" stroke="none" d="M16 3a1 1 0 0 1 .117 1.993l-.117 .007v4.764l1.894 3.789'
        'a1 1 0 0 1 .1 .331l.006 .116v2a1 1 0 0 1 -.883 .993l-.117 .007h-4v4a1 1 0 0 1 -1.993 .117'
        'l-.007 -.117v-4h-4a1 1 0 0 1 -.993 -.883l-.007 -.117v-2a1 1 0 0 1 .06 -.34l.046 -.107l1.894 -3.791'
        'v-4.762a1 1 0 0 1 -.117 -1.993l.117 -.007h8z"/>'
    ),
    "square": (
        '<rect width="18" height="18" x="3" y="3" rx="2"/>'
    ),
    "circle": (
        '<circle cx="12" cy="12" r="9"/>'
    ),
    "x": (
        '<line x1="18" y1="6" x2="6" y2="18"/>'
        '<line x1="6" y1="6" x2="18" y2="18"/>'
    ),
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "check": '<path d="m5 12 4 4L19 6"/>',
    "move": (
        '<path d="M12 3v18M3 12h18"/>'
        '<path d="m9 6 3-3 3 3m-6 12 3 3 3-3M6 9l-3 3 3 3m12-6 3 3-3 3"/>'
    ),
    "win-min": '<path d="M5 12h14"/>',
    "win-max": '<rect width="12" height="12" x="6" y="6" rx="1.2"/>',
    "exit-fullscreen": '<path d="M3 9h6V3m6 0v6h6M3 15h6v6m6 0v-6h6"/>',
    "win-restore": (
        '<rect width="9" height="9" x="8.5" y="6" rx="1"/>'
        '<path d="M6.5 9.5H6a1 1 0 0 0-1 1V18a1 1 0 0 0 1 1h7.5a1 1 0 0 0 1-1v-.5"/>'
    ),
    "win-close": (
        '<path d="M6.5 6.5 17.5 17.5"/>'
        '<path d="M17.5 6.5 6.5 17.5"/>'
    ),
    "translate": (
        '<path d="m5 8 6 6"/>'
        '<path d="m4 14 6-6 2-3"/>'
        '<path d="M2 5h12"/>'
        '<path d="M7 2h1"/>'
        '<path d="m21 21-4.5-9-4.5 9"/>'
        '<path d="M13.5 18h6"/>'
    ),
    "region-translate": (
        '<path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M4 16v3a1 1 0 0 0 1 1h3M16 20h3a1 1 0 0 0 1-1v-3"/>'
        '<path d="M8 9h5M10.5 7.5V9c0 2.5-1.5 4.2-3 5"/>'
        '<path d="m13 16 2-4.5L17 16m-3.2-1.3h2.4"/>'
    ),
    "sliders": (
        '<line x1="4" y1="6" x2="7" y2="6"/>'
        '<line x1="11" y1="6" x2="20" y2="6"/>'
        '<circle cx="9" cy="6" r="2"/>'
        '<line x1="4" y1="12" x2="13" y2="12"/>'
        '<line x1="17" y1="12" x2="20" y2="12"/>'
        '<circle cx="15" cy="12" r="2"/>'
        '<line x1="4" y1="18" x2="8" y2="18"/>'
        '<line x1="12" y1="18" x2="20" y2="18"/>'
        '<circle cx="10" cy="18" r="2"/>'
    ),
    "hard-drive": (
        '<rect x="3" y="4" width="18" height="16" rx="2"/>'
        '<line x1="3" y1="14" x2="21" y2="14"/>'
        '<line x1="7" y1="17" x2="7.01" y2="17" stroke-width="2.4"/>'
        '<line x1="11" y1="17" x2="11.01" y2="17" stroke-width="2.4"/>'
    ),
    "keyboard": (
        '<rect x="2.5" y="5" width="19" height="14" rx="2"/>'
        '<path d="M6.5 9h1M10 9h1M13.5 9h1M17 9h.5M6.5 12.5h1M10 12.5h1M13.5 12.5h1M17 12.5h.5M8 16h8"/>'
    ),
    "refresh-cw": (
        '<path d="M20 11A8.1 8.1 0 0 0 5.5 6.8L3 9"/>'
        '<path d="M3 4v5h5"/>'
        '<path d="M4 13a8.1 8.1 0 0 0 14.5 4.2L21 15"/>'
        '<path d="M21 20v-5h-5"/>'
    ),
}

_SPLIT_FILE_PAGE = (
    '<path d="M5 2.75h2.75l2.75 2.75V19a2.25 2.25 0 0 1-2.25 2.25H5A2.25 2.25 0 0 1 2.75 19V5'
    'A2.25 2.25 0 0 1 5 2.75zM7.75 2.75V5.5h2.75M5.5 11.5h2.25"/>'
)
_PAGE_ROTATE = (
    '<path d="M21.25 12A9.25 9.25 0 1 1 12 2.75c3.4 0 6.5 2 8.75 5.75m.5-5.25V9h-5.75"/>'
)


_NOTE_OUTLINE = (
    'M5 2.75h14A2.25 2.25 0 0 1 21.25 5v10.25l-6 6H5A2.25 2.25 0 0 1 2.75 19V5'
    'A2.25 2.25 0 0 1 5 2.75z'
)
_NOTE_DETAILS = '<path d="M15.25 21.25v-4a2 2 0 0 1 2-2h4M7 7.75h10M7 11.5h7"/>'


# These glyphs include their stroke in the centered 20-unit bounds of the 24-unit slot.
_PAGE_SIDEBAR = (
    '<rect x="2.75" y="2.75" width="18.5" height="18.5" rx="2"/>'
    '<path d="M9 2.75v18.5M5.5 7h1m-1 5h1m-1 5h1"/>'
)

_REFRESHED_PATHS: dict[str, str] = {
    "read-aloud": (
        '<path d="M3 8.5h4L12 4v16l-5-4.5H3z"/>'
        '<path d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9.25 9.25 0 0 1 0 13"/>'
    ),
    "speech-pause": '<path d="M8 5v14m8-14v14" stroke-width="3.5"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "speech-play": '<path d="M7 4.5v15l12-7.5z" fill="currentColor"/>',
    "speech-stop": '<rect x="5" y="5" width="14" height="14" rx="2" fill="currentColor"/>',
    "document-open": (
        '<path d="M2.75 18.5V5a2.25 2.25 0 0 1 2.25-2.25h3.5l2.5 3H17a2 2 0 0 1 2 2v2.5M2.75 18.5l3.5-6.75'
        'a2.5 2.5 0 0 1 2.25-1.5H20a1.25 1.25 0 0 1 1.25 1.25c0 .2-.05.4-.14.6l-3.4 7.75a2.5 2.5 0 0 1-2.27 1.4H5A2.25 2.25 0 0 1 2.75 19z"/>'
    ),
    "save": (
        '<path d="M12 2.75V15m-4.25-4.25L12 15l4.25-4.25M2.75 16.5V19A2.25 2.25 0 0 0 5 21.25h14'
        'A2.25 2.25 0 0 0 21.25 19v-2.5M7 18h10"/>'
    ),
    "print": (
        '<path d="M7 9V2.75h10V9M7 18H5a2.25 2.25 0 0 1-2.25-2.25v-4.5A2.25 2.25 0 0 1 5 9h14'
        'a2.25 2.25 0 0 1 2.25 2.25v4.5A2.25 2.25 0 0 1 19 18h-2M7 14.5h10v6.75H7z"/>'
    ),
    "document-search": (
        '<circle cx="9.75" cy="9.75" r="7"/>'
        '<path d="M14.7 14.7l6.55 6.55"/>'
    ),
    "compress-pdf": (
        '<path d="m3 3 6.5 6.5M4 9.5h5.5V4M21 21l-6.5-6.5M20 14.5h-5.5V20"/>'
        '<path d="m21 3-6.5 6.5M20 9.5h-5.5V4M3 21l6.5-6.5M4 14.5h5.5V20"/>'
    ),
    "scan-text": (
        '<path d="M3 8V5a2 2 0 0 1 2-2h3m8 0h3a2 2 0 0 1 2 2v3m0 8v3a2 2 0 0 1-2 2h-3'
        'M8 21H5a2 2 0 0 1-2-2v-3M8 8h8m-4 0v8m-2 0h4"/>'
    ),
    "reader-zoom-out": (
        '<circle cx="9.75" cy="9.75" r="7"/>'
        '<path d="M14.7 14.7l6.55 6.55"/>'
        '<path d="M6.75 9.75h6"/>'
    ),
    "reader-zoom-in": (
        '<circle cx="9.75" cy="9.75" r="7"/>'
        '<path d="M14.7 14.7l6.55 6.55"/>'
        '<path d="M6.75 9.75h6m-3-3v6"/>'
    ),
    "reader-fit-width": '<path d="M2.75 2.75v18.5m18.5-18.5v18.5M6 12h12m-9-3-3 3 3 3m6-6 3 3-3 3"/>',
    "reader-fit-page": (
        '<path d="M2.75 7.5V4.75a2 2 0 0 1 2-2H7.5m9 0h2.75a2 2 0 0 1 2 2V7.5'
        'm0 9v2.75a2 2 0 0 1-2 2H16.5m-9 0H4.75a2 2 0 0 1-2-2V16.5"/>'
        '<rect x="7" y="6.25" width="10" height="11.5" rx="1.25"/>'
    ),
    "command-search": (
        '<path d="M3 4.5h15M3 10h6M3 15.5h4"/>'
        '<circle cx="15" cy="14" r="5"/><path d="m18.5 17.5 3.25 3.25"/>'
    ),
    "page-sidebar": _PAGE_SIDEBAR,
    "tools-sidebar": '<g transform="translate(24 0) scale(-1 1)">' + _PAGE_SIDEBAR + '</g>',
    "merge-files": (
        '<path d="M5 2.75h4l3 3h7A2.25 2.25 0 0 1 21.25 8v11A2.25 2.25 0 0 1 19 21.25H5'
        'A2.25 2.25 0 0 1 2.75 19V5A2.25 2.25 0 0 1 5 2.75z"/>'
        '<path d="M8 13.5h8M12 9.5v8"/>'
    ),
    "split-file": _SPLIT_FILE_PAGE + '<g transform="translate(10.75 0)">' + _SPLIT_FILE_PAGE + "</g>",
    "extract-pages": '<path d="M12 6V2.75H2.75v14.5H6M16 11V6H6v15.25h10V17m-4-3h9.25m-3-3 3 3-3 3"/>',
    "cut-pages": (
        '<circle cx="6" cy="6" r="3.25"/><circle cx="6" cy="18" r="3.25"/>'
        '<path d="m8.4 8.2 12 12M8.4 15.8l12-12"/>'
    ),
    "insert-page": (
        '<path d="M13 2.75H5a2.25 2.25 0 0 0-2.25 2.25v14A2.25 2.25 0 0 0 5 21.25h7M13 2.75l5.5 5.5v2.25M13 2.75'
        'v4a1.5 1.5 0 0 0 1.5 1.5h4"/>'
        '<path d="M14.75 17.25h6.5M18 14v6.5"/>'
    ),
    "delete-page": (
        '<path d="M2.75 7h18.5M8.5 7V4.5a1.75 1.75 0 0 1 1.75-1.75h3.5a1.75 1.75 0 0 1 1.75 1.75V7"/>'
        '<path d="M5.25 7l1 12a2.5 2.5 0 0 0 2.5 2.25h6.5a2.5 2.5 0 0 0 2.5-2.25l1-12"/>'
        '<path d="M9.75 11v6M14.25 11v6"/>'
    ),
    "page-rotate-left": '<g transform="translate(24 0) scale(-1 1)">' + _PAGE_ROTATE + "</g>",
    "page-rotate-right": _PAGE_ROTATE,
    "export-excel": (
        '<rect x="2.75" y="2.75" width="18.5" height="18.5" rx="2"/>'
        '<path d="M2.75 8.5h18.5M2.75 15h18.5M9 8.5v12.75M15 8.5v12.75"/>'
    ),
    "review-pointer": '<path d="M2.75 2.75 21.25 12.1 13.85 13.9 18.2 19.1 15.5 21.25 11.1 15.8 7 20.5z"/>',
    "review-annotation-select": (
        '<path d="M4.5 2.75H15a1.75 1.75 0 0 1 1.75 1.75v4.25A1.75 1.75 0 0 1 15 10.5H8l-5.25 3V4.5'
        'A1.75 1.75 0 0 1 4.5 2.75zM6.25 6.75h6.5M12.75 12.5l1.6 8.75 2.45-3.65 4.45-1.35z"/>'
    ),
    "highlighter": (
        '<path d="M14.25 2.75 21.25 8.75 15 15.5H9V9.25zM11.6 6.1l7 6"/>'
        '<rect x="2.75" y="15.5" width="18.5" height="5.75" rx="1.25" fill="currentColor" fill-opacity=".18"/>'
    ),
    "underline": '<path d="M5.5 2.75v7.5a6.5 6.5 0 0 0 13 0v-7.5M2.75 21.25h18.5"/>',
    "arrow-up-right": (
        '<path d="M5.3 18.7 21.25 2.75m-7.5 0h7.5v7.5"/>'
        '<circle cx="4.25" cy="19.75" r="1.5"/>'
    ),
    "note-comment": f'<path d="{_NOTE_OUTLINE}"/>{_NOTE_DETAILS}',
    "text-edit": '<path d="M2.75 5.5h8.75m-8.75 6.5h8.75m-8.75 6.5h8.75M14 2.75h7.25m-3.625 0v18.5m-3.625 0h7.25"/>',
    "mosaic": (
        '<rect x="2.75" y="2.75" width="8" height="8" rx="1"/>'
        '<rect x="13.25" y="13.25" width="8" height="8" rx="1"/>'
        '<rect x="13.05" y="2" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
        '<rect x="18.05" y="2" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
        '<rect x="13.05" y="7.05" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
        '<rect x="18.05" y="7.05" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
        '<rect x="2" y="13.05" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
        '<rect x="7.05" y="13.05" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
        '<rect x="2" y="18.05" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
        '<rect x="7.05" y="18.05" width="3.95" height="3.95" rx="0.55" fill="currentColor" stroke="none"/>'
    ),
    "image": (
        '<path d="M12.75 2.75H5A2.25 2.25 0 0 0 2.75 5v14A2.25 2.25 0 0 0 5 21.25h14A2.25 2.25 0 0 0 21.25 19v-7'
        'M2.75 17.75l5.5-5.5 4.25 4.25 2.75-2.75 5.9 5.9M14.75 6h6.5M18 2.75v6.5"/>'
        '<circle cx="8" cy="7.5" r="1.3" fill="currentColor" stroke="none"/>'
    ),
    "review-text-box": (
        '<rect x="2.75" y="2.75" width="18.5" height="18.5" rx="2"/>'
        '<path d="M7.25 7.5h9.5M12 7.5v9"/>'
    ),
    "ink-pen": (
        '<path d="M2.75 21.25c.75-4.2 2.4-5.25 4.1-5.25 1.9 0 1.6 2.2 3.45 2.2 1.1 0 2.25-1.2 1.35-3.4'
        'm0 0 1.1-4.75 7.3-7.3 1.2 1.2v3.1l-5.15 5.15zM17.1 5.7l2.75 2.75"/>'
    ),
    "review-rectangle": (
        '<rect x="3.875" y="3.875" width="16.25" height="16.25" rx="0.4"/>'
        '<rect x="2" y="2" width="3.75" height="3.75" rx="0.45" fill="currentColor" stroke="none"/>'
        '<rect x="18.25" y="18.25" width="3.75" height="3.75" rx="0.45" fill="currentColor" stroke="none"/>'
    ),
    "review-ellipse": '<ellipse cx="12" cy="12" rx="11" ry="7.16" transform="rotate(-45 12 12)"/>',
}


_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
    'color="{color}" stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
    "{body}</svg>"
)


def note_marker_svg(color: str) -> bytes:
    hue, saturation, _, _ = QColor(color).getHslF()
    ink = QColor.fromHslF(hue, saturation * .32, .25)
    paper = QColor.fromHslF(hue, saturation * .64, .91)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="1.6 1.6 20.8 20.8" '
        f'fill="none" stroke="{ink.name()}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
        f'<path d="{_NOTE_OUTLINE}" fill="{paper.name()}"/>{_NOTE_DETAILS}'
        '</svg>'
    ).encode('utf-8')


@lru_cache(maxsize=64)
def note_marker(color: str) -> QSvgRenderer:
    """Cache the parsed SVG for direct painting on GUI surfaces."""
    return QSvgRenderer(QByteArray(note_marker_svg(color)))


def _pixmap(name: str, color: str, logical: int, scale: float | None = None) -> QPixmap:
    if scale is None:
        app = QApplication.instance()
        scale = max(float(app.devicePixelRatio()) if app else 1.0, 2.0)
    px = max(1, int(round(logical * scale)))
    body = _REFRESHED_PATHS.get(name)
    inset = 0.0
    if body is None:
        body = _PATHS[name]
        inset = px * 0.06
    svg = _SVG.format(color=color, body=body).encode("utf-8")
    renderer = QSvgRenderer(QByteArray(svg))
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(painter, QRectF(inset, inset, px - 2 * inset, px - 2 * inset))
    painter.end()
    pm.setDevicePixelRatio(scale)
    return pm


@lru_cache(maxsize=256)
def _cached_toolbar_icon(name: str, color: str, size: int, scale: float,
                         disabled_color: str = "#94A3B8", theme_source: str | None = None) -> QIcon:
    # The cache key separates fixed swatches from themed icons with identical pixels.
    icon = QIcon()
    pm = _pixmap(name, color, size, scale)
    disabled = _pixmap(name, disabled_color, size, scale)
    for mode in (QIcon.Mode.Normal, QIcon.Mode.Active, QIcon.Mode.Selected):
        icon.addPixmap(pm, mode)
    icon.addPixmap(disabled, QIcon.Mode.Disabled)
    return icon


_ICON_SOURCES: dict[int, tuple[str, str, int, bool]] = {}


def toolbar_icon(name: str, color: str = "#0F766E", size: int = 20, *, themed: bool = True) -> QIcon:
    app = QApplication.instance()
    scale = max(float(app.devicePixelRatio()) if app else 1.0, 2.0)
    actual = ui_color(color, foreground=True) if themed else color
    disabled = ui_color("disabled")
    # 返回共享像素的副本，调用方修改 QIcon 时不会污染缓存。
    icon = QIcon(_cached_toolbar_icon(name, actual, size, scale, disabled, color if themed else None))
    if themed:
        _ICON_SOURCES[icon.cacheKey()] = (name, color, size, themed)
    return icon


def refresh_theme_icon(target) -> None:
    source = _ICON_SOURCES.get(target.icon().cacheKey())
    if source is not None:
        name, color, size, themed = source
        target.setIcon(toolbar_icon(name, color, size, themed=themed))


def brand_icon() -> QIcon:
    """窗口、任务栏与 EXE 共用同一份 PDF 品牌图。"""
    from pathlib import Path
    return QIcon(str(Path(__file__).resolve().parent / "assets" / "app.png"))
