"""Opening many PDFs at once: the visible tab first, two reads at a time, no hidden rendering."""
import os
import sys
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from adf import loading, private_files, viewer
from adf.app import MainWindow
from adf.tabs import DocumentHost
from adf.window_manager import WindowManager


class MultiOpenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.patch('adf.fullscreen.motion_enabled', return_value=False)
        self.patch('adf.agent.running', return_value=False)
        self.errors = []
        self.patch_object(MainWindow, 'error', lambda window, error: self.errors.append(str(error)))
        for name in ('offer_update', 'offer_new_version'):
            self.patch_object(MainWindow, name)
        self.callback_errors = []
        self.old_hook = sys.excepthook
        sys.excepthook = lambda kind, error, tb: self.callback_errors.append(error)
        self.temp = tempfile.TemporaryDirectory(prefix='adf-multi-open-')
        self.root = Path(self.temp.name).resolve()
        self.paths = [self.make_pdf(f'doc{n}') for n in range(6)]

        # Every working copy this test makes, so cleanup can be checked
        # without looking at other processes' temporary folders.
        self.working = []
        working = self.working

        class ObservedFile(loading.WorkingPdf):
            def __init__(self):
                super().__init__()
                working.append(Path(self.directory.name))

        self.patch('adf.loading.WorkingPdf', ObservedFile)
        # Slow, overlapping reads so the queue order and concurrency show.
        self.patch('adf.loading.READ_CHUNK', 2048)
        self.patch('adf.loading.READ_CHUNK_DELAY', .003)

        self.events = []
        self.lock = threading.Lock()
        self.reading = 0
        self.most_reading = 0
        real_run = loading._ReadThread.run
        test = self

        def run(thread):
            with test.lock:
                test.reading += 1
                test.most_reading = max(test.most_reading, test.reading)
            try:
                real_run(thread)
            finally:
                with test.lock:
                    test.reading -= 1

        self.patch_object(loading._ReadThread, 'run', run)
        real_start = loading.PdfLoader._start_read

        def start_read(loader):
            self.events.append(('read', loader.parent()))
            return real_start(loader)

        self.patch_object(loading.PdfLoader, '_start_read', start_read)
        real_raster = viewer.page_raster

        def raster(page, *args, **kwargs):
            tab = next((tab for tab in self.manager.all_tabs() if tab.document.doc is page.parent), None)
            self.events.append(('raster', tab, page.number, tab is not None and tab is self.host.current_tab()))
            return real_raster(page, *args, **kwargs)

        self.patch_object(viewer, 'page_raster', raster)

        self.manager = WindowManager(smoke=True)
        self.manager.settings.remove('tabs/mode')
        self.host = self.manager.new_host()
        self.home = self.manager.new_tab(self.host)
        self.host.resize(900, 700)
        self.host.show()
        self.app.processEvents()

    def tearDown(self):
        with patch.object(MainWindow, 'maybe_save', return_value=True), \
                patch.object(DocumentHost, 'ask_dirty_tabs', return_value='each'):
            for host in list(self.manager.hosts):
                for tab in host.tabs():
                    if tab.loading is not None:
                        tab.cancel_loading()
                    for timer in tab.findChildren(QTimer):
                        timer.stop()
                host.close()
        self.app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        for thread in list(loading._threads):
            thread.wait(5000)
        loading._release_finished_threads()
        self.manager.settings.remove('tabs/mode')
        self.manager.deleteLater()
        sys.excepthook = self.old_hook
        self.temp.cleanup()
        self.assertEqual([folder for folder in self.working if folder.exists()], [])
        self.assertEqual(self.errors, [])
        self.assertEqual(self.callback_errors, [])

    def patch(self, target, *args, **kwargs):
        patcher = patch(target, *args, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def patch_object(self, owner, name, *args, **kwargs):
        patcher = patch.object(owner, name, *args, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_pdf(self, name, pages=12, **encryption):
        path = self.root/f'{name}.pdf'
        with pymupdf.open() as doc:
            for i in range(pages):
                page = doc.new_page(width=360, height=480)
                for line in range(20):
                    page.insert_text((20, 20+line*20), f'{name} page {i+1} line {line}', fontsize=8)
            doc.save(path, **encryption)
        return str(path)

    def wait_loaded(self, tabs, timeout=15.0):
        deadline = time.monotonic()+timeout
        while any(tab.loading is not None for tab in tabs):
            self.assertLess(time.monotonic(), deadline, 'opening did not finish')
            QTest.qWait(5)
        self.app.processEvents()

    def wait_for(self, condition, timeout=5.0):
        deadline = time.monotonic()+timeout
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(5)
        return bool(condition())

    def rasters(self, tab=None):
        return [event for event in self.events if event[0] == 'raster' and (tab is None or event[1] is tab)]

    def close_all(self, tabs):
        with patch.object(MainWindow, 'maybe_save', return_value=True):
            for tab in tabs:
                self.manager.close_tab(tab)
        self.app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_current_tab_reads_and_renders_first_and_hidden_tabs_never_render(self):
        self.patch('adf.private_files.PDF_MEMORY_FILE_BYTES', 1)
        tabs = self.manager.open_paths(self.paths, origin=self.home)
        self.assertEqual(len(tabs), 6)
        current = self.host.current_tab()
        self.assertIs(current, tabs[-1])
        self.assertTrue(all(tab.loading is not None for tab in tabs), 'every tab shows at once')
        self.wait_loaded(tabs)
        QTest.qWait(150)

        reads = [event[1] for event in self.events if event[0] == 'read']
        self.assertEqual(len(reads), 6)
        self.assertIs(reads[0], current, 'the visible tab reads first')
        self.assertEqual(self.most_reading, 2, 'at most two files are read at a time')
        self.assertTrue(all(tab.document._working_pdf is not None for tab in tabs))
        self.assertTrue(all(tab.document._stream is None for tab in tabs))

        rasters = self.rasters()
        self.assertTrue(rasters, 'the current tab shows its pages')
        self.assertEqual({event[1] for event in rasters}, {current}, 'hidden tabs render nothing')
        self.assertEqual(rasters[0][2], 0)
        first = self.events.index(rasters[0])
        self.assertLess(first, max(self.events.index(('read', tab)) for tab in tabs),
                        'the first page shows before every read has even started')

        # A hidden tab renders once it is selected, and only then.
        other = tabs[0]
        self.assertEqual(self.rasters(other), [])
        self.host.set_current(other)
        self.assertTrue(self.wait_for(lambda: self.rasters(other)))
        self.assertEqual(self.rasters(other)[0][2], 0)
        self.assertTrue(all(event[3] for event in self.rasters()), 'only the visible tab renders')

        self.close_all(tabs)
        self.assertEqual(len(self.working), 6)
        self.assertEqual([folder for folder in self.working if folder.exists()], [])

    def test_memory_budget_sends_later_files_to_working_copies(self):
        size = max(Path(path).stat().st_size for path in self.paths)
        self.assertLess(size*2.5, min(Path(path).stat().st_size for path in self.paths)*3)
        # Documents other tests left for the garbage collector still hold their share.
        earlier = set(private_files._reservations)
        self.patch('adf.private_files.PDF_MEMORY_TOTAL_BYTES', sum(r.size for r in earlier)+int(size*2.5))
        tabs = self.manager.open_paths(self.paths[:4], origin=self.home)
        self.wait_loaded(tabs)
        in_memory = [tab for tab in tabs if tab.document._stream is not None]
        working = [tab for tab in tabs if tab.document._working_pdf is not None]
        self.assertEqual((len(in_memory), len(working)), (2, 2))
        self.assertIn(self.host.current_tab(), in_memory, 'the visible tab read first, inside the budget')
        self.assertEqual(sorted(r.size for r in set(private_files._reservations)-earlier),
                         sorted(Path(tab.document.path).stat().st_size for tab in in_memory))
        # Closing an in-memory document returns its share of the budget.
        self.close_all([in_memory[0]])
        (again,) = self.manager.open_paths([self.paths[4]])
        self.wait_loaded([again])
        self.assertIsNotNone(again.document._stream)
        self.assertIsNone(again.document._working_pdf)

    def test_a_working_copy_tab_saves_over_its_source(self):
        self.patch('adf.private_files.PDF_MEMORY_FILE_BYTES', 1)
        (tab,) = self.manager.open_paths(self.paths[:1], origin=self.home)
        self.wait_loaded([tab])
        working = tab.document._working_pdf.path
        self.assertTrue(tab.edit(lambda: tab.document.rotate([0], 90)))
        with patch.object(pymupdf.Document, 'tobytes', side_effect=AssertionError('save copied the PDF to RAM')):
            self.assertTrue(tab.save())
        self.assertFalse(tab.document.dirty)
        self.assertTrue(working.is_file(), 'the open document keeps reading its working copy')
        with pymupdf.open(self.paths[0]) as saved:
            self.assertEqual(saved[0].rotation, 90)
            self.assertEqual(saved.page_count, 12)
        self.assertEqual(tab.document.doc[1].get_text().split()[:3], ['doc0', 'page', '2'])
        self.assertEqual(list(self.root.glob('.adf-*')), [])

    def test_password_retry_reuses_the_working_copy(self):
        self.patch('adf.private_files.PDF_MEMORY_FILE_BYTES', 1)
        locked = self.make_pdf('locked', encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw='owner', user_pw='reader')
        answers = iter([('wrong', True), ('reader', True)])
        prompts = []

        def ask(*args, **kwargs):
            prompts.append(args[1:3])
            return next(answers)

        self.patch('adf.app.QInputDialog.getText', side_effect=ask)
        reads = []
        real_read = loading._read_pdf
        self.patch('adf.loading._read_pdf', side_effect=lambda *args: reads.append(args[0]) or real_read(*args))
        (tab,) = self.manager.open_paths([locked], origin=self.home)
        self.wait_loaded([tab])
        self.assertEqual(len(prompts), 2)
        self.assertEqual(reads, [locked])
        self.assertEqual(len(self.working), 1)
        self.assertEqual(Path(tab.document._working_pdf.directory.name), self.working[0])
        self.assertEqual(tab.document.page_count, 12)

    def test_canceling_and_closing_remove_every_working_copy(self):
        self.patch('adf.private_files.PDF_MEMORY_FILE_BYTES', 1)
        self.patch('adf.loading.READ_CHUNK_DELAY', .01)
        tabs = self.manager.open_paths(self.paths, origin=self.home)
        current = self.host.current_tab()
        # Cancel the visible tab mid-read and one that has not started reading.
        self.assertTrue(self.wait_for(lambda: self.working and self.reading))
        waiting = next(tab for tab in tabs if ('read', tab) not in self.events)
        current.cancel_loading()
        waiting.cancel_loading()
        rest = [tab for tab in tabs if tab not in (current, waiting)]
        self.wait_loaded(rest)
        self.assertTrue(all(tab.document._working_pdf is not None for tab in rest))
        self.assertNotIn(('read', waiting), self.events)
        self.assertEqual(len(self.working), len(rest)+1)
        self.assertEqual({folder for folder in self.working if folder.exists()},
                         {Path(tab.document._working_pdf.directory.name) for tab in rest})
        self.close_all(rest)
        self.assertEqual([folder for folder in self.working if folder.exists()], [])


if __name__ == '__main__':
    unittest.main()
