"""In-process loading: a thread reads bytes, MuPDF opens them on the GUI thread."""
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from xdf import loading
from xdf.document import PasswordRequired, PdfDocument
from xdf.loading import LoadCanceled, PdfLoader, read_pdf_bytes

CHANGED = '파일을 읽는 동안 PDF가 변경되었습니다. 다시 열어 주세요.'


def wait_for(condition, timeout=5000):
    deadline = time.monotonic()+timeout/1000
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(5)
    return bool(condition())


class LoaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adf-loader-test-')
        self.folder = Path(self.temp.name)
        self.source = self.folder/'input.pdf'
        with pymupdf.open() as doc:
            for i in range(3):
                page = doc.new_page(width=420+i*10, height=595)
                page.insert_text((30, 40), f'Loader page {i+1}')
            doc.save(self.source)
        self.protected = self.folder/'protected.pdf'
        with pymupdf.open(self.source) as doc:
            doc.save(self.protected, encryption=pymupdf.PDF_ENCRYPT_AES_256,
                     owner_pw='owner', user_pw='reader', permissions=pymupdf.PDF_PERM_PRINT)
        # Three 4 MB slices and a remainder; read_pdf_bytes does not parse.
        self.large = self.folder/'large.bin'
        self.large.write_bytes(os.urandom(3*loading.READ_CHUNK+12345))

    def tearDown(self):
        for thread in list(loading._threads):
            thread.wait(5000)
        loading._release_finished_threads()
        self.temp.cleanup()

    def run_loader(self, loader, timeout=5000):
        events = dict(finished=[], failed=[], password=[], progress=[])
        loader.finished.connect(events['finished'].append)
        loader.failed.connect(events['failed'].append)
        loader.passwordNeeded.connect(events['password'].append)
        loader.progress.connect(events['progress'].append)
        loader.start()
        wait_for(lambda: events['finished'] or events['failed'] or events['password'], timeout)
        return events

    def test_bytes_equal_the_source_and_progress_counts_real_bytes(self):
        updates = []
        data = read_pdf_bytes(self.large, updates.append)
        self.assertIsInstance(data, bytearray)
        self.assertEqual(bytes(data), self.large.read_bytes())
        total = self.large.stat().st_size
        self.assertEqual([u['completed'] for u in updates],
                         [0, loading.READ_CHUNK, 2*loading.READ_CHUNK, 3*loading.READ_CHUNK, total])
        self.assertTrue(all(u['stage'] == '파일 읽기' and u['total'] == total for u in updates))
        self.assertEqual(bytes(read_pdf_bytes(self.source)), self.source.read_bytes())
        # The buffer is released: it can still be resized by its owner.
        data.append(0)

    def test_a_file_changed_during_the_read_is_refused(self):
        real = os.fstat
        calls = []

        def fstat(fd):
            result = real(fd)
            calls.append(fd)
            if len(calls) == 2:
                values = list(result)
                return os.stat_result(values[:8]+[values[8]+5]+values[9:],
                                      dict(st_mtime_ns=result.st_mtime_ns+5_000_000_000))
            return result

        with patch('xdf.loading.os.fstat', side_effect=fstat):
            with self.assertRaises(OSError) as raised:
                read_pdf_bytes(self.source)
        self.assertEqual(str(raised.exception), CHANGED)
        self.assertEqual(len(calls), 2)

    def test_canceled_read_raises(self):
        with self.assertRaises(LoadCanceled):
            read_pdf_bytes(self.large, canceled=lambda: True)

    def test_loader_opens_on_the_gui_thread(self):
        opened = []
        real = PdfDocument.open_bytes

        def open_bytes(document, data, path, password=None):
            opened.append(threading.current_thread() is threading.main_thread())
            return real(document, data, path, password)

        loader = PdfLoader(self.source)
        self.assertEqual(loader.path, str(self.source))
        with patch.object(PdfDocument, 'open_bytes', open_bytes):
            events = self.run_loader(loader)
        self.assertEqual(events['failed'], [])
        self.assertEqual(opened, [True])
        document = events['finished'][0]
        try:
            self.assertEqual(document.page_count, 3)
            self.assertEqual(document.path, str(self.source.resolve()))
            self.assertFalse(document.dirty)
            self.assertEqual([u['stage'] for u in events['progress']][-1], 'PDF 구조 확인')
            self.assertIn('파일 읽기', [u['stage'] for u in events['progress']])
        finally:
            document.close()
        self.assertFalse(loader.active)

    def test_cancel_during_a_slow_read_finishes_with_none(self):
        loader = PdfLoader(self.large)
        events = dict(finished=[], failed=[])
        loader.finished.connect(events['finished'].append)
        loader.failed.connect(events['failed'].append)
        with patch('xdf.loading.READ_CHUNK_DELAY', .05):
            loader.start()
            self.assertTrue(loader.active)
            wait_for(lambda: loader._thread.isRunning(), 2000)
            QTest.qWait(20)
            loader.cancel()
            thread = loader._thread
            self.assertTrue(thread.wait(5000))
            QTest.qWait(50)
        self.assertEqual(events, dict(finished=[None], failed=[]))
        self.assertFalse(loader.active)
        loader.cancel()
        self.assertEqual(events['finished'], [None])

    def test_a_done_queued_before_cancel_is_ignored(self):
        loader = PdfLoader(self.source)
        events = dict(finished=[], failed=[])
        loader.finished.connect(events['finished'].append)
        loader.failed.connect(events['failed'].append)
        paths, observe_files = self.observed_working_files()
        with patch('xdf.private_files.PDF_MEMORY_FILE_BYTES', 1), observe_files:
            loader.start()
            # The queued result owns the working copy until its event is delivered.
            self.assertTrue(loader._thread.wait(5000))
            self.assertTrue(paths[0].is_file())
            loader.cancel()
            self.assertTrue(wait_for(lambda: not paths[0].parent.exists()))
        self.assertEqual(events, dict(finished=[None], failed=[]))

    def test_password_retry_reuses_the_bytes(self):
        loader = PdfLoader(self.protected)
        with patch('xdf.loading.read_pdf_bytes', wraps=read_pdf_bytes) as reads:
            events = self.run_loader(loader)
            self.assertEqual(events['password'], [False])
            self.assertEqual(events['finished'], [])
            self.assertTrue(loader.active)
            loader.retry('wrong')
            wait_for(lambda: len(events['password']) == 2, 3000)
            self.assertEqual(events['password'], [False, True])
            loader.retry('reader')
            wait_for(lambda: events['finished'], 3000)
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(events['failed'], [])
        document = events['finished'][0]
        try:
            self.assertEqual(document.page_count, 3)
            self.assertFalse(document.editable)
            self.assertFalse(document.permissions & pymupdf.PDF_PERM_COPY)
        finally:
            document.close()

    def test_cancel_while_asking_for_a_password(self):
        loader = PdfLoader(self.protected)
        events = self.run_loader(loader)
        self.assertEqual(events['password'], [False])
        loader.cancel()
        loader.retry('reader')
        QTest.qWait(30)
        self.assertEqual(events['finished'], [None])

    def test_unreadable_files_fail(self):
        broken = self.folder/'broken.pdf'
        broken.write_bytes(b'not a pdf at all')
        events = self.run_loader(PdfLoader(broken))
        self.assertEqual(events['finished'], [])
        self.assertEqual(len(events['failed']), 1)
        events = self.run_loader(PdfLoader(self.folder/'missing.pdf'))
        self.assertIsInstance(events['failed'][0], OSError)

    def test_open_bytes_is_zero_copy_and_sizes_stay_lazy(self):
        data = bytearray(self.source.read_bytes())
        document = PdfDocument()
        document.open_bytes(data, self.source)
        self.assertIs(document._stream, data)
        self.assertEqual(document._page_sizes, {})
        # MuPDF reads the buffer in place, so it is locked against resizing.
        with self.assertRaises(BufferError):
            data.append(0)
        self.assertEqual(document.page_size(0), (420, 595))
        document.rotate([0], 90)
        self.assertEqual(document.page_size(0), (595, 420))
        self.assertTrue(document.can_undo)
        document.undo()
        self.assertEqual(document.page_size(0), (420, 595))
        document.close()
        self.assertIsNone(document._stream)
        data.append(0)

    def test_open_bytes_reports_the_path_for_a_password(self):
        document = PdfDocument()
        with self.assertRaises(PasswordRequired) as raised:
            document.open_bytes(bytearray(self.protected.read_bytes()), self.protected)
        self.assertEqual(raised.exception.path, str(self.protected))
        self.assertFalse(raised.exception.incorrect)
        self.assertIsNone(document.doc)
        document.open_bytes(bytearray(self.protected.read_bytes()), self.protected, 'reader')
        self.assertFalse(document.editable)
        document.close()

    def test_large_encrypted_document_reuses_and_removes_its_working_file(self):
        with patch('xdf.private_files.PDF_MEMORY_FILE_BYTES', 1):
            loader = PdfLoader(self.protected)
            events = self.run_loader(loader)
            self.assertEqual(events['password'], [False])
            working = loader._data[0].path
            self.assertTrue(working.is_file())
            loader.retry('owner')
            wait_for(lambda: bool(events['finished']), 3000)
        document = events['finished'][0]
        try:
            self.assertTrue(document.editable)
            self.assertIsNone(document._stream)
            self.assertEqual(document._working_pdf.path, working)
            document.rotate([0], 90)
            self.assertTrue(document.undo())
            self.assertFalse(working.exists())
            restored = document._working_pdf.path
            self.assertTrue(restored.is_file())
            self.assertEqual(document.doc[0].rotation, 0)
        finally:
            document.close()
        self.assertFalse(restored.exists())

    def test_reads_queue_at_most_two_threads_at_a_time(self):
        release = threading.Event()
        readers = [PdfLoader(self.source) for _ in range(6)]
        documents = []
        failures = []
        for reader in readers:
            reader.finished.connect(lambda item: documents.append(item) if item is not None else None)
            reader.failed.connect(failures.append)

        def read(*args, **kwargs):
            release.wait(5)
            return read_pdf_bytes(*args, **kwargs)

        with patch('xdf.loading.read_pdf_bytes', side_effect=read):
            try:
                for reader in readers:
                    reader.start()
                self.assertEqual(sum(reader._thread is not None for reader in readers), 2)
                self.assertTrue(all(reader.active for reader in readers))
                readers[-1].cancel()
                release.set()
                wait_for(lambda: len(documents) == 5 or bool(failures), 5000)
                self.assertEqual(failures, [])
                self.assertIsNone(readers[-1]._thread)
            finally:
                release.set()
                for reader in readers:
                    reader.cancel()
                for document in documents:
                    document.close()

    def test_cancelled_spill_removes_partial_working_file(self):
        real_read = loading._read_pdf
        for stop_at in (loading.READ_CHUNK, self.large.stat().st_size):
            with self.subTest(cancel_after_bytes=stop_at):
                paths, observe_files = self.observed_working_files()
                written, resume = threading.Event(), threading.Event()

                def read(path, progress, canceled, expected_size, output):
                    def checkpoint(update):
                        progress(update)
                        if update['completed'] == stop_at:
                            written.set()
                            if not resume.wait(5):
                                raise TimeoutError('Reader was not released after cancellation')
                    return real_read(path, checkpoint, canceled, expected_size, output)

                finished = []
                loader = PdfLoader(self.large)
                loader.finished.connect(finished.append)
                with (patch('xdf.private_files.PDF_MEMORY_FILE_BYTES', 1), observe_files,
                      patch('xdf.loading._read_pdf', read)):
                    loader.start()
                    try:
                        # The standalone loader starts immediately. Wait on its read
                        # thread so GUI events cannot delay the check past the pause.
                        self.assertTrue(written.wait(5))
                        self.assertTrue(paths[0].is_file())
                    finally:
                        loader.cancel()
                        resume.set()
                        self.assertTrue(loader._thread.wait(5000))
                self.assertEqual(finished, [None])
                self.assertFalse(paths[0].parent.exists())

    def observed_working_files(self):
        paths = []

        class ObservedFile(loading.WorkingPdf):
            def __init__(self):
                super().__init__()
                paths.append(self.path)

        return paths, patch('xdf.loading.WorkingPdf', ObservedFile)

    def test_a_broken_large_file_fails_without_naming_or_keeping_its_working_copy(self):
        broken = self.folder/'broken.pdf'
        broken.write_bytes(b'%PDF-1.7\n' + bytes(range(256))*20)
        paths, observed = self.observed_working_files()
        with patch('xdf.private_files.PDF_MEMORY_FILE_BYTES', 1), observed:
            events = self.run_loader(PdfLoader(broken))
        self.assertEqual(len(paths), 1)
        (error,) = events['failed']
        self.assertNotIn(paths[0].parent.name, str(error))
        self.assertIn('broken.pdf', str(error))
        # Removed at once, although the error object is still referenced.
        self.assertFalse(paths[0].parent.exists())

    def test_a_failed_open_returns_its_memory_budget_at_once(self):
        import gc
        import weakref
        broken = self.folder/'broken.pdf'
        broken.write_bytes(b'not a pdf at all')
        held = []
        real_reserve = loading.reserve_pdf_bytes

        def reserve(size):
            reservation = real_reserve(size)
            held.append(weakref.ref(reservation))
            return reservation

        gc.disable()
        try:
            with patch('xdf.loading.reserve_pdf_bytes', side_effect=reserve):
                events = self.run_loader(PdfLoader(broken))
            self.assertEqual(len(events['failed']), 1)
            # The error keeps its traceback for the log, but not the buffer.
            self.assertIsNotNone(events['failed'][0].__traceback__)
            self.assertIsNone(held[0]())
        finally:
            gc.enable()

    def test_canceling_a_password_prompt_removes_the_working_copy_at_once(self):
        paths, observed = self.observed_working_files()
        with patch('xdf.private_files.PDF_MEMORY_FILE_BYTES', 1), observed:
            loader = PdfLoader(self.protected)
            events = self.run_loader(loader)
            self.assertEqual(events['password'], [False])
            self.assertTrue(paths[0].is_file())
            loader.cancel()
        self.assertEqual(events['finished'], [None])
        self.assertFalse(paths[0].parent.exists())

    def test_queue_starts_the_visible_tabs_read_first(self):
        from PySide6.QtWidgets import QWidget
        release = threading.Event()
        hidden = QWidget()
        shown = QWidget()
        shown.show()
        for owner in (hidden, shown):
            owner.manager = object()  # tabs of a window manager start on the next turn
        order = []
        real_start = PdfLoader._start_read

        def start_read(loader):
            order.append(loader.parent())
            return real_start(loader)

        def read(*args, **kwargs):
            release.wait(5)
            return read_pdf_bytes(*args, **kwargs)

        loaders = [PdfLoader(self.source, hidden) for _ in range(3)] + [PdfLoader(self.source, shown)]
        documents = []
        for loader in loaders:
            loader.finished.connect(lambda item: documents.append(item) if item is not None else None)
        try:
            with (patch('xdf.loading.read_pdf_bytes', side_effect=read),
                  patch.object(PdfLoader, '_start_read', start_read)):
                for loader in loaders:
                    loader.start()
                self.assertEqual(order, [], 'reads wait for the next turn so every tab is queued')
                self.assertTrue(wait_for(lambda: len(order) == 2, 2000))
                QTest.qWait(30)
                self.assertEqual(order, [shown, hidden], 'the visible tab reads first, two at a time')
                release.set()
                self.assertTrue(wait_for(lambda: len(documents) == 4, 5000))
            self.assertEqual(order[2:], [hidden, hidden])
        finally:
            release.set()
            for loader in loaders:
                loader.cancel()
            for document in documents:
                document.close()
            shown.close()


    def test_window_password_retry_reads_the_file_once(self):
        from xdf.app import MainWindow
        window = MainWindow(smoke=True)
        answers = iter([('wrong', True), ('reader', True)])
        prompts = []

        def ask(*args, **kwargs):
            prompts.append(args[1:3])
            return next(answers)

        try:
            with patch('xdf.loading.read_pdf_bytes', wraps=read_pdf_bytes) as reads,                     patch('xdf.app.QInputDialog.getText', side_effect=ask), patch.object(window, 'error') as error:
                self.assertTrue(window.open_path(self.protected))
                error.assert_not_called()
            self.assertEqual(reads.call_count, 1)
            self.assertEqual(prompts, [('암호로 보호된 PDF', '문서 열람 암호')]*2)
            self.assertEqual(window.document.page_count, 3)
            self.assertFalse(window.document.editable)
            self.assertIsNone(window.loading)
            self.assertIsNone(window.loading_dialog)
            self.assertEqual(window.stack.currentIndex(), 1)
            # Declining the prompt cancels the open and keeps the open document.
            opened = window.document
            with patch('xdf.app.QInputDialog.getText', return_value=('', False)),                     patch.object(window, 'maybe_save', return_value=True):
                self.assertFalse(window.open_path(self.protected))
            self.assertIs(window.document, opened)
            self.assertEqual(window.notice.currentMessage(), '문서 열기를 취소했습니다')
            self.assertEqual(window.stack.currentIndex(), 1)
        finally:
            with patch.object(window, 'maybe_save', return_value=True):
                window.close()
            window.deleteLater()
            self.app.processEvents()

    def test_window_shows_the_skeleton_while_reading_and_stays_responsive(self):
        from xdf.app import MainWindow
        window = MainWindow(smoke=True)
        window.show()
        pages = []
        window.loadingStarted.connect(pages.append)
        ticks = []
        try:
            with patch.object(loading, 'READ_CHUNK_DELAY', .02), patch.object(loading, 'READ_CHUNK', 256):
                self.assertTrue(window.open_path_async(self.source))
                self.assertEqual(pages, [window.loading_page])
                self.assertIs(window.stack.currentWidget(), window.loading_page)
                self.assertIs(window.loading_dialog, window.loading_page)
                self.assertFalse(window.actions['save'].isEnabled())
                self.assertFalse(window.open_path_async(self.source))
                timer = QTimer(window)
                timer.timeout.connect(lambda: ticks.append(1))
                timer.start(5)
                self.assertTrue(wait_for(lambda: window.loading is None, 10000))
                timer.stop()
            self.assertGreater(len(ticks), 3)
            self.assertEqual(window.document.page_count, 3)
            self.assertEqual(window.stack.currentIndex(), 1)
            self.assertFalse(window.loading_page.isVisible())
        finally:
            with patch.object(window, 'maybe_save', return_value=True):
                window.close()
            window.deleteLater()
            self.app.processEvents()

    def test_window_close_cancels_a_running_load(self):
        from xdf.app import MainWindow
        window = MainWindow(smoke=True)
        window.show()
        with patch.object(loading, 'READ_CHUNK_DELAY', .05), patch.object(loading, 'READ_CHUNK', 256):
            self.assertTrue(window.open_path_async(self.source))
            self.assertTrue(window.close())
        self.assertIsNone(window.loading)
        self.assertEqual(window.document.page_count, 0)
        window.deleteLater()
        self.app.processEvents()

if __name__ == '__main__':
    unittest.main()
