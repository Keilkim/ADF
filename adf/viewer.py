from collections import OrderedDict, deque
import math
import time
import pymupdf
from PySide6.QtCore import Qt, QLineF, QRectF, QPointF, QPoint, QSize, QSizeF, QTimer, QElapsedTimer, Signal, QSignalBlocker, QEvent, QMimeData, QByteArray
from PySide6.QtGui import QColor, QDrag, QFont, QPalette, QPainter, QPixmap, QImage, QPen, QBrush, QCursor, QTransform, QTextCursor, QTextCharFormat, QTextBlockFormat, QInputDevice
from PySide6.QtWidgets import (QGraphicsView, QGraphicsScene, QGraphicsItem,
    QGraphicsObject, QGraphicsPixmapItem, QGraphicsProxyWidget, QListWidget, QListWidgetItem, QAbstractItemView, QToolButton, QApplication,
    QStyledItemDelegate, QStyleOptionViewItem, QStyle)

from . import pinch
from .theme import ACCENT, ACCENT_TEXT, ACCENT_SOFT, ACCENT_SELECTED, WORKSPACE
from .text_groups import new_text_box, text_group_at
from .page_layout import spread_groups
from .snapping import SnapIndex
from .skeleton import ShimmerClock, paint_skeleton
from .tabs import TAB_MIME
from .raster_cache import PAGE_CACHE_BYTES, PAGE_CACHE_ENTRIES, THUMB_CACHE_BYTES, RasterCache, pixmap_bytes, visible_rows


RENDER_OVERSAMPLE = 1.5
THUMB_PIXMAP_ROLE = Qt.ItemDataRole.UserRole + 6
# Pages dragged out of a thumbnail list, as a standalone PDF another XDF window can insert.
PAGES_MIME = 'application/x-xdf-pages'


def page_raster(page, scale, clip=None, max_pixels=16_000_000):
    """Return pixels and their exact page extent, including MuPDF's rounding."""
    bounds = page.rect if clip is None else pymupdf.Rect(clip) & page.rect
    area = bounds.width * bounds.height
    scale = min(scale, math.sqrt(max_pixels / max(1, area)))
    pm = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=bounds,
                         alpha=False, colorspace=pymupdf.csRGB)
    pixmap = QPixmap.fromImage(QImage(pm.samples_mv, pm.width, pm.height, pm.stride, QImage.Format.Format_RGB888).copy())
    return pixmap, QRectF(pm.x/scale, pm.y/scale, pm.width/scale, pm.height/scale)


def page_pixmap(page, scale):
    return page_raster(page, scale)[0]


class PageItem(QGraphicsItem):
    def __init__(self, index, width, height):
        super().__init__()
        self.index = index
        self.rect = QRectF(0, 0, width, height)
        self.pixmap = None
        self.raster_key = None
        self.pixmap_rect = QRectF(self.rect)
        self.highlights = []

    def boundingRect(self):
        return self.rect.adjusted(-2, -2, 4, 5)

    def paint(self, painter, option, widget=None):
        painter.fillRect(self.rect.translated(2, 3), QColor(0, 0, 0, 22))
        if self.pixmap:
            painter.fillRect(self.rect, Qt.GlobalColor.white)
            painter.save()
            painter.setClipRect(self.rect)
            painter.drawPixmap(self.pixmap_rect, self.pixmap, QRectF(self.pixmap.rect()))
            painter.restore()
        else:
            # Not rendered yet: the placeholder, its sweep shared across the
            # scene so side-by-side pages move as one.
            scene = self.scene()
            span = scene.sceneRect() if scene is not None else self.sceneBoundingRect()
            offset = self.scenePos().x()
            paint_skeleton(painter, self.rect, ShimmerClock.instance().phase(),
                           span.left()-offset, max(1.0, span.width()))
            painter.setPen(QColor('#b4bcc8'))
            painter.drawText(self.rect, Qt.AlignmentFlag.AlignCenter, str(self.index + 1))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 203, 65, 110))
        for rect in self.highlights:
            painter.drawRect(rect)


class ImagePlacement(QGraphicsObject):
    def __init__(self, pixmap, width, parent, view=None):
        super().__init__(parent)
        self.view = view
        self.dragging = False
        self._geometry_active = False
        self._press_offset = QPointF()
        self._drag_scene_pos = QPointF()
        self.pm = pixmap
        self.size = QSizeF(width, width * pixmap.height() / max(1, pixmap.width()))
        self.resizing = False
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsMovable | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setZValue(20)

    def boundingRect(self):
        return QRectF(0, 0, self.size.width(), self.size.height()).adjusted(-3, -3, 5, 5)

    def paint(self, painter, option, widget=None):
        r = QRectF(0, 0, self.size.width(), self.size.height())
        painter.drawPixmap(r, self.pm, QRectF(self.pm.rect()))
        painter.setPen(QPen(QColor(ACCENT), 1.4))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(r)
        painter.setBrush(QColor('white'))
        painter.drawRect(QRectF(r.right()-4, r.bottom()-4, 8, 8))

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        self.dragging = True
        self._geometry_active = False
        self._press_offset = event.pos()
        self._drag_scene_pos = event.scenePos()
        self.resizing = (event.pos() - QPointF(self.size.width(), self.size.height())).manhattanLength() < 22
        if self.resizing:
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._geometry_active = True
        self.update_geometry(event.scenePos(), event.modifiers())
        event.accept()

    def update_geometry(self, scene_pos, modifiers):
        self._drag_scene_pos = scene_pos
        local = self.mapFromScene(scene_pos)
        if self.resizing:
            self.prepareGeometryChange()
            width = min(max(15, local.x()), self.parentItem().rect.width() - self.pos().x())
            height = width * self.pm.height() / self.pm.width()
            maxh = self.parentItem().rect.height() - self.pos().y()
            if height > maxh:
                height = maxh
                width = height * self.pm.width() / self.pm.height()
            self.size = QSizeF(width, height)
        else:
            pos = self.parentItem().mapFromScene(scene_pos) - self._press_offset
            self.setPos(max(0, min(pos.x(), self.parentItem().rect.width()-self.size.width())),
                        max(0, min(pos.y(), self.parentItem().rect.height()-self.size.height())))
        if self.view:
            rect = self.view.snap_geometry(self.parentItem(), QRectF(self.pos(), self.size),
                modifiers, resize=self.resizing, ratio=self.pm.height()/self.pm.width(), minimum=(15., 0.))
            self.prepareGeometryChange()
            self.setPos(rect.topLeft())
            self.size = rect.size()
        self.update()

    def mouseReleaseEvent(self, event):
        if self._geometry_active:
            self.update_geometry(event.scenePos(), event.modifiers())
        self.dragging = False
        self.resizing = False
        if self.view:
            self.view.clear_snap_guides()
        super().mouseReleaseEvent(event)


class TextPlacement(QGraphicsObject):
    """Directly manipulated preview for a PDF paragraph, including line breaks."""

    geometryChanged = Signal()

    def __init__(self, text, rect, parent, rotation=0, editor=None, view=None):
        super().__init__(parent)
        self.view = view
        self.dragging = False
        self._geometry_active = False
        self._press_offset = QPointF()
        self._drag_scene_pos = QPointF()
        self.original_text = text
        self.preview_text = text
        self.size = QSizeF(max(18.0, rect.width()), max(10.0, rect.height()))
        self.resizing = False
        self.rotation = rotation
        self._press_pos = QPointF()
        self._press_size = QSizeF()
        self.setPos(rect.topLeft())
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsMovable | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setZValue(30)
        self.editor = editor
        self.proxy = None
        if editor is not None:
            editor.setParent(None)
            self.proxy = QGraphicsProxyWidget(self)
            self.proxy.setWidget(editor)
            self.proxy.setMinimumSize(1, 1)
            self.layout_editor()
            editor.show()

    def layout_editor(self):
        if self.proxy is None:
            return
        width, height = self.size.width(), self.size.height()
        if self.rotation in (90, 270):
            width, height = height, width
        self.proxy.resize(max(1, width), max(1, height))
        self.proxy.setRotation(self.rotation)
        x, y = {0:(0,0), 90:(self.size.width(),0),
                180:(self.size.width(),self.size.height()), 270:(0,self.size.height())}[self.rotation]
        self.proxy.setPos(x, y)

    def detach_editor(self, parent):
        if self.proxy:
            editor = self.editor
            self.proxy.setWidget(None)
            editor.hide()
            editor.setParent(parent)
            self.editor = None

    def boundingRect(self):
        return QRectF(0, 0, self.size.width(), self.size.height()).adjusted(-4, -4, 6, 6)

    def paint(self, painter, option, widget=None):
        rect = QRectF(0, 0, self.size.width(), self.size.height())
        painter.setPen(QPen(QColor(ACCENT), 1.5, Qt.PenStyle.SolidLine))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 2, 2)
        painter.setBrush(QColor('white'))
        painter.drawRect(QRectF(rect.right() - 4, rect.bottom() - 4, 8, 8))

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        self.dragging = True
        self._geometry_active = False
        self._press_offset = event.pos()
        self._drag_scene_pos = event.scenePos()
        self.resizing = (event.pos() - QPointF(self.size.width(), self.size.height())).manhattanLength() < 18
        self._press_pos = self.pos()
        self._press_size = QSizeF(self.size)
        if self.resizing:
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._geometry_active = True
        self.update_geometry(event.scenePos(), event.modifiers())
        event.accept()

    def update_geometry(self, scene_pos, modifiers):
        self._drag_scene_pos = scene_pos
        local = self.mapFromScene(scene_pos)
        previous_pos, previous_size = QPointF(self.pos()), QSizeF(self.size)
        if self.resizing:
            self.prepareGeometryChange()
            width = min(max(18.0, local.x()), self.parentItem().rect.width() - self.x())
            height = min(max(10.0, local.y()), self.parentItem().rect.height() - self.y())
            self.size = QSizeF(width, height)
        else:
            pos = self.parentItem().mapFromScene(scene_pos) - self._press_offset
            self.setPos(max(0.0, min(pos.x(), self.parentItem().rect.width() - self.size.width())),
                        max(0.0, min(pos.y(), self.parentItem().rect.height() - self.size.height())))
        if self.view:
            rect = self.view.snap_geometry(self.parentItem(), QRectF(self.pos(), self.size), modifiers,
                                           resize=self.resizing)
            self.prepareGeometryChange()
            self.setPos(rect.topLeft())
            self.size = rect.size()
        self.layout_editor()
        self.update()
        if self.pos() != previous_pos or self.size != previous_size:
            self.geometryChanged.emit()
            # Inline text can grow after rewrapping; guides describe the final box.
            if self.view:
                self.view.refresh_snap_guides(self.parentItem(), QRectF(self.pos(), self.size),
                                             modifiers, self.resizing)

    def mouseReleaseEvent(self, event):
        if self._geometry_active:
            self.update_geometry(event.scenePos(), event.modifiers())
        was_resizing = self.resizing
        self.dragging = False
        self.resizing = False
        if self.view:
            self.view.clear_snap_guides()
        if not was_resizing:
            super().mouseReleaseEvent(event)
        if self.pos() != self._press_pos or self.size != self._press_size:
            self.geometryChanged.emit()


