"""Meaning-based search: passages, the reference tokenizer, ranking and the search bar."""
from importlib.util import find_spec
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
import pymupdf
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from adf import search_worker, semantic_search
from adf.app import MainWindow
from adf.semantic_search import Encoder, available, page_passages, rank
from adf.search_worker import SearchEngine, SearchService

MODEL = available()
RUNTIME = MODEL and find_spec('onnxruntime') is not None and find_spec('sentencepiece') is not None
PARAGRAPHS = ['회의실 예약은 사내 포털에서 신청하고 사용한 뒤에는 정리합니다.',
              '계약을 해지하려면 30일 전에 서면으로 알려야 하며 위약금이 발생할 수 있습니다.',
              '분기별 매출 보고서는 매월 마지막 영업일까지 제출합니다.',
              '신규 직원은 입사 첫 주에 보안 교육을 이수해야 합니다.']


def paragraph_pdf(path, paragraphs=PARAGRAPHS):
    with pymupdf.open() as doc:
        for text in paragraphs:
            doc.new_page(width=420, height=300).insert_textbox(pymupdf.Rect(40, 60, 380, 200), text,
                                                              fontname='korea', fontsize=11)
        doc.save(path)


class KeywordEncoder:
    """A stand-in encoder with one dimension per keyword, so the ranking is predictable."""
    WORDS = ['회의실', '계약', '매출', '보안']

    def __init__(self, folder=None):
        pass

    def encode(self, texts, kind, cancelled=lambda: False, progress=lambda done: None):
        vectors = np.array([[1.0 if word in text else 0.0 for word in self.WORDS] + [0.1] for text in texts], np.float32)
        progress(len(texts))
        return vectors/np.linalg.norm(vectors, axis=1, keepdims=True)


class SlowKeywordEncoder(KeywordEncoder):
    def __init__(self):
        time.sleep(2)


class StubEncoder(KeywordEncoder):
    """Notes each model load in LOG; loads or encodes slowly, or stalls like a stuck ONNX session."""
    LOG = None
    INIT = 0.0
    RELEASE = None    # a file the test creates: the load lasts until it exists
    ENCODE = 0.0
    HANG = None       # 'init' or 'encode'
    HANG_ONCE = None  # a marker file: only the first process stalls

    def __init__(self, folder=None):
        if self.LOG:
            with open(self.LOG, 'a') as log:
                log.write(f'{os.getpid()}\n')
        time.sleep(self.INIT)
        if self.RELEASE:
            # However slow the runner, the load ends only when the test says so.
            deadline = time.monotonic() + 120
            while not Path(self.RELEASE).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        if self.HANG == 'init':
            self.stall()

    def stall(self):
        marker = Path(self.HANG_ONCE)
        if not marker.exists():
            marker.touch()
            time.sleep(3600)

    def encode(self, texts, kind, cancelled=lambda: False, progress=lambda done: None):
        if kind == 'passage':
            time.sleep(self.ENCODE)
            if self.HANG == 'encode':
                self.stall()
        return super().encode(texts, kind, cancelled, progress)


def worker_command(encoder='KeywordEncoder', **settings):
    child = (
        f'import sys; sys.path.insert(0, {str(Path(__file__).resolve().parent)!r}); '
        f'from test_semantic_search import {encoder}; '
        + ''.join(f'{encoder}.{name} = {value!r}; ' for name, value in settings.items()) +
        'from adf import semantic_search; from adf.search_worker import search_worker; '
        f'semantic_search.Encoder = {encoder}; raise SystemExit(search_worker(sys.argv[1]))'
    )
    return [sys.executable, '-c', child]


def wait_until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(20)
    return condition()


def loads(log):
    return len(log.read_text().split()) if log.exists() else 0


