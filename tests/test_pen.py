"""Ink survives PDF save/undo and uses page coordinates for mouse and tablet input."""
import os
from pathlib import Path
import random
import statistics
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QInputDevice, QPointingDevice, QTabletEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from adf.app import MainWindow
from adf.document import PdfDocument
from adf.ink import read_ink


class PenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adf-pen-')
        self.root = Path(self.temp.name)
        self.source = self.root/'source.pdf'
        with pymupdf.open() as doc:
            for rotation in (0, 90, 180, 270):
                page = doc.new_page(width=420, height=540)
                page.set_cropbox(pymupdf.Rect(20, 30, 400, 510))
                page.set_rotation(rotation)
            doc.save(self.source)
        self.original = self.source.read_bytes()
        self.window = MainWindow(smoke=True)
        self.errors = []
        self.window.error = lambda error: self.errors.append(str(error))
        self.window.show()
        self.window.open_path(self.source)
        self.window.set_view_mode('single')
        self.app.processEvents()
        self.window.show_pen_options('pen')
        self.window.pen_menu.hide()
        self.app.processEvents()

    def tearDown(self):
        with patch.object(self.window, 'maybe_save', return_value=True):
            self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()
        self.assertEqual(self.errors, [])

    def points(self, index=0):
        view = self.window.view
        view.goto(index)
        self.app.processEvents()
        page = view.pages[index]
        return [view.mapFromScene(page.mapToScene(QPointF(x, y)))
                for x, y in [(65, 75), (100, 100), (145, 85)]]

    def draw(self, index=0):
        points = self.points(index)
        viewport = self.window.view.viewport()
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=points[0])
        QTest.mouseMove(viewport, points[1])
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=points[2])

    def test_mouse_ink_roundtrip_crop_rotations_and_undo(self):
        for index in range(4):
            self.draw(index)
            page = self.window.document.doc[index]
            annotations = list(page.annots())
            self.assertEqual(len(annotations), 1)
            annotation = annotations[0]
            self.assertEqual(annotation.type[0], pymupdf.PDF_ANNOT_INK)
            self.assertTrue(annotation.flags & pymupdf.PDF_ANNOT_IS_PRINT)
            # Rotate saved PDF coordinates back to displayed page coordinates.
            start = pymupdf.Point(annotation.vertices[0][0])*page.rotation_matrix
            self.assertAlmostEqual(start.x, 65, delta=2)
            self.assertAlmostEqual(start.y, 75, delta=2)
            self.assertAlmostEqual(annotation.border['width'], 1.2, places=4)
        self.assertTrue(self.window.document.dirty)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.window.undo()
        self.assertEqual(len(list(self.window.document.doc[3].annots())), 0)
        self.window.redo()
        output = self.root/'ink.pdf'
        with patch.object(self.window, 'output_path', return_value=str(output)):
            self.assertTrue(self.window.save_as())
        with pymupdf.open(output) as saved:
            for page in saved:
                self.assertEqual(len(list(page.annots())), 1)
                self.assertNotEqual(page.get_pixmap(annots=True).samples,
                                    page.get_pixmap(annots=False).samples)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_separate_tool_toggles_and_corner_options(self):
        from PySide6.QtCore import QPoint
        for tool in ('pen', 'eraser'):
            button = getattr(self.window, tool+'_button')
            self.window.change_pointer('select_tool')
            QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=QPoint(12, 12))
            self.assertEqual(self.window.pointer_mode, tool)
            self.assertEqual(self.window.view.pen.tool, tool)
            self.assertTrue(self.window.view.pen.enabled)
            self.assertFalse(self.window.pen_menu.isVisible())
            QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=QPoint(12, 12))
            self.assertEqual(self.window.pointer_mode, 'select_tool')
            self.assertFalse(self.window.view.pen.enabled)
            QTest.mouseClick(button.options, Qt.MouseButton.LeftButton)
            self.assertTrue(self.window.pen_menu.isVisible())
            self.assertEqual(self.window.pointer_mode, tool)
            self.assertTrue(self.window.actions[tool].isChecked())
            QTest.keyClick(self.window.pen_menu, Qt.Key.Key_Escape)
            self.assertFalse(self.window.pen_menu.isVisible())
            self.assertTrue(self.window.view.pen.enabled)

    def test_hold_straightens_and_extends_original_direction_on_rotated_pages(self):
        import math
        view = self.window.view
        for index in range(4):
            with self.subTest(rotation=index*90):
                view.goto(index)
                self.app.processEvents()
                item = view.pages[index]
                def position(x, y):
                    return QPointF(view.mapFromScene(item.mapToScene(QPointF(x, y))))
                pen = view.pen
                revision = self.window.document.revision
                pen.begin(position(50, 100))
                pen.append(position(100, 111))
                pen.append(position(200, 115))
                QTest.qWait(pen.HOLD_MS+100)
                self.assertIsNotNone(pen.line_origin)
                self.assertEqual(len(pen.paths[0]), 2)
                self.assertEqual(self.window.document.revision, revision)
                origin, direction = pen.line_origin, pen.line_direction
                pen.append(position(240, 150))
                endpoint = pen.paths[0][-1]
                self.assertAlmostEqual((endpoint[0]-origin[0])*direction[1]-(endpoint[1]-origin[1])*direction[0], 0)
                self.assertGreater(math.dist(origin, endpoint), 160)
                pen.finish(position(240, 150))
                page = self.window.document.doc[index]
                stroke = read_ink(page.first_annot)['paths'][0]
                self.assertEqual(len(stroke), 2)
                shown = [tuple(pymupdf.Point(p)*page.rotation_matrix) for p in stroke]
                self.assertAlmostEqual(shown[1][0], endpoint[0], delta=.02)
                self.assertFalse(pen.hold_timer.isActive())
                self.window.undo()
                self.assertIsNone(self.window.document.doc[index].first_annot)
                self.window.redo()
                page = self.window.document.doc[index]
                self.assertEqual(len(read_ink(page.first_annot)['paths'][0]), 2)
        output = self.root/'straight.pdf'
        self.window.document.save(output)
        with pymupdf.open(output) as saved:
            for page in saved:
                self.assertEqual(len(page.first_annot.vertices[0]), 2)

    def test_hold_preserves_curves_and_release_or_escape_cancels_timer(self):
        view = self.window.view
        points = self.points()
        pen = view.pen
        pen.begin(QPointF(points[0]))
        pen.append(QPointF(points[1]))
        pen.append(QPointF(points[2]))
        QTest.qWait(pen.HOLD_MS+100)
        self.assertIsNone(pen.line_origin)
        self.assertEqual(len(pen.paths[0]), 3)
        pen.finish(QPointF(points[2]))
        self.assertFalse(pen.hold_timer.isActive())
        pen.begin(QPointF(points[0]))
        pen.append(QPointF(points[2]))
        self.window.escape()
        self.assertFalse(pen.hold_timer.isActive())
        self.assertIsNone(pen.page)
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)

    def test_width_and_color_preview_updates_for_each_tool_in_compact_popover(self):
        from PySide6.QtGui import QColor
        self.window.show_pen_options('pen')
        menu = self.window.pen_menu
        for index in range(menu.kind.count()):
            menu.kind.setCurrentIndex(index)
            menu.set_color(QColor('#d53939'))
            menu.slider.setValue(1)
            small = menu.preview.grab().toImage()
            menu.slider.setValue(60)
            large = menu.preview.grab().toImage()
            self.assertNotEqual(small, large)
            menu.set_color(QColor('#2869cf'))
            self.assertNotEqual(large, menu.preview.grab().toImage())
        self.assertLessEqual(menu.width(), 304)
        self.assertLessEqual(menu.height(), 470)
        self.window.show_pen_options('eraser')
        menu.slider.setValue(4)
        small = menu.preview.grab().toImage()
        menu.slider.setValue(60)
        self.assertNotEqual(small, menu.preview.grab().toImage())
        self.assertLessEqual(menu.width(), 248)
        self.assertLessEqual(menu.height(), 270)
        menu.hide()

    def test_tablet_events_create_one_stroke_and_save_current_file(self):
        device = QPointingDevice('test stylus', 19, QInputDevice.DeviceType.Stylus,
            QPointingDevice.PointerType.Pen, QInputDevice.Capability.Position | QInputDevice.Capability.Pressure, 1, 1)
        viewport = self.window.view.viewport()
        points = self.points()
        for kind, point in zip((QEvent.Type.TabletPress, QEvent.Type.TabletMove, QEvent.Type.TabletRelease), points):
            release = kind == QEvent.Type.TabletRelease
            event = QTabletEvent(kind, device, QPointF(point), QPointF(viewport.mapToGlobal(point)),
                0 if release else .7, 0, 0, 0, 0, 0, Qt.KeyboardModifier.NoModifier,
                Qt.MouseButton.NoButton if kind == QEvent.Type.TabletMove else Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton if release else Qt.MouseButton.LeftButton)
            QApplication.sendEvent(viewport, event)
            self.assertTrue(event.isAccepted())
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)
        with patch.object(self.window, 'output_path') as picker:
            self.window.actions['save'].trigger()
            picker.assert_not_called()
        self.assertFalse(self.window.document.dirty)
        with pymupdf.open(self.source) as saved:
            self.assertEqual(len(list(saved[0].annots())), 1)

    def test_color_slider_dot_and_escape_cancel(self):
        menu = self.window.pen_menu
        menu.colors.buttons()[1].click()
        menu.slider.setValue(10)
        QTest.keyClick(menu.slider, Qt.Key.Key_Right)
        self.assertEqual(self.window.view.pen.width, 2.2)
        viewport = self.window.view.viewport()
        point = self.points()[0]
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=point)
        page = self.window.document.doc[0]
        annotation = page.first_annot
        self.assertAlmostEqual(annotation.border['width'], 2.2, places=4)
        self.assertGreater(annotation.colors['stroke'][0], .8)
        self.assertNotEqual(page.get_pixmap(annots=True).samples, page.get_pixmap(annots=False).samples)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=point)
        self.window.escape()
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)
        self.window.escape()
        self.assertFalse(self.window.view.pen.enabled)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_leaving_page_does_not_join_unrelated_segments(self):
        view = self.window.view
        points = self.points()
        view.pen.begin(QPointF(points[0]))
        view.pen.append(QPointF(view.mapFromScene(view.pages[0].mapToScene(QPointF(-40, 70)))))
        view.pen.append(QPointF(points[1]))
        view.pen.finish(QPointF(points[2]))
        page = self.window.document.doc[0]
        self.assertEqual(len(page.first_annot.vertices), 2)

    def test_fullscreen_and_switching_tools(self):
        self.window.fullscreen.enter()
        self.draw()
        self.assertTrue(self.window.fullscreen.active)
        self.window.fullscreen.exit()
        self.window.toggle_text(True)
        self.assertFalse(self.window.view.pen.enabled)
        self.window.change_pointer('pen')
        self.assertTrue(self.window.view.pen.enabled)
        self.window.change_pointer('hand_tool')
        self.assertFalse(self.window.view.pen.enabled)
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)

    def test_hand_toggle_and_temporary_pan_restore_previous_tool(self):
        window, view = self.window, self.window.view
        view.set_zoom(3)
        self.app.processEvents()
        hand = window.actions['hand_tool']
        self.assertIs(window.hand_button.defaultAction(), hand)
        scroll = view.verticalScrollBar()
        start = QPointF(view.viewport().rect().center())
        for press, release in [
                (lambda: QTest.keyPress(view, Qt.Key.Key_Space), lambda: QTest.keyRelease(view, Qt.Key.Key_Space)),
                (lambda: QTest.mousePress(view.viewport(), Qt.MouseButton.MiddleButton, pos=start.toPoint()),
                 lambda: QTest.mouseRelease(view.viewport(), Qt.MouseButton.MiddleButton, pos=start.toPoint()))]:
            view.setFocus()
            scroll.setValue(scroll.maximum() // 2)
            before = scroll.value()
            press()
            self.assertTrue(hand.isChecked())
            self.assertEqual(view.viewport().cursor().shape() in
                             (Qt.CursorShape.OpenHandCursor, Qt.CursorShape.ClosedHandCursor), True)
            QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start.toPoint())
            QTest.mouseMove(view.viewport(), (start + QPointF(0, 60)).toPoint())
            QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=(start + QPointF(0, 60)).toPoint())
            self.assertLess(scroll.value(), before)
            release()
            self.assertFalse(view.pan.active)
            self.assertTrue(window.actions['pen'].isChecked())
            self.assertTrue(view.pen.enabled)
            self.assertEqual(window.pointer_mode, 'pen')
        # Nothing was drawn while panning.
        self.assertEqual(len(list(window.document.doc[0].annots())), 0)
        hand.trigger()
        self.assertEqual(window.pointer_mode, 'hand_tool')
        self.assertEqual(view.dragMode(), view.DragMode.ScrollHandDrag)
        hand.trigger()
        self.assertEqual(window.pointer_mode, 'pen')
        hand.trigger()
        window.escape()
        self.assertEqual(window.pointer_mode, 'pen')
        self.assertEqual(view.dragMode(), view.DragMode.NoDrag)

    def test_space_pans_with_pointer_movement_alone(self):
        # Touchpads ignore taps while a key is down; moving the finger still moves the pointer.
        view = self.window.view
        view.set_zoom(3)
        self.app.processEvents()
        scroll = view.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 2)
        before = scroll.value()
        start = view.viewport().rect().center()
        view.setFocus()
        QTest.keyPress(view, Qt.Key.Key_Space)
        QTest.mouseMove(view.viewport(), start)
        QTest.mouseMove(view.viewport(), start + QPoint(0, 60))
        self.assertLess(scroll.value(), before)
        QTest.keyRelease(view, Qt.Key.Key_Space)
        moved = scroll.value()
        QTest.mouseMove(view.viewport(), start)
        self.assertEqual(scroll.value(), moved)
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 0)

    def test_save_failure_keeps_original_and_unsaved_state(self):
        self.draw()
        with patch.object(self.window.document, 'save', side_effect=OSError('write failed')):
            self.assertFalse(self.window.save())
        self.assertEqual(self.errors.pop(), 'write failed')
        self.assertTrue(self.window.document.dirty)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_invalid_ink_does_not_change_history(self):
        for paths, color, width in [([[(float('nan'), 5)]], '#252525', 1.2),
                                     ([[(4, 5)]], '#252525', float('inf')),
                                     ([[(4, 5)]], 'wrong', 1.2)]:
            with self.assertRaises(ValueError):
                self.window.document.add_ink(0, paths, color, width)
        self.assertFalse(self.window.document.dirty)
        self.assertFalse(self.window.document.can_undo)

    def test_read_only_pdf_blocks_pen_and_preserves_file(self):
        restricted = self.root/'read-only.pdf'
        with pymupdf.open() as doc:
            doc.new_page()
            doc.save(restricted, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                     owner_pw='owner', user_pw='reader', permissions=pymupdf.PDF_PERM_PRINT)
        original = restricted.read_bytes()
        self.window.document.open(restricted, 'reader')
        self.window.refresh_document()
        self.assertFalse(self.window.actions['pen'].isEnabled())
        self.assertFalse(self.window.view.pen.enabled)
        with self.assertRaises(PermissionError):
            self.window.document.add_ink(0, [[(20, 30), (40, 50)]], '#252525', 1.2)
        self.assertEqual(restricted.read_bytes(), original)

    def test_save_new_document_requests_destination(self):
        self.draw()
        self.window.document.path = ''
        output = self.root/'new.pdf'
        with patch.object(self.window, 'output_path', return_value=str(output)) as picker:
            self.assertTrue(self.window.save())
            picker.assert_called_once()
        self.assertTrue(output.is_file())
        self.assertFalse(self.window.document.dirty)

    def select_drawn(self, index=0):
        self.window.change_pointer('select_tool')
        point = self.points(index)[1]
        QTest.mouseClick(self.window.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.app.processEvents()
        self.assertIsNotNone(self.window.view.ink_selection)
        return self.window.view.ink_selection

    def drag_object(self, start, end):
        viewport = self.window.view.viewport()
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, end)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=end)
        self.app.processEvents()
        self.assertEqual(self.errors, [])
        return self.window.view.ink_selection

    def test_select_move_resize_rotate_and_reopen_editable(self):
        self.draw()
        selection = self.select_drawn()
        view = self.window.view
        self.assertEqual(len(selection.handles()), 9)
        start = view.mapFromScene(selection.mapToScene(QPointF(0, 0)))
        from PySide6.QtCore import QPoint
        original = selection.data['frame'][:]
        selection = self.drag_object(start, start+QPoint(30, 25))
        self.assertGreater(selection.data['frame'][0], original[0])
        start = view.mapFromScene(selection.mapToScene(selection.handles()[4]))
        original_width = selection.size[0]
        selection = self.drag_object(start, start+QPoint(30, 20))
        self.assertGreater(selection.size[0], original_width)
        start = view.mapFromScene(selection.mapToScene(selection.handles()[8]))
        center = view.mapFromScene(selection.mapToScene(QPointF()))
        selection = self.drag_object(start, center+QPoint(45, 0))
        self.assertNotAlmostEqual(selection.data['frame'][4], 0)
        expected = selection.data['frame'][:]
        output = self.root/'objects.pdf'
        with patch.object(self.window, 'output_path', return_value=str(output)):
            self.assertTrue(self.window.save_as())
        self.window.undo()
        self.assertTrue(self.window.document.dirty)
        self.window.redo()
        self.assertFalse(self.window.document.dirty)
        self.assertTrue(self.window.open_path(output))
        page = self.window.document.doc[0]
        annotation = page.first_annot
        actual = read_ink(annotation)
        for a, b in zip(actual['frame'], expected):
            self.assertAlmostEqual(a, b, delta=.01)
        self.window.view.select_ink(0, annotation.xref)
        self.assertEqual(len(self.window.view.ink_selection.handles()), 9)
        self.assertEqual(len(list(page.annots())), 1)
        self.window.delete_selection()
        self.assertFalse(list(self.window.document.doc[0].annots()))
        self.window.undo()
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)

    def test_all_resize_handles_commit_and_cancel_does_not_edit(self):
        from PySide6.QtCore import QPoint
        self.draw()
        self.window.change_pointer('select_tool')
        deltas = [(-10,-10),(0,-10),(10,-10),(10,0),(10,10),(0,10),(-10,10),(-10,0)]
        for index, (dx, dy) in enumerate(deltas):
            page = self.window.document.doc[0]
            self.window.view.select_ink(0, page.first_annot.xref)
            selection = self.window.view.ink_selection
            start = self.window.view.mapFromScene(selection.mapToScene(selection.handles()[index]))
            self.drag_object(start, start+QPoint(dx,dy))
        revision = self.window.document.revision
        self.window.escape()
        self.assertIsNone(self.window.view.ink_selection)
        self.assertEqual(self.window.document.revision, revision)

    def test_three_pen_kinds_and_brush_appearance_on_rotated_crop(self):
        from adf.ink import KINDS
        for index, kind in enumerate(KINDS):
            self.window.pen_menu.kind.setCurrentIndex(index)
            self.assertEqual(self.window.view.pen.kind, kind)
            self.assertEqual(self.window.view.pen.width, KINDS[kind][1])
            self.draw(index)
            page = self.window.document.doc[index]
            annotation = page.first_annot
            data = read_ink(annotation)
            self.assertEqual(data['kind'], kind)
            self.assertAlmostEqual(1 if annotation.opacity < 0 else annotation.opacity, KINDS[kind][2], places=3)
            pixmap = page.get_pixmap()
            self.assertNotEqual(pixmap.pixel(100,100), (255,255,255))
        self.window.document.save(self.root/'styles.pdf')
        with pymupdf.open(self.root/'styles.pdf') as saved:
            page = saved[2]
            self.assertEqual(read_ink(page.first_annot)['kind'], 'brush')
            self.assertNotEqual(page.get_pixmap().samples, page.get_pixmap(annots=False).samples)

    def test_rotated_object_drag_and_escape_during_resize(self):
        from PySide6.QtCore import QPoint
        for index in range(4):
            self.window.change_pointer('pen')
            self.draw(index)
            selection = self.select_drawn(index)
            start = self.window.view.mapFromScene(selection.mapToScene(QPointF()))
            selection = self.drag_object(start, start+QPoint(25,15))
            page = self.window.document.doc[index]
            point = pymupdf.Point(page.first_annot.vertices[0][1])*page.rotation_matrix
            pixmap = page.get_pixmap()
            self.assertNotEqual(pixmap.pixel(round(point.x),round(point.y)), (255,255,255))
        revision = self.window.document.revision
        start = self.window.view.mapFromScene(selection.mapToScene(selection.handles()[4]))
        viewport = self.window.view.viewport()
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, start+QPoint(15,15))
        self.window.escape()
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=start+QPoint(15,15))
        self.assertIsNone(self.window.view.ink_selection)
        self.assertEqual(self.window.document.revision, revision)

    def test_popover_dismiss_click_and_drag_never_draw_or_erase(self):
        viewport = self.window.view.viewport()
        for tool in ('pen', 'eraser'):
            menu = self.window.pen_menu
            self.window.show_pen_options(tool)
            points = self.points()
            revision = self.window.document.revision
            # The dismissal gesture must be swallowed through mouse release.
            QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=points[1])
            QTest.mouseMove(viewport, points[2])
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=points[2])
            self.assertFalse(menu.isVisible())
            self.assertIsNone(self.window.view.pen.page)
            self.assertEqual(self.window.document.revision, revision)
            self.assertTrue(self.window.view.pen.enabled)
        self.window.pen_menu.change_tool('pen')
        self.draw()
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)

    def test_color_field_hex_and_tool_widths_stay_independent(self):
        from PySide6.QtGui import QColor
        menu = self.window.pen_menu
        menu.hex.setText('#A26FC4')
        menu.apply_hex()
        self.assertEqual(self.window.view.pen.color, '#a26fc4')
        menu.field.pick(QPointF(menu.field.width()*.5, menu.field.height()*.5))
        self.assertEqual(self.window.view.pen.color, menu.field.color().name())
        previous = self.window.view.pen.color
        menu.hex.setText('invalid')
        menu.apply_hex()
        self.assertEqual(self.window.view.pen.color, previous)
        menu.slider.setValue(11)
        menu.change_tool('eraser')
        menu.slider.setValue(38)
        menu.change_tool('pen')
        self.assertEqual(menu.slider.value(), 11)
        self.assertEqual(self.window.view.pen.width, 2.2)
        menu.change_tool('eraser')
        self.assertEqual(menu.slider.value(), 38)
        menu.change_tool('pen')
        menu.set_color(QColor('#d53939'))
        self.draw()
        page = self.window.document.doc[0]
        self.assertEqual(read_ink(page.first_annot)['color'], '#d53939')

    def test_partial_eraser_live_preview_rotations_save_undo_and_redo(self):
        from PySide6.QtCore import QPointF
        view = self.window.view
        for index in range(4):
            view.goto(index)
            self.app.processEvents()
            page = self.window.document.doc[index]
            paths = [[tuple(pymupdf.Point(p)*page.derotation_matrix) for p in [(40, 120), (200, 120)]]]
            self.window.document.add_ink(index, paths, '#252525', 2)
            view.invalidate_page(index)
            self.window.pen_menu.change_tool('eraser')
            points = [view.mapFromScene(view.pages[index].mapToScene(QPointF(x, y))) for x, y in [(110, 80), (110, 160)]]
            viewport = view.viewport()
            revision = self.window.document.revision
            QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=points[0])
            QTest.mouseMove(viewport, points[1])
            self.assertEqual(self.window.document.revision, revision)
            self.assertEqual(len(next(iter(view.pen.preview.ink.values()))['paths']), 2)
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=points[1])
            self.assertEqual(self.window.document.revision, revision+1)
            page = self.window.document.doc[index]
            self.assertEqual(len(page.first_annot.vertices), 2)
            raster = page.get_pixmap()
            self.assertEqual(raster.pixel(110, 120), (255, 255, 255))
            self.assertNotEqual(raster.pixel(50, 120), (255, 255, 255))
            self.window.undo()
            page = self.window.document.doc[index]
            self.assertEqual(len(page.first_annot.vertices), 1)
            self.window.redo()
        output = self.root/'erased.pdf'
        self.window.document.save(output)
        with pymupdf.open(output) as saved:
            for page in saved:
                self.assertEqual(len(read_ink(page.first_annot)['paths']), 2)
                self.assertEqual(page.get_pixmap().pixel(110, 120), (255, 255, 255))
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_eraser_cancel_miss_and_full_delete(self):
        self.draw()
        view = self.window.view
        self.window.pen_menu.change_tool('eraser')
        points = self.points()
        revision = self.window.document.revision
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=points[0])
        QTest.mouseMove(view.viewport(), points[1])
        self.window.escape()
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=points[1])
        self.assertEqual(self.window.document.revision, revision)
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)
        self.assertFalse(self.window.document.erase_ink(0, [((300, 300), (320, 320))], 10))
        self.assertEqual(self.window.document.revision, revision)
        self.draw()
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 0)
        self.window.undo()
        self.assertEqual(len(list(self.window.document.doc[0].annots())), 1)

    def test_eraser_preserves_brush_shape_and_ignores_locked_ink(self):
        doc = self.window.document
        doc.add_ink(0, [[(30, 130), (70, 130), (120, 130), (170, 130), (230, 130)]],
                    '#252525', 8, 'brush', [[.3, .5, 1., .7, .2]])
        page = doc.doc[0]
        before = page.get_pixmap(matrix=pymupdf.Matrix(3, 3))
        doc.erase_ink(0, [((115, 110), (115, 150))], 10)
        page = doc.doc[0]
        after = page.get_pixmap(matrix=pymupdf.Matrix(3, 3))
        for x in (40, 55, 80, 90, 150, 180, 210):
            self.assertEqual([before.pixel(x*3, y) for y in range(370, 410)],
                             [after.pixel(x*3, y) for y in range(370, 410)])
        self.assertIsNotNone(read_ink(page.first_annot)['weights'])
        output = self.root/'erased-brush.pdf'
        doc.save(output)
        with pymupdf.open(output) as saved:
            saved_page = saved[0]
            self.assertIsNotNone(read_ink(saved_page.first_annot)['weights'])
            self.assertEqual(saved_page.get_pixmap(matrix=pymupdf.Matrix(3, 3)).samples, after.samples)
        annotation = page.first_annot
        annotation.set_flags(annotation.flags | pymupdf.PDF_ANNOT_IS_LOCKED)
        revision = doc.revision
        self.assertFalse(doc.erase_ink(0, [((30, 130), (230, 130))], 36))
        self.assertEqual(doc.revision, revision)

    def test_eraser_failure_rolls_back_whole_gesture(self):
        self.draw()
        doc = self.window.document
        before = doc.doc[0].get_pixmap().samples
        revision = doc.revision
        with patch('adf.ink.write_ink', side_effect=OSError('failed')):
            with self.assertRaises(OSError):
                doc.erase_ink(0, [((100, 80), (100, 120))], 4)
        self.assertEqual(doc.revision, revision)
        self.assertEqual(doc.doc[0].get_pixmap().samples, before)

    def test_undo_redo_ink_reuses_objects_and_survives_page_history(self):
        document = self.window.document
        for index in range(4):
            with patch.object(document, '_snapshot', side_effect=AssertionError('ink used a full PDF')):
                document.add_ink(0, [[(20, 45 + index), (90, 65 + index)]], '#171717', 1, 'brush')
        painted = document.doc[0].get_pixmap().samples
        objects = document.doc.xref_length()
        with patch.object(document, '_snapshot', side_effect=AssertionError('ink used a full PDF')):
            for _ in range(6):
                self.assertTrue(document.undo())
                self.assertTrue(document.redo())
        self.assertEqual(document.doc.xref_length(), objects)
        document.rotate([0], 90)
        self.assertTrue(document.undo())
        self.assertTrue(document.undo())
        self.assertEqual(len(list(document.doc[0].annots())), 3)
        self.assertTrue(document.redo())
        self.assertEqual(document.doc[0].get_pixmap().samples, painted)
        self.assertTrue(document.redo())

    def test_ctrl_z_undoes_page_move_before_the_stroke_drawn_earlier(self):
        def state():
            doc = self.window.document.doc
            return [doc[i].rotation for i in range(doc.page_count)], [len(doc[i].annot_xrefs()) for i in range(doc.page_count)]

        self.draw(0)
        self.window.view.goto(0)
        self.app.processEvents()
        self.window.actions['down'].trigger()
        self.assertEqual(state(), ([90, 0, 180, 270], [0, 1, 0, 0]))
        self.window.activateWindow()
        self.window.view.setFocus()
        self.app.processEvents()
        QTest.keyClick(self.window.view.viewport(), Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.app.processEvents()
        # One history: the later page move comes back first, the stroke stays.
        self.assertEqual(state(), ([0, 90, 180, 270], [1, 0, 0, 0]))
        QTest.keyClick(self.window.view.viewport(), Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.app.processEvents()
        self.assertEqual(state(), ([0, 90, 180, 270], [0, 0, 0, 0]))
        self.assertFalse(self.window.document.can_undo)
        self.window.actions['redo'].trigger()
        self.assertEqual(state(), ([0, 90, 180, 270], [1, 0, 0, 0]))
        self.window.actions['redo'].trigger()
        self.assertEqual(state(), ([90, 0, 180, 270], [0, 1, 0, 0]))
        self.assertFalse(self.window.document.can_redo)

    def test_eraser_rolls_back_when_a_later_replacement_fails_after_creation(self):
        from adf.ink import write_ink
        document = self.window.document
        for y in (80, 100):
            document.add_ink(0, [[(20, y), (180, y)]], '#232323', 2)
        revision = document.revision
        page = document.doc[0]
        annotations = page.annot_xrefs()
        before = page.get_pixmap().samples
        written = []

        def fail_after_creating(*args, **kwargs):
            written.append(write_ink(*args, **kwargs))
            if len(written) == 2:
                raise OSError('replacement failed after creation')
            return written[-1]

        with patch('adf.ink.write_ink', side_effect=fail_after_creating):
            with self.assertRaises(OSError):
                document.erase_ink(0, [((100, 60), (100, 120))], 5)
        self.assertEqual(len(written), 2)
        self.assertEqual(document.revision, revision)
        self.assertEqual(page.annot_xrefs(), annotations)
        self.assertEqual(page.get_pixmap().samples, before)

    def test_popover_tablet_dismissal_and_eraser_tablet_input(self):
        device = QPointingDevice('test stylus', 20, QInputDevice.DeviceType.Stylus,
            QPointingDevice.PointerType.Pen, QInputDevice.Capability.Position | QInputDevice.Capability.Pressure, 1, 1)
        viewport = self.window.view.viewport()
        self.draw()
        self.window.pen_menu.change_tool('eraser')
        points = self.points()
        self.window.show_pen_options('eraser')
        revision = self.window.document.revision
        for dismissal in (True, False):
            for kind, point in zip((QEvent.Type.TabletPress, QEvent.Type.TabletMove, QEvent.Type.TabletRelease), points):
                release = kind == QEvent.Type.TabletRelease
                event = QTabletEvent(kind, device, QPointF(point), QPointF(viewport.mapToGlobal(point)),
                    0 if release else .7, 0, 0, 0, 0, 0, Qt.KeyboardModifier.NoModifier,
                    Qt.MouseButton.NoButton if kind == QEvent.Type.TabletMove else Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton if release else Qt.MouseButton.LeftButton)
                QApplication.sendEvent(viewport, event)
                self.assertTrue(event.isAccepted())
            if dismissal:
                self.assertEqual(self.window.document.revision, revision)
                self.assertFalse(self.window.pen_menu.isVisible())
            else:
                self.assertEqual(len(list(self.window.document.doc[0].annots())), 0)

    def test_eraser_never_changes_pdf_content_and_rejects_readonly_document(self):
        doc = self.window.document
        page = doc.doc[0]
        page.insert_text((40, 100), 'Original document')
        page.draw_rect((40, 120, 180, 170), color=(0, 0, 0))
        content = page.get_pixmap(annots=False).samples
        self.draw()
        doc.erase_ink(0, [((30, 80), (190, 160))], 36)
        self.assertEqual(doc.doc[0].get_pixmap(annots=False).samples, content)
        restricted = self.root/'erase-readonly.pdf'
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            from adf.ink import write_ink
            write_ink(page, [[(30, 40), (100, 40)]], '#252525', 3)
            pdf.save(restricted, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                     owner_pw='owner', user_pw='reader', permissions=pymupdf.PDF_PERM_PRINT)
        doc.open(restricted, 'reader')
        self.window.refresh_document()
        revision = doc.revision
        with self.assertRaises(PermissionError):
            doc.erase_ink(0, [((30, 40), (100, 40))], 10)
        self.assertEqual(doc.revision, revision)
        self.assertFalse(doc.can_undo)


class InkHistoryTests(unittest.TestCase):
    """Ink history records annotation objects instead of copying the whole PDF."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adf-ink-history-')
        self.root = Path(self.temp.name)
        self.document = PdfDocument()

    def tearDown(self):
        self.document.close()
        self.temp.cleanup()

    def open_new(self, pages=1, padding=0):
        with pymupdf.open() as pdf:
            for index in range(pages):
                pdf.new_page().insert_text((50, 50), f'page {index}')
            if padding:
                # Incompressible data keeps the file at its nominal size.
                pdf.embfile_add('padding', random.Random(7).randbytes(padding))
            data = bytearray(pdf.tobytes())
        self.document.open_bytes(data, self.root/'source.pdf')
        return len(data)

    def no_snapshots(self):
        return patch.object(self.document, '_snapshot', side_effect=AssertionError('ink used a full PDF'))

    def counted_snapshots(self):
        calls = []
        original = self.document._snapshot
        return calls, patch.object(self.document, '_snapshot', side_effect=lambda: calls.append(1) or original())

    def ink_state(self, index=0):
        page = self.document.doc[index]
        return ([(read_ink(annotation), round(annotation.opacity, 4), annotation.border['width'],
                  annotation.colors['stroke']) for annotation in page.annots()],
                page.get_pixmap().samples)

    def stroke_times(self):
        times = []
        with self.no_snapshots():
            for index in range(4):
                start = time.perf_counter()
                self.document.add_ink(0, [[(20, 45 + index), (90, 65 + index), (150, 70)]],
                                      '#171717', 1.2, 'pencil', [[.4, .8, .6]])
                times.append(time.perf_counter() - start)
        self.assertEqual(len(self.document.doc[0].annot_xrefs()), 4)
        return statistics.median(times)

    def test_four_strokes_on_16_mib_pdf_take_no_snapshot_and_do_not_scale_with_size(self):
        self.open_new()
        tiny = self.stroke_times()
        self.document.close()
        self.assertGreaterEqual(self.open_new(padding=16 << 20), 16 << 20)
        large = self.stroke_times()
        self.assertLessEqual(large, max(5 * tiny, tiny + .05))
        with self.no_snapshots():
            for _ in range(4):
                self.assertTrue(self.document.undo())
            for _ in range(4):
                self.assertTrue(self.document.redo())
        self.assertEqual(len(self.document.doc[0].annot_xrefs()), 4)

    def test_undo_redo_across_page_edits_keeps_xref_table_bounded(self):
        self.open_new(pages=2)
        document = self.document
        document.rotate([0], 90)
        document.add_ink(0, [[(20, 45), (90, 65)]], '#171717', 1)
        length = document.doc.xref_length()
        for _ in range(30):
            for step in (document.undo, document.undo, document.redo, document.redo):
                self.assertTrue(step())
        self.assertEqual(document.doc.xref_length(), length)
        self.assertEqual(len(document.doc[0].annot_xrefs()), 1)
        # Mixed ink and page steps, undone and redone completely each cycle.
        xref = document.add_ink(1, [[(30, 60), (120, 90)]], '#2040d0', 4, 'brush', [[.3, .9]])
        page = document.doc[1]
        data = read_ink(page.load_annot(xref))
        document.reorder([1, 0])
        xref = document.doc[0].annot_xrefs()[0][0]
        document.transform_ink(0, xref, [[(x + 10, y + 5) for x, y in data['paths'][0]]],
                               [data['frame'][0] + 10, data['frame'][1] + 5, *data['frame'][2:]])
        document.erase_ink(0, [((75, 50), (75, 120))], 4)
        document.rotate([1], 180)
        steps = len(document._undo)
        final = [self.ink_state(i) for i in range(2)]
        for cycle in range(12):
            for _ in range(steps):
                self.assertTrue(document.undo())
            self.assertEqual([len(document.doc[i].annot_xrefs()) for i in range(2)], [0, 0])
            for _ in range(steps):
                self.assertTrue(document.redo())
            if cycle == 0:
                length = document.doc.xref_length()
            self.assertEqual(document.doc.xref_length(), length)
        self.assertEqual([self.ink_state(i) for i in range(2)], final)
        output = self.root/'cycled.pdf'
        document.save(output)
        with pymupdf.open(output) as saved:
            self.assertEqual([len(page.annot_xrefs()) for page in saved], [1, 1])
            page = saved[0]
            self.assertEqual(len(read_ink(page.first_annot)['paths']), 2)

    def external_ink(self):
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            annotation = page.add_ink_annot([[(20, 45), (90, 65), (150, 70)]])
            annotation.set_info(title='Other app', subject='review')
            annotation.set_border(width=3)
            annotation.update()
            pdf.xref_set_key(annotation.xref, 'OtherAppData', '(kept by undo)')
            data = bytearray(pdf.tobytes())
        self.document.open_bytes(data, self.root/'external.pdf')
        return self.document.doc[0].annot_xrefs()[0][0]

    def objects(self):
        doc = self.document.doc
        return [(xref, doc.xref_object(xref, compressed=True)) for xref, _, _ in doc[0].annot_xrefs()]

    def assert_snapshot_round_trip(self, edit):
        before = self.objects(), self.document.doc[0].get_pixmap().samples
        calls, counting = self.counted_snapshots()
        with counting:
            edit()
            self.assertEqual(len(calls), 1)
        self.assertEqual(type(self.document._undo[-1]).__name__, '_Snapshot')
        after = self.objects(), self.document.doc[0].get_pixmap().samples
        self.assertNotEqual(after, before)
        self.assertTrue(self.document.undo())
        self.assertEqual((self.objects(), self.document.doc[0].get_pixmap().samples), before)
        self.assertTrue(self.document.redo())
        self.assertEqual((self.objects(), self.document.doc[0].get_pixmap().samples), after)
        self.assertTrue(self.document.undo())
        self.assertEqual((self.objects(), self.document.doc[0].get_pixmap().samples), before)

    def test_external_ink_edits_use_snapshots_and_undo_restores_them_exactly(self):
        xref = self.external_ink()
        self.assertIn('OtherAppData', self.document.doc.xref_get_keys(xref))
        page = self.document.doc[0]
        data = read_ink(page.load_annot(xref))
        moved = [[(x + 15, y + 10) for x, y in data['paths'][0]]]
        frame = [data['frame'][0] + 15, data['frame'][1] + 10, *data['frame'][2:]]
        self.assert_snapshot_round_trip(lambda: self.document.transform_ink(0, xref, moved, frame))
        self.assert_snapshot_round_trip(lambda: self.document.erase_ink(0, [((60, 30), (60, 90))], 5))
        self.assert_snapshot_round_trip(lambda: self.document.delete_ink(0, xref))
        self.assertIn('OtherAppData', self.document.doc.xref_get_keys(xref))

    def test_unrecordable_written_ink_falls_back_to_snapshot(self):
        from adf.ink_history import _InkObject
        self.open_new()
        document = self.document
        xref = document.add_ink(0, [[(20, 45), (90, 65)]], '#171717', 1)
        capture = _InkObject.capture
        refused = []

        def refuse_new(doc, captured, position):
            # Accept the existing ink, refuse what edit_ink just wrote.
            if captured != xref:
                refused.append(captured)
                return None
            return capture(doc, captured, position)

        for edit, added in ((lambda: document.add_ink(0, [[(30, 90), (140, 120)]], '#c03030', 2), 1),
                            (lambda: document.transform_ink(0, xref, [[(30, 55), (100, 75)]], [65, 65, 76, 26, 0]), 0)):
            before = self.objects(), document.doc[0].get_pixmap().samples
            revision = document.revision
            with patch.object(_InkObject, 'capture', side_effect=refuse_new):
                calls, counting = self.counted_snapshots()
                with counting:
                    edit()
                self.assertEqual(len(calls), 1)
            self.assertEqual(document.revision, revision + 1)
            self.assertEqual(type(document._undo[-1]).__name__, '_Snapshot')
            after = self.objects(), document.doc[0].get_pixmap().samples
            # The refused object is not left on the page beside the real edit.
            self.assertEqual(len(after[0]), len(before[0]) + added)
            self.assertNotIn(refused[-1], [x for x, _ in after[0]])
            self.assertTrue(document.undo())
            self.assertEqual((self.objects(), document.doc[0].get_pixmap().samples), before)
            self.assertTrue(document.redo())
            self.assertEqual((self.objects(), document.doc[0].get_pixmap().samples), after)
            xref = document.doc[0].annot_xrefs()[0][0]
        self.assertEqual(len(refused), 2)
        self.assertEqual(len(document.doc[0].annot_xrefs()), 2)

    def test_reopened_ink_transform_erase_delete_undo_restores_every_property(self):
        self.open_new()
        document = self.document
        document.add_ink(0, [[(30, 60), (90, 80), (150, 70)]], '#c03030', 2, 'pencil', [[.2, .6, .9]])
        document.add_ink(0, [[(30, 120), (200, 120)]], '#2040d0', 6, 'marker', [[.5, .7]])
        document.add_ink(0, [[(30, 180), (90, 200), (150, 190), (200, 185)]], '#108040', 4, 'brush',
                         [[.3, .9, .6, .2]])
        saved = self.root/'inked.pdf'
        document.save(saved)
        document.close()
        document.open(saved)
        states = [self.ink_state()]
        with self.no_snapshots():
            page = document.doc[0]
            first = page.annot_xrefs()[0][0]
            data = read_ink(page.load_annot(first))
            document.transform_ink(0, first, [[(x + 10, y + 5) for x, y in data['paths'][0]]],
                                   [data['frame'][0] + 10, data['frame'][1] + 5, data['frame'][2] * 1.2,
                                    data['frame'][3], 0])
            states.append(self.ink_state())
            self.assertTrue(document.erase_ink(0, [((110, 100), (110, 140))], 5))
            states.append(self.ink_state())
            document.delete_ink(0, document.doc[0].annot_xrefs()[-1][0])
            states.append(self.ink_state())
            for expected in reversed(states[:-1]):
                self.assertTrue(document.undo())
                self.assertEqual(self.ink_state(), expected)
            for expected in states[1:]:
                self.assertTrue(document.redo())
                self.assertEqual(self.ink_state(), expected)
        # Z-order: the moved pencil keeps its place beneath the erased marker.
        kinds = [ink[0]['kind'] for ink in states[0][0]]
        self.assertEqual(kinds, ['pencil', 'marker', 'brush'])
        self.assertEqual([ink[0]['kind'] for ink in states[1][0]], kinds)
        self.assertEqual([ink[0]['uid'] for ink in states[1][0]], [ink[0]['uid'] for ink in states[0][0]])
        self.assertEqual(len(states[2][0][1][0]['paths']), 2)
        self.assertEqual([ink[0]['kind'] for ink in states[3][0]], ['pencil', 'marker'])