class PdfView(QGraphicsView):
    pageChanged = Signal(int)
    zoomChanged = Signal(float)
    textRequested = Signal(int, object)
    textFinished = Signal()
    textGeometryChanged = Signal()
    textPreviewError = Signal(str)
    imageSelected = Signal(int, int)
    selectedText = Signal(str)
    selectionCleared = Signal()
    renderError = Signal(str)
    filesDropped = Signal(list)
    stampRequested = Signal(int, object)
    stampCanceled = Signal()
    inkTransformed = Signal(int, int, object, object)
    objectTransformed = Signal(int, object, object)
    nodesChanged = Signal(int, object, object)
    shapeDrawn = Signal(int, str, object)
    objectDeleteRequested = Signal()
    objectSelectionChanged = Signal(object)
    escapeRequested = Signal()
    regionCopied = Signal()
    # Once per load(): the pages in view are drawn (or could not be), so
    # slower work such as thumbnails can start without delaying them.
    renderSettled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.settle_pending = False
        # Where the paragraph editor goes when its placement ends; the
        # window when None.
        self.editor_home = None
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QColor(WORKSPACE))
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setAcceptDrops(True)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.document = None
        self.pages = []
        self.current = 0
        self.mode = 'continuous'
        self.page_wheel_clock = QElapsedTimer()
        self.reset_page_wheel()
        self.fit_mode = 'page'
        self.start_right = False
        self.text_mode = False
        self.text_add_mode = False
        self.new_text_size = 11
        self.text_placement = None
        self.text_page = None
        self.text_selection_data = None
        self.text_preview_source = None
        self.text_preview_document = None
        self.preview_revision = 0
        self.ink_selection = None
        self.object_selection = None
        self.node_editor = None
        self.object_above = None
        self.shape_kind = None
        self.shape_style = dict(fill=None, stroke=(0., 0., 0.), width=.5)
        self.shape_draft = None
        self.object_preview_document = None
        self.object_cache = OrderedDict()
        self.ink_preview_document = None
        self.text_preview_values = None
        self.text_preview_timer = QTimer(self)
        self.text_preview_timer.setSingleShot(True)
        self.text_preview_timer.timeout.connect(self.render_text_preview)
        self.image_mode = False
        self.object_mode = False
        self.copy_region_mode = False
        self.stamp_pixmap = None
        self.stamp_width_mm = 20
        self.stamp_ghost = None
        self.stamp_press_page = None
        self.placement = None
        self.snap_enabled = True
        self.snap_cache = OrderedDict()
        self.snap_guides = []
        self.snap_page = None
        self.cache = RasterCache(PAGE_CACHE_ENTRIES, PAGE_CACHE_BYTES)
        # Pages MuPDF could not draw, by (page, preview revision): the scale
        # of the failure, or None once another scale failed too. Skipped until
        # the page changes or the document reloads, whatever the region.
        self.failed_rasters = {}
        self.render_signature = None
        self.render_work = deque()
        self.displayed_pages = set()
        self.selection_start = None
        self.selection_item = None
        self.selected_page = None
        self.cursor_text_cache = OrderedDict()
        self.page_text_cache = OrderedDict()
        self.last_double_click = None
        self.selection_pointer = None
        self.selection_extending = False
        # Dragging a selection past the window edge scrolls the document.
        self.selection_scroll = QTimer(self)
        self.selection_scroll.setInterval(30)
        self.selection_scroll.timeout.connect(self.scroll_selection)
        self.highlight_data = []
        self.render_timer = QTimer(self)
        self.render_timer.setSingleShot(True)
        self.render_timer.timeout.connect(self.render_visible)
        self.verticalScrollBar().valueChanged.connect(self.schedule_render)
        self.horizontalScrollBar().valueChanged.connect(self.schedule_render)
        self.verticalScrollBar().valueChanged.connect(self.update_stamp_cursor)
        self.horizontalScrollBar().valueChanged.connect(self.update_stamp_cursor)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        from .pen import PenInput
        self.pen = PenInput(self)
        # Installed after the pen, so its filter sees mouse events first.
        from .pan import TemporaryPan
        self.pan = TemporaryPan(self)

    def load(self, document, current=0):
        self.reset_page_wheel()
        self.pen.cancel()
        self.clear_ink_selection()
        self.clear_object_selection()
        self.object_cache.clear()
        self.clear_text_selection()
        self.clear_region_selection()
        self.snap_cache.clear()
        self.cursor_text_cache.clear()
        self.page_text_cache.clear()
        self.placement = None
        self.text_placement = None
        self.text_page = None
        self.selection_item = None
        self.selection_start = None
        self.stamp_ghost = None
        self.selected_page = None
        self.render_work.clear()
        self.displayed_pages.clear()
        self.render_signature = None
        self.scene().clear()
        self.cache.clear()
        self.failed_rasters.clear()
        self.document = document
        self.pages = []
        self.current = min(max(current, 0), max(0, document.page_count-1))
        if document.doc:
            for i in range(document.page_count):
                width, height = document.page_size(i)
                item = PageItem(i, width, height)
                self.scene().addItem(item)
                self.pages.append(item)
        self.layout_pages()
        self.settle_pending = bool(self.pages)
        self.goto(self.current)
        self.update_stamp_cursor()
        if not self.pages:
            self.sync_shimmer(False)
            self.renderSettled.emit()

    def settle_render(self):
        if self.settle_pending:
            self.settle_pending = False
            self.renderSettled.emit()

    def sync_shimmer(self, waiting):
        """Sweep the placeholders only while a page in view waits to be drawn."""
        clock = ShimmerClock.instance()
        if waiting and self.isVisible():
            clock.subscribe(self)
        else:
            clock.unsubscribe(self)

    def hideEvent(self, event):
        self.render_timer.stop()
        self.render_signature = None
        self.render_work.clear()
        # A minimised window comes back as it was, so it keeps its images.
        # A tab sent to the back keeps them only in the shared reuse cache;
        # showEvent puts them back before the first paint.
        if not event.spontaneous():
            for page in self.displayed_pages:
                if page.pixmap is None or page.raster_key is None or page.raster_key[3] is not None:
                    continue    # stale since invalidate_page, or a live preview
                if page.raster_key[:3] not in self.cache.entries:
                    self.cache.put(page.raster_key[:3], (page.pixmap, page.pixmap_rect),
                                   pixmap_bytes(page.pixmap))
            self.retain_displayed_pages(set())
        self.sync_shimmer(False)
        super().hideEvent(event)

    def showEvent(self, event):
        # QGraphicsView re-centres on a centre point it last recorded, which
        # programmatic scrolling (goto, set_zoom) does not update; a tab
        # brought back would then jump away from the reading position.
        horizontal, vertical = self.horizontalScrollBar().value(), self.verticalScrollBar().value()
        super().showEvent(event)
        self.horizontalScrollBar().setValue(horizontal)
        self.verticalScrollBar().setValue(vertical)
        if self.pages:
            self.render_visible(cached_only=True)

    def invalidate_page(self, index):
        for key in list(self.snap_cache):
            if key[0] == index:
                del self.snap_cache[key]
        self.clear_snap_guides()
        for key in tuple(self.cache):
            if key[0] == index:
                self.cache.discard(key)
        self.failed_rasters = {key: scale for key, scale in self.failed_rasters.items() if key[0] != index}
        self.pages[index].raster_key = None
        self.schedule_render()

    @property
    def cache_bytes(self):
        return self.cache.byte_count

    def snap_index(self, page_item):
        exclusion = (tuple(self.text_selection_data['bbox'])
                     if self.text_selection_data and self.text_page == page_item.index else None)
        if self.object_selection is not None and self.object_selection.index == page_item.index:
            exclusion = self.object_selection.target['rect']
        key = (page_item.index, self.document.revision, exclusion)
        if key not in self.snap_cache:
            page = self.document.doc[page_item.index]
            objects = []

            def add(rect):
                rect = pymupdf.Rect(rect) * page.rotation_matrix
                objects.append(QRectF(rect.x0, rect.y0, rect.width, rect.height))

            excluded = pymupdf.Rect(exclusion) if exclusion else None
            data = page.get_text('dict', flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
            for block in data['blocks']:
                if block['type'] != 0:
                    continue
                block_rect = pymupdf.Rect()
                for line in block['lines']:
                    line_rect = pymupdf.Rect()
                    for span in line['spans']:
                        rect = pymupdf.Rect(span['bbox'])
                        if not span['text'].strip() or (excluded and excluded.contains((rect.tl + rect.br)/2)):
                            continue
                        add(rect)
                        line_rect |= rect
                    if not line_rect.is_empty:
                        add(line_rect)
                        block_rect |= line_rect
                if not block_rect.is_empty:
                    add(block_rect)
            for info in page.get_image_info():
                if not excluded or not excluded.contains(pymupdf.Rect(info['bbox']).tl):
                    add(info['bbox'])
            for drawing in page.get_drawings():
                if not excluded or not excluded.contains(drawing['rect'].tl):
                    add(drawing['rect'])
            for annotation in page.annots() or ():
                add(annotation.rect)
            self.snap_cache[key] = SnapIndex(page_item.rect, objects)
            while len(self.snap_cache) > 8:
                self.snap_cache.popitem(last=False)
        self.snap_cache.move_to_end(key)
        return self.snap_cache[key]

    def clear_snap_guides(self):
        self.snap_guides = []
        self.snap_page = None
        self.viewport().update()

    def snapping_active(self, modifiers):
        return self.snap_enabled and not (modifiers & Qt.KeyboardModifier.AltModifier)

    def snap_geometry(self, page, rect, modifiers=Qt.KeyboardModifier.NoModifier, **options):
        if not self.snapping_active(modifiers):
            self.clear_snap_guides()
            return rect
        result, self.snap_guides = self.snap_index(page).snap(
            rect, 7.0 / max(.01, abs(self.transform().m11())), **options)
        self.snap_page = page
        self.viewport().update()
        return result

    def refresh_snap_guides(self, page, rect, modifiers, resize=False):
        if self.snapping_active(modifiers):
            self.snap_guides = self.snap_index(page).guides(rect, resize)
            self.snap_page = page
            self.viewport().update()
        else:
            self.clear_snap_guides()

    def set_snap_enabled(self, enabled):
        self.snap_enabled = enabled
        self.clear_snap_guides()
        self.refresh_snap_interaction(QApplication.keyboardModifiers())

    def refresh_snap_interaction(self, modifiers):
        for placement in (self.placement, self.text_placement):
            if placement is not None and placement.dragging and placement._geometry_active:
                placement.update_geometry(placement._drag_scene_pos, modifiers)
        if self.stamp_pixmap is not None:
            self.update_stamp_cursor(modifiers=modifiers)

    def has_snap_interaction(self):
        return self.stamp_pixmap is not None or any(
            item is not None and item.dragging and item._geometry_active
            for item in (self.placement, self.text_placement))

    def holds_space(self, event):
        # Space types in the text editor; everywhere else it holds the hand tool.
        return (event.key() == Qt.Key.Key_Space and not event.modifiers()
                and self.scene().focusItem() is None)

    def keyPressEvent(self, event):
        if self.holds_space(event):
            if not event.isAutoRepeat():
                self.pan.begin('space')
            event.accept()
            return
        if event.key() == Qt.Key.Key_Alt and self.has_snap_interaction():
            self.refresh_snap_interaction(event.modifiers() | Qt.KeyboardModifier.AltModifier)
            event.accept()
            return
        if self.arrow_page(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def arrow_page(self, event):
        """Arrow keys in page-by-page views: scroll a zoomed page first, then turn it at its edge."""
        keys = {Qt.Key.Key_Up: -1, Qt.Key.Key_Down: 1, Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1}
        if (event.key() not in keys or self.mode not in ('single', 'spread') or not self.pages
                or event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
                or self.scene().focusItem() is not None or self.placement is not None):
            return False
        step = keys[event.key()]
        vertical = event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)
        scroll = self.verticalScrollBar() if vertical else self.horizontalScrollBar()
        at_edge = scroll.value() >= scroll.maximum() - 1 if step > 0 else scroll.value() <= scroll.minimum() + 1
        if not at_edge:
            size = self.viewport().height() if vertical else self.viewport().width()
            scroll.setValue(scroll.value() + step * max(40, round(size * .12)))
            return True
        # Holding the key scrolls to the edge and stops; a new press turns the page.
        if event.isAutoRepeat():
            return True
        target = self.navigation_target(step)
        if 0 <= target < len(self.pages):
            self.goto(target)
            if vertical:
                scroll.setValue(scroll.minimum() if step > 0 else scroll.maximum())
        return True

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key.Key_Space and 'space' in self.pan.sources:
            if not event.isAutoRepeat():
                self.pan.end('space')
            event.accept()
            return
        if event.key() == Qt.Key.Key_Alt and self.has_snap_interaction():
            self.refresh_snap_interaction(event.modifiers() & ~Qt.KeyboardModifier.AltModifier)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        # A key released in another window never arrives here.
        self.pan.end('space')
        self.clear_snap_guides()
        # Edge scrolling stops; a drag that goes on restarts it on the next move.
        self.selection_scroll.stop()
        super().focusOutEvent(event)

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if not self.snap_guides or self.snap_page is None or not self.snap_page.isVisible():
            return
        painter.save()
        bounds = self.snap_page.rect
        pen = QPen(QColor('#d63f88'), 1, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        painter.setPen(pen)
        for axis, value in set(self.snap_guides):
            start, end = ((QPointF(value, bounds.top()), QPointF(value, bounds.bottom())) if axis == 0
                          else (QPointF(bounds.left(), value), QPointF(bounds.right(), value)))
            painter.drawLine(self.snap_page.mapToScene(start), self.snap_page.mapToScene(end))
        painter.restore()

    def start_stamp(self, pixmap, width_mm):
        self.stop_stamp()
        self.stamp_pixmap = pixmap
        self.stamp_width_mm = width_mm
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self.update_stamp_cursor()

    def stop_stamp(self):
        self.clear_snap_guides()
        if self.stamp_ghost is not None:
            self.scene().removeItem(self.stamp_ghost)
            self.stamp_ghost = None
        self.stamp_pixmap = None
        self.stamp_press_page = None
        self.viewport().unsetCursor()

    def stamp_target(self, scene_point, modifiers=None):
        if self.stamp_pixmap is None or not self.document or not self.document.editable:
            return None
        page = self.page_at(scene_point)
        if page is None:
            return None
        ratio = self.stamp_pixmap.height()/self.stamp_pixmap.width()
        width = min(self.stamp_width_mm*72/25.4, page.rect.width(), page.rect.height()/ratio)
        height = width*ratio
        local = page.mapFromScene(scene_point)
        x = max(0, min(local.x()-width/2, page.rect.width()-width))
        y = max(0, min(local.y()-height/2, page.rect.height()-height))
        modifiers = QApplication.keyboardModifiers() if modifiers is None else modifiers
        return page, self.snap_geometry(page, QRectF(x, y, width, height), modifiers)

    def update_stamp_cursor(self, *_, modifiers=None):
        if self.stamp_pixmap is None:
            return
        local = self.viewport().mapFromGlobal(QCursor.pos())
        if not self.viewport().rect().contains(local):
            self.clear_snap_guides()
            if self.stamp_ghost is not None:
                self.stamp_ghost.hide()
            return
        self.move_stamp_preview(self.mapToScene(local), modifiers)

    def move_stamp_preview(self, scene_point, modifiers=None):
        target = self.stamp_target(scene_point, modifiers)
        if target is None:
            self.clear_snap_guides()
            if self.stamp_ghost is not None:
                self.stamp_ghost.hide()
            self.viewport().setCursor(Qt.CursorShape.ForbiddenCursor)
            return
        page, rect = target
        self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        if self.stamp_ghost is None:
            self.stamp_ghost = self.scene().addPixmap(self.stamp_pixmap)
            self.stamp_ghost.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self.stamp_ghost.setOpacity(.6)
            self.stamp_ghost.setZValue(50)
        self.stamp_ghost.setParentItem(page)
        self.stamp_ghost.setScale(rect.width()/self.stamp_pixmap.width())
        self.stamp_ghost.setPos(rect.topLeft())
        self.stamp_ghost.show()

    def leaveEvent(self, event):
        self.clear_snap_guides()
        if self.stamp_ghost is not None:
            self.stamp_ghost.hide()
        super().leaveEvent(event)

    def layout_pages(self):
        self.pen.cancel()
        self.cancel_shape()
        self.clear_snap_guides()
        if not self.pages:
            return
        gap = 24
        if self.mode == 'single':
            groups = [[self.current]]
        elif self.is_spread:
            groups = spread_groups(len(self.pages), self.start_right)
            if self.mode == 'spread':
                groups = [next(row for row in groups if self.current in row)]
        elif self.mode == 'grid':
            groups = [list(range(i, min(i+3, len(self.pages)))) for i in range(0, len(self.pages), 3)]
        else:
            groups = [[i] for i in range(len(self.pages))]
        for item in self.pages:
            item.hide()
        if self.is_spread:
            # Reserve both physical slots, including an absent first/last leaf.
            # Align pages to a shared gutter even when paper sizes differ.
            # A single spread fits its own pages; a wider leaf elsewhere must not shrink it.
            all_groups = groups if self.mode == 'spread' else spread_groups(len(self.pages), self.start_right)
            columns = [max(self.pages[row[col] if row[col] is not None else row[1-col]].rect.width()
                           for row in all_groups) for col in (0, 1)]
            maxwidth = sum(columns) + gap
        else:
            maxwidth = max(sum(self.pages[i].rect.width() for i in row) + gap*(len(row)-1) for row in groups)
        y = gap
        for row in groups:
            if self.is_spread:
                for col, i in enumerate(row):
                    if i is not None:
                        x = gap + columns[0] - self.pages[i].rect.width() if col == 0 else gap*2 + columns[0]
                        self.pages[i].setPos(x, y)
                        self.pages[i].show()
                y += max(self.pages[i].rect.height() for i in row if i is not None) + gap
                continue
            width = sum(self.pages[i].rect.width() for i in row) + gap*(len(row)-1)
            x = gap + (maxwidth-width)/2
            for i in row:
                self.pages[i].setPos(x, y)
                self.pages[i].show()
                x += self.pages[i].rect.width() + gap
            y += max(self.pages[i].rect.height() for i in row) + gap
        self.scene().setSceneRect(0, 0, maxwidth+gap*2, y)
        self.apply_fit()
        self.schedule_render()

    @property
    def is_spread(self):
        return self.mode in ('spread', 'spread_continuous')

    def current_group(self):
        if self.is_spread and self.pages:
            return [i for row in spread_groups(len(self.pages), self.start_right)
                    if self.current in row for i in row if i is not None]
        return [self.current]

    def navigation_target(self, step):
        if self.is_spread and self.pages:
            groups = spread_groups(len(self.pages), self.start_right)
            target = next(i for i, row in enumerate(groups) if self.current in row) + step
            if target < 0:
                return -1
            if target >= len(groups):
                return len(self.pages)
            return next(i for i in groups[target] if i is not None)
        return self.current + step

    def navigate(self, step):
        target = self.navigation_target(step)
        if 0 <= target < len(self.pages):
            self.goto(target)

    def set_mode(self, mode):
        self.reset_page_wheel()
        self.mode = mode
        self.layout_pages()
        self.goto(self.current)

    def set_zoom(self, zoom, manual=True):
        if manual:
            self.fit_mode = None
        zoom = max(.12, min(4, zoom))
        anchor = self.transformationAnchor()
        if not manual:
            # Opening a dock or toolbar refits the page without a mouse move.
            # The under-mouse anchor may still refer to an old page position.
            self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setTransform(QTransform.fromScale(zoom, zoom))
        self.setTransformationAnchor(anchor)
        self.zoomChanged.emit(zoom)
        self.schedule_render()

    def apply_fit(self):
        if not self.pages or not self.fit_mode:
            return
        width = self.sceneRect().width()
        if self.mode == 'continuous':
            # Fit the page being read, not the widest page of a mixed-size document.
            width = self.pages[self.current].rect.width() + 48
        zoom = (self.viewport().width()-16) / max(1, width)
        if self.fit_mode == 'page':
            height = max(self.pages[i].rect.height() for i in self.current_group())
            zoom = min(zoom, (self.viewport().height()-30)/(height+48))
        self.set_zoom(zoom, False)
        if self.mode == 'continuous':
            horizontal = self.horizontalScrollBar()
            horizontal.setValue((horizontal.minimum() + horizontal.maximum()) // 2)

    def fit(self, mode):
        self.fit_mode = mode
        self.apply_fit()

    def goto(self, index):
        if self.ink_selection is not None and self.ink_selection.index != index:
            self.clear_ink_selection()
        if self.pen.page is not None and self.pen.page.index != index:
            self.pen.cancel()
        if not self.pages:
            return
        self.current = max(0, min(index, len(self.pages)-1))
        if self.mode in ('single', 'spread'):
            self.layout_pages()
        elif self.mode == 'continuous' and self.fit_mode:
            self.apply_fit()
        page = self.pages[self.current]
        top = self.mapFromScene(page.scenePos()).y()
        self.verticalScrollBar().setValue(self.verticalScrollBar().value()+top-20)
        self.pageChanged.emit(self.current)
        self.schedule_render()

    def schedule_render(self, *args):
        self.render_signature = None
        if self.isVisible() and not self.render_timer.isActive():
            self.render_timer.start(12)

    def retain_displayed_pages(self, visible):
        for page in self.displayed_pages - visible:
            page.pixmap = None
            page.raster_key = None
            page.update()
        self.displayed_pages.intersection_update(visible)

    def plan_render(self, visible, scale, previews):
        nearby = visible.adjusted(0, -100, 0, 100)
        targets = [p for p in self.scene().items(nearby, Qt.ItemSelectionMode.IntersectsItemBoundingRect)
                   if isinstance(p, PageItem)]
        on_screen = {p for p in targets if p.sceneBoundingRect().intersects(visible)}
        self.retain_displayed_pages(on_screen)
        center = visible.center()
        distances = {p: abs(p.sceneBoundingRect().center().y() - center.y()) for p in targets}
        if on_screen:
            nearest = min(on_screen, key=lambda p: (distances[p], p.index))
            previous = self.pages[self.current]
            current = self.current if previous in on_screen and distances[previous] <= distances[nearest]+1 else nearest.index
            if current != self.current and self.mode not in ('single', 'spread'):
                self.current = current
                self.pageChanged.emit(current)
        targets.sort(key=lambda p: (p not in on_screen, p.index not in previews, distances[p], p.index))
        self.render_work.clear()
        for p in targets:
            failed = (p.index, self.preview_revision if p.index in previews else None)
            if failed in self.failed_rasters and self.failed_rasters[failed] in (None, scale):
                continue
            clip = None
            if p.rect.width() * p.rect.height() * scale * scale > 8_000_000:
                # Zoomed documents / large drawing sheets only need the visible
                # region at full screen resolution. Snap to a pixel grid with
                # overscan to reuse images during small scrolls.
                local = p.mapRectFromScene(visible)
                step = 256 / scale
                clip = pymupdf.Rect(math.floor(local.left()/step)*step-step,
                                    math.floor(local.top()/step)*step-step,
                                    math.ceil(local.right()/step)*step+step,
                                    math.ceil(local.bottom()/step)*step+step) & pymupdf.Rect(
                                        0, 0, p.rect.width(), p.rect.height())
                if clip.is_empty:
                    continue
            region = tuple(clip) if clip is not None else None
            key = (p.index, scale, region)
            if p in on_screen or p.index not in previews:
                self.render_work.append((p, key, p in on_screen))
        # Everything planned fits the reuse cache, so drawing the last page
        # never evicts the first; the byte budget still bounds memory.
        self.cache.entry_limit = max(PAGE_CACHE_ENTRIES, len(self.render_work))

    def render_visible(self, cached_only=False):
        """Draw the planned pages one per turn of the event loop. With
        `cached_only`, only put back images the reuse cache already holds."""
        self.render_timer.stop()
        if not self.isVisible() or not self.document or not self.document.doc:
            self.sync_shimmer(False)
            return
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        scale = self.transform().m11() * self.viewport().devicePixelRatioF() * RENDER_OVERSAMPLE
        previews = {}
        if self.text_preview_document is not None:
            previews[self.text_page] = self.text_preview_document
        if self.ink_preview_document is not None:
            previews[self.ink_selection.index] = self.ink_preview_document
        if self.object_preview_document is not None:
            previews[self.object_selection.index] = self.object_preview_document
        signature = (visible, scale, self.preview_revision, tuple(previews))
        if self.render_signature != signature:
            self.render_signature = signature
            self.plan_render(visible, scale, previews)
        uncached = deque()
        while self.render_work:
            p, key, display = self.render_work.popleft()
            preview = previews.get(p.index)
            raster_key = (*key, self.preview_revision if preview is not None else None)
            if display and p.pixmap is not None and p.raster_key == raster_key:
                continue
            raster = self.cache.get(key) if preview is None else None
            rendered = raster is None
            if rendered and cached_only:
                if display and p.pixmap is None and preview is None:
                    # Show this page's image at another scale, as during a
                    # zoom, until the exact one is drawn after the first paint.
                    stand_in = self.stand_in_raster(p, scale, visible)
                    if stand_in is not None:
                        (p.pixmap, p.pixmap_rect), p.raster_key = stand_in
                        self.displayed_pages.add(p)
                        p.update()
                uncached.append((p, key, display))
                continue
            failure = None
            if rendered:
                source = self.document.doc if preview is None else preview
                clip = None if key[2] is None else pymupdf.Rect(key[2])
                try:
                    raster = page_raster(source[p.index if preview is None else 0], scale, clip)
                except Exception as error:
                    # Leave this page out until it changes, and go on with
                    # the pages after it. Another scale may try it once more.
                    failed = (p.index, raster_key[3])
                    self.failed_rasters = {k: v for k, v in self.failed_rasters.items()
                                           if k[1] is None or k[1] == self.preview_revision}
                    self.failed_rasters[failed] = None if failed in self.failed_rasters else scale
                    signal = self.textPreviewError if source is self.text_preview_document else self.renderError
                    failure = signal, str(error)
                    raster = None
                if raster is not None and preview is None:
                    self.cache.put(key, raster, pixmap_bytes(raster[0]))
            if display and raster is not None:
                p.pixmap, p.pixmap_rect = raster
                p.raster_key = raster_key
                self.displayed_pages.add(p)
                p.update()
            if rendered:
                if self.render_work:
                    self.render_timer.start(0)
                    self.sync_shimmer(any(visible and page.pixmap is None for page, _, visible in self.render_work))
                else:
                    self.sync_shimmer(False)
                    self.settle_render()
                # Last, as a handler may change what is planned.
                if failure is not None:
                    failure[0].emit(failure[1])
                return
        if uncached:
            # The rest is drawn after the first paint.
            self.render_work = uncached
            self.render_timer.start(12)
            self.sync_shimmer(any(visible and page.pixmap is None for page, _, visible in uncached))
            return
        self.sync_shimmer(False)
        self.settle_render()

    def stand_in_raster(self, page, scale, visible):
        """The reuse cache's image of `page` nearest to `scale` that covers
        the part in view, with its raster key, or None."""
        shown = page.mapRectFromScene(visible).intersected(page.rect)
        best = None
        for key in self.cache:
            if key[0] != page.index or key[1] == scale:
                continue
            if key[2] is not None and not QRectF(QPointF(*key[2][:2]), QPointF(*key[2][2:])).contains(shown):
                continue
            distance = abs(math.log(key[1] / scale))
            if best is None or distance < best[0]:
                best = distance, key
        if best is None:
            return None
        return self.cache.get(best[1]), (*best[1], None)

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, 'render_timer'):
            self.schedule_render()
        return result

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.apply_fit()
        self.schedule_render()

    def reset_page_wheel(self):
        self.page_wheel_clock.invalidate()
        self.page_wheel_delta = 0
        self.page_wheel_pixels = None
        self.page_wheel_turned = False

    def scroll_page_wheel(self, event, precise):
        if not precise:
            super().wheelEvent(event)
        else:
            # QGraphicsView's scene wheel path reduces precise pixel scrolling
            # to an angle delta. Keep macOS scrolling at its native distance.
            dx, dy = event.pixelDelta().x(), event.pixelDelta().y()
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                dx, dy = dy, dx
            horizontal, vertical = self.horizontalScrollBar(), self.verticalScrollBar()
            horizontal.setValue(horizontal.value() - dx)
            vertical.setValue(vertical.value() - dy)
        event.accept()

    def wheel_page(self, event):
        phase = event.phase()
        if (phase == Qt.ScrollPhase.ScrollBegin or
                (phase == Qt.ScrollPhase.NoScrollPhase and self.page_wheel_clock.isValid()
                 and self.page_wheel_clock.elapsed() > 250)):
            self.reset_page_wheel()
        if phase == Qt.ScrollPhase.ScrollEnd:
            self.reset_page_wheel()
            event.accept()
            return
        self.page_wheel_clock.start()
        # Cocoa also supplies estimated pixels for ordinary mouse notches.
        # Only precise devices / phased gestures should use pixel thresholds.
        pixels = not event.pixelDelta().isNull() and (
            phase != Qt.ScrollPhase.NoScrollPhase or
            bool(event.pointingDevice().capabilities() & QInputDevice.Capability.PixelScroll))
        delta = event.pixelDelta() if pixels else event.angleDelta()
        if delta.isNull():
            event.accept()
            return
        if (abs(delta.x()) > abs(delta.y()) or
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.page_wheel_delta = 0
            self.scroll_page_wheel(event, pixels)
            return
        # A trackpad gesture can deliver dozens of updates and momentum events.
        # Once it turns a page, leave that page still until the next gesture.
        if self.page_wheel_turned:
            event.accept()
            return
        scroll = self.verticalScrollBar()
        dy = delta.y()
        at_edge = (dy < 0 and scroll.value() >= scroll.maximum() - 1 or
                   dy > 0 and scroll.value() <= scroll.minimum() + 1)
        if not at_edge:
            self.page_wheel_delta = 0
            self.scroll_page_wheel(event, pixels)
            return
        event.accept()
        if phase == Qt.ScrollPhase.ScrollMomentum:
            return
        if self.page_wheel_pixels != pixels or self.page_wheel_delta * dy < 0:
            self.page_wheel_delta = 0
        self.page_wheel_pixels = pixels
        self.page_wheel_delta += dy
        # One mouse notch is 120 eighth-degrees; touch scrolling uses pixels.
        if abs(self.page_wheel_delta) < (48 if pixels else 120):
            return
        self.page_wheel_delta = 0
        target = self.navigation_target(1 if dy < 0 else -1)
        if 0 <= target < len(self.pages):
            self.goto(target)
            scroll.setValue(scroll.minimum() if dy < 0 else scroll.maximum())
            self.page_wheel_turned = pixels or phase != Qt.ScrollPhase.NoScrollPhase

    def scrollContentsBy(self, dx, dy):
        # QWidget.scroll() also moves the viewport's child widgets. Floating
        # tool panels stay where the user put them while the pages scroll.
        floating = [(child, child.pos()) for child in self.viewport().children()
                    if child.isWidgetType() and child.property('floating')]
        super().scrollContentsBy(dx, dy)
        for child, pos in floating:
            if child.pos() != pos:
                child.move(pos)

    def wheelEvent(self, event):
        if pinch.zooms(event):
            self.reset_page_wheel()
            if event.angleDelta().y():
                self.set_zoom(self.transform().m11() * pinch.wheel_zoom(event))
            event.accept()
        elif self.mode in ('single', 'spread') and self.pages:
            self.wheel_page(event)
        else:
            super().wheelEvent(event)

    def viewportEvent(self, event):
        factor = pinch.gesture_zoom(event)
        if factor is None:
            return super().viewportEvent(event)
        self.reset_page_wheel()
        self.set_zoom(self.transform().m11() * factor)
        event.accept()
        return True

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(TAB_MIME):
            event.ignore()   # a dragged tab belongs to the window around the view
        elif event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(TAB_MIME):
            event.ignore()
        elif event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasFormat(TAB_MIME):
            event.ignore()
        elif event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.toLocalFile().lower().endswith('.pdf')]
            if paths:
                self.filesDropped.emit(paths)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def page_at(self, scene_pos):
        for item in self.scene().items(scene_pos):
            if isinstance(item, PageItem):
                return item
        return None

    def set_highlights(self, matches):
        for p in self.pages:
            p.highlights = []
        for index, rect in matches:
            r = pymupdf.Rect(rect) * self.document.doc[index].rotation_matrix
            self.pages[index].highlights.append(QRectF(r.x0, r.y0, r.width, r.height))
        self.scene().update()

    def mouseDoubleClickEvent(self, event):
        if self.stamp_pixmap is not None:
            self.mousePressEvent(event)
            return
        pos = self.mapToScene(event.position().toPoint())
        item = self.page_at(pos)
        if item is not None and self.selects_text(event) and self.select_text_unit(item, pos, 'word'):
            self.last_double_click = (time.monotonic(), event.position().toPoint())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def selects_text(self, event):
        return (event.button() == Qt.MouseButton.LeftButton and not self.copy_region_mode and not self.text_mode
                and not self.image_mode and not self.object_mode and not self.placement and self.stamp_pixmap is None
                and self.dragMode() == QGraphicsView.DragMode.NoDrag)

    def page_text(self, index):
        from .selection_widgets import PageText
        key = (index, self.document.revision)
        if key not in self.page_text_cache:
            try:
                self.page_text_cache[key] = PageText(self.document.doc[index])
            except Exception:
                self.page_text_cache[key] = PageText(None)
            while len(self.page_text_cache) > 8:
                self.page_text_cache.popitem(last=False)
        self.page_text_cache.move_to_end(key)
        return self.page_text_cache[key]

    def page_point(self, item, scene_pos):
        local = item.mapFromScene(scene_pos)
        return pymupdf.Point(local.x(), local.y()) * self.document.doc[item.index].derotation_matrix

    def select_text_unit(self, item, pos, unit):
        """Select the word (double-click) or paragraph (triple-click) under the pointer."""
        from .selection_widgets import TextSelection
        text = self.page_text(item.index)
        page = self.document.doc[item.index]
        point = self.page_point(item, pos)
        span = text.word(point) if unit == 'word' else text.paragraph(page, point)
        if not span:
            return False
        self.selectionCleared.emit()
        self.clear_region_selection()
        self.selected_page = item
        self.selection_item = TextSelection(self, item, text, page, span[0])
        self.selection_item.select(*span)
        self.selectedText.emit(self.selection_item.finish())
        return True

    def start_selection(self, item, pos, event):
        """Drag text in reading order like Acrobat. Alt, the capture tool, a page
        without text, or a drag that starts on a picture away from text select an area."""
        from .selection_widgets import RegionSelection, TextSelection
        self.clear_region_selection()
        self.selection_start = pos
        self.selection_press_position = event.position().toPoint()
        self.selection_pointer = event.position().toPoint()
        self.selected_page = item
        page = self.document.doc[item.index]
        point = self.page_point(item, pos)
        text = None
        if not self.copy_region_mode and not event.modifiers() & Qt.KeyboardModifier.AltModifier:
            text = self.page_text(item.index)
            if not text.chars or (not text.near(point) and any(
                    point in pymupdf.Rect(info['bbox']) for info in page.get_image_info())):
                text = None
        if text is not None:
            self.selection_item = TextSelection(self, item, text, page, text.caret(point))
        else:
            self.selection_item = RegionSelection(self, item)
            self.selection_item.set_scene_rect(QRectF(pos, pos))

    def update_selection_drag(self, viewport_pos):
        from .selection_widgets import TextSelection
        scene = self.mapToScene(viewport_pos)
        selection = self.selection_item
        if isinstance(selection, TextSelection):
            selection.select(selection.anchor, selection.page_text.caret(self.page_point(self.selected_page, scene)))
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        else:
            selection.set_scene_rect(QRectF(self.selection_start, scene).normalized())
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)

    def scroll_selection(self):
        pointer = self.selection_pointer
        # A release another window took (a lost grab) never reaches mouseReleaseEvent.
        if (self.selection_start is None or pointer is None
                or not QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
            self.selection_scroll.stop()
            return
        area, margin = self.viewport().rect(), 24

        def overshoot(value, low, high):
            if value < low+margin:
                return max(-60, value-low-margin)
            if value > high-margin:
                return min(60, value-high+margin)
            return 0
        moved = False
        for bar, amount in ((self.horizontalScrollBar(), overshoot(pointer.x(), area.left(), area.right())),
                            (self.verticalScrollBar(), overshoot(pointer.y(), area.top(), area.bottom()))):
            if amount:
                before = bar.value()
                bar.setValue(before + int(math.copysign(max(1, abs(amount)//2), amount)))
                moved = moved or bar.value() != before
        if moved:
            self.update_selection_drag(pointer)

    def mousePressEvent(self, event):
        pos = self.mapToScene(event.position().toPoint())
        if event.button() == Qt.MouseButton.RightButton and (
                self.object_mode or self.text_mode or self.image_mode or self.copy_region_mode
                or self.placement is not None or self.stamp_pixmap is not None
                or self.object_selection is not None or self.ink_selection is not None):
            self.escapeRequested.emit()
            event.accept()
            return
        if self.object_selection is not None and self.object_selection.contains(self.object_selection.mapFromScene(pos)):
            super().mousePressEvent(event)
            return
        if (self.node_editor is not None and event.button() == Qt.MouseButton.LeftButton
                and self.node_editor.target_at(self.node_editor.mapFromScene(pos)) is not None):
            super().mousePressEvent(event)
            return
        if self.ink_selection is not None and self.ink_selection.contains(self.ink_selection.mapFromScene(pos)):
            super().mousePressEvent(event)
            return
        if self.object_mode and event.button() == Qt.MouseButton.LeftButton:
            self.selectionCleared.emit()
            item = self.page_at(pos)
            if item is not None and self.shape_kind is not None:
                self.begin_shape(item, pos)
            elif item is not None:
                from .ink_widgets import ink_at
                xref = ink_at(self,item,pos)
                if xref is not None:
                    self.select_ink(item.index,xref)
                elif self.select_object_at(item,pos):
                    super().mousePressEvent(event)
            event.accept()
            return
        if (not self.copy_region_mode and not self.text_mode and not self.image_mode and not self.placement and self.stamp_pixmap is None
                and self.dragMode() == QGraphicsView.DragMode.NoDrag and event.button() == Qt.MouseButton.LeftButton):
            item = self.page_at(pos)
            if item is not None:
                from .ink_widgets import ink_at
                xref = ink_at(self, item, pos)
                if xref is not None:
                    self.selectionCleared.emit()
                    self.select_ink(item.index, xref)
                    event.accept()
                    return
        if self.stamp_pixmap is not None:
            if event.button() == Qt.MouseButton.RightButton:
                self.stampCanceled.emit()
            elif event.button() == Qt.MouseButton.LeftButton:
                target = self.stamp_target(pos, event.modifiers())
                self.stamp_press_page = target[0].index if target else None
            event.accept()
            return
        item = self.page_at(pos)
        if item is not None and self.selects_text(event):
            double = self.last_double_click
            self.last_double_click = None
            if (double and time.monotonic()-double[0] <= QApplication.doubleClickInterval()/1000
                    and (event.position().toPoint()-double[1]).manhattanLength() < 2*QApplication.startDragDistance()
                    and self.select_text_unit(item, pos, 'paragraph')):
                event.accept()
                return
            from .selection_widgets import TextSelection
            selection = self.selection_item
            if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier and isinstance(selection, TextSelection)
                    and selection.finished and self.selected_page is item):
                # Shift+click extends the selection from its first end, as in Acrobat.
                selection.finished = False
                self.selection_extending = True
                self.selection_start = pos
                self.selection_press_position = event.position().toPoint()
                self.selection_pointer = event.position().toPoint()
                self.update_selection_drag(self.selection_pointer)
                event.accept()
                return
        if event.button() == Qt.MouseButton.LeftButton and not self.text_mode and not self.placement:
            self.selectionCleared.emit()
        if not item and self.text_mode and event.button() == Qt.MouseButton.LeftButton:
            self.textFinished.emit()
        if item and not self.placement and event.button() == Qt.MouseButton.LeftButton:
            if self.text_mode:
                if self.text_placement and self.text_placement.contains(self.text_placement.mapFromScene(pos)):
                    super().mousePressEvent(event)
                    return
                page = self.document.doc[item.index]
                local = item.mapFromScene(pos)
                point = pymupdf.Point(local.x(), local.y()) * page.derotation_matrix
                group = None if self.text_add_mode else text_group_at(page, point)
                if group is None:
                    group = new_text_box(page, point, self.new_text_size)
                if group:
                    group['click_point'] = (point.x, point.y)
                    self.textRequested.emit(item.index, group)
                    event.accept()
                    return
                self.textFinished.emit()
            if self.image_mode:
                if self.select_image_at(item, pos):
                    event.accept()
                    return
            if self.dragMode() == QGraphicsView.DragMode.NoDrag and not self.text_mode:
                self.start_selection(item, pos, event)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.shape_draft is not None:
            self.shape_draft.set_end(self.shape_draft.parentItem().mapFromScene(self.mapToScene(event.position().toPoint())),
                                     event.modifiers())
            event.accept()
            return
        if self.stamp_pixmap is not None:
            self.move_stamp_preview(self.mapToScene(event.position().toPoint()), event.modifiers())
            event.accept()
            return
        if self.selection_start is not None:
            self.selection_pointer = event.position().toPoint()
            self.update_selection_drag(self.selection_pointer)
            if not self.selection_scroll.isActive():
                self.selection_scroll.start()
            event.accept()
            return
        super().mouseMoveEvent(event)
        self.update_content_cursor(self.mapToScene(event.position().toPoint()))

    def update_content_cursor(self, scene_pos=None):
        if self.pan.active:
            return
        if self.pen.enabled:
            self.pen.update_cursor()
            return
        if self.copy_region_mode:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
            return
        if self.object_mode:
            if scene_pos is not None and any(item is not None and item.contains(item.mapFromScene(scene_pos))
                                             for item in (self.object_selection, self.node_editor)):
                return
            self.viewport().setCursor(Qt.CursorShape.CrossCursor if self.shape_kind else Qt.CursorShape.ArrowCursor)
            return
        if (self.stamp_pixmap is not None or self.placement is not None or self.text_placement is not None
                or self.dragMode() != QGraphicsView.DragMode.NoDrag):
            return
        cursor = Qt.CursorShape.ArrowCursor
        if scene_pos is None:
            scene_pos = self.mapToScene(self.viewport().mapFromGlobal(QCursor.pos()))
        if self.ink_selection is not None and self.ink_selection.contains(self.ink_selection.mapFromScene(scene_pos)):
            return
        item = self.page_at(scene_pos) if not self.image_mode else None
        if item is not None and self.text_mode and self.text_add_mode:
            cursor = Qt.CursorShape.IBeamCursor
        elif item is not None:
            page = self.document.doc[item.index]
            key = (item.index, self.document.revision)
            if key not in self.cursor_text_cache:
                try:
                    self.cursor_text_cache[key] = [pymupdf.Rect(word[:4]) for word in page.get_text('words')]
                except Exception:
                    self.cursor_text_cache[key] = []
                while len(self.cursor_text_cache) > 16:
                    self.cursor_text_cache.popitem(last=False)
            self.cursor_text_cache.move_to_end(key)
            local = item.mapFromScene(scene_pos)
            point = pymupdf.Point(local.x(), local.y()) * page.derotation_matrix
            if any(point in rect for rect in self.cursor_text_cache[key]):
                cursor = Qt.CursorShape.IBeamCursor
        self.viewport().setCursor(cursor)

    def mouseReleaseEvent(self, event):
        if self.shape_draft is not None:
            if event.button() == Qt.MouseButton.LeftButton:
                self.finish_shape(self.mapToScene(event.position().toPoint()), event.modifiers())
            event.accept()
            return
        if self.stamp_pixmap is not None:
            target = self.stamp_target(self.mapToScene(event.position().toPoint()), event.modifiers())
            self.clear_snap_guides()
            if event.button() == Qt.MouseButton.LeftButton and target and target[0].index == self.stamp_press_page:
                page, shown = target
                self.stamp_press_page = None
                rect = pymupdf.Rect(shown.x(), shown.y(), shown.right(), shown.bottom()) * self.document.doc[page.index].derotation_matrix
                self.stampRequested.emit(page.index, rect)
            self.stamp_press_page = None
            event.accept()
            return
        if self.selection_start is not None:
            from .selection_widgets import TextSelection
            self.selection_scroll.stop()
            item = self.selected_page
            pos = self.mapToScene(event.position().toPoint())
            self.update_selection_drag(event.position().toPoint())
            # A click selects an image; a drag selects text, including OCR text
            # drawn over a scanned page image. Shift+click extends a selection.
            clicked = (event.position().toPoint() - self.selection_press_position).manhattanLength() < QApplication.startDragDistance()
            if clicked and not self.selection_extending:
                self.clear_region_selection()
                if not self.copy_region_mode:
                    self.select_image_at(item, pos)
                self.update_content_cursor(pos)
                event.accept()
                return
            if isinstance(self.selection_item, TextSelection) and self.selection_item.text_path.isEmpty():
                # Dragging across empty space selects nothing. Shift+clicking back onto the
                # anchor empties a selection, so its text must not stay copyable either.
                self.clear_region_selection()
                self.selectionCleared.emit()
                self.update_content_cursor(pos)
                event.accept()
                return
            text = self.selection_item.finish(self.document.doc[item.index], not self.copy_region_mode)
            self.selectedText.emit(text)
            self.selection_start = None
            self.selection_extending = False
            if self.copy_region_mode:
                self.regionCopied.emit()
            self.update_content_cursor(pos)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def page_scan(self, index):
        from .pdf_objects import scan_page
        key = (index,self.document.revision)
        if key not in self.object_cache:
            self.object_cache[key] = scan_page(self.document.doc[index])
            while len(self.object_cache) > 8:
                self.object_cache.popitem(last=False)
        return self.object_cache[key]

    def page_objects(self, index):
        return self.page_scan(index)[0]

    def object_target(self, index, ref):
        objects, groups = self.page_scan(index)
        if isinstance(ref, tuple):
            return groups[ref[1]] if ref[0] == 'group' else objects[ref[1]]
        return objects[ref]

    def select_object_at(self, item, scene_pos, direct=False):
        """Select the topmost painted object under the pointer, or the clipping group it is in."""
        from .pdf_objects import object_layer
        page = self.document.doc[item.index]
        point = self.page_point(item,scene_pos)
        radius = 6/max(.01,self.transform().m11())
        for target in reversed(self.page_objects(item.index)):
            if point not in pymupdf.Rect(target['rect'])+(-radius,-radius,radius,radius):
                continue
            layer = object_layer(page,target['id'])
            try:
                shown_point = point*page.rotation_matrix
                clip = pymupdf.Rect(shown_point.x-radius,shown_point.y-radius,shown_point.x+radius,shown_point.y+radius)&page.rect
                if clip.is_empty:
                    continue
                pixels = layer[0].get_pixmap(matrix=pymupdf.Matrix(2,2),clip=clip,alpha=True)
                if not any(pixels.samples[3::4]):
                    continue
                if target['group'] is not None and not direct:
                    self.select_object(item.index,('group',target['group']))
                else:
                    chosen_layer, layer = layer, None
                    self.select_object(item.index,target['id'],chosen_layer)
                return True
            finally:
                if layer is not None:
                    layer.close()
        return False

    def select_object(self, index, object_id, layer=None):
        """Show the selection frame; the page keeps rendering in its own paint order."""
        from .pdf_objects import object_layer
        from .object_widgets import ObjectSelection
        self.clear_object_selection(notify=False)
        target = self.object_target(index, object_id)
        page = self.document.doc[index]
        layer = layer if layer is not None else object_layer(page,object_id)
        try:
            shown = pymupdf.Rect(target['rect'])*page.rotation_matrix & page.rect
            pixmap, bounds = self.layer_pixmap(layer[0], shown)
            self.object_selection = ObjectSelection(self,self.pages[index],target,pixmap,bounds)
            self.object_selection.committed.connect(self.objectTransformed.emit)
            self.object_selection.deleteRequested.connect(self.objectDeleteRequested.emit)
            self.object_selection.doubleClicked.connect(self.object_double_clicked)
            self.objectSelectionChanged.emit(target)
        except BaseException:
            self.clear_object_selection()
            raise
        finally:
            layer.close()

    def layer_pixmap(self, page, shown):
        scale = min(3.,max(1.,self.transform().m11()*self.viewport().devicePixelRatioF()),
                    math.sqrt(8_000_000/max(1,shown.width*shown.height)))
        pixels = page.get_pixmap(matrix=pymupdf.Matrix(scale,scale),clip=shown,alpha=True)
        pixmap = QPixmap.fromImage(QImage(pixels.samples,pixels.width,pixels.height,pixels.stride,
                                          QImage.Format.Format_RGBA8888_Premultiplied).copy())
        return pixmap, QRectF(pixels.x/scale,pixels.y/scale,pixels.width/scale,pixels.height/scale)

    def begin_object_drag(self):
        """Lift the selection between what is painted below and above it, keeping its depth."""
        from .pdf_objects import object_layer
        selection = self.object_selection
        if selection is None:
            return
        page = self.document.doc[selection.index]
        below = object_layer(page,selection.object_id,'below')
        try:
            with object_layer(page,selection.object_id,'above') as above:
                pixmap, bounds = self.layer_pixmap(above[0], page.rect)
        except BaseException:
            below.close()
            raise
        self.object_preview_document = below
        self.preview_revision += 1
        self.object_above = QGraphicsPixmapItem(pixmap, self.pages[selection.index])
        self.object_above.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.object_above.setOffset(0, 0)
        self.object_above.setPos(bounds.topLeft())
        self.object_above.setScale(bounds.width()/max(1, pixmap.width()))
        self.object_above.setZValue(selection.zValue()+.5)
        self.object_above.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.render_visible()

    def end_object_drag(self):
        if self.object_above is not None:
            item, self.object_above = self.object_above, None
            if item.scene() is not None:
                item.scene().removeItem(item)
        if self.object_preview_document is not None:
            self.object_preview_document.close()
            self.object_preview_document = None
        self.schedule_render()

    def object_double_clicked(self, scene_pos):
        selection = self.object_selection
        if selection is None:
            return
        item = self.pages[selection.index]
        if selection.target['kind'] == 'group':
            self.select_object_at(item, scene_pos, direct=True)
        elif selection.target['kind'] == 'path':
            self.edit_nodes(selection.index, selection.object_id)

    def edit_nodes(self, index, object_id):
        from .pdf_objects import path_parts
        from .object_widgets import NodeEditor
        target = self.object_target(index, object_id)
        self.clear_object_selection(notify=False)
        self.node_editor = NodeEditor(self, self.pages[index], target, path_parts(self.document.doc[index], target))
        self.node_editor.committed.connect(self.nodesChanged.emit)
        self.objectSelectionChanged.emit(target)

    def clear_object_selection(self, notify=True):
        self.cancel_shape()
        for name in ('object_selection', 'node_editor'):
            item = getattr(self, name)
            if item is not None:
                setattr(self, name, None)
                if item.scene() is not None:
                    item.scene().removeItem(item)
                item.setParentItem(None)
                item.deleteLater()
        self.end_object_drag()
        self.clear_snap_guides()
        if notify:
            self.objectSelectionChanged.emit(None)

    def cancel_shape(self):
        draft, self.shape_draft = self.shape_draft, None
        if draft is not None:
            if draft.scene() is not None:
                draft.scene().removeItem(draft)
            draft.setParentItem(None)
            draft.deleteLater()

    def begin_shape(self, item, scene_pos):
        from .object_widgets import ShapeDraft
        self.clear_object_selection()
        local = item.mapFromScene(scene_pos)
        self.shape_draft = ShapeDraft(self, item, self.shape_kind, local, self.shape_style)

    def finish_shape(self, scene_pos, modifiers):
        draft, self.shape_draft = self.shape_draft, None
        draft.set_end(draft.parentItem().mapFromScene(scene_pos), modifiers)
        page_item = draft.parentItem()
        start, end, frame = draft.start, draft.end, draft.frame()
        if draft.scene() is not None:
            draft.scene().removeItem(draft)
        draft.deleteLater()
        if QLineF(start, end).length() < 2/max(.01, self.transform().m11()):
            return
        page = self.document.doc[page_item.index]
        if draft.kind == 'line':
            points = (start, end)
        else:
            points = (frame.topLeft(), frame.bottomRight())
        unrotated = [pymupdf.Point(p.x(), p.y())*page.derotation_matrix for p in points]
        self.shapeDrawn.emit(page_item.index, draft.kind, unrotated)

    def select_ink(self, index, xref):
        from .ink_widgets import InkSelection
        self.clear_ink_selection()
        preview = pymupdf.open()
        try:
            original = self.document.doc[index]
            ordinal = [annotation.xref for annotation in original.annots()].index(xref)
            preview.insert_pdf(self.document.doc, from_page=index, to_page=index)
            page = preview[0]
            annotation = list(page.annots())[ordinal]
            page.delete_annot(annotation)
            self.ink_selection = InkSelection(self, self.pages[index], xref)
            self.ink_selection.committed.connect(self.inkTransformed.emit)
            self.ink_preview_document = preview
            self.preview_revision += 1
            self.render_visible()
        except Exception:
            preview.close()
            self.clear_ink_selection()
            raise

    def clear_ink_selection(self):
        if self.ink_selection is not None:
            item = self.ink_selection
            self.ink_selection = None
            if item.scene() is not None:
                item.scene().removeItem(item)
            item.setParentItem(None)
            item.deleteLater()
        if self.ink_preview_document is not None:
            self.ink_preview_document.close()
            self.ink_preview_document = None
        self.schedule_render()

    def clear_region_selection(self):
        self.selection_scroll.stop()
        self.selection_start = None
        self.selection_extending = False
        self.selected_page = None
        if self.selection_item is not None:
            self.selection_item.dispose()
            self.selection_item = None

    def selected_region(self):
        if self.selected_page is None or self.selection_item is None or self.selection_start is not None:
            return None
        item = self.selected_page
        r = self.selection_item.rect()
        if r.width() < .5 or r.height() < .5:
            return None
        return item.index, pymupdf.Rect(r.left(), r.top(), r.right(), r.bottom())

    def select_image_at(self, item, scene_pos):
        page = self.document.doc[item.index]
        local = item.mapFromScene(scene_pos)
        point = pymupdf.Point(local.x(), local.y()) * page.derotation_matrix
        for info in reversed(page.get_image_info(xrefs=True)):
            if info['xref'] and point in pymupdf.Rect(info['bbox']):
                self.clear_region_selection()
                self.set_highlights([(item.index, info['bbox'])])
                self.imageSelected.emit(item.index, info['xref'])
                return True
        return False

    def place_image(self, pixmap, width_mm=None, page_index=None, point=None):
        if not self.pages:
            return
        self.cancel_image()
        p = self.pages[self.current if page_index is None else page_index]
        cursor = self.viewport().mapFromGlobal(QCursor.pos())
        scene_cursor = self.mapToScene(cursor)
        under_cursor = self.page_at(scene_cursor) if self.viewport().rect().contains(cursor) else None
        if under_cursor and width_mm is None:
            p = under_cursor
        width = min(160, p.rect.width()*.4, p.rect.height()*.4*pixmap.width()/max(1,pixmap.height()))
        if width_mm is not None:
            width = min(width_mm*72/25.4, p.rect.width(), p.rect.height()*pixmap.width()/max(1,pixmap.height()))
        self.placement = ImagePlacement(pixmap, width, p, self)
        if point is not None:
            self.placement.setPos(max(0,min(point.x(),p.rect.width()-width)),max(0,min(point.y(),p.rect.height()-self.placement.size.height())))
        elif under_cursor and width_mm is None:
            local = p.mapFromScene(scene_cursor)
            self.placement.setPos(max(0,min(local.x(),p.rect.width()-width)),max(0,min(local.y(),p.rect.height()-self.placement.size.height())))
        else:
            self.placement.setPos((p.rect.width()-width)/2, min(p.rect.height()/3,p.rect.height()-self.placement.size.height()))
        rect = self.snap_geometry(p, QRectF(self.placement.pos(), self.placement.size), QApplication.keyboardModifiers())
        self.placement.setPos(rect.topLeft())
        self.clear_snap_guides()

    def cancel_image(self):
        self.clear_snap_guides()
        if self.placement:
            self.scene().removeItem(self.placement)
            self.placement = None

    def image_rect(self):
        p = self.placement
        index = p.parentItem().index
        rect = pymupdf.Rect(p.x(), p.y(), p.x()+p.size.width(), p.y()+p.size.height())
        return index, rect * self.document.doc[index].derotation_matrix

    def select_text(self, page_index, span, editor=None):
        self.clear_text_selection()
        page = self.document.doc[page_index]
        shown = pymupdf.Rect(span['bbox']) * page.rotation_matrix
        item = self.pages[page_index]
        self.text_placement = TextPlacement(
            span.get('text', ''), QRectF(shown.x0, shown.y0, shown.width, shown.height), item, page.rotation, editor, self)
        self.text_placement.geometryChanged.connect(self.textGeometryChanged.emit)
        self.text_page = page_index
        self.text_selection_data = span
        self.scene().setFocusItem(self.text_placement)
        if editor is not None:
            self.text_preview_values = ('', None, 11, (0,0,0), None)
            self.render_text_preview()

    def style_text_editor(self, font, size, color):
        placement = self.text_placement
        if not placement or placement.editor is None:
            return
        editor = placement.editor
        lineheight = self.text_selection_data.get('lineheight') or 1.4
        signature = (font.family(), size, color.name(), lineheight)
        if getattr(editor, '_adf_style', None) == signature and abs(editor.textCursor().blockFormat().lineHeight() - size * lineheight) < .01:
            return
        editor._adf_style = signature
        blocker = QSignalBlocker(editor)
        font = QFont(font)
        font.setPointSizeF(size * 72 / editor.logicalDpiY())
        family = font.family().replace('"', '')
        editor.setStyleSheet(f'QTextEdit {{ background: transparent; border: none; padding: 0; font-family: "{family}"; font-size: {size}px; color: {color.name()}; }}')
        editor.document().setDefaultFont(font)
        saved_cursor = editor.textCursor()
        cursor = QTextCursor(editor.document())
        cursor.beginEditBlock()
        cursor.select(QTextCursor.SelectionType.Document)
        char_format = QTextCharFormat()
        char_format.setFont(font)
        char_format.setForeground(color)
        cursor.setCharFormat(char_format)
        block = QTextBlockFormat()
        block.setLineHeight(size * lineheight, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        cursor.setBlockFormat(block)
        cursor.endEditBlock()
        editor.setTextCursor(saved_cursor)
        editor.setCurrentCharFormat(char_format)
        palette = editor.palette()
        palette.setColor(QPalette.ColorRole.Text, color)
        palette.setColor(QPalette.ColorRole.Base, QColor(0,0,0,0))
        editor.setPalette(palette)

    def grow_text_editor(self, text, fontfile, size, fontbuffer=None):
        placement = self.text_placement
        if not placement or placement.editor is None or not text:
            return
        from .document import _font, _wrapped_text
        font, _, _ = _font(text, fontfile, fontbuffer)
        target = self.text_rect()
        lines = _wrapped_text(text, font, size, target.width)
        if lines is None:
            return
        factor = self.text_selection_data.get('lineheight') or max(font.ascender-font.descender, 1.2)
        height = max((font.ascender-font.descender + (len(lines)-1) * factor) * size,
                     placement.editor.document().size().height()) + 1
        if height <= target.height:
            return
        bounds = self.document.doc[self.text_page].rect * self.document.doc[self.text_page].derotation_matrix
        target.y1 = min(bounds.y1, target.y0 + height)
        shown = target * self.document.doc[self.text_page].rotation_matrix
        placement.prepareGeometryChange()
        placement.size = QSizeF(shown.width, shown.height)
        placement.setPos(shown.x0, shown.y0)
        placement.layout_editor()
        placement.update()

    def update_text_preview(self, text, fontfile, size, color, fontbuffer=None):
        if self.text_placement:
            try:
                self.grow_text_editor(text, fontfile, size, fontbuffer)
            except (ValueError, RuntimeError) as exc:
                self.textPreviewError.emit(str(exc))
            self.text_preview_values = (text, fontfile, size, color, fontbuffer)
            if not self.text_preview_timer.isActive():
                self.text_preview_timer.start(80)

    def render_text_preview(self):
        if not self.text_placement or self.text_preview_values is None:
            return
        # The inline widget paints new text. Its background only needs one
        # redaction of the original paragraph, never one redaction per keypress.
        if self.text_placement.editor is not None and self.text_preview_document is not None:
            return
        from .document import replace_page_text
        preview = None
        try:
            if self.text_preview_source is None:
                with pymupdf.open() as source:
                    source.insert_pdf(self.document.doc, from_page=self.text_page, to_page=self.text_page)
                    self.text_preview_source = source.tobytes()
            preview = pymupdf.open(stream=self.text_preview_source, filetype='pdf')
            text, fontfile, size, color, fontbuffer = self.text_preview_values
            selection = self.text_selection_data
            replace_page_text(preview[0], selection['bbox'], '' if self.text_placement.editor else text, font_size=size, color=color,
                              fontfile=fontfile, fit=True, target_rect=self.text_rect(),
                              source_rects=selection.get('source_rects'), lineheight=selection.get('lineheight'), fontbuffer=fontbuffer)
            if self.text_preview_document is not None:
                self.text_preview_document.close()
            self.text_preview_document = preview
            self.preview_revision += 1
            preview = None
            self.render_visible()
        except Exception as e:
            self.textPreviewError.emit(str(e))
        finally:
            if preview is not None:
                preview.close()

    def clear_text_selection(self):
        self.clear_snap_guides()
        self.text_preview_timer.stop()
        if self.text_preview_document is not None:
            self.text_preview_document.close()
        self.text_preview_document = None
        self.text_preview_source = None
        self.text_preview_values = None
        self.text_selection_data = None
        if self.text_placement:
            try:
                self.text_placement.detach_editor(self.editor_home or self.window())
                self.scene().removeItem(self.text_placement)
                self.text_placement.deleteLater()
            except RuntimeError:
                pass
        self.text_placement = None
        self.text_page = None
        self.schedule_render()

    def text_rect(self):
        if not self.text_placement or self.text_page is None:
            return None
        placement = self.text_placement
        shown = pymupdf.Rect(placement.x(), placement.y(),
                             placement.x() + placement.size.width(), placement.y() + placement.size.height())
        return shown * self.document.doc[self.text_page].derotation_matrix


class ThumbnailDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        view = self.parent()
        body = view.item_body_rect(index.row())
        page = view.thumbnail_rect(index.row())
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(ACCENT_SOFT))
            painter.drawRoundedRect(body.adjusted(5, 3, -5, -3), 12, 12)
        painter.fillRect(page.translated(1, 2), QColor(0, 0, 0, 24))
        pm = index.data(THUMB_PIXMAP_ROLE)
        if isinstance(pm, QPixmap) and not pm.isNull():
            painter.fillRect(page, Qt.GlobalColor.white)
            painter.drawPixmap(page, pm, QRectF(pm.rect()))
        else:
            # Not rendered yet; one sweep crosses the whole rail.
            paint_skeleton(painter, page, ShimmerClock.instance().phase(), 0.0, max(1.0, float(view.viewport().width())))
        if selected and not hovered:
            outline = QColor(ACCENT)
            outline.setAlpha(110)
            painter.setPen(QPen(outline, 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(page.adjusted(-2, -2, 2, 2), 2, 2)
        painter.setPen(QColor(ACCENT_TEXT if selected else '#697586'))
        painter.drawText(QRectF(body.left(), page.bottom()+6, body.width(), 22),
                         Qt.AlignmentFlag.AlignCenter, str(index.data(Qt.ItemDataRole.DisplayRole)))
        painter.restore()


class ThumbnailList(QListWidget):
    # Five 36px footer buttons and their four 6px gaps.
    THUMB_WIDTH = 204
    CELL_WIDTH = THUMB_WIDTH + 24
    GAP = 40
    HOVER_OPEN_DELAY = 120
    HOVER_CLOSE_DELAY = 250
    reordered = Signal(list)
    pagesMovedOut = Signal(list)
    filesDropped = Signal(list)
    filesInserted = Signal(list, int)
    insertionRequested = Signal(int, object)
    renderError = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('pageThumbnails')
        self.setStyleSheet('QListWidget#pageThumbnails::item { padding: 0; margin: 0; border: none; }')
        self.columns = 1
        self.setViewMode(QListWidget.ViewMode.IconMode)
        self.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.setMovement(QListWidget.Movement.Snap)
        self.setFlow(QListWidget.Flow.LeftToRight)
        self.setWrapping(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setWordWrap(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDropIndicatorShown(True)
        self.setItemDelegate(ThumbnailDelegate(self))
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.hover_slot = None
        self.pending_slot = None
        self.gap_heights = {}
        self.hover_timer = QTimer(self)
        self.hover_timer.setSingleShot(True)
        self.hover_timer.timeout.connect(lambda: self.set_hover_slot(self.pending_slot, animate=True))
        self.gap_timer = QTimer(self)
        self.gap_timer.setInterval(15)
        self.gap_timer.timeout.connect(self.step_gaps)
        self.drag_active = False
        self.dropped_here = False
        # Called with (pdf_bytes, index) for pages dropped from another document; returns whether they were added.
        self.page_drop_handler = None
        self.insert_button = QToolButton(self.viewport())
        from .theme import icon
        self.insert_button.setIcon(icon('plus', ACCENT))
        self.insert_button.setToolTip('페이지 추가')
        self.insert_button.setAccessibleName('이 위치에 페이지 추가')
        self.insert_button.setFixedSize(30, 30)
        self.insert_button.setStyleSheet('QToolButton { background: white; border: 1px solid #bfc1c6; border-radius: 15px; padding: 3px; } QToolButton:hover { background: #e0e1e4; }')
        self.insert_button.hide()
        self.insert_button.clicked.connect(self.request_insertion)
        self.document = None
        self.mixed_orientation = False
        self.cache = RasterCache(48, THUMB_CACHE_BYTES)
        self.displayed_rows = set()
        self.layout_signature = None
        self.drop_y = None
        self.drop_line = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.render_visible)
        self.verticalScrollBar().valueChanged.connect(self.schedule_render)
        # Thumbnails of a new document wait for the page view's first pages
        # (see follow_view), or this long at most.
        self.render_source = None
        self.settle_fallback = QTimer(self)
        self.settle_fallback.setSingleShot(True)
        self.settle_fallback.setInterval(60)
        self.settle_fallback.timeout.connect(self.start_rendering)

    def follow_view(self, view):
        """Render after `view` has drawn the pages it shows for the same document."""
        if self.render_source is not None:
            self.render_source.renderSettled.disconnect(self.view_settled)
        self.render_source = view
        if view is not None:
            view.renderSettled.connect(self.view_settled)

    def view_settled(self):
        if self.settle_fallback.isActive():
            self.start_rendering()

    def start_rendering(self):
        self.settle_fallback.stop()
        if self.isVisible():
            self.timer.start(0)

    def schedule_render(self, *_):
        if self.isVisible() and not self.settle_fallback.isActive():
            self.timer.start(15)

    def sync_shimmer(self, waiting):
        clock = ShimmerClock.instance()
        if waiting and self.isVisible():
            clock.subscribe(self)
        else:
            clock.unsubscribe(self)

    def hideEvent(self, event):
        self.timer.stop()
        self.settle_fallback.stop()
        self.retain_displayed_rows(set())
        self.sync_shimmer(False)
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self.count():
            self.schedule_render()

    def load(self, document, current=0):
        self.set_hover_slot(None)
        self.blockSignals(True)
        self.displayed_rows.clear()
        self.clear()
        self.cache.clear()
        self.document = document
        self.layout_signature = None
        sizes = [document.page_size(i) for i in range(document.page_count)]
        self.mixed_orientation = (any(w > h for w, h in sizes) and any(h > w for w, h in sizes))
        for i in range(document.page_count):
            item = QListWidgetItem(str(i+1))
            item.setData(Qt.ItemDataRole.UserRole, i)
            self.addItem(item)
        self.update_thumbnail_layout()
        if self.count():
            self.setCurrentRow(min(current, self.count()-1))
        self.blockSignals(False)
        self.timer.stop()
        source = self.render_source
        if self.isVisible() and source is not None and source.document is document and source.settle_pending:
            # The first page the person looks at comes before the rail.
            self.settle_fallback.start()
        else:
            self.start_rendering()
        self.sync_shimmer(bool(self.count()))

    def invalidate_page(self, index):
        self.cache.discard(index)
        self.displayed_rows.discard(index)
        item = self.item(index)
        if item is not None:
            item.setData(THUMB_PIXMAP_ROLE, None)
        self.schedule_render()

    def retain_displayed_rows(self, rows):
        for row in self.displayed_rows - rows:
            item = self.item(row)
            if item is not None:
                item.setData(THUMB_PIXMAP_ROLE, None)
        self.displayed_rows.intersection_update(rows)

    def render_visible(self):
        if not self.isVisible() or not self.document or not self.document.doc:
            self.sync_shimmer(False)
            return
        self.update_thumbnail_layout()
        viewport = self.viewport().rect()
        rows = list(visible_rows(self, viewport.adjusted(0, -180, 0, 180)))
        self.retain_displayed_rows(set(rows))
        rows.sort(key=lambda row: not self.visualItemRect(self.item(row)).intersects(viewport))
        for row in rows:
            item = self.item(row)
            index = item.data(Qt.ItemDataRole.UserRole)
            if row in self.displayed_rows:
                continue
            pm = self.cache.get(index)
            rendered = pm is None
            try:
                if rendered:
                    page = self.document.doc[index]
                    rect = self.thumbnail_rect(row)
                    pm = page_pixmap(page, rect.width()/page.rect.width * self.viewport().devicePixelRatioF() * RENDER_OVERSAMPLE)
                    self.cache.put(index, pm, pixmap_bytes(pm))
                item.setData(THUMB_PIXMAP_ROLE, pm)
                self.displayed_rows.add(row)
            except Exception as e:
                self.sync_shimmer(False)
                self.renderError.emit(str(e))
                return
            if rendered and len(self.displayed_rows) < len(rows):
                self.timer.start(0)
                self.sync_shimmer(True)
                return
        self.sync_shimmer(False)

    def thumbnail_size(self, row):
        width = self.THUMB_WIDTH
        if not self.document or not self.document.doc:
            return QSizeF(width, width * 1.414)
        page_width, page_height = self.document.page_size(row)
        if self.mixed_orientation:
            # Portrait and landscape pages share the long side, so the same paper
            # looks the same size turned either way instead of a portrait page
            # standing much taller than the landscape pages around it.
            scale = width / max(page_width, page_height)
            return QSizeF(page_width * scale, page_height * scale)
        # Fixed artwork width; cap exceptionally tall pages to two widths.
        height = min(width * page_height / page_width, width * 2)
        return QSizeF(height * page_width / page_height, height)

    def row_gaps(self, row):
        """Open insertion gap heights (above, below) for a row; slot 0 sits above the first page."""
        return (self.gap_heights.get(0, 0) if row == 0 else 0), self.gap_heights.get(row + 1, 0)

    def row_size(self, row):
        gap = round(sum(self.row_gaps(row)))
        return QSize(max(self.CELL_WIDTH, (self.viewport().width() - 1) // self.columns), self.cell_height(row) + gap)

    def cell_height(self, row):
        # Only pages sharing a visual row share a height, so one portrait page
        # does not pad every landscape page in the list.
        start = row - row % self.columns
        rows = range(start, min(start + self.columns, self.count()))
        return max((math.ceil(self.thumbnail_size(i).height()) + 46 for i in rows), default=334)

    def item_body_rect(self, row):
        rect = QRectF(self.visualItemRect(self.item(row)))
        before, after = self.row_gaps(row)
        rect.adjust(0, round(before), 0, -round(after))
        return rect

    def thumbnail_rect(self, row):
        body = self.item_body_rect(row)
        size = self.thumbnail_size(row)
        return QRectF(body.center().x()-size.width()/2, body.top()+10, size.width(), size.height())

    def update_thumbnail_layout(self):
        signature = (self.viewport().width(), self.viewport().devicePixelRatioF())
        if signature == self.layout_signature:
            return
        old_signature = self.layout_signature
        self.layout_signature = signature
        self.columns = max(1, (self.viewport().width() - 1) // self.CELL_WIDTH)
        # Resizing only reflows fixed-size thumbnails. Re-render on a display
        # density change, but keep cached artwork when adding/removing columns.
        invalidate = old_signature is None or old_signature[1] != signature[1]
        if invalidate:
            self.cache.clear()
            self.retain_displayed_rows(set())
        for row in range(self.count()):
            self.item(row).setSizeHint(self.row_size(row))
        self.doItemsLayout()
        self.position_insert_button()

    def position_insert_button(self):
        if self.hover_slot is not None:
            gap = self.hover_gap_rect()
            self.insert_button.move(round(gap.center().x()-15), round(gap.center().y()-15))

    def request_hover_slot(self, slot):
        """Open or close a gap only after the pointer settles, so passing over edges stays calm."""
        if slot == self.pending_slot:
            return
        self.pending_slot = slot
        if slot == self.hover_slot:
            self.hover_timer.stop()
        else:
            self.hover_timer.start(self.HOVER_OPEN_DELAY if slot is not None else self.HOVER_CLOSE_DELAY)

    def set_hover_slot(self, slot, animate=False):
        if self.drag_active or QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            slot = None
        self.hover_timer.stop()
        self.pending_slot = slot
        if slot is not None and not self.count():
            slot = None
        self.hover_slot = slot
        if animate:
            self.gap_timer.start()
            self.step_gaps()
        else:
            self.gap_timer.stop()
            self.apply_gaps({slot: self.GAP} if slot is not None else {})

    def step_gaps(self):
        heights = {}
        for slot in set(self.gap_heights) | ({self.hover_slot} - {None}):
            target = self.GAP if slot == self.hover_slot else 0
            height = self.gap_heights.get(slot, 0)
            height += (target - height) * .3
            if abs(target - height) < .75:
                height = target
            if height:
                heights[slot] = height
        if all(height in (0, self.GAP) for height in heights.values()) and all(
                (height == self.GAP) == (slot == self.hover_slot) for slot, height in heights.items()):
            self.gap_timer.stop()
        self.apply_gaps(heights)

    def apply_gaps(self, heights):
        rows = {max(0, slot - 1) for slot in set(self.gap_heights) | set(heights)}
        self.gap_heights = heights
        for row in rows:
            if row < self.count():
                self.item(row).setSizeHint(self.row_size(row))
        if rows:
            self.doItemsLayout()
        # The button appears once its gap is mostly open, and never over a closing gap.
        if self.hover_slot is not None and self.gap_heights.get(self.hover_slot, 0) >= self.GAP * .6:
            self.position_insert_button()
            if not self.insert_button.isVisible():
                self.insert_button.show()
                self.insert_button.raise_()
        else:
            self.insert_button.hide()
        self.viewport().update()

    def hover_gap_rect(self):
        if self.hover_slot is None:
            return QRectF()
        height = self.gap_heights.get(self.hover_slot, 0)
        rect = QRectF(self.visualItemRect(self.item(max(0, self.hover_slot - 1))))
        return QRectF(rect.left(), rect.top() if self.hover_slot == 0 else rect.bottom()-height,
                      rect.width(), height)

    def request_insertion(self):
        if self.hover_slot is not None and not self.drag_active:
            slot = self.hover_slot
            self.insertionRequested.emit(slot, self.insert_button.mapToGlobal(self.insert_button.rect().bottomLeft()))
            self.set_hover_slot(None)

    def mouseMoveEvent(self, event):
        point = event.position()
        slot = None
        if self.hover_slot is not None and self.hover_gap_rect().adjusted(0, -10, 0, 10).contains(point):
            slot = self.hover_slot
        elif not self.drag_active and not event.buttons():
            for row in range(self.count()):
                rect = self.visualItemRect(self.item(row))
                if not rect.left() <= point.x() <= rect.right():
                    continue
                if abs(point.y() - rect.top()) < 12:
                    slot = row
                    break
                if abs(point.y() - rect.bottom()) < 12:
                    slot = row + 1
                    break
        self.request_hover_slot(slot)
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        self.set_hover_slot(None, animate=True)
        super().mousePressEvent(event)

    def leaveEvent(self, event):
        if not self.viewport().rect().contains(self.viewport().mapFromGlobal(QCursor.pos())):
            self.request_hover_slot(None)
        super().leaveEvent(event)

    def wheelEvent(self, event):
        self.set_hover_slot(None, animate=True)
        super().wheelEvent(event)

    def startDrag(self, actions):
        rows = sorted(self.row(item) for item in self.selectedItems())
        if not rows or not self.document or not self.document.doc:
            return
        pages = [self.item(row).data(Qt.ItemDataRole.UserRole) for row in rows]
        mime = QMimeData()
        try:
            mime.setData(PAGES_MIME, QByteArray(self.document.page_bytes(pages)))
        except Exception:
            pass  # Copy-protected pages can still be reordered within this list.
        drag = QDrag(self)
        drag.setMimeData(mime)
        pixmap = self.drag_pixmap(rows)
        drag.setPixmap(pixmap)
        drag.setHotSpot(QPoint(pixmap.width() // 2, pixmap.height() // 2))
        self.drag_active = True
        self.dropped_here = False
        self.set_hover_slot(None)
        allowed = Qt.DropAction.CopyAction | (Qt.DropAction.MoveAction if self.document.editable else Qt.DropAction.IgnoreAction)
        try:
            result = drag.exec(allowed, Qt.DropAction.MoveAction if self.document.editable else Qt.DropAction.CopyAction)
        finally:
            self.drag_active = False
            self.drop_y = None
            self.drop_line = None
            self.viewport().update()
        # Another document took the pages; a move removes them here (Ctrl+drag copies).
        if not self.dropped_here and result == Qt.DropAction.MoveAction and mime.hasFormat(PAGES_MIME):
            self.pagesMovedOut.emit(pages)

    def drag_pixmap(self, rows):
        source = self.item(rows[0]).data(THUMB_PIXMAP_ROLE)
        size = self.thumbnail_size(rows[0]).scaled(QSizeF(96, 128), Qt.AspectRatioMode.KeepAspectRatio).toSize()
        ratio = self.devicePixelRatioF()
        pixmap = QPixmap(round((size.width() + 16) * ratio), round((size.height() + 16) * ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        page = QRectF(4, 10, size.width(), size.height())
        if len(rows) > 1:
            # A second sheet behind the first shows that several pages travel together.
            painter.fillRect(page.translated(6, -6), QColor('#e3e5e8'))
        painter.fillRect(page.translated(1, 2), QColor(0, 0, 0, 40))
        painter.fillRect(page, Qt.GlobalColor.white)
        if isinstance(source, QPixmap) and not source.isNull():
            painter.drawPixmap(page, source, QRectF(source.rect()))
        painter.setPen(QPen(QColor(ACCENT), 1.5))
        painter.drawRect(page)
        if len(rows) > 1:
            badge = QRectF(page.right() - 14, page.top() - 6, 26, 20)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(ACCENT))
            painter.drawRoundedRect(badge, 10, 10)
            painter.setPen(Qt.GlobalColor.white)
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, str(len(rows)))
        painter.end()
        return pixmap

    def accepts_drag(self, event):
        mime = event.mimeData()
        return mime.hasUrls() or event.source() is self or mime.hasFormat(PAGES_MIME)

    def insertion_index_at(self, point):
        item = self.itemAt(point.toPoint())
        if item:
            rect = self.visualItemRect(item)
            after = point.x() > rect.center().x() if self.columns > 1 else point.y() > rect.center().y()
            return self.row(item) + int(after)
        if self.count() and point.y() < self.visualItemRect(self.item(0)).top():
            return 0
        # Empty space after the final tile of a visual row belongs to that row.
        for row in range(self.count() - 1, -1, -1):
            rect = self.visualItemRect(self.item(row))
            if rect.top() <= point.y() <= rect.bottom():
                return row + 1
        return self.count()

    def dropEvent(self, event):
        if event.mimeData().hasFormat(TAB_MIME):
            event.ignore()   # a dragged tab is no page or file
            return
        target = self.insertion_index_at(event.position())
        self.drag_active = False
        self.drop_y = None
        self.drop_line = None
        self.viewport().update()
        if event.mimeData().hasUrls():
            from .document import PAGE_FILE_SUFFIXES
            from pathlib import Path
            paths = [u.toLocalFile() for u in event.mimeData().urls()
                     if u.isLocalFile() and Path(u.toLocalFile()).suffix.lower() in PAGE_FILE_SUFFIXES]
            if paths:
                self.filesInserted.emit(paths, target)
            event.acceptProposedAction()
            return
        if event.source() is not self and event.mimeData().hasFormat(PAGES_MIME):
            data = bytes(event.mimeData().data(PAGES_MIME))
            if self.page_drop_handler is not None and self.page_drop_handler(data, target):
                event.acceptProposedAction()
            else:
                # The source keeps its pages when this document could not take them.
                event.setDropAction(Qt.DropAction.IgnoreAction)
                event.ignore()
            return
        self.dropped_here = True
        # Explicit ordering avoids QListWidget IconMode's visual-only move semantics.
        selected = sorted(self.row(i) for i in self.selectedItems())
        rest = [i for i in range(self.count()) if i not in selected]
        insert = target - sum(i < target for i in selected)
        order = rest[:insert] + selected + rest[insert:]
        event.accept()
        if order != list(range(self.count())):
            self.reordered.emit(order)

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(TAB_MIME):
            event.ignore()
            return
        self.drag_active = True
        self.set_hover_slot(None)
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)
        if self.accepts_drag(event):
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(TAB_MIME):
            event.ignore()
            return
        self.drag_active = True
        self.set_hover_slot(None)
        item = self.itemAt(event.position().toPoint())
        if item:
            rect = self.visualItemRect(item)
            self.drop_y = rect.top()-2 if event.position().y() < rect.center().y() else rect.bottom()+2
        else:
            self.drop_y = self.visualItemRect(self.item(self.count()-1)).bottom()+2 if self.count() else 5
        if self.columns > 1 and self.count():
            slot = self.insertion_index_at(event.position())
            rect = self.visualItemRect(self.item(min(slot, self.count() - 1)))
            x = rect.right() - 3 if slot == self.count() else rect.left() + 3
            self.drop_line = (x, rect.top() + 8, x, rect.bottom() - 8)
        else:
            self.drop_line = (12, self.drop_y, self.viewport().width() - 12, self.drop_y)
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)
            if self.accepts_drag(event):
                event.acceptProposedAction()
        self.viewport().update()

    def dragLeaveEvent(self, event):
        self.drag_active = False
        self.drop_y = None
        self.drop_line = None
        self.viewport().update()
        super().dragLeaveEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.drop_line is not None:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(ACCENT),3))
            painter.drawLine(*self.drop_line)
            painter.end()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_thumbnail_layout()
        self.schedule_render()

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, 'timer'):
            self.update_thumbnail_layout()
            self.timer.start(0)
        return result
