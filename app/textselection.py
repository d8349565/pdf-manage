"""Read-only text-flow selection for visible and invisible PDF text layers."""
from app.i18n import tr
from math import isfinite
from time import perf_counter

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QPointF, Qt, QTimer
from PyQt6.QtGui import QColor, QContextMenuEvent, QPainterPath, QPen, QShortcut, QTransform
from PyQt6.QtWidgets import QApplication, QGraphicsPathItem

from app.rendering import RenderSignals
from app.themes import CommandMenu


def _single_paragraph(text):
    """Join visual line breaks without separating CJK glyphs or merging English words."""
    from unicodedata import east_asian_width

    parts = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if parts:
            previous = parts[-1]
            if '\t' in previous or '\t' in line:
                parts.append(' ')  # Keep adjacent table rows distinct.
            elif previous.endswith('\u00ad'):
                parts[-1] = previous[:-1]
            elif not (previous.endswith(('-', '‐', '‑', '（', '「', '『', '【', '“', '('))
                      or line[0] in '，。；：？！、）》」』】”,.;:?!%)'
                      or (east_asian_width(previous[-1]) in ('W', 'F')
                          and east_asian_width(line[0]) in ('W', 'F'))):
                parts.append(' ')
        parts.append(line)
    return ''.join(parts).replace('\t', ' ')