class PassageTests(unittest.TestCase):
    def test_empty_index_does_not_load_a_model(self):
        engine = SearchEngine()
        with patch.object(semantic_search, 'Encoder', side_effect=AssertionError('model loaded for an empty document')):
            self.assertTrue(engine.lookup('scan', '계약')['needs_passages'])
            self.assertEqual(engine.append([], final=True), {'matches': []})
            self.assertEqual(engine.lookup('scan', '해약'), {'matches': []})

    def test_a_document_too_large_to_keep_leaves_other_indexes(self):
        engine = SearchEngine()
        passages = lambda count: [(page, (0, 0, 10, 10), f'{page}쪽 계약') for page in range(count)]
        # Five keyword dimensions and the per-passage overhead: room for three passages.
        with patch.object(semantic_search, 'Encoder', KeywordEncoder), \
                patch.object(search_worker, 'INDEX_BYTES', 3 * (5 * 4 + 640)):
            engine.lookup('small', '계약')
            self.assertEqual(len(engine.append(passages(2), final=True)['matches']), 2)
            engine.lookup('large', '계약')
            engine.append(passages(2), final=False)
            self.assertIn('small', engine.indexes, 'Room is made only for an index that fits')
            self.assertEqual(len(engine.append(passages(2), final=True)['matches']), 4)
            self.assertEqual(list(engine.indexes), ['small'])
            self.assertTrue(engine.lookup('large', '계약')['needs_passages'])
            # A document that fits takes the place of the oldest.
            engine.append(passages(2), final=True)
            self.assertEqual(list(engine.indexes), ['large'])
            self.assertLessEqual(engine.index_bytes, search_worker.INDEX_BYTES)

    def test_blocks_become_passages_and_long_blocks_split_after_sentences(self):
        long = ' '.join(f'{index}번째 문장은 긴 문단을 나누는지 확인합니다.' for index in range(40))
        with pymupdf.open() as doc:
            page = doc.new_page(width=600, height=800)
            page.insert_textbox(pymupdf.Rect(40, 40, 560, 120), PARAGRAPHS[0], fontname='korea', fontsize=11)
            page.insert_textbox(pymupdf.Rect(40, 200, 560, 700), long, fontname='korea', fontsize=9)
            page.insert_text((40, 760), 'x')
            texts = [text for _, text in page_passages(page)]
        self.assertEqual(texts[0], PARAGRAPHS[0])
        self.assertGreater(len(texts), 2)
        self.assertTrue(all(len(text) < semantic_search.PASSAGE_CHARACTERS+60 for text in texts))
        self.assertEqual(' '.join(texts[1:]), long)

    def test_pages_without_text_have_no_passages(self):
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.draw_rect((50, 50, 200, 200), fill=(0, 0, 0))
            self.assertEqual(page_passages(page), [])

    def test_rank_orders_by_similarity(self):
        passages = np.eye(3, dtype=np.float32)
        query = np.array([.2, .9, .5], np.float32)
        self.assertEqual(rank(query, passages), [1, 2, 0])
        self.assertEqual(rank(query, passages, limit=1), [1])


