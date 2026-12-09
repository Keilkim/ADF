"""Several documents at once: tabs in a DocumentHost, coordinated by a WindowManager."""
import hashlib
import os
import sys
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import QEvent, QMimeData, QObject, QPoint, QPointF, QSettings, Qt, QTimer, QUrl, Signal, qInstallMessageHandler
from PySide6.QtGui import QColor, QDrag, QDragEnterEvent, QDragMoveEvent, QDropEvent, QHelpEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QMessageBox, QRadioButton, QToolTip

from xdf.app import ADFApplication, MainWindow
from xdf.tabs import DocumentHost, TabSpinner
from xdf.updates import Package
from xdf.window_manager import ALREADY_OPEN, WindowManager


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
        self.closed = 0

    def start(self):
        self.started += 1

    def check_if_stale(self):
        pass

    def shutdown(self):
        self.closed += 1


def click(text, record=None):
    """Replace QMessageBox.exec: note the prompt, then press the button labelled `text`."""
    def exec_(box):
        if record is not None:
            record.append((box.text(), sorted(button.text() for button in box.buttons())))
        for button in box.buttons():
            if button.text() == text:
                button.click()
                return 0
        raise AssertionError(f'no button {text!r} in {[b.text() for b in box.buttons()]}')
    return exec_


def choosing(text, record):
    """Replace the drop menu: note its entries, then pick the one labelled `text` (None: none)."""
    class Menu(QMenu):
        def exec(self, *args):
            record.append([action.text() for action in self.actions()])
            return next((action for action in self.actions() if action.text() == text), None)
    return patch('xdf.app.QMenu', Menu)


class TabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls.app.setStyle('Fusion')
        from xdf.theme import STYLE
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        for target, value in [('xdf.fullscreen.motion_enabled', False), ('xdf.agent.running', False)]:
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.errors = []
        patcher = patch.object(MainWindow, 'error', lambda window, error: self.errors.append(str(error)))
        patcher.start()
        self.addCleanup(patcher.stop)
        # Update prompts are dialogs; these tests look at who owns them, not at them.
        for name in ('offer_update', 'offer_new_version'):
            patcher = patch.object(MainWindow, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.callback_errors = []
        self.old_hook = sys.excepthook
        sys.excepthook = lambda kind, error, tb: self.callback_errors.append(error)
        self.temp = tempfile.TemporaryDirectory(prefix='adf-tabs-')
        self.root = Path(self.temp.name).resolve()
        self.paths = {}
        for name, pages in [('alpha', 2), ('bravo', 3), ('charlie', 4), ('delta', 5)]:
            path = self.root/f'{name}.pdf'
            with pymupdf.open() as doc:
                for i in range(pages):
                    doc.new_page(width=360, height=480).insert_text((40, 60), f'{name} page {i+1}')
                doc.save(path)
            self.paths[name] = str(path)
        self.manager = WindowManager(smoke=True)
        self.manager.settings.remove('tabs/mode')
        self.host = self.manager.new_host()
        self.home = self.manager.new_tab(self.host)
        self.host.show()
        self.app.processEvents()

    def tearDown(self):
        with patch.object(MainWindow, 'maybe_save', return_value=True), \
                patch.object(DocumentHost, 'ask_dirty_tabs', return_value='each'):
            for host in list(self.manager.hosts):
                for tab in host.tabs():
                    tab.fullscreen.exit()
                    if tab.loading is not None:
                        tab.cancel_loading()
                    for timer in tab.findChildren(QTimer):
                        timer.stop()
                host.close()
        self.app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.manager.settings.remove('tabs/mode')
        self.manager.deleteLater()
        sys.excepthook = self.old_hook
        self.temp.cleanup()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.callback_errors, [])

    # Helpers.
    def wait_loaded(self, tabs, timeout=8.0):
        deadline = time.monotonic() + timeout
        while any(tab.loading is not None for tab in tabs):
            self.assertLess(time.monotonic(), deadline, 'opening did not finish')
            self.app.processEvents()
            # Let the Python read threads run between event turns, as app.exec() does.
            time.sleep(0.01)
        self.app.processEvents()

    def open(self, *names, **options):
        tabs = self.manager.open_paths([self.paths[name] for name in names], **options)
        self.wait_loaded(tabs)
        return tabs

    def slow_reads(self, chunk=2048, delay=0.01):
        for target, value in [('xdf.loading.READ_CHUNK', chunk), ('xdf.loading.READ_CHUNK_DELAY', delay)]:
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def big_pdf(self, name, pages=40):
        path = self.root/f'{name}.pdf'
        with pymupdf.open() as doc:
            for i in range(pages):
                page = doc.new_page(width=360, height=480)
                for line in range(30):
                    page.insert_text((20, 20+line*15), f'{name} page {i+1} line {line} ' * 3, fontsize=8)
            doc.save(path)
        return str(path)

    def labels(self, host=None):
        host = host or self.host
        return [host.bar.tabText(i) for i in range(host.bar.count())]

    # Acceptance.
    def test_three_paths_become_three_tabs_with_independent_undo(self):
        self.assertFalse(self.host.strip.isVisible(), 'a lone home tab needs no tab strip')
        tabs = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        self.assertIs(tabs[0], self.home, 'the blank home tab is reused')
        self.assertEqual(self.host.tabs(), tabs)
        self.assertEqual([tab.document.page_count for tab in tabs], [2, 3, 4])
        self.assertEqual(len({id(tab.document) for tab in tabs}), 3)
        self.assertEqual(self.labels(), ['alpha.pdf', 'bravo.pdf', 'charlie.pdf'])
        self.assertTrue(self.host.strip.isVisible())
        self.assertIs(self.host.current_tab(), tabs[2])
        self.assertIs(self.host.stack.currentWidget(), tabs[2])
        self.assertTrue(tabs[1].edit(lambda: tabs[1].document.rotate([0], 90)))
        self.assertTrue(tabs[1].document.can_undo)
        self.assertFalse(tabs[0].document.can_undo or tabs[2].document.can_undo)
        self.assertEqual(self.host.bar.tabText(1), '● bravo.pdf')
        self.assertEqual(self.host.bar.tabTextColor(1), QColor('#d93025'))
        self.assertEqual(self.host.bar.tabToolTip(1), str(Path(self.paths['bravo']).resolve()))
        tabs[0].undo()
        self.assertTrue(tabs[1].document.can_undo)
        self.assertEqual(tabs[1].document.doc[0].rotation, 90)
        tabs[1].undo()
        self.assertEqual(tabs[1].document.doc[0].rotation, 0)
        self.assertEqual(self.host.bar.tabText(1), 'bravo.pdf')
        self.assertFalse(self.host.bar.tabTextColor(1).isValid())
        self.host.set_current(tabs[0])
        self.assertEqual(self.host.windowTitle(), tabs[0].windowTitle())

    def test_opening_an_open_path_again_activates_its_tab(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        self.assertIs(self.host.current_tab(), second)
        again = self.manager.open_paths([self.paths['alpha']])
        self.assertEqual(again, [first])
        self.assertEqual(len(self.host.tabs()), 2)
        self.assertIs(self.host.current_tab(), first)
        self.assertEqual(first.notice.currentMessage(), ALREADY_OPEN)
        if sys.platform == 'win32':
            self.host.set_current(second)
            other_case = self.manager.open_paths([self.paths['alpha'].upper()])
            self.assertEqual(other_case, [first])
            self.assertEqual(len(self.host.tabs()), 2)
            self.assertIs(self.host.current_tab(), first)

    def test_shortcuts_reach_only_the_visible_tab(self):
        messages = []
        previous = qInstallMessageHandler(lambda kind, context, text: messages.append(text))
        try:
            first, second = self.open('alpha', 'bravo', origin=self.home)
            self.host.activateWindow()
            QTest.qWaitForWindowActive(self.host)
            self.host.set_current(first)
            QTest.keyClick(first.view.viewport(), Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
            self.assertFalse(first.searchbar.isHidden())
            self.assertTrue(second.searchbar.isHidden())
            first.close_search()
            saved = []
            with patch.object(first.document, 'save', lambda path: saved.append('first')), \
                    patch.object(second.document, 'save', lambda path: saved.append('second')):
                self.host.set_current(second)
                QTest.keyClick(second.view.viewport(), Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
                self.host.set_current(first)
                QTest.keyClick(first.view.viewport(), Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(saved, ['second', 'first'])
            self.assertTrue(second.searchbar.isHidden())
        finally:
            qInstallMessageHandler(previous)
        self.assertFalse([text for text in messages if 'mbiguous' in text], messages)

    def test_tab_keys(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        self.host.activateWindow()
        QTest.qWaitForWindowActive(self.host)
        ctrl = Qt.KeyboardModifier.ControlModifier
        QTest.keyClick(second.view.viewport(), Qt.Key.Key_PageUp, ctrl)
        self.assertIs(self.host.current_tab(), first)
        QTest.keyClick(first.view.viewport(), Qt.Key.Key_Tab, ctrl)
        self.assertIs(self.host.current_tab(), second)
        QTest.keyClick(second.view.viewport(), Qt.Key.Key_PageDown, ctrl)
        self.assertIs(self.host.current_tab(), first, 'the next tab wraps around')
        QTest.keyClick(first.view.viewport(), Qt.Key.Key_T, ctrl)
        self.assertEqual(len(self.host.tabs()), 3)
        blank = self.host.current_tab()
        self.assertFalse(blank.document.page_count)
        self.assertEqual(self.host.bar.tabText(2), '새 탭')
        self.assertEqual(blank.actions['close'].text(), '탭 닫기')
        QTest.keyClick(blank, Qt.Key.Key_F4, ctrl)
        self.assertEqual(self.host.tabs(), [first, second])
        self.host.set_current(second)
        QTest.keyClick(second.view.viewport(), Qt.Key.Key_W, ctrl)
        self.assertEqual(self.host.tabs(), [first])
        QTest.keyClick(first.view.viewport(), Qt.Key.Key_T, ctrl | Qt.KeyboardModifier.ShiftModifier)
        self.wait_loaded(self.host.tabs())
        self.assertEqual(len(self.host.tabs()), 2)
        self.assertEqual(self.host.current_tab().document.path, self.paths['bravo'])
        menus = [action.text() for action in first.menuBar().actions()]
        self.assertIn('창', menus)

    def test_tab_strip_mouse_and_context_menu(self):
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        bar = self.host.bar
        self.assertTrue(bar.isMovable() and bar.tabsClosable() and bar.documentMode())
        self.assertEqual(bar.elideMode(), Qt.TextElideMode.ElideMiddle)
        QTest.mouseClick(bar, Qt.MouseButton.MiddleButton, pos=bar.tabRect(2).center())
        self.assertEqual(self.host.tabs(), [first, second])
        empty = QPoint(bar.tabRect(1).right() + 40, bar.height() // 2)
        bar.resize(bar.tabRect(1).right() + 120, bar.height())
        with patch('xdf.app.QFileDialog.getOpenFileNames', return_value=([self.paths['delta']], '')):
            QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, pos=empty)
        self.wait_loaded(self.host.tabs())
        self.assertEqual([tab.document.page_count for tab in self.host.tabs()], [2, 3, 5])
        menu = bar.context_menu(0)
        texts = [action.text() for action in menu.actions() if not action.isSeparator()]
        self.assertEqual(texts, ['탭 닫기', '다른 탭 닫기', '오른쪽 탭 닫기', '새 창으로 분리', '경로 복사'])
        next(action for action in menu.actions() if action.text() == '경로 복사').trigger()
        self.assertEqual(QApplication.clipboard().text(), str(Path(self.paths['alpha'])))
        next(action for action in menu.actions() if action.text() == '오른쪽 탭 닫기').trigger()
        self.assertEqual(self.host.tabs(), [first])
        menu.deleteLater()

    def test_close_button_has_an_inset_glyph_and_no_tooltip_after_reordering(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        bar = self.host.bar
        close = bar.tabButton(0, bar.close_side)
        self.assertEqual(close.accessibleName(), '탭 닫기')
        self.assertEqual(close.toolTip(), '')
        center = close.geometry().center().x()
        self.assertGreaterEqual(min(center - bar.tabRect(0).left(), bar.tabRect(0).right() - center), 15)
        QTest.mouseMove(bar, bar.tabRect(0).center())

        def glyph_center_y(button):
            image = button.grab().toImage()
            rows = [y for y in range(image.height()) for x in range(image.width() // 4, 3 * image.width() // 4)
                    if (color := image.pixelColor(x, y)).alpha() > 127 and color.value() < 190]
            top = button.mapTo(self.host.strip, QPoint()).y()
            return top + (min(rows) + max(rows) + 1) / (2 * image.devicePixelRatio())

        self.assertAlmostEqual(glyph_center_y(close), glyph_center_y(self.host.new_button), delta=1)
        QTest.mouseMove(self.host.new_button)
        normal = close.grab().toImage()
        label_pos = bar.tabRect(0).center()
        QTest.mouseMove(bar, label_pos)
        QApplication.sendEvent(bar, QHelpEvent(QEvent.Type.ToolTip, label_pos, bar.mapToGlobal(label_pos)))
        self.assertEqual(QToolTip.text(), self.paths['alpha'])
        QTest.mouseMove(close)
        hovered = close.grab().toImage()
        self.assertNotEqual(normal, hovered)
        self.assertEqual(normal.pixelColor(4, 5), hovered.pixelColor(4, 5))
        pos = close.rect().center()
        QApplication.sendEvent(close, QHelpEvent(QEvent.Type.ToolTip, pos, close.mapToGlobal(pos)))
        deadline = time.monotonic() + 1
        while QToolTip.isVisible():
            self.assertLess(time.monotonic(), deadline, 'the tab tooltip should close over the button')
            QTest.qWait(20)
        self.assertEqual(bar.tabToolTip(0), self.paths['alpha'])
        bar.moveTab(0, 1)
        QTest.mouseClick(close, Qt.MouseButton.LeftButton)
        self.assertEqual(self.host.tabs(), [second])

    def test_floating_stamp_library_follows_its_tab(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        self.host.set_current(first)
        first.show_stamps()
        dock = first.stamp_dock
        self.assertTrue(dock.isVisible())
        self.host.set_current(second)
        self.assertFalse(dock.isVisible(), 'a docked library goes with its tab')
        self.host.set_current(first)
        self.assertTrue(dock.isVisible())
        dock.setFloating(True)
        dock.show()
        self.app.processEvents()
        self.host.set_current(second)
        self.assertFalse(dock.isVisible())
        self.host.set_current(first)
        self.assertTrue(dock.isVisible())
        dock.setFloating(False)

    def test_closing_a_tab_cancels_its_pending_view_update(self):
        first, second = self.open('alpha', 'bravo')
        first.view_unsettled = True
        self.host.set_current(first)
        self.assertTrue(self.manager.close_tab(first))
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.assertIs(self.host.current_tab(), second)

    def test_ctrl_w_on_a_dirty_tab_keeps_it_when_canceled(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        second.edit(lambda: second.document.rotate([0], 90))
        self.host.activateWindow()
        QTest.qWaitForWindowActive(self.host)
        with patch.object(QMessageBox, 'exec', click('취소')):
            QTest.keyClick(second.view.viewport(), Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.host.tabs(), [first, second])
        self.assertTrue(second.document.dirty)
        with patch.object(QMessageBox, 'exec', click('저장하지 않음')):
            QTest.keyClick(second.view.viewport(), Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.host.tabs(), [first])
        self.assertEqual(self.manager.closed_paths[-1], self.paths['bravo'])

    def test_closing_a_window_stops_at_the_first_refusal(self):
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        second.edit(lambda: second.document.rotate([0], 90))
        prompts = []
        with patch.object(QMessageBox, 'exec', click('취소', prompts)):
            self.assertFalse(self.host.close())
        self.assertEqual(len(prompts), 1, 'one dirty tab asks with its own prompt')
        self.assertEqual(self.host.tabs(), [second, third])
        self.assertIs(self.host.current_tab(), second)
        self.assertTrue(self.host.isVisible())
        self.assertIn(self.host, self.manager.hosts)

    def test_closing_a_window_with_several_documents_asks_tab_or_all(self):
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        self.host.set_current(second)
        prompts = []
        # The window frame's close (X, Alt+F4) asks; 취소 keeps everything.
        frame = Mock()
        frame.spontaneous.return_value = True
        with patch.object(QMessageBox, 'exec', click('취소', prompts)):
            self.host.closeEvent(frame)
        frame.ignore.assert_called()
        frame.accept.assert_not_called()
        self.assertEqual(prompts, [('이 창에 문서 3개가 열려 있습니다.',
                                    sorted(['이 탭만 닫기', '모든 탭 닫기 (3개)', '취소']))])
        self.assertEqual(self.host.tabs(), [first, second, third])
        # 이 탭만 닫기 keeps the window on the next tab.
        with patch.object(QMessageBox, 'exec', click('이 탭만 닫기', prompts)):
            second.actions['close_window'].trigger()
        self.app.processEvents()
        self.assertEqual(self.host.tabs(), [first, third])
        self.assertTrue(self.host.isVisible())
        self.assertIn(self.host, self.manager.hosts)
        self.assertIn(self.host.current_tab(), (first, third))
        # 모든 탭 닫기 closes the window with its tabs.
        with patch.object(QMessageBox, 'exec', click('모든 탭 닫기 (2개)', prompts)):
            self.assertTrue(self.host.request_close())
        self.assertNotIn(self.host, self.manager.hosts)
        self.assertFalse(self.host.isVisible())
        self.assertEqual(len(prompts), 3)

    def test_closing_a_window_with_one_document_or_from_xdf_never_asks(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        other = self.manager.detach_to_new_window(second)
        self.app.processEvents()
        frame = Mock()
        frame.spontaneous.return_value = True
        with patch.object(QMessageBox, 'exec', side_effect=AssertionError('no prompt')):
            other.closeEvent(frame)
            frame.accept.assert_called()
            # XDF's own closes (updates, emptied windows) are not spontaneous.
            self.open('charlie', target=self.host)
            self.assertTrue(self.host.close())
        self.assertNotIn(self.host, self.manager.hosts)

    def test_another_xdf_closing_for_an_update_never_asks(self):
        from xdf import updates
        self.open('alpha', 'bravo', origin=self.home)
        mark = self.root/'update-closing'
        frame = Mock()
        frame.spontaneous.return_value = True
        with patch('xdf.updates.update_closing_mark', return_value=mark),                 patch('xdf.updates._windows_api', return_value=(None, None, Mock(), None, None)):
            self.assertFalse(updates.closing_for_update())
            # close_windows marks before it posts WM_CLOSE to the other XDF.
            updates.close_windows({1: [1]})
            self.assertTrue(updates.closing_for_update())
            with patch.object(QMessageBox, 'exec', side_effect=AssertionError('no prompt')):
                self.host.closeEvent(frame)
        frame.accept.assert_called()
        self.assertNotIn(self.host, self.manager.hosts)
        old = time.time() - updates.UPDATE_CLOSING_AGE - 5
        os.utime(mark, (old, old))
        with patch('xdf.updates.update_closing_mark', return_value=mark):
            self.assertFalse(updates.closing_for_update())

    def test_two_dirty_tabs_share_one_prompt(self):
        tabs = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        for tab in tabs[:2]:
            tab.edit(lambda tab=tab: tab.document.rotate([0], 90))
        before = {name: hashlib.sha256(Path(path).read_bytes()).digest() for name, path in self.paths.items()}
        prompts = []
        with patch.object(QMessageBox, 'exec', click('취소', prompts)):
            self.assertFalse(self.host.close())
        self.assertEqual(prompts, [('저장하지 않은 문서가 2개 있습니다.',
                                    sorted(['모두 저장', '하나씩 확인', '저장하지 않고 닫기', '취소']))])
        self.assertEqual(self.host.tabs(), tabs)
        with patch.object(QMessageBox, 'exec', click('저장하지 않고 닫기', prompts)):
            self.assertTrue(self.host.close())
        self.assertEqual(len(prompts), 2)
        self.assertNotIn(self.host, self.manager.hosts)
        self.assertFalse(self.host.isVisible())
        after = {name: hashlib.sha256(Path(path).read_bytes()).digest() for name, path in self.paths.items()}
        self.assertEqual(before, after)

    def test_last_tab_rules(self):
        (tab,) = self.open('alpha', origin=self.home)
        self.assertTrue(self.manager.close_tab(tab))
        self.assertEqual(self.host.tabs(), [tab], 'the last tab of the last window stays as the home tab')
        self.assertFalse(tab.document.page_count)
        self.assertIs(tab.stack.currentWidget(), tab.empty_workspace)
        self.assertFalse(self.host.strip.isVisible())
        self.assertTrue(self.host.isVisible())
        self.assertEqual(self.manager.closed_paths, [self.paths['alpha']])
        other = self.manager.new_host()
        other_tab = self.manager.new_tab(other)
        other.show()
        self.manager.open_paths([self.paths['bravo']], origin=other_tab)
        self.wait_loaded([other_tab])
        self.assertEqual(other_tab.document.page_count, 3)
        self.assertTrue(self.manager.close_tab(other_tab))
        self.assertNotIn(other, self.manager.hosts)
        self.assertFalse(other.isVisible())
        self.assertEqual(self.manager.hosts, [self.host])

    def test_two_tabs_load_at_once_while_another_stays_interactive(self):
        (ready,) = self.open('alpha', origin=self.home)
        slow = [self.big_pdf('slow-one'), self.big_pdf('slow-two')]
        self.slow_reads()
        tabs = self.manager.open_paths(slow)
        self.assertEqual(len(tabs), 2)
        self.assertTrue(all(tab.loading is not None for tab in tabs))
        for tab in tabs:
            self.assertIsInstance(self.host.bar.tabButton(self.host.bar.index_of(tab), self.host.bar.spinner_side),
                                  TabSpinner)
        self.host.set_current(ready)
        fired = []
        QTimer.singleShot(0, lambda: fired.append(True))
        QTest.qWait(30)
        self.assertEqual(fired, [True])
        self.assertTrue(ready.actions['rotate'].isEnabled())
        self.assertTrue(ready.edit(lambda: ready.document.rotate([0], 90)))
        self.assertTrue(any(tab.loading is not None for tab in tabs), 'the reads should still run')
        self.wait_loaded(tabs)
        self.assertEqual([tab.document.page_count for tab in tabs], [40, 40])
        for tab in tabs:
            self.assertIsNone(self.host.bar.tabButton(self.host.bar.index_of(tab), self.host.bar.spinner_side))
        self.assertEqual(ready.document.doc[0].rotation, 90)

    def test_canceling_a_load_in_a_fresh_tab_removes_it(self):
        (ready,) = self.open('alpha', origin=self.home)
        slow = self.big_pdf('slow')
        self.slow_reads()
        (tab,) = self.manager.open_paths([slow])
        self.assertEqual(len(self.host.tabs()), 2)
        self.assertIs(self.host.current_tab(), tab)
        tab.loading_page.reject()
        QTest.qWait(20)
        self.assertEqual(self.host.tabs(), [ready])
        self.assertIsNone(self.manager.find_tab(slow))
        # The home tab of a window stays when its own load is canceled.
        self.manager.close_tab(ready)
        (home,) = self.manager.open_paths([slow], origin=ready)
        self.assertIs(home, ready)
        home.cancel_loading()
        QTest.qWait(20)
        self.assertEqual(self.host.tabs(), [ready])
        self.assertIs(ready.stack.currentWidget(), ready.empty_workspace)

    def test_drop_rules(self):
        (first,) = self.open('alpha', origin=self.home)
        # The tab strip: dropped PDFs open as tabs where they land.
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(self.paths['bravo']), QUrl.fromLocalFile(self.paths['charlie'])])
        bar = self.host.bar
        left = bar.tabRect(0).topLeft() + QPoint(4, 4)
        event = QDropEvent(left.toPointF(), Qt.DropAction.CopyAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        bar.dropEvent(event)
        self.wait_loaded(self.host.tabs())
        self.assertEqual(self.labels(), ['bravo.pdf', 'charlie.pdf', 'alpha.pdf'])
        self.assertFalse(mime.hasFormat('application/x-xdf-tab'))
        # The thumbnails still insert pages.
        first.thumbnails.filesInserted.emit([self.paths['delta']], 0)
        self.assertEqual(first.document.page_count, 2+5)
        self.assertEqual(len(self.host.tabs()), 3)
        # The page view of an open document asks first.
        menus = []
        fourth = self.big_pdf('echo', pages=2)
        self.host.set_current(first)
        with choosing('새 탭으로 열기', menus):
            first.view.filesDropped.emit([fourth])
        self.wait_loaded(self.host.tabs())
        self.assertEqual(menus, [['새 탭으로 열기', '현재 문서에 페이지로 추가']])
        self.assertEqual(len(self.host.tabs()), 4)
        self.assertEqual(self.host.current_tab().document.path, fourth)
        self.assertEqual(first.document.page_count, 7)
        self.host.set_current(first)
        fifth = self.big_pdf('foxtrot', pages=1)
        with choosing('현재 문서에 페이지로 추가', menus):
            first.view.filesDropped.emit([fifth])
        self.assertEqual(first.document.page_count, 8)
        self.assertEqual(len(self.host.tabs()), 4)
        # A blank tab opens dropped files as tabs, without asking.
        blank = self.manager.new_tab(self.host)
        with choosing(None, menus):
            blank.view.filesDropped.emit([self.big_pdf('golf', pages=1)])
        self.wait_loaded(self.host.tabs())
        self.assertEqual(blank.document.page_count, 1)
        self.assertEqual(len(self.host.tabs()), 5)
        self.assertEqual(len(menus), 2, 'no menu for a blank tab')

    def test_windows_mode_opens_a_window_per_file_and_persists(self):
        (first,) = self.open('alpha', origin=self.home)

        def pick_windows(dialog):
            for radio in dialog.findChildren(QRadioButton):
                if radio.text() == '문서마다 새 창으로 열기':
                    radio.setChecked(True)
            return QDialog.DialogCode.Accepted
        with patch.object(QDialog, 'exec', pick_windows):
            first.view_settings()
        self.assertEqual(self.manager.mode(), 'windows')
        stored = QSettings(str(Path(tempfile.gettempdir())/'adf-smoke-settings.ini'), QSettings.Format.IniFormat)
        self.assertEqual(stored.value('tabs/mode'), 'windows')
        tabs = self.open('bravo', 'charlie', origin=first)
        self.assertEqual(len(self.manager.hosts), 3)
        self.assertEqual(sorted(len(host.tabs()) for host in self.manager.hosts), [1, 1, 1])
        self.assertEqual(len({id(self.manager.host_of(tab)) for tab in tabs + [first]}), 3)
        for host in self.manager.hosts:
            self.assertTrue(host.isVisible())
        menus = []
        with choosing('취소하기', menus):
            first.view.filesDropped.emit([self.paths['delta']])
        self.assertEqual(menus[0][0], '새 창으로 열기')
        # Settings is usable on an empty tab too.
        blank = self.manager.new_tab(self.manager.host_of(first))
        self.assertTrue(blank.actions['settings'].isEnabled())

    def test_fullscreen_tab_fills_the_screen_with_its_window(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        before = self.host.geometry()
        self.assertTrue(self.host.strip.isVisible())
        QTest.keyClick(second.view.viewport(), Qt.Key.Key_F11)
        QTest.qWait(30)
        self.assertTrue(second.fullscreen.active)
        self.assertTrue(self.host.isFullScreen())
        self.assertFalse(self.host.strip.isVisible())
        self.assertFalse(self.host.bar.isEnabled())
        QTest.keyClick(second.view.viewport(), Qt.Key.Key_Escape)
        QTest.qWait(30)
        self.assertFalse(second.fullscreen.active)
        self.assertFalse(self.host.isFullScreen())
        self.assertTrue(self.host.strip.isVisible())
        self.assertTrue(self.host.bar.isEnabled())
        self.assertEqual(self.host.geometry(), before)

    def test_one_update_notifier_handed_over_when_its_tab_closes(self):
        service = FakeService()
        self.addCleanup(service.deleteLater)
        with patch('xdf.agent.ensure') as ensure:
            self.manager.ensure_updates(service)
            self.manager.ensure_updates()
        self.assertEqual(service.started, 1)
        ensure.assert_called_once()
        tabs = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        self.assertEqual(len(tabs), 3)
        self.assertTrue(all(tab.updates is service for tab in tabs))
        self.assertEqual(sum(tab.update_notifier is not None for tab in tabs), 1)
        owner = self.manager.update_owner
        self.assertIs(owner, self.home)
        service.package = Package('9.9.9', 'XDF-Update.exe', '0'*64, 'full')
        service.state = 'ready'
        service.changed.emit()
        self.assertTrue(all(not tab.update_button.isHidden() for tab in tabs))
        # Several tabs no longer stop an update (WP9); a busy other tab does.
        tabs[1].worker = object()
        try:
            with patch.object(QMessageBox, 'information') as information:
                owner.install_update()
        finally:
            tabs[1].worker = None
        information.assert_called_once()
        self.assertEqual(information.call_args.args[2], '진행 중인 작업을 마치거나 취소한 뒤 다시 눌러 주세요.')
        self.assertFalse(owner.installing_update)
        self.assertTrue(self.manager.close_tab(owner))
        rest = self.host.tabs()
        self.assertEqual(len(rest), 2)
        self.assertIn(self.manager.update_owner, rest)
        self.assertEqual(sum(tab.update_notifier is not None for tab in rest), 1)
        self.assertIsNotNone(self.manager.update_owner.update_notifier)
        self.assertEqual(service.closed, 0)
        with patch.object(MainWindow, 'maybe_save', return_value=True):
            self.assertTrue(self.host.close())
        self.assertEqual(service.closed, 1, 'the service stops with the last tab')
        self.assertIsNone(self.manager.updates)

    def test_application_window_is_the_active_tab(self):
        first, second = self.open('alpha', 'bravo', origin=self.home)
        self.host.activateWindow()
        QTest.qWaitForWindowActive(self.host)
        holder = type('Holder', (), {'manager': self.manager, '_window': None})()
        self.assertIs(ADFApplication.window.fget(holder), second)
        self.host.set_current(first)
        self.assertIs(ADFApplication.window.fget(holder), first)
        holder.manager = None
        holder._window = 'standalone'
        self.assertEqual(ADFApplication.window.fget(holder), 'standalone')

    # Moving tabs between windows (WP8). QDrag.exec cannot run offscreen, so
    # the decisions around it and move_tab / detach_to_new_window are tested.
    def second_host(self, *names):
        other = self.manager.new_host()
        home = self.manager.new_tab(other)
        other.show()
        tabs = self.manager.open_paths([self.paths[name] for name in names], origin=home, target=other)
        self.wait_loaded(tabs)
        return other, tabs

    def test_tear_off_and_drop_decisions(self):
        from xdf.tabs import TAB_MIME, drag_outcome, dragged_tab, tab_mime, tear_off_distance, tears_off
        self.assertEqual(tear_off_distance(30, 4), 15 + 24)
        self.assertEqual(tear_off_distance(30, 10), 15 + 30)
        self.assertFalse(tears_off(15 + 39, 30, 4))
        self.assertTrue(tears_off(15 + 40, 30, 4))
        self.assertTrue(tears_off(15 - 40, 30, 4), 'upwards tears off too')
        self.assertFalse(tears_off(28, 30, 4), 'sliding along the bar only reorders')
        first, second = self.open('alpha', 'bravo', origin=self.home)
        mime = tab_mime(second)
        self.assertTrue(mime.hasFormat(TAB_MIME))
        self.assertFalse(mime.hasUrls())
        self.assertFalse(mime.hasText())
        bar = self.host.bar
        self.assertIs(dragged_tab(mime, bar, self.manager), second)
        self.assertIsNone(dragged_tab(mime, None, self.manager), 'a drag from another program has no source')
        self.assertIsNone(dragged_tab(mime, second.view, self.manager), 'only a tab bar drags tabs')
        self.assertIsNone(dragged_tab(tab_mime(second, pid=os.getpid() + 1), bar, self.manager))
        other, (delta,) = self.second_host('delta')
        self.assertIsNone(dragged_tab(mime, other.bar, self.manager), 'the tab must be on the bar it came from')
        files = QMimeData()
        files.setUrls([QUrl.fromLocalFile(self.paths['alpha'])])
        self.assertIsNone(dragged_tab(files, bar, self.manager))
        files.setData(TAB_MIME, mime.data(TAB_MIME))
        self.assertIsNone(dragged_tab(files, bar, self.manager), 'a tab drag never carries files')
        self.assertEqual(drag_outcome(Qt.DropAction.MoveAction, False, None), 'dropped')
        self.assertEqual(drag_outcome(Qt.DropAction.IgnoreAction, True, None), 'restore', 'Esc keeps the tab')
        self.assertEqual(drag_outcome(Qt.DropAction.IgnoreAction, False, other), 'restore')
        self.assertEqual(drag_outcome(Qt.DropAction.IgnoreAction, False, None), 'tear')
        self.assertEqual(drag_outcome(Qt.DropAction.IgnoreAction, False, first.stamp_dock), 'tear')

    def test_move_tab_keeps_the_document_and_works_in_its_new_window(self):
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        other, (delta,) = self.second_host('delta')
        self.host.set_current(second)
        document = second.document
        self.assertTrue(second.edit(lambda: second.document.rotate([0], 90)))
        second.searchbar.show()
        second.search_input.setText('page')
        deadline = time.monotonic() + 5
        while second.search_page < second.document.page_count:
            self.assertLess(time.monotonic(), deadline)
            QTest.qWait(10)
        QTest.qWait(10)
        matches = list(second.search_matches)
        self.assertTrue(matches)
        # After the search (which shows its first match): a page and a zoom of our own.
        second.view.set_zoom(1.37)
        self.app.processEvents()
        second.view.goto(2)
        QTest.qWait(30)
        current, zoom = second.current, second.view.transform().m11()
        self.assertEqual(current, 2)
        self.assertTrue(self.manager.move_tab(second, other, 0))
        self.assertEqual(self.host.tabs(), [first, third])
        self.assertEqual(other.tabs(), [second, delta])
        self.assertIs(other.current_tab(), second)
        self.assertIs(second.window(), other)
        self.assertIs(self.manager.host_of(second), other)
        self.assertIs(second.document, document)
        self.assertTrue(second.document.can_undo)
        self.assertEqual(second.current, current)
        self.assertAlmostEqual(second.view.transform().m11(), zoom)
        self.assertEqual(second.search_matches, matches)
        self.assertEqual(second.search_input.text(), 'page')
        self.assertEqual(other.bar.tabText(0), '● bravo.pdf')
        self.assertEqual(other.windowTitle(), second.windowTitle())
        # The notice still sits above the page navigation.
        second.notice.showMessage('옮긴 탭', 3000)
        self.app.processEvents()
        nav = second.page_nav
        self.assertLess(second.notice.geometry().bottom(), nav.mapTo(second, nav.rect().topLeft()).y())
        # The new window's shortcuts drive the moved tab.
        other.activateWindow()
        QTest.qWaitForWindowActive(other)
        second.close_search()
        QTest.keyClick(second.view.viewport(), Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        self.assertFalse(second.searchbar.isHidden())
        second.close_search()
        QTest.keyClick(second.view.viewport(), Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(second.document.doc[0].rotation, 0)
        self.assertEqual(first.document.page_count, 2)
        # The paragraph editor comes back to the tab, not to either window.
        second.view.set_mode('single')
        second.view.goto(0)
        second.view.fit('page')
        self.app.processEvents()
        second.actions['text'].trigger()
        self.app.processEvents()
        word = next(pymupdf.Rect(w[:4]) for w in second.document.doc[0].get_text('words') if w[4] == 'bravo')
        point = second.view.mapFromScene(second.view.pages[0].mapToScene(
            QPointF(word.x0 + word.width/2, word.y0 + word.height/2)))
        QTest.mouseClick(second.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertIsNotNone(second.view.text_placement)
        self.assertIsNot(second.text_value.parent(), second)
        second.view.clear_text_selection()
        self.assertIs(second.text_value.parent(), second)
        self.assertIs(second.text_value.window(), other)

    def test_move_within_its_own_bar_reorders(self):
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        self.host.bar.setTabVisible(0, False)     # as during its drag
        self.assertTrue(self.manager.move_tab(first, self.host, 3))
        self.assertEqual(self.host.tabs(), [second, third, first])
        self.assertTrue(self.host.bar.isTabVisible(2))
        self.assertIs(self.host.current_tab(), first)
        self.assertTrue(self.manager.move_tab(first, self.host, 0))
        self.assertEqual(self.host.tabs(), [first, second, third])
        self.assertTrue(self.manager.move_tab(third, self.host, 2))
        self.assertEqual(self.host.tabs(), [first, second, third], 'dropped on its own place')

    def test_a_busy_tab_refuses_to_move(self):
        from xdf.window_manager import MOVE_REFUSED
        first, second = self.open('alpha', 'bravo', origin=self.home)
        other, (delta,) = self.second_host('delta')
        second.worker = object()
        try:
            self.assertFalse(self.manager.move_tab(second, other, 0))
            self.assertIsNone(self.manager.detach_to_new_window(second))
        finally:
            second.worker = None
        self.assertEqual(second.notice.currentMessage(), MOVE_REFUSED)
        self.assertEqual(self.host.tabs(), [first, second])
        self.assertEqual(len(self.manager.hosts), 2)
        # A tab in fullscreen stays where it is as well.
        self.host.set_current(second)
        second.actions['fullscreen'].trigger()
        QTest.qWait(30)
        self.assertTrue(second.fullscreen.active)
        self.assertFalse(self.manager.move_tab(second, other, 0))
        self.assertIsNone(self.manager.detach_to_new_window(second))
        second.fullscreen.exit()
        QTest.qWait(30)
        # So does one that is still opening.
        self.slow_reads()
        (slow,) = self.manager.open_paths([self.big_pdf('slow')])
        self.assertIsNotNone(slow.loading)
        self.assertFalse(self.manager.move_tab(slow, other, 0))
        self.assertIs(self.manager.host_of(slow), self.host)
        self.wait_loaded([slow])
        self.assertTrue(self.manager.move_tab(slow, other, 0))
        # Canceling a pending image placement keeps the tab where it is.
        with patch.object(MainWindow, 'resolve_placement', return_value=False):
            self.assertFalse(self.manager.move_tab(second, other, 0))
        self.assertEqual(self.host.tabs(), [first, second])

    def test_an_emptied_window_closes_on_the_next_turn(self):
        (first,) = self.open('alpha', origin=self.home)
        other, (delta,) = self.second_host('delta')
        self.assertTrue(self.manager.move_tab(delta, self.host, 0))
        self.assertEqual(self.host.tabs(), [delta, first])
        self.assertEqual(other.tabs(), [])
        self.assertIn(other, self.manager.hosts, 'never closed while a drag may still run')
        self.assertTrue(other.isVisible())
        QTest.qWait(10)
        self.assertNotIn(other, self.manager.hosts)
        from shiboken6 import isValid
        self.assertTrue(not isValid(other) or not other.isVisible())
        self.assertEqual(self.manager.hosts, [self.host])
        self.assertIs(delta.window(), self.host)

    def test_detach_to_new_window(self):
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        self.host.resize(1200, 820)
        self.app.processEvents()
        screen = self.host.screen().availableGeometry()
        new = self.manager.detach_to_new_window(second, screen.center())
        self.assertIsNotNone(new)
        self.assertIsNot(new, self.host)
        self.assertEqual(new.tabs(), [second])
        self.assertEqual(self.host.tabs(), [first, third])
        self.assertIs(second.window(), new)
        self.assertEqual(new.size(), self.host.size().boundedTo(new.size()))
        self.assertTrue(new.isVisible())
        frame = new.frameGeometry()
        self.assertGreaterEqual(frame.left(), screen.left())
        self.assertGreaterEqual(frame.top(), screen.top())
        self.assertTrue(new.strip.isVisible(), 'a document tab shows its strip')
        self.assertEqual(second.document.page_count, 3)
        self.app.processEvents()
        out = os.environ.get('XDF_DETACH_SHOT')
        if out:
            from PySide6.QtGui import QPainter, QPixmap
            shots = [self.host.grab(), new.grab()]
            canvas = QPixmap(sum(shot.width() for shot in shots) + 20, max(shot.height() for shot in shots))
            canvas.fill(QColor('#80868b'))
            painter = QPainter(canvas)
            painter.drawPixmap(0, 0, shots[0])
            painter.drawPixmap(shots[0].width() + 20, 0, shots[1])
            painter.end()
            canvas.save(out)
        # A window with a single tab is moved instead of split.
        before = len(self.manager.hosts)
        self.assertIs(self.manager.detach_to_new_window(second, screen.topLeft() + QPoint(200, 100)), new)
        self.assertEqual(len(self.manager.hosts), before)
        self.assertEqual(new.tabs(), [second])
        # The context menu splits a tab off, and is off for a lone tab.
        menu = self.host.bar.context_menu(1)
        action = next(action for action in menu.actions() if action.text() == '새 창으로 분리')
        self.assertTrue(action.isEnabled())
        action.trigger()
        menu.deleteLater()
        self.assertEqual(self.host.tabs(), [first])
        self.assertEqual(len(self.manager.hosts), 3)
        self.assertEqual(self.manager.host_of(third).tabs(), [third])
        menu = self.host.bar.context_menu(0)
        self.assertFalse(next(a for a in menu.actions() if a.text() == '새 창으로 분리').isEnabled())
        menu.deleteLater()

    def test_tab_drag_from_the_bar(self):
        from PySide6.QtGui import QDrag
        from xdf.tabs import TAB_MIME
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)
        bar = self.host.bar
        seen = []

        def fake_exec(result):
            def exec_(drag, *args):
                index = bar.index_of(second)
                seen.append((bar.isTabVisible(index), drag.mimeData().hasFormat(TAB_MIME),
                             drag.mimeData().hasUrls(), drag.pixmap().width()))
                return result
            return exec_
        # Esc during the drag: the button is still down, the tab comes back.
        with patch.object(QDrag, 'exec', fake_exec(Qt.DropAction.IgnoreAction)), \
                patch('xdf.tabs.left_button_down', return_value=True):
            bar.drag_tab(second)
        self.assertEqual(seen, [(False, True, False, 320)])
        self.assertEqual(self.host.tabs(), [first, second, third])
        self.assertTrue(bar.isTabVisible(1))
        self.assertIs(self.host.current_tab(), second)
        self.assertEqual(len(self.manager.hosts), 1)
        # Released over an XDF window that did not take it: back as well.
        with patch.object(QDrag, 'exec', fake_exec(Qt.DropAction.IgnoreAction)), \
                patch('xdf.tabs.left_button_down', return_value=False), \
                patch('xdf.tabs.QApplication.topLevelAt', return_value=self.host):
            bar.drag_tab(second)
        self.assertEqual(self.host.tabs(), [first, second, third])
        self.assertTrue(bar.isTabVisible(1))
        # Released over the desktop: a new window.
        with patch.object(QDrag, 'exec', fake_exec(Qt.DropAction.IgnoreAction)), \
                patch('xdf.tabs.left_button_down', return_value=False), \
                patch('xdf.tabs.QApplication.topLevelAt', return_value=None):
            bar.drag_tab(second)
        self.assertEqual(self.host.tabs(), [first, third])
        self.assertEqual(len(self.manager.hosts), 2)
        self.assertEqual(self.manager.host_of(second).tabs(), [second])
        # Pulling a tab far enough below the bar starts the drag; along the bar it only slides.
        started = []
        with patch.object(type(bar), 'drag_tab', lambda bar, tab: started.append(tab)):
            start = bar.tabRect(1).center()
            QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(bar, start + QPoint(4, 2))
            self.assertEqual(started, [])
            QTest.mouseMove(bar, start + QPoint(4, bar.height() + 60))
            QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=start + QPoint(4, bar.height() + 60))
        self.assertEqual(started, [third])

    def test_a_drag_that_empties_its_window_closes_it_after_the_drag(self):
        from PySide6.QtGui import QDrag
        from shiboken6 import isValid
        (first,) = self.open('alpha', origin=self.home)
        other, (delta,) = self.second_host('delta')
        during = []

        def drop_elsewhere(drag, *args):
            # The drop lands on the first window while the platform's drag loop still runs timers.
            self.assertTrue(self.manager.move_tab(delta, self.host, 1))
            QTest.qWait(20)
            during.append((other in self.manager.hosts, isValid(other) and other.isVisible()))
            return Qt.DropAction.MoveAction
        with patch.object(QDrag, 'exec', drop_elsewhere):
            other.bar.drag_tab(delta)
        self.assertEqual(during, [(True, True)])
        self.assertEqual(self.host.tabs(), [first, delta])
        self.assertIn(other, self.manager.hosts)
        QTest.qWait(10)
        self.assertNotIn(other, self.manager.hosts)
        self.assertEqual(self.manager.drags, 0)
        self.assertIs(delta.window(), self.host)

    def test_tab_dropped_on_another_window(self):
        from PySide6.QtGui import QDragMoveEvent
        from xdf.tabs import tab_mime
        first, second = self.open('alpha', 'bravo', origin=self.home)
        other, (charlie, delta) = self.second_host('charlie', 'delta')
        mime = tab_mime(second)
        source = self.host.bar
        target = other.bar
        at = target.tabRect(1).topLeft() + QPoint(4, 4)

        def event(kind, widget_pos):
            if kind is QDropEvent:
                return QDropEvent(widget_pos.toPointF(), Qt.DropAction.MoveAction, mime,
                                  Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            return QDragMoveEvent(widget_pos, Qt.DropAction.MoveAction, mime,
                                  Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        with patch.object(QDropEvent, 'source', return_value=None):
            move = event(QDragMoveEvent, at)
            target.dragMoveEvent(move)
            self.assertFalse(move.isAccepted(), 'no source: not one of our tabs')
            self.assertIsNone(target.drop_index)
        with patch.object(QDropEvent, 'source', return_value=source):
            # The page view and the thumbnails leave a tab to the window.
            for widget in (delta.view, delta.thumbnails):
                move = event(QDragMoveEvent, QPoint(20, 20))
                move.accept()
                widget.dragMoveEvent(move)
                self.assertFalse(move.isAccepted())
            move = event(QDragMoveEvent, at)
            target.dragMoveEvent(move)
            self.assertTrue(move.isAccepted())
            self.assertEqual(target.drop_index, 1)
            self.assertEqual(target.indicator_x(1), target.tabRect(1).left())
            image = target.grab().toImage()
            from xdf.brand import ACCENT
            self.assertEqual(image.pixelColor(target.tabRect(1).left(), target.height()//2).name(), QColor(ACCENT).name())
            drop = event(QDropEvent, at)
            target.dropEvent(drop)
            self.assertTrue(drop.isAccepted())
            self.assertEqual(drop.dropAction(), Qt.DropAction.MoveAction)
            self.assertIsNone(target.drop_index)
        self.assertEqual(other.tabs(), [charlie, second, delta])
        self.assertEqual(self.host.tabs(), [first])
        # Over a window's document, the tab joins that window at the end.
        back = tab_mime(second)
        with patch.object(QDropEvent, 'source', return_value=other.bar):
            enter = QDragMoveEvent(QPoint(30, 30), Qt.DropAction.MoveAction, back,
                                   Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            first.dragMoveEvent(enter)
            self.assertTrue(enter.isAccepted())
            drop = QDropEvent(QPointF(30, 30), Qt.DropAction.MoveAction, back,
                              Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            first.dropEvent(drop)
            self.assertTrue(drop.isAccepted())
        self.assertEqual(self.host.tabs(), [first, second])
    def test_drag_out_over_the_document_and_back_onto_the_original_strip(self):
        first, second, third = self.open('alpha', 'bravo', 'charlie', origin=self.home)

        def drop_at(host, pos):
            # Send native-window events through Qt's child hit testing. The
            # platform loop is the only replacement, and supplies no QObject source.
            def exec_(drag, actions):
                for kind in (QDragEnterEvent, QDragMoveEvent, QDropEvent):
                    event = kind(pos if kind is not QDropEvent else pos.toPointF(), actions, drag.mimeData(),
                                 Qt.MouseButton.LeftButton if kind is not QDropEvent else Qt.MouseButton.NoButton,
                                 Qt.KeyboardModifier.NoModifier)
                    QApplication.sendEvent(host.windowHandle(), event)
                    self.assertTrue(event.isAccepted())
                return event.dropAction()
            return exec_

        self.host.set_current(second)
        self.host.showMaximized()
        self.app.processEvents()
        bar = self.host.bar
        start = bar.tabRect(1).center()
        pos = second.view.viewport().mapTo(self.host, second.view.viewport().rect().center())
        with patch.object(QDrag, 'exec', drop_at(self.host, pos)):
            QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(bar, start + QPoint(0, bar.height() + 60))
            QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=start)
        detached = self.manager.host_of(second)
        self.assertIsNot(detached, self.host)
        self.assertEqual(self.host.tabs(), [first, third])
        pos = bar.mapTo(self.host, bar.tabRect(1).topLeft() + QPoint(3, 8))
        with patch.object(QDrag, 'exec', drop_at(self.host, pos)):
            lone = detached.bar
            start = lone.tabRect(0).center()
            QTest.mousePress(lone, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(lone, QPoint(lone.width() + 40, start.y()))
            QTest.mouseRelease(lone, Qt.MouseButton.LeftButton, pos=start)
        self.assertEqual(self.host.tabs(), [first, second, third])
        self.assertIs(self.host.current_tab(), second)
        QTest.qWait(10)
        self.assertNotIn(detached, self.manager.hosts)

    def test_detached_blank_tab_can_return_from_its_menu(self):
        first, third = self.open('alpha', 'charlie', origin=self.home)
        blank = self.manager.new_tab(self.host, 1)
        detach = self.host.bar.context_menu(1)
        next(action for action in detach.actions() if action.text() == '새 창으로 분리').trigger()
        detached = self.manager.host_of(blank)
        self.assertTrue(detached.strip.isVisible())
        menu = detached.bar.context_menu(0)
        next(action for action in menu.actions() if action.text() == '원래 창으로 복귀').trigger()
        self.assertEqual(self.host.tabs(), [first, blank, third])
        self.assertIsNone(self.manager.return_destination(blank))

    def test_standalone_window_is_unchanged(self):
        window = MainWindow(smoke=True)
        try:
            self.assertIsNone(window.manager)
            self.assertNotIn('new_tab', window.actions)
            self.assertEqual(window.actions['close'].text(), '문서 닫기')
            self.assertNotIn('창', [action.text() for action in window.menuBar().actions()])
            self.assertTrue(window.isWindow())
        finally:
            window.close()
            window.deleteLater()


if __name__ == '__main__':
    unittest.main()