class TextSelection(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.view = host, host.preview_view
        self.snapshot = None
        self.page_index = None
        self.key = None
        self.generation = None
        self.start = None
        self._dragging = False
        self.selecting_translation = False
        self.text = ''
        self.area = None
        self._layout = None
        self._selected_raw = None
        self.quads = ()
        self.overlay = None
        self._pending = None
        self._selection_serial = 0
        self.signals = RenderSignals(self)
        self.signals.done.connect(self._snapshot_ready, Qt.ConnectionType.QueuedConnection)
        self.shortcut = QShortcut(self.view)
        self.shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self.shortcut.activated.connect(self.copy)
        self.shortcut.setEnabled(False)
        host.shortcut_manager.bind_shortcut('reader.copy_text', self.shortcut)
        self.translate_shortcut = QShortcut(self.view)
        self.translate_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self.translate_shortcut.activated.connect(self.translate)
        self.translate_shortcut.setEnabled(False)
        host.shortcut_manager.bind_shortcut('reader.translate_selection', self.translate_shortcut)
        self.view.viewport().installEventFilter(self)
        self.view.installEventFilter(self)
        self.sync_shortcut_hint()

    def sync_shortcut_hint(self):
        manager = self.host.shortcut_manager
        drag = tr('Alt＋拖动页面') if manager.uses_reader_space() else tr('按住空格拖动页面（也可 Alt＋拖动）')
        self.view.setAccessibleDescription(tr('点击链接跳转；拖动选择文字；') + manager.hint('reader.copy_text', tr('复制文字')) + '；' + drag)

    def clear(self):
        self._pending = None
        self._selection_serial += 1
        overlay, self.overlay = self.overlay, None
        if overlay is not None and not sip.isdeleted(overlay):
            scene = overlay.scene()
            if scene is not None:
                scene.removeItem(overlay)
        self.text, self.start, self.area = '', None, None
        self._layout = self._selected_raw = None
        self.quads = ()
        self._dragging = False
        self.selecting_translation = False
        self.snapshot, self.page_index, self.key = None, None, None
        self.shortcut.setEnabled(False)
        self.translate_shortcut.setEnabled(False)
        on_cleared = getattr(self.host, '_on_text_selection_cleared', None)
        if on_cleared is not None:
            on_cleared()

    def sync(self):
        if self._pending is not None and not self._pending_current(self._pending):
            self.clear()
        if self.page_index is not None and (
                self.page_index >= len(self.host.ws.pages)
                or self.host.ws.pages[self.page_index].render_key != self.key
                or self.view.layout_generation != self.generation
                or (self.selecting_translation and not self.host._translation.inline_layer.showing_translation(self.page_index))):
            self.clear()

    def active(self):
        tools = getattr(self.host, 'annotation_tools', None)
        translation = getattr(self.host, '_translation', None)
        return (getattr(self.host, '_task_dialog', None) is None
                and not (translation and translation.region_active)
                and getattr(self.host, '_reading_tool', 'select') == 'select'
                and not (tools and tools.isVisible() and tools.tool.currentData() != 'browse'))

    def eventFilter(self, watched, event):
        self.sync()
        if not self.active():
            if self._pending is not None:
                self.clear()
            return False
        if (event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape
                and (self.text or self.start is not None or self._pending is not None)):
            self.clear()
            return True
        if event.type() == QEvent.Type.ContextMenu:
            if not self.handles_menu(event):
                return False
            self.menu(self._keyboard_menu_position() if event.reason() == QContextMenuEvent.Reason.Keyboard
                      else event.pos())
            return True
        if watched is not self.view.viewport() or not self.host.ws.pages:
            return False
        word = event.type() == QEvent.Type.MouseButtonDblClick
        if (event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton):
            if word and self.host.reader_interaction.panning:
                return False
            self.clear()
            if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                return False
            point = self.view.mapToScene(event.position().toPoint())
            index = self.view.page_at_point(point)
            if not 0 <= index < len(self.view.page_rects) or not self.view.page_rects[index].contains(point):
                return False
            ref = self.host.ws.pages[index]
            reason = self.host.store.operation_reason([ref], 'copy')
            if reason:
                self.host.statusBar().showMessage(reason, 5000)
                return False
            if index != self.host.ws.preview_index():
                self.host.go_to_page(index + 1, reveal=False)
            generation = self.view.layout_generation
            snapshot = (self.host.store.cached_text_snapshot(ref, include_tables=True)
                        or self.host.store.cached_text_snapshot(ref, include_tables=False))
            translation = getattr(self.host, '_translation', None)
            displayed = (translation is not None and not translation.panel.selection_btn.isChecked()
                         and translation.inline_layer.showing_translation(index))
            if translation and (snapshot is None or not any(b.get('lines') for b in snapshot['raw'].get('blocks', ()))):
                snapshot = translation.ocr_selection_snapshot(ref) or snapshot
            if snapshot is not None:
                return self._begin(snapshot, ref, index, point, generation, displayed, word=word)
            key = ('text_selection', self._selection_serial, *ref.render_key)
            pending = dict(key=key, pages=self.host.ws.pages, ref=ref, index=index,
                           generation=generation, start=point, end=point, released=word,
                           started=perf_counter(), displayed=displayed, word=word)
            self._pending = pending
            self.view.setFocus(Qt.FocusReason.MouseFocusReason)
            self.host.statusBar().showMessage(tr('正在准备当前页文字…'))
            self.host.rendering.request(ref, None, key, self.signals,
                lambda: self._pending is not pending or not self._pending_current(pending), 50, kind='text')
            return True
        if self._pending is not None and event.type() in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease):
            if event.type() == QEvent.Type.MouseButtonRelease and event.button() != Qt.MouseButton.LeftButton:
                return False
            if not self._pending['released']:
                self._pending['end'] = self.view.mapToScene(event.position().toPoint())
                self._pending['released'] = event.type() == QEvent.Type.MouseButtonRelease
            return True
        if self.start is not None and event.type() in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease):
            if event.type() == QEvent.Type.MouseButtonRelease and event.button() != Qt.MouseButton.LeftButton:
                return False
            self.select(self.view.mapToScene(event.position().toPoint()))
            if event.type() == QEvent.Type.MouseButtonRelease:
                self._finish()
            return True
        return False

    def _pending_current(self, pending):
        index, pages = pending['index'], self.host.ws.pages
        return (pages is pending['pages'] and index < len(pages) and pages[index] is pending['ref']
                and self.host.ws.preview_index() == index
                and self.view.layout_generation == pending['generation'] and self.active())

    def _begin(self, snapshot, ref, index, point, generation, displayed, *, word=False):
        if displayed and not self.host._translation.inline_layer.showing_translation(index):
            return False
        if not displayed and not any(block.get('lines') for block in snapshot['raw'].get('blocks', ())):
            return False
        self.selecting_translation = displayed
        self.snapshot, self.page_index, self.key = snapshot, index, ref.render_key
        self.generation, self.start = generation, point
        self.view.setFocus(Qt.FocusReason.MouseFocusReason)
        if word:
            self.select(point, word=True)
            self._finish()
        return True

    def _snapshot_ready(self, key, result):
        pending = self._pending
        if pending is None or pending['key'] != key:
            return
        self._pending = None
        if (not self._pending_current(pending) or result.cancelled
                or result.generation != self.host.rendering.generation):
            return
        self.host.rendering.diagnostics.record('text_selection_snapshot',
            duration_ms=round((perf_counter() - pending['started']) * 1000, 2), failed=bool(result.error))
        if result.error or result.value is None:
            self.host.statusBar().showMessage(tr('当前页文字暂时无法读取，请重试。'), 5000)
            return
        if not self._begin(result.value, pending['ref'], pending['index'], pending['start'],
                           pending['generation'], pending['displayed'], word=pending['word']):
            self.host.statusBar().showMessage(tr('当前页没有可选择的文字层。'), 5000)
            return
        if pending['word']:
            return
        self.select(pending['end'])
        if pending['released']:
            self._finish()
        else:
            self.host.statusBar().showMessage(tr('当前页文字已准备好，可继续拖动选择。'), 3500)

    def _finish(self):
        point, self.start = self.start, None
        self._layout = None
        if not self.text:
            reader = self.host._active_aloud()
            jump = (point is not None and not self._dragging and not self.selecting_translation
                    and reader is not None and not reader.selection)
            if jump:
                index = self.page_index
                local = point - self.view.page_rects[index].topLeft()
                generation = reader.generation
                snapshot = self.snapshot
            self.clear()
            if jump:
                # Wait for the system double-click interval so word selection wins.
                serial = self._selection_serial

                def seek():
                    if (not sip.isdeleted(self) and serial == self._selection_serial
                            and self.active() and reader.generation == generation):
                        reader.jump_to_text(index, local, snapshot)

                QTimer.singleShot(QApplication.doubleClickInterval(), seek)
            return
        if self.selecting_translation:
            self.host.statusBar().showMessage(self.host.shortcut_manager.hint('reader.copy_text', tr('复制译文')), 5000)
            return
        self.host.statusBar().showMessage(self.host.shortcut_manager.hint('reader.copy_text',
            tr('已选取 {p0} 字 · 可右键复制、查找或翻译', p0=f'{len(self.text)}')), 5000)
        on_selected = getattr(self.host, '_on_text_selected', None)
        if on_selected is not None:
            on_selected(self.text, self.page_index, self.area)

    def select(self, point, *, word=False):
        try:
            self._update_selection(point, word=word)
        except (ArithmeticError, LookupError, RuntimeError, TypeError, ValueError) as error:
            self.clear()
            self.host.rendering.diagnostics.record('text_selection_failed', error=type(error).__name__)
            self.host.statusBar().showMessage(tr('当前页文字暂时无法读取，请重试。'), 5000)

    def _update_selection(self, point, *, word):
        import pymupdf as p
        from app.pdfedits import SelectionLayout, selected_lines, selection_range, selection_quads, selection_word
        if not self._dragging:
            if not word:
                distance = (self.view.mapFromScene(point) - self.view.mapFromScene(self.start)).manhattanLength()
                if distance < QApplication.startDragDistance():
                    return
                self._dragging = True
            translation = getattr(self.host, '_translation', None)
            if self.selecting_translation:
                self.snapshot = translation.inline_layer.selection_snapshot(self.page_index, self.snapshot)
            elif translation:
                translation.inline_layer.set_selecting_source(True)
        if self.start is None or self.page_index is None or self.snapshot is None:
            return
        bounds = self.view.page_rects[self.page_index]
        point = QPointF(max(bounds.left(), min(bounds.right(), point.x())),
                        max(bounds.top(), min(bounds.bottom(), point.y())))
        matrix = p.Matrix(self.snapshot['matrix'])
        end = p.Point(point.x() - bounds.left(), point.y() - bounds.top()) * ~matrix
        tables = () if word else self.snapshot.get('tables', ())
        if word:
            raw, self.area = selection_word(self.snapshot['raw'], end)
        else:
            start = p.Point(self.start.x() - bounds.left(), self.start.y() - bounds.top()) * ~matrix
            if self._layout is None:
                self._layout = SelectionLayout(self.snapshot['raw'])
            raw, self.area = selection_range(self.snapshot['raw'], start, end, tables, layout=self._layout)
            self._selected_raw = raw
        from app.documentlayout import selection_text
        # Partial overlap with an inferred table must not reorder surrounding prose.
        tables = [table for table in tables if p.Rect(table.bbox).contains(self.area)]
        if self.selecting_translation:
            from app.translation.visibletext import excerpt
            self.text = excerpt(raw, self.area, tables)
        else:
            self.text = selection_text(raw, self.area, tables)
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        try:
            quads = selection_quads(raw, self.area)
        except (ArithmeticError, RuntimeError, ValueError):
            quads = (tuple(tuple(pt) for pt in p.Rect(char['bbox']).quad)
                     for _, chars in selected_lines(raw, self.area) for char, _ in chars)
        # Keep the exact bands painted on screen, including double-click and multi-column ranges.
        self.quads = tuple(q for q in quads if all(isfinite(x) and isfinite(y) for x, y in q))
        for quad in self.quads:
            path.moveTo(*quad[0])
            for i in (1, 3, 2):
                path.lineTo(*quad[i])
            path.closeSubpath()
        # Transform the entire selection in Qt, once, even for hundreds of
        # separate OCR word boxes. PDF and Qt use the same affine convention.
        transform = QTransform(matrix.a, matrix.b, matrix.c, matrix.d,
                               matrix.e + bounds.left(), matrix.f + bounds.top())
        if self.overlay is None or sip.isdeleted(self.overlay):
            self.overlay = QGraphicsPathItem()
            self.overlay.setZValue(6)
            self.overlay.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self.overlay.setPen(QPen(Qt.PenStyle.NoPen))
            self.overlay.setBrush(QColor(20, 149, 135, 70))
        if self.overlay.scene() is None:
            self.view.scene().addItem(self.overlay)
        self.overlay.setPath(transform.map(path))
        self.shortcut.setEnabled(bool(self.text))
        self.translate_shortcut.setEnabled(bool(self.text) and not self.selecting_translation)

    def copy(self, *, as_paragraph=False):
        self.sync()
        if not self.text or self.page_index is None:
            return
        if not self.host._allow_operation('copy'):
            return
        plain_fallback = False
        # Cross-column ranges may still need table separators. A single
        # resolved column or a contents list already has its final order.
        if (self._selected_raw is not None
                and ('flow_text' not in self._selected_raw or self._selected_raw.get('cross_column'))
                and ('tables' not in self.snapshot or
                     (not self.snapshot['tables'] and self.snapshot.get('aligned_tables_checked') is False))):
            from app.progress import run_operation
            ref = self.host.ws.pages[self.page_index]
            try:
                snapshot = run_operation(self.host, '整理所选文字',
                    lambda progress: self.host.store.text_snapshot(ref, infer_aligned_tables=True))
            except Exception:
                plain_fallback = True
            else:
                self.sync()
                if not self.text or self.page_index is None:
                    return
                from app.documentlayout import selection_text
                import pymupdf as p
                self.snapshot = snapshot
                # Late table detection may add tabs, never change the highlighted glyphs.
                tables = [table for table in snapshot.get('tables', ()) if p.Rect(table.bbox).contains(self.area)]
                if tables:
                    self.text = selection_text(self._selected_raw, self.area, tables)
        self.sync()
        if not self.text or self.page_index is None:
            return
        copied = _single_paragraph(self.text) if as_paragraph else self.text
        QApplication.clipboard().setText(copied)
        self.host.statusBar().showMessage(
            tr('表格排版无法读取，已按普通文字复制。') if plain_fallback else tr('已复制 {p0} 字', p0=f'{len(copied)}'), 5000 if plain_fallback else 3500)

    def translate(self):
        self.sync()
        if not self.text or self.page_index is None or self.selecting_translation:
            return
        if not self.host._allow_operation('copy'):
            return
        handler = getattr(self.host, 'translate_selected_text', None)
        if handler is not None:
            handler()

    def search_in_document(self):
        self.sync()
        query = ' '.join((self.text or '').split())
        bar = getattr(self.host, 'search_bar', None)
        if not query or self.selecting_translation or bar is None or not self.host.ws.pages:
            return
        query = query[:bar.input.maxLength()]
        self.host.open_search()
        bar.input.setText(query)
        bar.enter()

    def handles_menu(self, event):
        self.sync()
        if not self.text or not self.active():
            return False
        if event.reason() == QContextMenuEvent.Reason.Keyboard:
            return True
        item = self.overlay
        return (item is not None and not sip.isdeleted(item) and item.isVisible()
                and item.contains(item.mapFromScene(self.view.mapToScene(event.pos()))))

    def _keyboard_menu_position(self):
        viewport = self.view.viewport().rect()
        if self.overlay is not None and not sip.isdeleted(self.overlay):
            center = self.view.mapFromScene(self.overlay.boundingRect().center())
            if viewport.contains(center):
                return center
        return viewport.center()

    def _read_on(self):
        self.sync()
        reader = self.host._active_aloud()
        if reader is None or not self.quads or self.selecting_translation or self.page_index is None:
            return
        # Anchor at the start of the first painted band, including reversed selections.
        a, b, c, d = (QPointF(*p) for p in self.quads[0])
        start = (a + c) / 2
        along = (b + d) / 2 - start
        point = start + along / max(2., abs(along.x()) + abs(along.y()))
        local = QTransform(*self.snapshot['matrix']).map(point)
        reader.read_from(self.page_index, local)

    def menu(self, position):
        self.sync()
        if not self.text or not self.active():
            return
        controller = getattr(self.host, '_translation', None)
        if controller is not None and controller.mini_bar.isVisible():
            controller.mini_bar.hide()
        menu = CommandMenu(self.view)
        binding = self.host.shortcut_manager.label('reader.copy_text')
        label = tr('复制译文') if self.selecting_translation else tr('复制文字')
        copy = menu.addAction(label + ('\t' + binding if binding else ''))
        copy.triggered.connect(self.copy)
        if not self.selecting_translation:
            menu.addAction(tr('复制为单段文字')).triggered.connect(lambda: self.copy(as_paragraph=True))
            menu.addSeparator()
            if self.text.strip():
                if self.quads and self.host._active_aloud() is not None:
                    menu.addAction(tr('从选区开头往下读')).triggered.connect(self._read_on)
                menu.addAction(tr('在文档中查找')).triggered.connect(self.search_in_document)
            t_binding = self.host.shortcut_manager.label('reader.translate_selection')
            translate = menu.addAction(tr('翻译所选文字') + ('\t' + t_binding if t_binding else ''))
            translate.triggered.connect(self.translate)
            menu.addSeparator()
            tools = self.host._ensure_annotation_tools()
            ref = self.host.ws.pages[self.page_index]
            editable = bool(self.quads) and not self.host.store.operation_reason(self.host.ws.pages, 'annotate')
            for kind, title in (('highlight', tr('高亮所选文字')), ('underline', tr('下划线')), ('note', tr('添加便签'))):
                action = menu.addAction(title)
                action.setEnabled(editable)
                action.triggered.connect(lambda checked=False, k=kind: tools.mark_selection(k, ref, position))
                if kind == 'highlight':
                    tools.add_highlight_colors(menu, ref, position, editable)
            menu.addSeparator()
            self.host._sync_selection_bar_action()
            menu.addAction(self.host.selection_bar_action)
        menu.addAction(tr('取消选择') + '\tEsc').triggered.connect(self.clear)
        try:
            menu.exec(self.view.viewport().mapToGlobal(position))
        finally:
            menu.deleteLater()
