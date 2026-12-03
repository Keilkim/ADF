"""Screen density, clipped zoom rendering and responsive page thumbnails."""
import math
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import Qt, QTimer, QRectF, QPointF, QMimeData
from PySide6.QtGui import QImage, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from adf.app import MainWindow
from adf.viewer import page_raster, PAGE_CACHE_BYTES, RENDER_OVERSAMPLE, THUMB_PIXMAP_ROLE


class RenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls.app.setStyle('Fusion')
        from adf.theme import STYLE
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adf-render-test-')
        self.source = Path(self.temp.name)/'render.pdf'
        with pymupdf.open() as doc:
            for width, height in [(595, 842), (842, 595), (595, 842)]:
                page = doc.new_page(width=width, height=height)
                for y in range(40, int(height)-20, 20):
                    page.insert_text((40, y), 'Sharp PDF text 0123456789', fontsize=9)
                    page.draw_line((35, y+3), (width-35, y+3), width=.25)
            doc[2].set_rotation(90)
            doc.save(self.source)
        self.window = MainWindow(smoke=True)
        self.errors = []
        self.window.error = lambda e: self.errors.append(str(e))
        self.window.view.renderError.connect(self.errors.append)
        self.window.thumbnails.renderError.connect(self.errors.append)
        self.window.show()
        self.window.open_path(self.source)
        self.app.processEvents()
        QTest.qWait(80)

    def tearDown(self):
        for timer in self.window.findChildren(QTimer):
            timer.stop()
        with patch.object(self.window, 'maybe_save', return_value=True):
            self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()
        self.assertEqual(self.errors, [])

    def test_fixed_thumbnails_reflow_into_only_complete_columns(self):
        source = Path(self.temp.name) / 'many.pdf'
        with pymupdf.open() as document:
            # One orientation: every thumbnail takes the full artwork width.
            for _ in range(12):
                document.new_page(width=595, height=842)
            document.save(source)
        self.window.open_path(source)
        thumbs = self.window.thumbnails
        # Leave room for five columns plus the platform's navigation controls.
        self.window.resize(max(2000, self.window.minimumSizeHint().width()
                               + 5 * thumbs.CELL_WIDTH + 12), 1000)
        previous_width = thumbs.thumbnail_rect(0).width()
        self.assertGreater(previous_width, 180)
        for width, expected_columns in ((248, 1), (467, 1), (468, 2), (696, 3),
                                        (924, 4), (1152, 5), (468, 2), (248, 1)):
            available = self.window.reader_splitter.width() - self.window.reader_splitter.handleWidth()
            self.window.reader_splitter.setSizes([width, available - width])
            QTest.qWait(70)
            self.assertEqual(thumbs.columns, expected_columns)
            first_row_y = thumbs.visualItemRect(thumbs.item(0)).y()
            first_row = [thumbs.visualItemRect(thumbs.item(i)) for i in range(thumbs.count())
                         if thumbs.visualItemRect(thumbs.item(i)).y() == first_row_y]
            self.assertEqual(len(first_row), expected_columns)
            for row in range(thumbs.count()):
                rect = thumbs.thumbnail_rect(row)
                cell = thumbs.visualItemRect(thumbs.item(row))
                self.assertAlmostEqual(rect.width(), previous_width, delta=.01)
                self.assertGreaterEqual(rect.left(), 0)
                self.assertLessEqual(rect.right(), thumbs.viewport().width())
                self.assertAlmostEqual(rect.center().x(), cell.center().x(), delta=1)
            self.assertEqual(thumbs.horizontalScrollBar().maximum(), 0)
            for button in self.window.side_buttons.values():
                self.assertTrue(self.window.sidebar.rect().contains(button.geometry()))
            thumb = thumbs.item(0).data(THUMB_PIXMAP_ROLE)
            self.assertIsNotNone(thumb)
            expected = thumbs.thumbnail_rect(0).width() * thumbs.viewport().devicePixelRatioF() * RENDER_OVERSAMPLE
            self.assertGreaterEqual(thumb.width(), expected-1)
        self.assertEqual(thumbs.thumbnail_rect(0).width(), previous_width)

    def test_page_pixels_follow_device_density_and_zoom_above_old_limit(self):
        view = self.window.view
        view.set_mode('single')
        for density in (1, 1.5, 2):
            with patch.object(view.viewport(), 'devicePixelRatioF', return_value=density):
                for zoom in (1, 2, 4):
                    view.set_zoom(zoom)
                    view.render_visible()
                    item = view.pages[view.current]
                    self.assertIsNotNone(item.pixmap)
                    observed = item.pixmap.width()/item.pixmap_rect.width()
                    self.assertAlmostEqual(observed, zoom*density*RENDER_OVERSAMPLE, delta=.01)
                    visible = item.mapRectFromScene(view.mapToScene(view.viewport().rect()).boundingRect()).intersected(item.rect)
                    self.assertTrue(item.pixmap_rect.adjusted(-.01, -.01, .01, .01).contains(visible))
                    self.assertLessEqual(view.cache_bytes, PAGE_CACHE_BYTES)

    def test_grid_selection_drop_order_and_collapse_restore(self):
        self.window.resize(1600, 1000)
        splitter = self.window.reader_splitter
        splitter.setSizes([700, splitter.width()-700-splitter.handleWidth()])
        QTest.qWait(60)
        thumbs = self.window.thumbnails
        self.assertEqual(thumbs.columns, 3)
        for row, modifiers in ((0, Qt.KeyboardModifier.NoModifier), (2, Qt.KeyboardModifier.ControlModifier)):
            QTest.mouseClick(thumbs.viewport(), Qt.MouseButton.LeftButton, modifiers,
                             thumbs.visualItemRect(thumbs.item(row)).center())
        self.assertEqual(self.window.selected_pages(), [0, 2])
        width = self.window.page_sidebar.rail.width()
        self.window.page_sidebar.set_expanded(False)
        self.app.processEvents()
        self.window.page_sidebar.set_expanded(True)
        QTest.qWait(30)
        self.assertEqual(self.window.page_sidebar.rail.width(), width)
        self.assertEqual(self.window.selected_pages(), [0, 2])
        self.assertEqual(thumbs.columns, 3)
        # Drop the second page after the third tile using its right half.
        thumbs.clearSelection()
        thumbs.item(1).setSelected(True)
        tile = thumbs.visualItemRect(thumbs.item(2))
        point = QPointF(tile.right()-8, tile.center().y())
        self.assertEqual(thumbs.insertion_index_at(point), 3)
        mime = QMimeData()
        event = QDropEvent(point, Qt.DropAction.MoveAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        thumbs.dropEvent(event)
        self.assertEqual([page.rotation for page in self.window.document.doc], [0, 90, 0])
        self.window.undo()
        self.assertEqual([page.rotation for page in self.window.document.doc], [0, 0, 90])

    def test_clipped_rotated_page_matches_the_same_area_of_full_pdf_render(self):
        for rotation in (0, 90, 180, 270):
            page = self.window.document.doc[0]
            page.set_rotation(rotation)
            scale = 2.125
            clip = pymupdf.Rect(20.2, 31.6, 199.7, 300.1)
            pixmap, extent = page_raster(page, scale, clip)
            whole = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
            image = QImage(whole.samples, whole.width, whole.height, whole.stride, QImage.Format.Format_RGB888).copy()
            expected = image.copy(round(extent.x()*scale), round(extent.y()*scale), pixmap.width(), pixmap.height())
            # MuPDF clips the outermost partial pixel; inspect the interior.
            actual = pixmap.toImage().convertToFormat(QImage.Format.Format_RGB888)
            self.assertEqual(actual.copy(1, 1, actual.width()-2, actual.height()-2),
                             expected.copy(1, 1, expected.width()-2, expected.height()-2))

    def test_clipped_image_tracks_scroll_without_changing_document(self):
        view = self.window.view
        view.set_mode('single')
        view.set_zoom(4)
        view.render_visible()
        before = QRectF(view.pages[0].pixmap_rect)
        view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
        view.render_visible()
        after = view.pages[0].pixmap_rect
        self.assertGreater(after.top(), before.top())
        self.assertGreaterEqual(after.bottom(), view.pages[0].rect.bottom())
        self.assertFalse(self.window.document.dirty)

    def test_zoom_cache_is_limited_by_bytes_and_count(self):
        view = self.window.view
        view.set_mode('single')
        for step in range(22):
            view.set_zoom(1 + step*.04)
            view.render_visible()
            self.assertLessEqual(len(view.cache), 18)
            self.assertLessEqual(view.cache_bytes, PAGE_CACHE_BYTES)
            self.assertIsNotNone(view.pages[0].pixmap)

    def test_arrow_keys_scroll_a_zoomed_single_page_then_turn_it(self):
        view = self.window.view
        view.set_mode('single')
        view.goto(0)
        self.app.processEvents()
        QTest.keyClick(view, Qt.Key.Key_Down)
        self.assertEqual(view.current, 1)
        QTest.keyClick(view, Qt.Key.Key_Up)
        self.assertEqual(view.current, 0)
        QTest.keyClick(view, Qt.Key.Key_Right)
        self.assertEqual(view.current, 1)
        QTest.keyClick(view, Qt.Key.Key_Left)
        self.assertEqual(view.current, 0)
        view.set_zoom(3)
        self.app.processEvents()
        scroll = view.verticalScrollBar()
        scroll.setValue(scroll.minimum())
        self.assertGreater(scroll.maximum(), scroll.minimum())
        QTest.keyClick(view, Qt.Key.Key_Down)
        self.assertEqual(view.current, 0)
        self.assertGreater(scroll.value(), scroll.minimum())
        QTest.keyClick(view, Qt.Key.Key_Up)
        self.assertEqual(scroll.value(), scroll.minimum())
        self.assertEqual(view.current, 0)
        scroll.setValue(scroll.maximum())
        QTest.keyClick(view, Qt.Key.Key_Down)
        self.assertEqual(view.current, 1)
        self.assertEqual(scroll.value(), scroll.minimum())

    def test_landscape_thumbnail_rows_are_not_padded_to_portrait_height(self):
        thumbs = self.window.thumbnails
        thumbs.resize(260, 900)
        thumbs.update_thumbnail_layout()
        self.assertEqual(thumbs.columns, 1)
        portrait, landscape = (thumbs.item(i).sizeHint().height() for i in (0, 1))
        self.assertEqual(landscape, math.ceil(thumbs.thumbnail_size(1).height()) + 46)
        self.assertLess(landscape, portrait - 50)

    def test_mixed_orientation_thumbnails_keep_the_same_paper_the_same_size(self):
        thumbs = self.window.thumbnails
        self.assertTrue(thumbs.mixed_orientation)
        portrait, landscape = thumbs.thumbnail_size(0), thumbs.thumbnail_size(1)
        # A portrait A4 is a landscape A4 turned, not a page 1.4 times as tall.
        self.assertAlmostEqual(portrait.height(), landscape.width(), delta=.01)
        self.assertAlmostEqual(portrait.width(), landscape.height(), delta=.01)
        self.assertAlmostEqual(portrait.height(), thumbs.THUMB_WIDTH, delta=.01)
        # A document of one orientation still fills the full thumbnail width.
        with pymupdf.open() as doc:
            for _ in range(2):
                doc.new_page(width=595, height=842)
            doc.save(self.source)
        self.window.open_path(self.source)
        self.app.processEvents()
        self.assertFalse(thumbs.mixed_orientation)
        self.assertAlmostEqual(thumbs.thumbnail_size(0).width(), thumbs.THUMB_WIDTH, delta=.01)

    def test_hover_gap_opens_and_closes_gradually(self):
        thumbs = self.window.thumbnails
        normal = thumbs.item(0).sizeHint().height()
        thumbs.set_hover_slot(1, animate=True)
        self.assertLess(thumbs.item(0).sizeHint().height(), normal + 40)
        self.assertFalse(thumbs.insert_button.isVisible())
        for _ in range(40):
            thumbs.step_gaps()
        self.assertEqual(thumbs.item(0).sizeHint().height(), normal + 40)
        self.assertFalse(thumbs.gap_timer.isActive())
        thumbs.set_hover_slot(None, animate=True)
        self.assertGreater(thumbs.item(0).sizeHint().height(), normal)
        for _ in range(40):
            thumbs.step_gaps()
        self.assertEqual(thumbs.item(0).sizeHint().height(), normal)
        self.assertEqual(thumbs.gap_heights, {})

    def test_hover_gap_keeps_current_thumbnail_size_and_center(self):
        thumbs = self.window.thumbnails
        size = thumbs.thumbnail_size(0)
        normal = thumbs.item(0).sizeHint().height()
        thumbs.set_hover_slot(1)
        self.assertEqual(thumbs.thumbnail_size(0), size)
        self.assertEqual(thumbs.item(0).sizeHint().height(), normal+40)
        self.assertAlmostEqual(thumbs.insert_button.geometry().center().x(), thumbs.viewport().rect().center().x(), delta=1)
        thumbs.set_hover_slot(None)
        self.assertEqual(thumbs.item(0).sizeHint().height(), normal)

    def test_first_view_page_renders_before_the_first_thumbnail(self):
        import adf.viewer as viewer
        order = []
        original = viewer.page_raster

        def view_raster(page, scale, clip=None, max_pixels=16_000_000):
            order.append('view')
            return original(page, scale, clip, max_pixels)

        def thumbnail_pixmap(page, scale):
            order.append('thumbnail')
            return original(page, scale)[0]

        other = Path(self.temp.name)/'order.pdf'
        with pymupdf.open(self.source) as doc:
            doc.save(other)
        with patch.object(viewer, 'page_raster', view_raster), patch.object(viewer, 'page_pixmap', thumbnail_pixmap):
            self.assertTrue(self.window.open_path(other))
            QTest.qWait(200)
        self.assertIn('thumbnail', order)
        self.assertEqual(order[0], 'view')
        self.assertFalse(self.window.view.settle_pending)

    def test_placeholder_sweep_runs_only_while_pages_in_view_wait(self):
        from adf.skeleton import ShimmerClock
        clock = ShimmerClock.instance()
        view = self.window.view

        def forget_pixels():
            view.cache.clear()
            view.cache_bytes = 0
            for page in view.pages:
                page.pixmap = None

        QTest.qWait(80)
        self.assertNotIn(view, set(clock.subscribers))
        self.assertFalse(clock.timer.isActive())
        with patch('adf.fullscreen.motion_enabled', return_value=True):
            view.start_right = True
            view.set_mode('spread')
            view.goto(1)            # pages 2 and 3 side by side
            view.render_timer.stop()
            forget_pixels()
            view.render_visible()   # one of the two pages in view; the other waits
            self.assertIn(view, set(clock.subscribers))
            self.assertTrue(clock.timer.isActive())
            self.assertGreater(clock.phase(), -1)
            self.window.hide()
            self.assertNotIn(view, set(clock.subscribers))
            view.render_visible()   # a hidden view never starts the sweep again
            self.assertNotIn(view, set(clock.subscribers))
            self.window.show()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and any(page.pixmap is None for page in view.pages[1:]):
                QTest.qWait(10)
            self.assertTrue(all(page.pixmap is not None for page in view.pages[1:]))
            self.assertNotIn(view, set(clock.subscribers))
            self.assertFalse(clock.timer.isActive())
        with patch('adf.fullscreen.motion_enabled', return_value=False):
            view.render_timer.stop()
            forget_pixels()
            view.render_visible()
            self.assertIn(view, set(clock.subscribers))
            self.assertFalse(clock.timer.isActive())
            self.assertEqual(clock.phase(), 0)
            QTest.qWait(150)
        self.assertFalse(clock.timer.isActive())

    def test_unrendered_pages_and_thumbnails_paint_the_placeholder(self):
        from adf.theme import SKELETON_BASE
        view, thumbs = self.window.view, self.window.thumbnails
        view.set_mode('single')
        QTest.qWait(60)
        view.render_timer.stop()
        thumbs.timer.stop()
        page = view.pages[view.current]
        page.pixmap = None
        thumbs.item(0).setData(THUMB_PIXMAP_ROLE, None)
        center = view.mapFromScene(page.sceneBoundingRect().center()) + QPointF(0, 30).toPoint()
        image = view.viewport().grab().toImage()
        self.assertEqual(image.pixelColor(center).name(), SKELETON_BASE)
        rect = thumbs.thumbnail_rect(0)
        image = thumbs.viewport().grab().toImage()
        self.assertEqual(image.pixelColor(rect.center().toPoint() + QPointF(0, 20).toPoint()).name(), SKELETON_BASE)