@unittest.skipUnless(MODEL, 'Run scripts/prepare-ocr.py for the search model')
class ModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = Encoder()

    def test_tokens_match_the_reference_tokenizer(self):
        # Expected ids come from the model's tokenizer.json read by the tokenizers library.
        fixtures = {
            'query: 계약 해지 조건': [0, 41, 1294, 12, 99414, 8280, 1190, 116551, 2],
            'passage: ＡＢＣ　１２３ 全角 문자와 ㈜, ①, ℃, ㎏ 기호':
                [0, 46692, 12, 47457, 37638, 6, 2476, 12514, 149050, 2020, 15, 2688, 247, 106, 4, 16207, 441, 4, 5279, 7463, 7346, 2],
            'passage: 이모지 😀👍 그리고 줄바꿈\n탭\t공백   여러 개':
                [0, 46692, 12, 1504, 7923, 1190, 21119, 118280, 14238, 29800, 12775, 223343, 6, 243421, 9045, 23527, 37747, 16538, 2],
        }
        for text, ids in fixtures.items():
            with self.subTest(text=text):
                self.assertEqual(self.encoder.tokens(text), ids)
        self.assertEqual(self.encoder.tokens('query: 계약 해지 조건  '), fixtures['query: 계약 해지 조건'])
        self.assertEqual(len(self.encoder.tokens('passage: '+'긴 문장 '*2000)), semantic_search.MAX_TOKENS)

    def test_model_loads_from_a_folder_with_a_korean_name(self):
        # An installation under a Korean Windows user name has such a path.
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)/'사용자 이름'
            folder.mkdir()
            (folder/semantic_search.VOCABULARY_FILE).write_bytes((semantic_search.model_folder()/semantic_search.VOCABULARY_FILE).read_bytes())
            # The ONNX model is large; this checks the tokenizer, which could not open such a path.
            with patch('onnxruntime.InferenceSession', return_value=self.encoder.session):
                encoder = Encoder(folder)
            self.assertEqual(encoder.tokens('query: 계약 해지 조건'), self.encoder.tokens('query: 계약 해지 조건'))

    def test_paraphrases_and_other_languages_find_the_related_passage(self):
        vectors = self.encoder.encode(PARAGRAPHS, 'passage')
        self.assertTrue(np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-5))
        for query, expected in [('계약 해지 조건', 1), ('해약하려면 어떻게 해야 하나요', 1),
                                ('how do I terminate the contract', 1), ('보안 교육은 언제 받나요', 3),
                                ('매출 보고 마감일', 2)]:
            with self.subTest(query=query):
                self.assertEqual(rank(self.encoder.encode([query], 'query')[0], vectors)[0], expected)

    def test_encoding_stops_between_batches_when_cancelled(self):
        with self.assertRaises(InterruptedError):
            self.encoder.encode(PARAGRAPHS*10, 'passage', cancelled=lambda: True)


class SearchBarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='adf-semantic-test-')
        self.root = Path(self.directory.name)
        paragraph_pdf(self.root/'source.pdf')
        self.service = SearchService(command=worker_command())
        patcher = patch('adf.search_worker.search_service', return_value=self.service)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.read_passages = []
        self.window = MainWindow(smoke=True)
        self.window.show()
        self.assertTrue(self.window.open_path(self.root/'source.pdf'))
        self.window.show_search()
        read = self.window.semantic_passages

        def observe_passages():
            self.read_passages.append(self.window.document.revision)
            return read()

        self.window.semantic_passages = observe_passages

    def tearDown(self):
        with patch.object(self.window, 'maybe_save', return_value=True):
            self.window.close()
        self.window.deleteLater()
        self.service.shutdown()
        self.app.processEvents()
        self.directory.cleanup()

    def wait(self, window=None, timeout=10):
        window = window or self.window
        wait_until(lambda: window.semantic_job is None and not window.search_timer.isActive(), timeout)

    def search(self, query, window=None):
        window = window or self.window
        window.search_input.setText(query)
        window.run_semantic_search()
        self.wait(window)
        return [page for page, _ in window.search_matches]

    def use_worker(self, **settings):
        """A stub worker that notes its model loads; returns the log."""
        log = self.root/f'loads-{len(list(self.root.glob("loads-*")))}.txt'
        self.service.command = worker_command('StubEncoder', LOG=str(log), **settings)
        return log

    def limit(self, **limits):
        for name, value in limits.items():
            patcher = patch.object(search_worker, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def record_commands(self):
        commands = []
        message = search_worker._message

        def record(value):
            commands.append(dict(value))
            return message(value)
        patcher = patch.object(search_worker, '_message', record)
        patcher.start()
        self.addCleanup(patcher.stop)
        return commands

    def other_window(self):
        """A second tab-like window with its own copy of the document, sharing the service."""
        paragraph_pdf(self.root/'other.pdf')
        window = MainWindow(smoke=True)
        window.show()
        self.assertTrue(window.open_path(self.root/'other.pdf'))
        window.show_search()
        window.semantic_toggle.setChecked(True)

        def close():
            with patch.object(window, 'maybe_save', return_value=True):
                window.close()
            window.deleteLater()
            self.app.processEvents()
        self.addCleanup(close)
        return window

    def start_loading(self, query='계약'):
        self.window.semantic_toggle.setChecked(True)
        self.window.search_input.setText(query)
        self.window.run_semantic_search()
        self.assertTrue(wait_until(lambda: self.service.loading and self.service.wire == b''),
                        'The model load never started')

    def test_meaning_search_ranks_pages_and_indexes_once_per_revision(self):
        self.window.semantic_toggle.setChecked(True)
        self.assertEqual(self.window.search_input.placeholderText(), '찾고 싶은 내용을 문장으로 입력하세요')
        self.assertEqual(self.search('계약 문의')[0], 1)
        self.assertEqual(self.window.current, 1)
        self.assertEqual(self.window.search_count.text(), f'1 / {len(self.window.search_matches)}')
        self.assertEqual(self.search('보안 점검')[0], 3)
        self.assertEqual(len(self.read_passages), 1, 'Passages are embedded once per document revision')
        self.assertTrue(self.window.edit(lambda: self.window.document.rotate([0], 90)))
        self.assertEqual(self.search('매출 현황')[0], 2)
        self.assertEqual(len(self.read_passages), 2, 'An edit indexes the document again')

    def test_typing_waits_escape_cancels_and_exact_search_still_works(self):
        self.window.semantic_toggle.setChecked(True)
        self.window.search_input.setText('계약')
        self.assertTrue(self.window.semantic_delay.isActive())
        self.assertIsNone(self.window.semantic_job)
        self.window.escape()
        self.assertFalse(self.window.semantic_delay.isActive())
        self.assertTrue(self.window.searchbar.isHidden())
        self.window.show_search()
        self.window.semantic_toggle.setChecked(False)
        self.assertEqual(self.window.search_input.placeholderText(), '문서에서 찾을 텍스트')
        self.window.search_input.setText('위약금')
        self.window.start_search()
        QTest.qWait(200)
        self.wait()
        self.assertEqual([page for page, _ in self.window.search_matches], [1])
        self.assertEqual(self.read_passages, [])

    def test_documents_without_text_explain_the_limit(self):
        with pymupdf.open() as doc:
            doc.new_page().draw_rect((50, 50, 200, 200), fill=(0, 0, 0))
            doc.save(self.root/'scan.pdf')
        self.assertTrue(self.window.open_path(self.root/'scan.pdf'))
        self.window.show_search()
        self.window.semantic_toggle.setChecked(True)
        self.assertEqual(self.search('계약'), [])
        self.assertEqual(self.window.search_count.text(), '찾을 글자가 없습니다')

    def test_closing_the_document_forgets_its_index_and_preserves_shared_model(self):
        self.window.semantic_toggle.setChecked(True)
        self.search('계약')
        self.assertIsNotNone(self.window.semantic_index)
        worker = self.service.process.processId()
        self.assertGreater(worker, 0)
        self.window.close_document()
        self.assertIsNone(self.window.semantic_index)
        self.assertEqual(self.service.process.processId(), worker)

    def test_repeated_cancel_and_close_during_model_initialization(self):
        self.service.command = worker_command('SlowKeywordEncoder')
        self.window.semantic_toggle.setChecked(True)
        self.window.search_input.setText('계약')
        self.window.run_semantic_search()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not (
                self.service.wire == b'' and self.service.active and self.service.active.needs_passages):
            QTest.qWait(20)
        self.assertEqual(self.service.wire, b'')
        self.assertTrue(self.service.active.needs_passages)
        worker = self.service.process.processId()
        for _ in range(6):
            self.window.close_search()
            self.window.run_semantic_search()
        self.assertEqual(self.service.process.processId(), worker)
        self.assertEqual(len(self.service.pending), 1)
        start = time.monotonic()
        self.assertTrue(self.window.close())
        self.assertLess(time.monotonic() - start, 1)
        self.assertFalse(self.service.pending)

    def test_six_cancels_during_a_slow_model_load_load_it_once(self):
        # The load lasts until the test releases it, so every cancel lands on it
        # however slow the runner is; it must never be stopped.
        release = self.root/'release'
        log = self.use_worker(RELEASE=str(release))
        self.start_loading()
        worker = self.service.process.processId()
        for _ in range(6):
            self.window.close_search()
            QTest.qWait(50)
            self.window.show_search()
            self.window.run_semantic_search()
        self.assertTrue(self.service.loading, 'The load ended before the test released it')
        release.touch()
        self.wait(timeout=15)
        self.assertEqual([page for page, _ in self.window.search_matches][:1], [1])
        self.assertEqual(self.service.process.processId(), worker)
        self.assertEqual(loads(log), 1, 'Six cancels in a row load the model once')
        self.assertEqual(self.search('보안 점검')[0], 3)
        self.assertEqual(loads(log), 1)

    def test_a_cancel_waits_for_a_slow_unit_and_keeps_the_model(self):
        # One batch takes far longer than the old five-second grace would allow,
        # scaled down; it is still well within its work limit.
        self.limit(WORK_SECONDS=30.0)
        log = self.use_worker(ENCODE=1.5)
        commands = self.record_commands()
        self.window.semantic_toggle.setChecked(True)
        self.window.search_input.setText('계약')
        self.window.run_semantic_search()
        self.assertTrue(wait_until(lambda: self.service.wire == b'' and any(
            command['op'] == 'append' and command['passages'] for command in commands)), 'Indexing never started')
        worker = self.service.process.processId()
        self.window.close_search()
        self.assertTrue(self.service.active.cancelled)
        # Well past a short grace, the unit is still running and nothing is stopped.
        QTest.qWait(500)
        self.assertEqual(self.service.wire, b'', 'The slow unit was stopped by the cancel')
        self.assertTrue(wait_until(lambda: self.service.active is None and self.service.wire is None, 15),
                        'The cancelled unit never finished')
        self.assertEqual(self.service.process.processId(), worker)
        self.window.show_search()
        self.assertEqual(self.search('보안 점검')[0], 3)
        self.assertEqual(self.service.process.processId(), worker)
        self.assertEqual(loads(log), 1, 'A cancel during a slow unit never reloads the model')

    def test_a_cancelled_unit_that_hangs_meets_the_work_limit(self):
        self.limit(WORK_SECONDS=1.0)
        log = self.use_worker(HANG='encode', HANG_ONCE=str(self.root/'stalled'))
        self.window.semantic_toggle.setChecked(True)
        self.window.search_input.setText('계약')
        self.window.run_semantic_search()
        self.assertTrue(wait_until(lambda: (self.root/'stalled').exists()), 'The worker never stalled')
        worker = self.service.process.processId()
        self.window.close_search()
        self.assertTrue(wait_until(lambda: self.service.process.processId() != worker
                                   and self.service.active is None, 15), 'The hung unit was never stopped')
        self.window.show_search()
        self.assertEqual(self.search('보안 점검')[0], 3)
        self.assertEqual(loads(log), 2)

    def stalled_search_recovers(self, **stall):
        self.limit(LOAD_SECONDS=1.0, WORK_SECONDS=1.0)
        log = self.use_worker(HANG_ONCE=str(self.root/'stalled'), **stall)
        other = self.other_window()
        self.window.semantic_toggle.setChecked(True)
        self.window.search_input.setText('계약')
        self.window.run_semantic_search()
        self.assertTrue(wait_until(lambda: (self.root/'stalled').exists()), 'The worker never stalled')
        worker = self.service.process.processId()
        other.search_input.setText('보안 점검')
        other.run_semantic_search()
        self.assertTrue(self.service.queued(other))
        # Nobody cancels: the watchdog stops the search process alone.
        self.wait(timeout=10)
        self.assertEqual(self.window.search_count.text(), '검색 실패')
        self.assertEqual(self.window.notice.currentMessage(), search_worker.STALLED)
        self.assertEqual(self.window.search_matches, [])
        self.wait(other, timeout=10)
        self.assertEqual([page for page, _ in other.search_matches][0], 3)
        self.assertNotEqual(self.service.process.processId(), worker)
        self.assertEqual(loads(log), 2, 'The restarted process loads the model again')
        # The tab that failed searches again on the new process.
        self.assertEqual(self.search('계약 문의')[0], 1)
        self.assertEqual(loads(log), 2)

    def test_a_stalled_model_load_stops_only_the_search_process(self):
        self.stalled_search_recovers(HANG='init')

    def test_stalled_inference_stops_only_the_search_process(self):
        self.stalled_search_recovers(HANG='encode')

    def test_a_queued_request_is_replaced_by_the_newest_query(self):
        log = self.use_worker(INIT=1.0)
        commands = self.record_commands()
        other = self.other_window()
        self.start_loading()
        for query in ('계약', '계약 해지', '보안 점검'):
            other.search_input.setText(query)
            other.run_semantic_search()
            self.assertTrue(self.service.queued(other))
        self.wait(other, timeout=10)
        self.assertEqual([page for page, _ in other.search_matches][0], 3)
        key = other.semantic_index['key']
        self.assertEqual([command['query'] for command in commands
                          if command['op'] == 'lookup' and command['key'] == key], ['보안 점검'])
        self.assertEqual(loads(log), 1)

    def test_a_new_query_while_indexing_reuses_the_finished_index(self):
        self.use_worker(ENCODE=0.5)
        commands = self.record_commands()
        self.window.semantic_toggle.setChecked(True)
        self.window.search_input.setText('계약')
        self.window.run_semantic_search()
        self.assertTrue(wait_until(lambda: any(command['op'] == 'append' and command['passages']
                                               for command in commands)), 'Indexing never started')
        self.assertEqual(self.search('보안 점검')[0], 3)
        self.assertEqual(len(self.read_passages), 1)
        self.assertEqual(len([command for command in commands if command['op'] == 'append' and command['passages']]), 1,
                         'The document is embedded once')
        self.assertEqual([command['query'] for command in commands if command['op'] == 'lookup'], ['계약', '보안 점검'])


class TabSearchTests(unittest.TestCase):
    """Tabs of one window share the search process; closing one never stops the others or XDF."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from adf.window_manager import WindowManager
        for target, value in [('adf.fullscreen.motion_enabled', False), ('adf.agent.running', False)]:
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.directory = tempfile.TemporaryDirectory(prefix='adf-semantic-tabs-')
        self.root = Path(self.directory.name)
        self.log = self.root/'loads.txt'
        # The model load lasts until the test releases it, however slow the runner.
        self.release = self.root/'release'
        self.service = SearchService(command=worker_command('StubEncoder', LOG=str(self.log),
                                                            RELEASE=str(self.release)))
        patcher = patch('adf.search_worker.search_service', return_value=self.service)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.quitting = []
        self.app.aboutToQuit.connect(self.note_quit)
        self.manager = WindowManager(smoke=True)
        self.manager.settings.remove('tabs/mode')
        self.host = self.manager.new_host()
        self.manager.new_tab(self.host)
        self.host.show()
        paths = []
        for name in ('first', 'second'):
            paragraph_pdf(self.root/f'{name}.pdf')
            paths.append(self.root/f'{name}.pdf')
        self.tabs = self.manager.open_paths(paths)
        self.assertTrue(wait_until(lambda: all(tab.loading is None for tab in self.tabs)))
        self.assertTrue(all(tab.document.page_count == len(PARAGRAPHS) for tab in self.tabs))

    def note_quit(self):
        self.quitting.append(True)

    def tearDown(self):
        from adf.tabs import DocumentHost
        with patch.object(MainWindow, 'maybe_save', return_value=True), \
                patch.object(DocumentHost, 'ask_dirty_tabs', return_value='each'):
            for host in list(self.manager.hosts):
                for tab in host.tabs():
                    for timer in tab.findChildren(QTimer):
                        timer.stop()
                host.close()
        self.service.shutdown()
        self.app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.app.aboutToQuit.disconnect(self.note_quit)
        self.manager.settings.remove('tabs/mode')
        self.manager.deleteLater()
        self.directory.cleanup()

    def test_closing_a_tab_during_a_slow_model_load(self):
        first, second = self.tabs
        self.manager.activate(first)
        first.show_search()
        first.semantic_toggle.setChecked(True)
        first.search_input.setText('계약')
        first.run_semantic_search()
        self.assertTrue(wait_until(lambda: self.service.loading and self.service.wire == b''))
        worker = self.service.process.processId()
        start = time.monotonic()
        self.assertTrue(self.manager.close_tab(first))
        self.assertLess(time.monotonic() - start, 1, 'Closing waits for the model')
        self.assertNotIn(first, self.host.tabs())
        self.assertFalse(self.service.pending)
        self.assertTrue(self.service.active.cancelled)
        self.assertTrue(self.service.loading, 'Closing the tab stopped the model load')
        self.app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        # The other tab still searches, on the same process and the model loaded once.
        second.show_search()
        second.semantic_toggle.setChecked(True)
        second.search_input.setText('보안 점검')
        second.run_semantic_search()
        self.release.touch()
        self.assertTrue(wait_until(lambda: second.semantic_job is None, 15))
        self.assertEqual([page for page, _ in second.search_matches][0], 3)
        self.assertEqual(self.service.process.processId(), worker)
        self.assertEqual(loads(self.log), 1)
        self.assertEqual(self.quitting, [])
        self.assertIn(self.host, self.manager.hosts)
        self.assertTrue(self.host.isVisible())


@unittest.skipUnless(MODEL, 'Run scripts/prepare-ocr.py for the search model')
class BundledModelSearchTests(unittest.TestCase):
    def test_release_check_finds_a_paraphrase_with_the_real_model(self):
        from adf.release_checks import check_semantic_search
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        with tempfile.TemporaryDirectory(prefix='adf-semantic-release-') as directory:
            window = MainWindow(smoke=True)
            try:
                window.show()
                result = check_semantic_search(window, Path(directory), Path(directory)/'smoke.json')
                self.assertTrue(result['semantic_search'])
            finally:
                with patch.object(window, 'maybe_save', return_value=True):
                    window.close()
                if window.semantic_service is not None:
                    window.semantic_service.shutdown()
                window.deleteLater()
                app.processEvents()


@unittest.skipUnless(RUNTIME, 'Run scripts/prepare-ocr.py for the search model and ONNX Runtime')
class RealModelServiceTests(unittest.TestCase):
    def test_the_search_process_ranks_a_paraphrase_and_searches_again_quickly(self):
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        with tempfile.TemporaryDirectory(prefix='adf-semantic-real-') as directory:
            paragraph_pdf(Path(directory)/'source.pdf')
            service = SearchService()
            with patch('adf.search_worker.search_service', return_value=service):
                window = MainWindow(smoke=True)
                try:
                    window.show()
                    self.assertTrue(window.open_path(Path(directory)/'source.pdf'))
                    window.show_search()
                    window.semantic_toggle.setChecked(True)
                    timings = []
                    # The first search starts the process, loads the model and indexes the
                    # document; the second, on the same revision, only embeds its query.
                    for query in ('해약하려면 어떻게 해야 하나요', 'how do I terminate the contract'):
                        window.search_input.setText(query)
                        start = time.monotonic()
                        window.run_semantic_search()
                        self.assertTrue(wait_until(lambda: window.semantic_job is None, 120))
                        timings.append(time.monotonic() - start)
                        diagnostic = (query, window.search_count.text(), window.notice.currentMessage())
                        self.assertTrue(window.search_matches, diagnostic)
                        self.assertEqual(window.search_matches[0][0], 1, diagnostic)
                    first, again = timings
                    self.assertLess(again * 3, first, f'first search {first:.2f}s, same revision again {again:.2f}s')
                finally:
                    with patch.object(window, 'maybe_save', return_value=True):
                        window.close()
                    service.shutdown()
                    window.deleteLater()
                    app.processEvents()


if __name__ == '__main__':
    unittest.main()
