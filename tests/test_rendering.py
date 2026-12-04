"""Screen density, clipped zoom rendering and responsive page thumbnails."""
import math
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from weakref import WeakSet

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import Qt, QEvent, QTimer, QRectF, QPointF, QMimeData
from PySide6.QtGui import QImage, QDropEvent, QResizeEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QAbstractItemView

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

    def test_large_visible_grid_settles_when_it_outgrows_the_reuse_cache(self):
        from adf import viewer
        source = Path(self.temp.name) / 'many.pdf'
        with pymupdf.open() as document:
            for _ in range(60):
                document.new_page(width=595, height=842)
            document.save(source)
        self.window.resize(1460, 920)
        self.assertTrue(self.window.open_path(source))
        view = self.window.view
        view.set_mode('grid')
        view.set_zoom(.12)
        view.goto(0)
        visible = view.mapToScene(view.viewport().rect()).boundingRect()
        pages = [page for page in view.pages if page.sceneBoundingRect().intersects(visible)]
        self.assertGreater(len(pages), 18)
        with patch.object(viewer, 'page_raster', wraps=page_raster) as raster:
            for _ in range(80):
                view.render_visible()
            self.assertTrue(all(page.pixmap is not None for page in pages))
            self.assertFalse(view.render_timer.isActive())
            self.assertFalse(view.settle_pending)
            visited = [call.args[0].number for call in raster.call_args_list]
            self.assertEqual(len(visited), len(set(visited)))
            # The reuse cache grows to what is planned, not past it.
            self.assertGreaterEqual(len(view.cache), len(pages))
            self.assertLessEqual(len(view.cache), view.cache.entry_limit)
            self.assertLessEqual(view.cache.entry_limit, len(view.pages))
            self.assertLessEqual(view.cache_bytes, PAGE_CACHE_BYTES)

    # A4 pages at 12% in the grid: the spec's 60 pages, 27 of them in view.
    def open_sheets(self, count=60, rotate_every_second=False):
        source = Path(self.temp.name) / f'sheets-{len(list(Path(self.temp.name).iterdir()))}.pdf'
        with pymupdf.open() as document:
            for index in range(count):
                page = document.new_page(width=595, height=842)
                page.insert_text((50, 60), f'page {index + 1}', fontsize=40)
                if rotate_every_second and index % 2:
                    page.set_rotation(90)
            document.save(source)
        self.assertTrue(self.window.open_path(source))
        self.window.thumbnails.timer.stop()
        return self.window.view

    def visible_pages(self, view):
        visible = view.mapToScene(view.viewport().rect()).boundingRect()
        return {page.index for page in view.pages
                if page.isVisible() and page.sceneBoundingRect().intersects(visible)}

    def settle(self, view):
        """Run the view's render turns until no more are planned."""
        for _ in range(400):
            view.render_visible()
            if not view.render_timer.isActive():
                return
        self.fail('the view kept rendering')

    def count_renders(self):
        """Count body renders only; thumbnails draw through page_pixmap."""
        from adf import viewer
        renders = []

        def body_raster(page, scale, clip=None, max_pixels=16_000_000):
            renders.append(page.number)
            return page_raster(page, scale, clip, max_pixels)

        stack = ExitStack()
        stack.enter_context(patch.object(viewer, 'page_raster', body_raster))
        stack.enter_context(patch.object(viewer, 'page_pixmap', lambda page, scale: page_raster(page, scale)[0]))
        self.addCleanup(stack.close)
        return renders

    def assert_draws_each_page_once_then_stays_still(self, view, renders, mode, page=0):
        """Every page in view is drawn exactly once, and nothing that leaves
        the view as it is draws again."""
        # No event loop turn between arranging and settling, so every render
        # counted below is at the new scale.
        before = len(renders)
        view.set_mode(mode)
        view.set_zoom(.12)
        view.goto(page)
        self.settle(view)
        drawn = renders[before:]
        visible = self.visible_pages(view)
        self.assertEqual(len(drawn), len(set(drawn)))
        self.assertLessEqual(visible, set(drawn))
        self.assertEqual([p.index for p in view.pages if p.index in visible and p.pixmap is None], [])
        self.assertFalse(view.settle_pending)
        settled = len(renders)
        view.schedule_render()
        self.settle(view)
        QApplication.sendEvent(view, QEvent(QEvent.Type.DevicePixelRatioChange))
        self.settle(view)
        view.resizeEvent(QResizeEvent(view.size(), view.size()))
        self.settle(view)
        self.window.hide()
        self.window.show()
        self.settle(view)
        QTest.qWait(30)
        self.assertEqual(renders[settled:], [])
        self.assertEqual([p.index for p in view.pages if p.index in visible and p.pixmap is None], [])
        return visible

    def test_sixty_page_grid_at_twelve_percent_draws_27_pages_once(self):
        renders = self.count_renders()
        self.window.resize(1460, 1000)
        view = self.open_sheets()
        visible = self.assert_draws_each_page_once_then_stays_still(view, renders, 'grid')
        self.assertGreater(len(visible), 18)    # more than the cache's floor
        if self.window.view.viewport().height() >= 886:
            self.assertEqual(len(visible), 27)

    def test_other_layouts_draw_once_then_stay_still(self):
        renders = self.count_renders()
        self.window.resize(1460, 920)
        for mode, rotate, density in (('grid', False, 1), ('spread_continuous', False, 1),
                                      ('spread', False, 1), ('grid', True, 1), ('grid', False, 2),
                                      ('spread_continuous', True, 2)):
            with self.subTest(mode=mode, rotate=rotate, density=density):
                view = self.open_sheets(rotate_every_second=rotate)
                with patch.object(view.viewport(), 'devicePixelRatioF', return_value=density):
                    visible = self.assert_draws_each_page_once_then_stays_still(view, renders, mode, 2)
                    self.assertGreaterEqual(len(visible), 2)
                    page = view.pages[min(visible)]
                    expected = page.rect.width() * .12 * density * RENDER_OVERSAMPLE
                    self.assertAlmostEqual(page.pixmap.width(), expected, delta=1.5)

    def test_minimised_window_keeps_its_images(self):
        renders = self.count_renders()
        self.window.resize(1460, 1000)
        view = self.open_sheets()
        view.set_mode('grid')
        view.set_zoom(.12)
        view.goto(0)
        self.settle(view)
        visible = self.visible_pages(view)
        pixmaps = {index: view.pages[index].pixmap for index in visible}
        settled = len(renders)
        self.window.showMinimized()
        QTest.qWait(40)
        self.assertTrue(all(view.pages[index].pixmap is pixmaps[index] for index in visible))
        self.window.showNormal()
        QTest.qWait(40)
        self.settle(view)
        self.assertEqual(renders[settled:], [])
        self.assertTrue(all(view.pages[index].pixmap is pixmaps[index] for index in visible))

    def test_a_view_shown_again_keeps_its_reading_position(self):
        # QGraphicsView re-centres on a stale centre point: one it recorded
        # while the pointer rested over the view as the window appeared, and
        # not one programmatic scrolling (goto) updates. A tab brought back
        # must not jump away from the reading position.
        from PySide6.QtGui import QCursor
        self.window.resize(1460, 920)
        QCursor.setPos(self.window.view.viewport().mapToGlobal(self.window.view.viewport().rect().center()))
        QTest.qWait(50)
        with patch.object(self.window, 'maybe_save', return_value=True):
            self.window.close()
        self.window.deleteLater()
        self.window = MainWindow(smoke=True)
        self.window.resize(1460, 920)
        self.window.show()
        view = self.open_sheets()
        view.set_mode('continuous')
        view.set_zoom(1)
        view.goto(20)
        self.settle(view)
        QTest.qWait(50)
        position = view.verticalScrollBar().value()
        self.assertGreater(position, 0)
        QCursor.setPos(0, 0)
        QTest.qWait(50)
        self.window.hide()
        self.window.show()
        QTest.qWait(80)
        self.assertEqual(view.verticalScrollBar().value(), position)
        self.assertEqual(view.current, 20)

    def test_tab_in_the_back_holds_only_the_shared_cache_and_returns_drawn(self):
        from adf.skeleton import ShimmerClock
        renders = self.count_renders()
        self.window.resize(1460, 1000)
        view = self.open_sheets()
        view.set_mode('grid')
        view.set_zoom(.12)
        view.goto(0)
        self.settle(view)
        visible = self.visible_pages(view)
        self.assertGreater(len(visible), 18)
        settled = len(renders)
        self.window.hide()          # the tab goes to the back
        self.assertEqual(view.displayed_pages, set())
        self.assertTrue(all(page.pixmap is None for page in view.pages))
        view.schedule_render()      # nothing is planned for a hidden tab
        self.assertFalse(view.render_timer.isActive())
        self.window.show()          # its images are back before the first paint
        self.assertEqual([index for index in visible if view.pages[index].pixmap is None], [])
        self.assertNotIn(view, set(ShimmerClock.instance().subscribers))
        self.settle(view)
        QTest.qWait(30)
        self.assertEqual(renders[settled:], [])

    def test_a_page_that_cannot_be_drawn_does_not_hold_back_the_rest(self):
        from adf import viewer
        self.window.resize(1460, 1000)
        view = self.open_sheets(12)
        view.set_mode('grid')
        view.set_zoom(.12)
        view.goto(0)
        self.settle(view)
        broken, attempts = [], []

        def raster(page, scale, clip=None, max_pixels=16_000_000):
            attempts.append(page.number)
            broken[:] = broken or [page.number]     # the first page planned
            if page.number == broken[0]:
                raise RuntimeError('broken page')
            return page_raster(page, scale, clip, max_pixels)

        failures = []
        view.renderError.connect(failures.append)
        thumbnails = patch.object(viewer, 'page_pixmap', lambda page, scale: page_raster(page, scale)[0])
        with patch.object(viewer, 'page_raster', raster), thumbnails:
            view.set_zoom(.13)
            self.settle(view)
            visible = self.visible_pages(view)
            scale = view.render_signature[1]
            self.assertIn(broken[0], visible)
            self.assertEqual([i for i in visible if i != broken[0]
                              and (view.pages[i].raster_key or (0, 0))[1] != scale], [])
            self.assertEqual(failures, ['broken page'])
            # Planning again leaves the page out instead of failing first.
            count = len(attempts)
            view.schedule_render()
            self.settle(view)
            view.resizeEvent(QResizeEvent(view.size(), view.size()))
            self.settle(view)
            self.assertEqual(attempts[count:], [])
            self.assertEqual(failures, ['broken page'])
            # The page tries again once its content changes.
            view.invalidate_page(broken[0])
            self.settle(view)
            self.assertEqual(attempts[count:], broken)
            self.assertEqual(len(failures), 2)
        self.assertEqual(self.errors, failures)
        self.errors.clear()

    def test_a_zoomed_broken_page_is_tried_once_across_scrolled_regions(self):
        from adf import viewer
        view = self.window.view
        view.set_mode('single')
        view.goto(0)
        attempts, failures = [], []

        def raster(page, scale, clip=None, max_pixels=16_000_000):
            attempts.append((page.number, scale, None if clip is None else tuple(clip)))
            if page.number == 0:
                raise RuntimeError('broken page')
            return page_raster(page, scale, clip, max_pixels)

        view.renderError.connect(failures.append)
        thumbnails = patch.object(viewer, 'page_pixmap', lambda page, scale: page_raster(page, scale)[0])
        with patch.object(viewer, 'page_raster', raster), thumbnails:
            view.set_zoom(4)
            self.settle(view)
            page = view.pages[0]
            scale = view.render_signature[1]
            # Above the clip threshold only the region in view is drawn.
            self.assertGreater(page.rect.width() * page.rect.height() * scale * scale, 8_000_000)
            self.assertEqual(attempts, [(0, scale, attempts[0][2])])
            self.assertIsNotNone(attempts[0][2])
            vertical, horizontal = view.verticalScrollBar(), view.horizontalScrollBar()
            self.assertGreater(vertical.maximum() - vertical.minimum(), 3 * view.viewport().height())
            regions = set()
            for step in range(12):
                vertical.setValue(vertical.minimum() + (vertical.maximum()-vertical.minimum()) * step // 11)
                horizontal.setValue(horizontal.minimum() + (horizontal.maximum()-horizontal.minimum()) * (step % 3) // 2)
                visible = view.mapToScene(view.viewport().rect()).boundingRect()
                regions.add((visible.left()//(256/scale), visible.top()//(256/scale)))
                self.settle(view)
            self.assertGreater(len(regions), 3)
            self.assertEqual([a for a in attempts if a[0] == 0], attempts[:1])
            self.assertEqual(failures, ['broken page'])
            # A new zoom may try the page once more, then it stays out.
            for zoom in (3.5, 3, 3.75, 4):
                view.set_zoom(zoom)
                self.settle(view)
            self.assertEqual(len([a for a in attempts if a[0] == 0]), 2)
            self.assertEqual(failures, ['broken page'] * 2)
            self.assertLessEqual(len(view.failed_rasters), 1)
            # Changing the page tries it again.
            view.invalidate_page(0)
            self.settle(view)
            self.assertEqual(len([a for a in attempts if a[0] == 0]), 3)
            self.assertEqual(len(failures), 3)
        self.assertEqual(self.errors, failures)
        self.errors.clear()

    def test_fitted_page_resized_in_the_back_returns_with_its_old_image(self):
        from adf.skeleton import ShimmerClock
        renders = self.count_renders()
        self.window.resize(1460, 1000)
        view = self.open_sheets(12)
        view.set_mode('continuous')
        view.fit('width')
        view.goto(3)
        self.settle(view)
        visible = self.visible_pages(view)
        old_scale = view.render_signature[1]
        self.assertTrue(visible)
        self.window.hide()          # the tab goes to the back
        self.assertTrue(all(page.pixmap is None for page in view.pages))
        self.window.resize(1200, 900)
        settled = len(renders)
        self.window.show()
        # Width fit follows the new window: no image at that scale is cached,
        # so the old one stands in, scaled, before the first paint.
        new_scale = view.transform().m11() * view.viewport().devicePixelRatioF() * RENDER_OVERSAMPLE
        self.assertNotAlmostEqual(new_scale, old_scale, places=3)
        visible = self.visible_pages(view)
        self.assertEqual([i for i in visible if view.pages[i].pixmap is None], [])
        self.assertTrue(all(view.pages[i].raster_key[1] == old_scale for i in visible))
        self.assertNotIn(view, set(ShimmerClock.instance().subscribers))
        self.assertEqual(renders[settled:], [])
        # The exact image is then drawn once for each page.
        self.settle(view)
        QTest.qWait(30)
        drawn = renders[settled:]
        self.assertEqual(len(drawn), len(set(drawn)))
        self.assertLessEqual(visible, set(drawn))
        scale = view.render_signature[1]
        self.assertEqual([i for i in visible if view.pages[i].raster_key[1] != scale], [])
        settled = len(renders)
        view.schedule_render()
        self.settle(view)
        self.assertEqual(renders[settled:], [])

    def test_raster_budget_counts_caches_together(self):
        from adf import raster_cache
        with patch.object(raster_cache.RasterCache, '_caches', WeakSet()), patch.object(raster_cache, 'RASTER_CACHE_BYTES', 30):
            body = raster_cache.RasterCache(18, 30)
            rail = raster_cache.RasterCache(48, 30)
            body.put('first', 'page 1', 15)
            rail.put('second', 'preview', 15)
            self.assertEqual(body.get('first'), 'page 1')
            body.put('third', 'page 3', 15)
            self.assertEqual(body.byte_count + rail.byte_count, 30)
            self.assertIsNone(rail.get('second'))

    def test_page_picker_releases_previews_outside_its_viewport(self):
        from adf.dialogs import ThumbnailList
        with pymupdf.open() as document:
            for _ in range(1000):
                document.new_page()
            picker = ThumbnailList(document)
            # Exercise a distant jump before the layout has placed all 1,000 rows.
            picker.setBatchSize(2)
            picker.resize(760, 520)
            picker.show()
            try:
                QTest.qWait(40)
                for row in range(0, 1000, 8):
                    picker.scrollToItem(picker.item(row), QAbstractItemView.ScrollHint.PositionAtCenter)
                    for _ in range(18):
                        picker._timer.stop()
                        picker._render_visible()
                        if not picker._timer.isActive():
                            break
                self.assertIn(992, picker._rendered)
                self.assertNotIn(0, picker._rendered)
                self.assertLess(len(picker._rendered), 48)
                picker.hide()
                self.assertFalse(picker._rendered)
            finally:
                picker.close()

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
            view.render_signature = None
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
