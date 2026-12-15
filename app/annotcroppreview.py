"""Live output preview and on-paper placement for region extraction."""
from dataclasses import dataclass
from functools import partial

from PyQt6.QtCore import QPointF, QRectF, QSignalBlocker, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QSpinBox, QStackedWidget, QToolButton, QVBoxLayout, QWidget

from app.annotcrop import CropPlacement, render_crop_sheet
from app.i18n import tr
from app.icons import toolbar_icon
from app.pagepreviewlist import ScrollablePagePreview
from app.themes import set_theme_style


def _rect(bounds):
    left, top, right, bottom = bounds
    return QRectF(left, top, right - left, bottom - top)


@dataclass
class _Grab:
    index: int
    press: QPointF
    offset: QPointF
    draft: CropPlacement | None = None


class _SheetView(ScrollablePagePreview):
    moved = pyqtSignal(int, int, float, float)
    picked = pyqtSignal(int, int)
    move_state_changed = pyqtSignal()

    def __init__(self, store, pages, parent):
        self.expanded = False
        self.sheet = self.grabbed = self.hover_index = self.selected = None
        self.movable = False
        self.ignore_release = False
        self.placement_revision = 0
        self.render_final = partial(render_crop_sheet, store, pages)
        super().__init__(store, [], parent, paper_size=self.sheet_size, page_caption=self.dimensions, draw_content=self.draw_sheet,
                         render_image=partial(render_crop_sheet, store, pages, transparent=True))
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setMinimumSize(110, 100)
        self.max_paper_width = 2400
        self.set_fit_page(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setAccessibleName(tr('成品预览'))

    def item_size(self, position):
        if not self.fit_page:
            return super().item_size(position)
        return QSize(max(1, self.viewport().width() - 2), max(1, self.viewport().height() - 2))

    def paper_rect(self, row, rectangle):
        if not self.fit_page:
            return super().paper_rect(row, rectangle)
        available = QRectF(rectangle).adjusted(9, 26 if self.expanded else 8, -9, -8)
        width, height = self.sheet_size(row)
        scale = max(0.001, min(available.width() / width, available.height() / height))
        paper = QRectF(0, 0, width * scale, height * scale)
        paper.moveCenter(available.center())
        return paper

    def sheet_size(self, row):
        sheet = self.pages[row]
        return sheet.width, sheet.height

    def dimensions(self, row):
        if not self.expanded:
            return ''
        width, height = self.sheet_size(row)
        return f'{width * 25.4 / 72:.1f} × {height * 25.4 / 72:.1f} mm'

    def image_key(self, row):
        paper = self.paper_rect(row, self.viewport().rect())
        return self.generation, row, max(1, round(paper.width() * self.devicePixelRatioF()))

    def show_sheet(self, base, sheet, movable, selected):
        changed = self.sheet != sheet
        if changed:
            self.placement_revision += 1
        if self.movable != movable:
            self.setAccessibleDescription(tr('拖动选区调整 A4 上的位置，方向键每次微调 1 毫米。') if movable else '')
        if changed or self.movable != movable:
            self.cancel_move()
            self.hover_index = None
        self.sheet, self.movable, self.selected = sheet, movable, selected
        pages = [base] if base is not None else []
        if self.pages != pages:
            self.pages = pages
            self.set_rows(range(len(pages)), force=True)
        self.update_cursor()
        self.refresh_pages()

    def render_next(self):
        super().render_next()
        if self.closed or self.busy or self.moving or not self.isVisible() or not self.sheet or self.sheet == self.pages[0]:
            return
        base_key = self.image_key(0)
        final_key = (*base_key, self.placement_revision)
        if base_key in self.images and final_key not in self.images and final_key not in self.errors:
            self.request_image(self.sheet, final_key, self.render_final)

    @property
    def moving(self):
        return self.grabbed is not None and self.grabbed.draft is not None

    def draw_sheet(self, painter, paper, row, image):
        sheet, base = self.sheet, self.pages[row]
        painter.save()
        painter.setClipRect(paper)
        painter.translate(paper.topLeft())
        painter.scale(paper.width() / sheet.width, paper.height() / sheet.height)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        final = self.images.get((*self.image_key(row), self.placement_revision))
        if not self.moving and (sheet == base or final is not None):
            painter.drawImage(QRectF(0, 0, sheet.width, sheet.height), final if final is not None else image)
        else:
            # The automatic layout has disjoint regions. Its transparent render supplies
            # each region's pixels, even after the user has overlapped them on the sheet.
            sx, sy = image.width() / base.width, image.height() / base.height
            for index, (original, placed) in enumerate(zip(base.placements, sheet.placements)):
                source = _rect(original.target)
                pixels = QRectF(source.x() * sx, source.y() * sy, source.width() * sx, source.height() * sy)
                if self.moving and index == self.grabbed.index:
                    placed = self.grabbed.draft
                painter.drawImage(_rect(placed.target), image, pixels)
        index = self.hover_index
        if self.moving:
            guide = QPen(QColor('#849790'), 1, Qt.PenStyle.DashLine)
            guide.setCosmetic(True)
            painter.setPen(guide)
            painter.drawLine(QPointF(0, sheet.height / 2), QPointF(sheet.width, sheet.height / 2))
            painter.drawLine(QPointF(sheet.width / 2, 0), QPointF(sheet.width / 2, sheet.height))
            area = self.grabbed.draft.target
            # Show matching edges on the paper only, without changing the user's placement.
            current = _rect(area)
            tolerance = 3 * sheet.width / paper.width()
            for i, placed in enumerate(sheet.placements):
                if i == self.grabbed.index:
                    continue
                other = _rect(placed.target)
                for x in (other.left(), other.right()):
                    if min(abs(current.left()-x), abs(current.right()-x)) <= tolerance:
                        painter.drawLine(QPointF(x, 0), QPointF(x, sheet.height))
                for y in (other.top(), other.bottom()):
                    if min(abs(current.top()-y), abs(current.bottom()-y)) <= tolerance:
                        painter.drawLine(QPointF(0, y), QPointF(sheet.width, y))
        else:
            if index is None and self.hasFocus() and self.movable:
                index = next((i for i, item in enumerate(sheet.placements) if (item.row, item.number) == self.selected), None)
            area = sheet.placements[index].target if index is not None else None
        if area is not None:
            outline = QPen(QColor('#0F766E'), 1.5)
            outline.setCosmetic(True)
            painter.setPen(outline)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(_rect(area))
        painter.restore()

    def paper_point(self, point):
        paper = self.paper_rect(0, self.visualRect(self.page_model.index(0)))
        return QPointF((point.x() - paper.left()) * self.sheet.width / paper.width(),
                       (point.y() - paper.top()) * self.sheet.height / paper.height())

    def item_at(self, pos):
        if not self.movable or not self.sheet or self.image_key(0) not in self.images:
            return None
        point = self.paper_point(pos)
        for index in reversed(range(len(self.sheet.placements))):
            if _rect(self.sheet.placements[index].target).contains(point):
                return index
        return None

    def update_cursor(self):
        if self.moving:
            shape = Qt.CursorShape.ClosedHandCursor
        elif self.hover_index is not None:
            shape = Qt.CursorShape.OpenHandCursor
        else:
            shape = Qt.CursorShape.ArrowCursor if self.expanded else Qt.CursorShape.PointingHandCursor
        self.viewport().setCursor(shape)

    def cancel_move(self):
        pending, moving = self.grabbed is not None, self.moving
        self.grabbed = None
        if pending:
            self.ignore_release = True
            self.update_cursor()
            self.viewport().update()
        if moving:
            self.move_state_changed.emit()
        return pending

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.ignore_release = False
            index = self.item_at(event.position())
            if index is not None:
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                origin = _rect(self.sheet.placements[index].target).topLeft()
                self.grabbed = _Grab(index, event.position(), self.paper_point(event.position()) - origin)
                self.hover_index = index
                self.viewport().update()
                event.accept()
                return
        if event.button() == Qt.MouseButton.RightButton and self.cancel_move():
            event.accept()
            return
        super().mousePressEvent(event)

    def update_move(self, point):
        grab = self.grabbed
        was_moving = self.moving
        if not was_moving and (point - grab.press).manhattanLength() < QApplication.startDragDistance():
            return
        origin = self.paper_point(point) - grab.offset
        item = self.sheet.placements[grab.index]
        grab.draft = item.at_position((origin.x(), origin.y()), self.sheet.width, self.sheet.height)
        if not was_moving:
            self.update_cursor()
            self.move_state_changed.emit()
        self.viewport().update()

    def mouseMoveEvent(self, event):
        if self.grabbed is not None:
            self.update_move(event.position())
            event.accept()
            return
        index = self.item_at(event.position())
        if index != self.hover_index:
            self.hover_index = index
            self.update_cursor()
            self.viewport().update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.ignore_release and event.button() == Qt.MouseButton.LeftButton:
            self.ignore_release = False
            event.accept()
            return
        if self.grabbed is None or event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        self.update_move(event.position())
        grab, self.grabbed = self.grabbed, None
        item = self.sheet.placements[grab.index]
        if grab.draft is None:
            self.picked.emit(item.row, item.number)
            self.clicked.emit(self.page_model.index(0))
        else:
            if grab.draft.target != item.target:
                self.moved.emit(item.row, item.number, *grab.draft.target[:2])
            self.move_state_changed.emit()
        self.hover_index = self.item_at(event.position())
        self.update_cursor()
        self.viewport().update()
        event.accept()

    def leaveEvent(self, event):
        self.hover_index = None
        self.viewport().update()
        super().leaveEvent(event)

    def focusOutEvent(self, event):
        self.cancel_move()
        super().focusOutEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.cancel_move():
            event.accept()
            return
        steps = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0), Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1)}
        if self.movable and self.sheet and self.grabbed is None and event.key() in steps and not event.modifiers():
            item = next((item for item in self.sheet.placements if (item.row, item.number) == self.selected), None)
            if item is not None:
                dx, dy = steps[event.key()]
                x, y = item.target[:2]
                moved = item.at_position((x + dx * 72 / 25.4, y + dy * 72 / 25.4), self.sheet.width, self.sheet.height)
                if moved.target != item.target:
                    self.moved.emit(item.row, item.number, *moved.target[:2])
                event.accept()
                return
        super().keyPressEvent(event)


