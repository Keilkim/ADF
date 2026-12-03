"""Loading skeleton: immediate placeholders, delayed strip, one shared shimmer clock."""
import gc
import os
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QScrollArea, QWidget

from adf.skeleton import (PERIOD_MS, SKELETON_BASE, SKELETON_HIGHLIGHT, LoadingSkeleton, ShimmerClock,
                          paint_skeleton)


class SkeletonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.clock = ShimmerClock.instance()
        for widget in list(self.clock.subscribers):
            self.clock.unsubscribe(widget)
        self.assertFalse(self.clock.timer.isActive())

    def skeleton(self):
        widget = LoadingSkeleton()
        widget.resize(900, 700)
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.hide)
        return widget

    def test_tokens(self):
        self.assertEqual((SKELETON_BASE, SKELETON_HIGHLIGHT, PERIOD_MS), ('#e3e7ed', '#f1f4f8', 1200))
        self.assertEqual(self.clock.timer.interval(), 33)
        self.assertIs(ShimmerClock.instance(), self.clock)

    def test_strip_reveals_only_after_the_delay(self):
        widget = self.skeleton()
        self.assertEqual(widget.reveal_delay_ms, 300)
        self.assertEqual(widget.objectName(), 'loadingSkeleton')
        self.assertEqual(widget.accessibleName(), '문서를 불러오는 중')
        widget.set_name('보고서.pdf')
        widget.show()
        QTest.qWait(100)
        self.assertTrue(widget.isVisible())
        self.assertFalse(widget.strip.isVisible())
        self.assertEqual(widget.name.text(), '보고서.pdf')
        QTest.qWait(300)
        self.assertTrue(widget.strip.isVisible())
        widget.reset('다음.pdf')
        self.assertFalse(widget.strip.isVisible())
        self.assertEqual(widget.name.text(), '다음.pdf')
        QTest.qWait(400)
        self.assertTrue(widget.strip.isVisible())

    def test_reject_emits_cancel_once_and_stops_progress(self):
        widget = self.skeleton()
        requests = []
        widget.cancelRequested.connect(lambda: requests.append(True))
        self.assertEqual(widget.cancel_button.text(), '취소')
        widget.cancel_button.click()
        widget.reject()
        self.assertTrue(widget.canceled)
        self.assertEqual(requests, [True])
        self.assertFalse(widget.cancel_button.isEnabled())
        stage = widget.stage.text()
        widget.update_progress(dict(stage='파일 읽기', completed=1, total=2))
        self.assertEqual(widget.stage.text(), stage)
        widget.reset()
        self.assertFalse(widget.canceled)
        self.assertTrue(widget.cancel_button.isEnabled())

    def test_progress_matches_the_dialog_rules(self):
        widget = self.skeleton()
        seen = []
        widget.progressed.connect(seen.append)
        widget.update_progress(dict(stage='파일 읽기', completed=7, total=31, detail='a.pdf · 바이트'))
        self.assertEqual((widget.bar.maximum(), widget.bar.value()), (100, 22))
        self.assertEqual(widget.detail.text(), 'a.pdf · 바이트')
        widget.update_progress(dict(stage='PDF 구조 확인', detail='암호와 문서 구조를 확인합니다.'))
        self.assertEqual((widget.bar.minimum(), widget.bar.maximum()), (0, 0))
        self.assertNotIn('%', widget.count.text())
        self.assertEqual([d['stage'] for d in seen], ['파일 읽기', 'PDF 구조 확인'])

    def test_reduced_motion_never_starts_the_clock(self):
        with patch('adf.fullscreen.motion_enabled', return_value=False):
            widget = self.skeleton()
            widget.show()
            QTest.qWait(80)
            self.assertIn(widget, set(self.clock.subscribers))
            self.assertFalse(self.clock.timer.isActive())
            self.assertEqual(self.clock.phase(), 0.0)
            widget.reveal_delay_ms = 0
            widget.reset()
            self.assertTrue(widget.strip.isVisible())
            self.assertIsNone(widget.strip.graphicsEffect())

    def test_clock_stops_when_subscribers_leave(self):
        with patch('adf.fullscreen.motion_enabled', return_value=True):
            first, second = QWidget(), QWidget()
            self.clock.subscribe(first)
            self.clock.subscribe(second)
            self.assertTrue(self.clock.timer.isActive())
            self.clock.unsubscribe(first)
            self.assertTrue(self.clock.timer.isActive())
            self.clock.unsubscribe(second)
            self.assertFalse(self.clock.timer.isActive())
            # A subscriber that is deleted without unsubscribing ends the clock too.
            gone = QWidget()
            self.clock.subscribe(gone)
            self.assertTrue(self.clock.timer.isActive())
            del gone
            gc.collect()
            QTest.qWait(80)
            self.assertFalse(self.clock.timer.isActive())
            # Showing and hiding a skeleton subscribes and unsubscribes it.
            widget = self.skeleton()
            widget.show()
            self.assertTrue(self.clock.timer.isActive())
            widget.hide()
            self.assertFalse(self.clock.timer.isActive())

    def test_scroll_area_subscribers_repaint_their_viewport(self):
        with patch('adf.fullscreen.motion_enabled', return_value=True):
            area = QScrollArea()
            self.addCleanup(area.deleteLater)
            with patch.object(area.viewport(), 'update') as update:
                self.clock.subscribe(area)
                self.clock.tick()
            self.clock.unsubscribe(area)
            self.assertTrue(update.called)

    def test_grab_shows_placeholder_grey(self):
        widget = self.skeleton()
        widget.show()
        QTest.qWait(50)
        image = widget.grab().toImage()
        base = QColor(SKELETON_BASE).rgb()
        hits = sum(image.pixel(x, y) == base for x in range(0, image.width(), 7) for y in range(0, image.height(), 7))
        self.assertGreater(hits, 100)

    def test_paint_skeleton_sweeps_the_shared_span(self):
        image = QImage(400, 40, QImage.Format.Format_RGB32)
        image.fill(QColor('white'))
        painter = QPainter(image)
        paint_skeleton(painter, image.rect(), 0.0)
        painter.end()
        base = QColor(SKELETON_BASE).rgb()
        self.assertTrue(all(image.pixel(x, 20) == base for x in range(0, 400, 5)))
        painter = QPainter(image)
        paint_skeleton(painter, image.rect(), .5)
        painter.end()
        self.assertNotEqual(image.pixel(200, 20), base)
        self.assertEqual(image.pixel(2, 20), base)
        self.assertEqual(image.pixel(397, 20), base)


if __name__ == '__main__':
    unittest.main()
