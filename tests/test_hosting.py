"""A document window embedded as a page of another window, as a tab is."""
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import QObject, QProcess, QRect, Qt, QTimer, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow, QStackedWidget

from xdf.app import MainWindow
from xdf.updates import Package


class Host(QMainWindow):
    """A plain outer window that records the fullscreen hooks a tab host offers."""

    def __init__(self):
        super().__init__()
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self.hooks = []

    def enter_tab_fullscreen(self):
        self.hooks.append('enter')

    def exit_tab_fullscreen(self):
        self.hooks.append('exit')


class FakeService(QObject):
    changed = Signal()
    notify = Signal()
    found = Signal()

    def __init__(self):
        super().__init__()
        self.state = 'idle'
        self.package = None
        self.percent = 0
        self.reason = None
        self.platform = 'win32'
        self.owner = False
        self.download_pending = False
        self.started = 0

    def start(self):
        self.started += 1

    def check_if_stale(self):
        pass

    def shutdown(self):
        pass


class HostingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls.app.setStyle('Fusion')
        from xdf.theme import STYLE
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        animation = patch('xdf.fullscreen.motion_enabled', return_value=False)
        animation.start()
        self.addCleanup(animation.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='adf-hosting-')
        self.source = Path(self.temp.name)/'hosted.pdf'
        with pymupdf.open() as doc:
            for i in range(4):
                doc.new_page(width=360, height=480).insert_text((40, 60), f'Hosted page {i+1}')
            doc.save(self.source)
        self.errors = []
        self.callback_errors = []
        self.old_hook = sys.excepthook
        sys.excepthook = lambda kind, error, tb: self.callback_errors.append(error)
        self.host = Host()
        self.tab = MainWindow(smoke=True)
        self.tab.error = lambda error: self.errors.append(str(error))
        self.tab.setWindowFlags(Qt.WindowType.Widget)
        self.host.stack.addWidget(self.tab)
        self.host.setGeometry(QRect(60, 50, 1300, 880))
        self.host.show()
        self.app.processEvents()
        self.tab.open_path(self.source)
        self.app.processEvents()

    def tearDown(self):
        self.tab.fullscreen.exit()
        for timer in self.tab.findChildren(QTimer):
            timer.stop()
        with patch.object(self.tab, 'maybe_save', return_value=True):
            self.tab.close()
        self.host.close()
        self.host.deleteLater()
        self.app.processEvents()
        sys.excepthook = self.old_hook
        self.temp.cleanup()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.callback_errors, [])

    def test_tab_is_embedded(self):
        self.assertIs(self.tab.window(), self.host)
        self.assertFalse(self.tab.isWindow())
        self.assertEqual(self.tab.document.page_count, 4)

    def test_f11_fills_the_screen_with_the_outer_window_and_escape_restores_it(self):
        before = self.host.geometry()
        QTest.keyClick(self.tab.view.viewport(), Qt.Key.Key_F11)
        QTest.qWait(30)
        self.assertTrue(self.tab.fullscreen.active)
        self.assertIs(self.tab.fullscreen.top, self.host)
        self.assertTrue(self.host.isFullScreen())
        self.assertEqual(self.host.hooks, ['enter'])
        QTest.keyClick(self.tab.view.viewport(), Qt.Key.Key_Escape)
        QTest.qWait(30)
        self.assertFalse(self.tab.fullscreen.active)
        self.assertFalse(self.host.isFullScreen())
        self.assertEqual(self.host.geometry(), before)
        self.assertEqual(self.host.hooks, ['enter', 'exit'])
        self.assertIs(self.tab.view.window(), self.host)

    def test_outer_window_leaving_fullscreen_ends_the_reader(self):
        self.tab.actions['fullscreen'].trigger()
        QTest.qWait(30)
        self.assertTrue(self.tab.fullscreen.active)
        self.host.showNormal()
        QTest.qWait(30)
        self.assertFalse(self.tab.fullscreen.active)
        self.assertIsNotNone(self.tab.centralWidget())
        self.assertIn('exit', self.host.hooks)

    def test_notice_sits_above_the_page_navigation(self):
        self.tab.notice.showMessage('알림 위치 확인', 3000)
        self.app.processEvents()
        nav = self.tab.page_nav
        self.assertTrue(nav.isVisible())
        nav_top = nav.mapTo(self.tab, nav.rect().topLeft()).y()
        self.assertLess(self.tab.notice.geometry().bottom(), nav_top)
        self.assertGreater(self.tab.notice.geometry().bottom(), nav_top - 60)

    def test_worker_progress_blocks_only_its_own_window(self):
        with patch.object(QProcess, 'start'):
            self.tab.run_worker(dict(operation='compress', source=str(self.source)), '압축하는 중')
        try:
            self.assertIsNotNone(self.tab.worker)
            self.assertEqual(self.tab.progress.windowModality(), Qt.WindowModality.WindowModal)
            self.assertIs(self.tab.progress.parentWidget(), self.tab)
        finally:
            self.tab.progress.blockSignals(True)
            self.tab.progress.close()
            self.tab.worker.deleteLater()
            self.tab.worker = None
            self.tab.worker_temp.cleanup()
            self.tab.worker_temp = None

    def test_released_tab_no_longer_follows_the_update_service(self):
        service = FakeService()
        self.addCleanup(service.deleteLater)
        calls = []
        for name in ('show_update_state', 'follow_update_download', 'announce_update', 'new_version_found'):
            real = getattr(self.tab, name)
            setattr(self.tab, name, lambda real=real, name=name: (calls.append(name), real()))
        with patch('xdf.agent.running', return_value=False), \
                patch.object(MainWindow, 'offer_new_version'):
            self.tab.start_updates(service, ui=True, start=False)
            self.assertEqual(service.started, 0)
            self.assertIsNotNone(self.tab.update_notifier)
            self.assertIsNotNone(self.tab.app_state_connection)
            service.package = Package('9.9.9', 'XDF-Update.exe', '0'*64, 'full')
            service.state = 'ready'
            service.changed.emit()
            self.assertFalse(self.tab.update_button.isHidden())
            self.assertEqual(self.tab.update_button.text(), '업데이트 설치 · 9.9.9')
            with patch.object(self.tab.update_notifier, 'show'):
                service.notify.emit()
            service.found.emit()
            self.assertEqual(set(calls), {'show_update_state', 'follow_update_download',
                                          'announce_update', 'new_version_found'})
            self.tab.release_updates()
            self.assertIsNone(self.tab.updates)
            self.assertIsNone(self.tab.update_notifier)
            self.assertIsNone(self.tab.update_toast)
            self.assertIsNone(self.tab.app_state_connection)
            self.assertTrue(self.tab.update_button.isHidden())
            calls.clear()
            service.changed.emit()
            service.notify.emit()
            service.found.emit()
            QTest.qWait(10)
            self.assertEqual(calls, [])
            self.assertTrue(self.tab.update_button.isHidden())

    def test_a_tab_without_update_ui_shows_only_its_button(self):
        service = FakeService()
        self.addCleanup(service.deleteLater)
        service.package = Package('9.9.9', 'XDF-Update.exe', '0'*64, 'full')
        service.state = 'available'
        with patch('xdf.agent.running', return_value=False):
            self.tab.start_updates(service, ui=False, start=False)
            # Joining a service that already found a version shows it at once.
            self.assertFalse(self.tab.update_button.isHidden())
            self.assertIsNone(self.tab.update_notifier)
            self.assertIsNone(self.tab.update_toast)
            self.assertIsNone(self.tab.app_state_connection)
            service.notify.emit()
            service.state = 'idle'
            service.changed.emit()
            self.assertTrue(self.tab.update_button.isHidden())
        self.tab.release_updates()


if __name__ == '__main__':
    unittest.main()
