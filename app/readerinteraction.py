"""Reader panning, link activation and cache-only hover hit testing."""
from app.i18n import tr
import math

from PyQt6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication

from app.rendering import RenderSignals


class ReaderInteraction(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.view = host, host.preview_view
        self.space = False
        self.origin = None
        self._middle_drag = False
        self._global_filter = False
        self.previous_cursor = None
        self.hand_press = None
        self.link_press = self.link_jump = None
        self._link_serial = 0
        self.signals = RenderSignals(self)
        self.signals.done.connect(self._metadata_ready, Qt.ConnectionType.QueuedConnection)
        self.view.viewport().setMouseTracking(True)
        self.attach_filters()

    def attach_filters(self):
        self.detach_filters()
        self.host.installEventFilter(self)
        self.view.installEventFilter(self)
        self.view.viewport().installEventFilter(self)

    def detach_filters(self):
        self._set_global_filter(False)
        for target in (self.host, self.view, self.view.viewport()):
            try:
                target.removeEventFilter(self)
            except RuntimeError:
                pass

    def _set_global_filter(self, active):
        if self._global_filter == active:
            return
        app = QApplication.instance()
        if app is None:
            self._global_filter = False
            return
        if active:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
        self._global_filter = active

    @property
    def panning(self):
        return self.space or self.origin is not None

    def _end_pan(self):
        self._middle_drag = False
        self._set_global_filter(False)
        if self.origin is not None:
            self.origin = None
            self.view.viewport().update()

    def reset(self):
        self.space = False
        self._end_pan()
        self.hand_press = None
        self.link_press = self.link_jump = None
        if self.view.viewport().toolTip():
            self.view.viewport().setToolTip('')
        previous = self.previous_cursor
        self.previous_cursor = None
        if previous is not None and self.view.viewport().cursor() != previous:
            self.view.viewport().setCursor(previous)
        if (self.host.ws.pages and self.view.isVisible()
                and getattr(self.host, '_reading_tool', 'select') == 'hand' and self.links_enabled()
                and self.view.viewport().cursor().shape() != Qt.CursorShape.OpenHandCursor):
            self.view.viewport().setCursor(Qt.CursorShape.OpenHandCursor)

    def busy_gesture(self, *, buttons=True):
        tools = getattr(self.host, 'annotation_tools', None)
        images = getattr(self.host, 'image_tools', None)
        return (self._middle_drag or bool(buttons and QApplication.mouseButtons())
                or self.host.text_selection.start is not None
                or bool(tools and (tools.stroke or tools._move_state or tools._move_committing))
                or bool(images and images.drag))

    def links_enabled(self):
        tools = getattr(self.host, 'annotation_tools', None)
        images = getattr(self.host, 'image_tools', None)
        capture = getattr(self.host, 'region_capture', None)
        translation = getattr(self.host, '_translation', None)
        return (not self.panning and not getattr(self.host, '_task_dialog', None)
                and not (tools and (tools.stroke or tools._move_state or tools._move_committing
                                    or (tools.isVisible() and tools.tool.currentData() != 'browse')))
                and not (images and images.engaged) and not (capture and capture.active)
                and not (translation and translation.region_active))

    def link_at(self, position, *, attachments=False):
        point = self.view.mapToScene(position)
        index = self.view.page_at_point(point)
        if not 0 <= index < len(self.host.ws.pages):
            return None
        summary = self.host.store.cached_annotations(self.host.ws.pages[index])
        if summary:
            local = point - self.view.page_rects[index].topLeft()
            targets = summary.get('links', ())
            if attachments:
                targets = summary.get('file_attachments', ()) + targets
            for link in targets:
                x0, y0, x1, y1 = link['from']
                if x0 <= local.x() <= x1 and y0 <= local.y() <= y1:
                    return index, link
        return None

    def _current(self, pending):
        index, pages = pending['index'], self.host.ws.pages
        return (pages is pending['pages'] and index < len(pages) and pages[index] is pending['ref']
                and self.view.layout_generation == pending['generation'] and self.view.isVisible()
                and self.links_enabled()
                and (pending is self.link_press or (pending is self.link_jump
                     and self.host.ws.preview_index() == index)))

    def _request_metadata(self, pending):
        self._link_serial += 1
        pending['key'] = ('reader_link', self._link_serial, *pending['ref'].render_key)
        self.host.rendering.request(pending['ref'], None, pending['key'], self.signals,
                                    lambda: not self._current(pending), 60, kind='metadata')

    def _metadata_ready(self, key, result):
        for pending in (self.link_press, self.link_jump):
            if pending is None or pending.get('key') != key or not self._current(pending):
                continue
            if result.cancelled or result.generation != self.host.rendering.generation:
                return
            if result.error:
                self.link_press = self.link_jump = None
                self.host.statusBar().showMessage(tr('链接暂时无法读取，请重试。'), 5000)
            elif pending is self.link_jump:
                self._finish_jump(pending)
            elif pending['released']:
                self._finish_click(pending)
            return

    def _finish_click(self, pending, *, deferred=False):
        if not self._current(pending) or pending['dragged']:
            self.link_press = None
            return False
        if self.host.store.cached_annotations(pending['ref']) is None:
            return False
        hit = self.link_at(pending['position'], attachments=True)
        self.link_press = None
        end_hit = self.link_at(pending['end'], attachments=True)
        if hit is not None and hit == end_hit:
            self.host.text_selection.clear()
            self._follow_link(pending['ref'], hit[1])
            return True
        controller = getattr(self.host, '_translation', None)
        segment = pending['translation_segment']
        if controller and segment is not None and hit is None and end_hit is None:
            if segment is controller.segment_at(pending['index'], pending['end']):
                panel = controller.panel
                if (not deferred and self.host.text_selection.active()
                        and (not panel.isVisible() or panel.width() < panel.minimumWidth())):
                    # Opening the sidebar moves the page before a second click can hit the word.
                    self.link_press = pending

                    def open_single_click():
                        if not self.host._closing and self._current(pending):
                            self._finish_click(pending, deferred=True)

                    QTimer.singleShot(QApplication.doubleClickInterval(), Qt.TimerType.PreciseTimer, open_single_click)
                    return False
                self.host.text_selection.clear()
                controller.activate_page_segment(pending['index'], segment)
                return True
        return False

    def _begin_link(self, position, *, released=False, end=None):
        """Activate links, attachments and translated passages only on release."""
        index = self.view.page_at_point(self.view.mapToScene(position))
        if not 0 <= index < len(self.host.ws.pages):
            return
        ref = self.host.ws.pages[index]
        controller = getattr(self.host, '_translation', None)
        segment = controller.segment_at(index, position) if controller else None
        if (self.host.store.cached_annotations(ref) is None
                or self.link_at(position, attachments=True) or segment is not None):
            pending = dict(index=index, ref=ref, pages=self.host.ws.pages,
                           generation=self.view.layout_generation, position=position,
                           end=position if end is None else end, released=released, dragged=False,
                           translation_segment=segment)
            self.link_press = pending
            if self.host.store.cached_annotations(ref) is None:
                self._request_metadata(pending)
            elif released:
                self._finish_click(pending)

    def _follow_link(self, ref, link):
        if link.get('embedded_pdf') is not None:
            self._follow_embedded_pdf(ref, link['embedded_pdf'])
            return
        if 'attachment_id' in link:
            from app.attachmentui import open_attachment
            open_attachment(self.host, ref, link['attachment_id'])
            return
        import pymupdf as p
        if link.get('kind') == p.LINK_URI:
            url = QUrl(str(link.get('uri', '')).strip())
            allowed = (url.scheme().lower() in ('http', 'https') and bool(url.host())
                       or url.scheme().lower() == 'mailto' and bool(url.path()))
            if not url.isValid() or not allowed:
                self.host.statusBar().showMessage(tr('此链接类型暂不支持打开。'), 5000)
                return
            opened = QDesktopServices.openUrl(url)
            self.host.statusBar().showMessage(tr('已交给默认应用打开链接。') if opened
                                             else tr('链接未能打开，请检查系统默认浏览器或邮件应用。'), 5000)
        elif link.get('kind') == p.LINK_GOTO:
            matches = [i for i, target in enumerate(self.host.ws.pages)
                       if target.source_id == ref.source_id and target.source_page == link.get('page')]
            if not matches:
                self.host.statusBar().showMessage(tr('链接指向的页面已不在当前文档中。'), 5000)
                return
            index = next((i for i in matches if self.host.ws.pages[i].copy_group == ref.copy_group), matches[0])
            self._jump_to(index, link.get('to', (0, 0)))
        else:
            self.host.statusBar().showMessage(tr('此链接类型暂不支持打开。'), 5000)

    def _follow_embedded_pdf(self, ref, target):
        from app.attachmentui import open_attachment

        original = self.host.ws
        if not open_attachment(self.host, ref, target) or self.host.ws is original:
            return
        index, point = target.destination, target.point
        if isinstance(index, str):
            destination = self.host.store.named_link_destination(self.host.ws.pages[0], index) or {}
            index, point = destination.get('page', -1), destination.get('to')
        if not 0 <= index < len(self.host.ws.pages):
            self.host.statusBar().showMessage(tr('链接指向的页面已不在当前文档中。'), 5000)
            return
        self._jump_to(index, tuple(point) if point is not None else None)

    def _jump_to(self, index, point):
        self.host.go_to_page(index + 1)
        if point is None:
            return
        pending = dict(index=index, ref=self.host.ws.pages[index], pages=self.host.ws.pages,
                       generation=self.view.layout_generation, point=point)
        self.link_jump = pending
        if self.host.store.cached_annotations(pending['ref']) is None:
            self._request_metadata(pending)
        else:
            self._finish_jump(pending)

    def _finish_jump(self, pending):
        if not self._current(pending):
            return
        import pymupdf as p
        summary = self.host.store.cached_annotations(pending['ref'])
        self.link_jump = None
        point = pending['point']
        if (not isinstance(point, (tuple, list)) or len(point) != 2
                or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in point)):
            return
        mapped = p.Point(point) * p.Matrix(summary['source_pdf_matrix'])
        bounds = self.view.page_rects[pending['index']]
        position = bounds.topLeft() + QPointF(max(0, min(bounds.width(), mapped.x)),
                                             max(0, min(bounds.height(), mapped.y)))
        if not getattr(self.view, 'fit_page', False):
            self.view.ensureVisible(QRectF(position.x(), position.y(), 1, 1), 48, 72)

    def text_cursor(self, position):
        tools = getattr(self.host, 'annotation_tools', None)
        images = getattr(self.host, 'image_tools', None)
        if ((tools and tools.isVisible() and tools.tool.currentData() != 'browse')
                or (images and images.engaged)):
            return
        point = self.view.mapToScene(position)
        index = self.view.page_at_point(point)
        hand = getattr(self.host, '_reading_tool', 'select') == 'hand'
        cursor = Qt.CursorShape.OpenHandCursor if hand else Qt.CursorShape.ArrowCursor
        hit = self.link_at(position, attachments=True) if self.links_enabled() else None
        if hit is not None:
            target = hit[1]
            if 'attachment_id' in target or target.get('embedded_pdf') is not None:
                tooltip = tr('打开附件')
            else:
                tooltip = target.get('uri') or (tr('跳转到文档内页面') if 'page' in target
                                                else tr('此链接类型暂不支持打开'))
            self.view.viewport().setToolTip(tooltip)
            self.view.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            return
        self.view.viewport().setToolTip('')
        if not hand and 0 <= index < len(self.host.ws.pages) and index < len(self.view.page_rects):
            bounds = self.view.page_rects[index]
            ref = self.host.ws.pages[index]
            summary = self.host.store.cached_annotations(ref)
            if bounds.contains(point) and not self.host.store.operation_reason([ref], 'copy'):
                local = point - bounds.topLeft()
                native_text = summary and any(x0 <= local.x() <= x1 and y0 <= local.y() <= y1
                                              for x0, y0, x1, y1 in summary.get('text_boxes', ()))
                translation = getattr(self.host, '_translation', None)
                if native_text or (translation and self.links_enabled() and translation.segment_at(index, position)):
                    cursor = Qt.CursorShape.IBeamCursor
        self.view.viewport().setCursor(cursor)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.Type.WindowDeactivate and watched is self.host:
            self.reset()
        if (self._middle_drag and kind == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.MiddleButton):
            self.view.pan_by(event.globalPosition().toPoint() - self.origin)
            self.reset()
            return watched is self.view.viewport()
        if watched not in (self.view, self.view.viewport()):
            return False
        if (kind in (QEvent.Type.Hide, QEvent.Type.FocusOut)
                or kind == QEvent.Type.UngrabMouse and self._middle_drag):
            self.reset()
            return False
        if not self.view.isVisible() or not self.host.ws.pages or getattr(self.host, '_task_dialog', None):
            self.reset()
            return False
        if kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride):
            if kind == QEvent.Type.KeyPress:
                self.link_press = self.link_jump = None
            if event.key() != Qt.Key.Key_Space:
                return False
            shortcuts = self.host.shortcut_manager
            if shortcuts.uses_reader_space(event):
                return False
            # Only the canvas owns this shortcut; editors keep their normal spaces.
            if QApplication.focusWidget() not in (self.view, self.view.viewport()):
                return False
            if kind == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event.isAutoRepeat():
                return True
            if kind == QEvent.Type.KeyPress:
                if not self.panning and not self.busy_gesture():
                    self.previous_cursor = self.view.viewport().cursor()
                    self.space = True
                    self.view.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            else:
                self.space = False
                if self.origin is None:
                    self.reset()
            return True
        if watched is not self.view.viewport():
            return False
        if self._middle_drag:
            if kind == QEvent.Type.MouseMove and not event.buttons() & Qt.MouseButton.MiddleButton:
                self.reset()
                return False
            if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                        QEvent.Type.MouseButtonDblClick, QEvent.Type.Wheel):
                return True
        middle_press = (kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                        and event.button() == Qt.MouseButton.MiddleButton
                        and event.buttons() == Qt.MouseButton.MiddleButton and not self.panning)
        attachment_press = False
        if (kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton
                and not event.modifiers() and self.links_enabled()):
            tools = getattr(self.host, 'annotation_tools', None)
            pos = event.position().toPoint()
            hit = self.link_at(pos, attachments=True)
            attachment_press = hit is not None and 'attachment_id' in hit[1]
            if tools and not getattr(tools, '_inline_text_box', None):
                annot = tools.annotation_at_position(pos)
                if annot and not attachment_press and (annot['kind'] not in (8, 9) or hit is None):
                    self.link_press = self.link_jump = None
                    return False
                tools.clear_selection()
        left_pan = (kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton
                    and (self.space or event.modifiers() & Qt.KeyboardModifier.AltModifier
                         or (getattr(self.host, '_reading_tool', 'select') == 'hand' and self.links_enabled())))
        if (middle_press or left_pan) and not self.busy_gesture(buttons=False):
            self._middle_drag = middle_press
            if middle_press:
                self._set_global_filter(True)
            if self.previous_cursor is None:
                self.previous_cursor = self.view.viewport().cursor()
            self.origin = event.globalPosition().toPoint()
            if middle_press:
                self.link_press = self.link_jump = None
            elif not self.space and not event.modifiers() & Qt.KeyboardModifier.AltModifier:
                self.hand_press = dict(position=event.position().toPoint(), dragged=False)
            self.view.setFocus(Qt.FocusReason.MouseFocusReason)
            self.view.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return True
        if self.origin is not None:
            if kind == QEvent.Type.MouseMove:
                if self.hand_press is not None:
                    self.hand_press['dragged'] |= ((event.position().toPoint() - self.hand_press['position']).manhattanLength()
                                                    >= QApplication.startDragDistance())
                    if not self.hand_press['dragged']:
                        return True
                position = event.globalPosition().toPoint()
                delta = position - self.origin
                self.origin = position
                self.view.pan_by(delta)
                return True
            if kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                hand_press = self.hand_press
                self._end_pan()
                if self.space:
                    self.view.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
                else:
                    self.reset()
                if (hand_press is not None and not hand_press['dragged'] and self.links_enabled()
                        and (event.position().toPoint() - hand_press['position']).manhattanLength() < QApplication.startDragDistance()):
                    self._begin_link(hand_press['position'], released=True, end=event.position().toPoint())
                return True
        if kind == QEvent.Type.MouseMove and self.space:
            self.view.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            return True
        if kind == QEvent.Type.Wheel:
            self.link_press = self.link_jump = None
        if kind == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
            self.link_press = None
            if not event.modifiers() and self.links_enabled():
                hit = self.link_at(event.position().toPoint(), attachments=True)
                if hit is not None and 'attachment_id' in hit[1]:
                    return True
        if kind == QEvent.Type.MouseButtonPress:
            self.link_press = self.link_jump = None
            if (event.button() == Qt.MouseButton.LeftButton and not event.modifiers()
                    and self.links_enabled()):
                self._begin_link(event.position().toPoint())
                if attachment_press:
                    return True
        pending = self.link_press
        if (pending is not None and not pending['released']
                and kind in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease)):
            pending['end'] = event.position().toPoint()
            pending['dragged'] |= ((pending['end'] - pending['position']).manhattanLength()
                                   >= QApplication.startDragDistance())
            if kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                pending['released'] = True
                if self._finish_click(pending):
                    return True
        if kind == QEvent.Type.MouseMove and not event.buttons():
            self.text_cursor(event.position().toPoint())
        return False