class CropOutputPreview(QWidget):
    toggle_size = pyqtSignal()

    def __init__(self, store, pages, parent):
        super().__init__(parent)
        self.sheets = []
        self.base_sheets = []
        self.movable = False
        self.focus_region = None
        self.expanded = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        header = QHBoxLayout()
        title = QLabel(tr('成品预览'))
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        header.addWidget(title)
        header.addStretch()
        self.enlarge = QToolButton()
        self.enlarge.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.enlarge.clicked.connect(self.toggle_size)
        layout.addLayout(header)

        self.view = _SheetView(store, pages, self)
        self.view.clicked.connect(self.open_from_paper)
        self.fit_width = QToolButton()
        self.fit_width.setText(tr('适合宽度'))
        self.fit_width.setToolTip(tr('适合宽度'))
        self.fit_width.setIcon(toolbar_icon('fit-width'))
        self.fit_width.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.fit_width.setCheckable(True)
        self.fit_width.toggled.connect(self.zoom_to_width)
        self.empty = QLabel()
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        set_theme_style(self.empty, 'background: #EAF0EB; color: #53635B; border: 1px solid #D5DFD6; border-radius: 8px; padding: 8px;')
        self.stack = QStackedWidget()
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.view)
        layout.addWidget(self.stack, 1)

        self.navigation = QWidget()
        nav = QHBoxLayout(self.navigation)
        nav.setContentsMargins(0, 0, 0, 0)
        nav.setSpacing(1)
        self.previous = QToolButton()
        self.previous.setIcon(toolbar_icon('chevron-left'))
        self.previous.setAccessibleName(tr('上一页'))
        self.previous.setToolTip(tr('上一页'))
        self.page = QSpinBox()
        self.page.setAccessibleName(tr('成品页码'))
        self.page.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.page.setKeyboardTracking(False)
        self.page.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.next = QToolButton()
        self.next.setIcon(toolbar_icon('chevron-right'))
        self.next.setAccessibleName(tr('下一页'))
        self.next.setToolTip(tr('下一页'))
        for widget in (self.previous, self.page, self.next):
            nav.addWidget(widget)
        header.addWidget(self.navigation)
        header.addWidget(self.fit_width)
        header.addWidget(self.enlarge)
        self.previous.clicked.connect(self.page.stepDown)
        self.next.clicked.connect(self.page.stepUp)
        self.page.valueChanged.connect(self.show_page)
        self.set_expanded(False)
        self.set_sheets([], None)

    def open_from_paper(self, _):
        if not self.expanded and self.enlarge.isEnabled():
            self.toggle_size.emit()

    def zoom_to_width(self, checked):
        self.view.cancel_move()
        self.view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded if checked
                                             else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.set_fit_page(not checked)

    def set_expanded(self, expanded):
        self.expanded = expanded
        self.view.expanded = expanded
        self.enlarge.setText(tr('返回框选') if expanded else tr('放大'))
        self.enlarge.setToolTip(tr('返回框选') if expanded else tr('放大预览'))
        self.enlarge.setAccessibleName(self.enlarge.toolTip())
        self.enlarge.setIcon(toolbar_icon('zoom-out' if expanded else 'zoom-in'))
        self.enlarge.setEnabled(expanded or bool(self.sheets))
        self.fit_width.setVisible(expanded)
        if not expanded:
            self.fit_width.setChecked(False)
        self.view.update_cursor()
        self.view.refresh_pages(layout=True)

    def set_sheets(self, sheets, focus_region, *, movable=False, positions=None):
        self.base_sheets, self.movable = sheets, movable
        if positions:
            sheets = [sheet.with_positions(positions) for sheet in sheets]
        number = max(1, min(self.page.value(), len(sheets)))
        if focus_region is not None and (self.sheets != sheets or focus_region != self.focus_region):
            number = next((i for i, sheet in enumerate(sheets, 1)
                           if any((item.row, item.number) == focus_region for item in sheet.placements)), number)
        self.sheets, self.focus_region = sheets, focus_region
        with QSignalBlocker(self.page):
            self.page.setRange(1 if sheets else 0, len(sheets))
            self.page.setSuffix(f' / {len(sheets)}')
            self.page.setValue(number if sheets else 0)
        self.navigation.setVisible(len(sheets) > 1)
        self.enlarge.setEnabled(bool(sheets) or self.expanded)
        self.fit_width.setEnabled(bool(sheets))
        self.stack.setCurrentWidget(self.view if sheets else self.empty)
        self.show_page(self.page.value())

    def show_page(self, number):
        base = self.base_sheets[number - 1] if self.sheets else None
        sheet = self.sheets[number - 1] if self.sheets else None
        self.view.show_sheet(base, sheet, self.movable, self.focus_region)
        self.previous.setEnabled(number > 1)
        self.next.setEnabled(number < len(self.sheets))
