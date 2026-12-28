"""Editable recognition boxes on the same rotated page used by the splitter."""
from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen

from app.i18n import tr
from app.pagepreviewlist import ScrollablePagePreview, draw_fitted_page


# The substrate is white paper even in the dark theme.
BOX_COLORS = ('#067564', '#295AAF', '#A34D0E', '#8045AC', '#9F3159')


def region_rect(region):
    return QRectF(*(region[k] for k in ('x', 'y', 'width', 'height')))


def fractions(rect):
    return dict(zip(('x', 'y', 'width', 'height'), rect.getRect()))


class NamingPreview(ScrollablePagePreview):
    picked = pyqtSignal(int)
    edited = pyqtSignal(int, object)

    def __init__(self, store, pages):
        super().__init__(store, pages, draw_content=self.draw,
                         page_caption=lambda row: tr('第 {p0} 页', p0=row+1))
        self.viewport().setMouseTracking(True)
        self.setMinimumSize(265, 250)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.set_fit_page(True)
        self.max_paper_width = 1280
        self.boxes = []
        self.selected = -1
        self.drag = self.draft = None
        self.drawing = self.direct = False
        self.setAccessibleName(tr('识别区域预览'))

    def image_key(self, row):
        width, height = self.store.page_size(self.pages[row])
        return self.generation, row, max(1, round(min(1250, 2100 * width / height)))

    def display(self, boxes, selected, drawing=False):
        self.boxes, self.selected, self.drawing = boxes, selected, drawing
        self.cancel_drag()

    def show_selected(self):
        if not self.fit_page:
            area = self.paper()
            for index, rect, _, _ in self.boxes:
                if index == self.selected:
                    bar = self.verticalScrollBar()
                    offset = self.scaled(rect, area).center().y() - self.viewport().height()/2
                    bar.setValue(bar.value()+round(offset))
                    break

    def cancel_drag(self):
        self.drag = self.draft = None
        self.setCursor(Qt.CursorShape.CrossCursor if self.drawing or self.direct else Qt.CursorShape.ArrowCursor)
        self.viewport().update()

    @staticmethod
    def scaled(rect, paper):
        return QRectF(paper.x()+rect.x()*paper.width(), paper.y()+rect.y()*paper.height(),
                      rect.width()*paper.width(), rect.height()*paper.height())

    def draw(self, painter, paper, row, image):
        draw_fitted_page(painter, paper, image)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipRect(paper)
        boxes = sorted(self.boxes, key=lambda b: b[0] == self.selected)
        new = self.drag and self.drag[0] < 0
        if new and self.draft is not None:
            boxes.append((-1, self.draft, tr('新区域'), BOX_COLORS[0]))
        occupied = []
        if self.direct:
            occupied = [self.scaled(self.draft if self.drag and i == self.drag[0] and self.draft else r, paper)
                        for i, r, _, _ in boxes]
        for index, norm, name, color in boxes:
            active = index == (-1 if new else self.selected)
            area = self.scaled(self.draft if active and self.draft is not None else norm, paper)
            ink = QColor(color)
            tint = QColor(ink)
            tint.setAlpha(28 if active else 14)
            painter.fillRect(area, tint)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ink, 2 if active else 1.4))
            painter.drawRect(area)
            metrics = painter.fontMetrics()
            text = metrics.elidedText(name, Qt.TextElideMode.ElideRight, max(32, int(paper.width()*.52)))
            w, h = metrics.horizontalAdvance(text)+14, metrics.height()+4
            badge = QRectF(min(paper.right()-w, area.left()), max(paper.top(), area.top()-h), w, h)
            if occupied:
                # Closely spaced document rows should still be readable after
                # selecting the next field. Avoid covering another value.
                for candidate in (badge, QRectF(area.right()+6, area.center().y()-h/2, w, h),
                                  QRectF(area.left()-w-6, area.center().y()-h/2, w, h)):
                    if paper.contains(candidate) and not any(candidate.intersects(v) for v in occupied):
                        badge = candidate
                        break
                else:
                    if not active:
                        continue
                occupied.append(badge)
            painter.setBrush(ink)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(badge, 3, 3)
            painter.setPen(QColor('white'))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
            if active:
                painter.setPen(QPen(ink, 1.6))
                painter.setBrush(QColor('white'))
                for pt in (area.topLeft(), area.topRight(), area.bottomLeft(), area.bottomRight()):
                    painter.drawEllipse(pt, 4, 4)
        painter.restore()

    def paper(self):
        if not self.rows:
            return QRectF()
        return self.paper_rect(self.rows[0], self.visualRect(self.page_model.index(0)))

    def hit(self, position):
        paper = self.paper()
        if not paper.adjusted(-5, -5, 5, 5).contains(position):
            return None
        if self.drawing:
            return -1, QRectF(), 'new'
        for index, norm, _, _ in sorted(self.boxes, key=lambda b: b[0] != self.selected):
            rect = self.scaled(norm, paper)
            if not rect.adjusted(-5, -5, 5, 5).contains(position):
                continue
            x, y = position.x(), position.y()
            edge = 'l' if abs(rect.left()-x) < 6 else 'r' if abs(rect.right()-x) < 6 else ''
            edge += 't' if abs(rect.top()-y) < 6 else 'b' if abs(rect.bottom()-y) < 6 else ''
            return index, norm, edge
        if self.direct and paper.contains(position):
            return -1, QRectF(), 'new'
        return None

    def mousePressEvent(self, event):
        hit = self.hit(event.position())
        if not hit or event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        index, norm, edge = hit
        if index >= 0:
            self.picked.emit(index)
        self.setFocus()
        self.drag = index, norm, edge, event.position(), self.paper()
        event.accept()

    def mouseMoveEvent(self, event):
        if not self.drag:
            hit = self.hit(event.position())
            cursor = Qt.CursorShape
            shapes = {'new': cursor.CrossCursor, '': cursor.SizeAllCursor,
                      'lt': cursor.SizeFDiagCursor, 'rb': cursor.SizeFDiagCursor,
                      'rt': cursor.SizeBDiagCursor, 'lb': cursor.SizeBDiagCursor,
                      't': cursor.SizeVerCursor, 'b': cursor.SizeVerCursor,
                      'l': cursor.SizeHorCursor, 'r': cursor.SizeHorCursor}
            self.setCursor(shapes[hit[2]] if hit else cursor.ArrowCursor)
            return super().mouseMoveEvent(event)
        self.drag_to(event.position())
        event.accept()

    def drag_to(self, pos):
        _, norm, edge, start, paper = self.drag
        if not paper.isValid():
            return
        dx, dy = (pos.x()-start.x())/paper.width(), (pos.y()-start.y())/paper.height()
        rect = QRectF(norm)
        if edge == 'new':
            first = QPointF((start.x()-paper.x())/paper.width(), (start.y()-paper.y())/paper.height())
            rect = QRectF(first, first+QPointF(dx, dy)).normalized().intersected(QRectF(0, 0, 1, 1))
        elif not edge:
            rect.moveTo(max(0, min(1-rect.width(), rect.left()+dx)), max(0, min(1-rect.height(), rect.top()+dy)))
        else:
            if 'l' in edge:
                rect.setLeft(max(0, min(rect.right()-.005, rect.left()+dx)))
            if 'r' in edge:
                rect.setRight(min(1, max(rect.left()+.005, rect.right()+dx)))
            if 't' in edge:
                rect.setTop(max(0, min(rect.bottom()-.005, rect.top()+dy)))
            if 'b' in edge:
                rect.setBottom(min(1, max(rect.top()+.005, rect.bottom()+dy)))
        self.draft = rect if min(rect.width(), rect.height()) >= .00499 else None
        self.viewport().update()

    def mouseReleaseEvent(self, event):
        if not self.drag or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        self.drag_to(event.position())
        index, original = self.drag[:2]
        draft = self.draft
        if self.drawing and index < 0 and draft is None and self.drag[4].isValid():
            paper = self.drag[4]
            x = (event.position().x()-paper.x())/paper.width()
            y = (event.position().y()-paper.y())/paper.height()
            draft = QRectF(min(.76, max(0, x-.12)), min(.90, max(0, y-.05)), .24, .10)
        # Leave a freshly drawn frame visible until the field menu is dismissed.
        if draft and draft != original and index < 0 and self.direct:
            self.viewport().repaint()
            self.edited.emit(index, fractions(draft))
            self.cancel_drag()
        else:
            self.cancel_drag()
            if draft and draft != original:
                self.edited.emit(index, fractions(draft))
        event.accept()

    def keyPressEvent(self, event):
        if self.drawing and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Space, Qt.Key.Key_Enter):
            self.edited.emit(-1, fractions(QRectF(.38, .45, .24, .10)))
            return
        if event.key() == Qt.Key.Key_Escape and (self.drag or self.drawing):
            self.cancel_drag()
            self.picked.emit(self.selected)
            return
        super().keyPressEvent(event)
