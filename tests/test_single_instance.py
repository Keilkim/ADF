"""One XDF per session: later starts hand their PDFs to the running one."""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch
import uuid

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import QEvent, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from adf import single_instance
from adf.single_instance import (InstanceServer, decode_frame, encode_frame, forwardable, parse_arguments,
                                 valid_request)

ROOT = Path(__file__).resolve().parent.parent
WINDOWS = sys.platform == 'win32'


def unique_key():
    return 'test-' + uuid.uuid4().hex[:12]


def make_pdf(path, pages=1):
    with pymupdf.open() as doc:
        for i in range(pages):
            doc.new_page(width=300, height=400).insert_text((40, 60), f'{Path(path).stem} {i+1}')
        doc.save(path)
    return str(Path(path).resolve())


CLIENT_SCRIPT = textwrap.dedent('''
    import json, os, struct, sys
    sys.path.insert(0, {root!r})
    from adf import single_instance
    mode, arguments = sys.argv[1], json.loads(sys.argv[2])
    if mode == 'send':
        result = single_instance.send_request(*arguments)
    elif mode == 'raw':
        from PySide6.QtNetwork import QLocalSocket
        socket = QLocalSocket()
        socket.connectToServer(arguments[0])
        socket.waitForConnected(1000)
        socket.write(struct.pack('>I', single_instance.MAX_FRAME + 1))
        socket.flush()
        data = b''
        while socket.waitForReadyRead(2000):
            data += bytes(socket.readAll())
            if single_instance.decode_frame(data)[0] is not None:
                break
        result = single_instance.decode_frame(data)[0]
    else:
        from PySide6.QtCore import QSettings
        from unittest.mock import patch
        key, argv, ini = arguments
        with patch('adf.single_instance.allow_foreground') as foreground:
            result = [single_instance.startup(argv, key, QSettings(ini, QSettings.Format.IniFormat)),
                      foreground.call_count, single_instance.is_primary()]
    print(json.dumps(result))
''').format(root=str(ROOT))


def client(mode, *arguments):
    """Run a client in another process, as a later XDF start would, while this one serves."""
    env = dict(os.environ, XDF_NO_SINGLE_INSTANCE='')
    process = subprocess.Popen([sys.executable, '-c', CLIENT_SCRIPT, mode, json.dumps(arguments)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    deadline = time.monotonic() + 30
    while process.poll() is None:
        if time.monotonic() > deadline:
            process.kill()
            raise AssertionError('the client did not finish')
        QTest.qWait(10)
    out, error = process.communicate()
    if process.returncode:
        raise AssertionError(error.decode('utf-8', 'replace'))
    return json.loads(out.decode('utf-8').strip().splitlines()[-1])


class HeldMutex:
    """Another 'primary' holding the session mutex, on a thread of its own."""
    def __init__(self, key):
        self.key = key
        self.ready = threading.Event()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.hold, daemon=True)

    def hold(self):
        ctypes, kernel = single_instance._kernel()
        handle = kernel.CreateMutexW(None, True, single_instance.mutex_name(self.key))
        self.ready.set()
        self.done.wait(30)
        kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)

    def __enter__(self):
        self.thread.start()
        self.ready.wait(5)
        return self

    def __exit__(self, *exc):
        self.release()

    def release(self):
        self.done.set()
        self.thread.join(5)


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adf-instance-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_frames_round_trip_and_wait_for_the_whole_message(self):
        message = {'v': 1, 'files': [r'C:\문서\계약 초안.pdf'], 'help': None, 'update_now': False}
        frame = encode_frame(message)
        self.assertEqual(struct.unpack('>I', frame[:4])[0], len(frame) - 4)
        for cut in (0, 3, 4, len(frame) - 1):
            self.assertEqual(decode_frame(frame[:cut]), (None, frame[:cut]))
        self.assertEqual(decode_frame(frame + b'rest'), (message, b'rest'))

    def test_oversized_or_malformed_frames_are_refused(self):
        with self.assertRaises(ValueError):
            decode_frame(struct.pack('>I', single_instance.MAX_FRAME + 1))
        with self.assertRaises(ValueError):
            encode_frame({'files': ['x' * single_instance.MAX_FRAME]})
        with self.assertRaises(ValueError):
            decode_frame(struct.pack('>I', 2) + b'[]')
        with self.assertRaises(ValueError):
            decode_frame(struct.pack('>I', 3) + b'{x}')

    def test_requests_keep_only_absolute_existing_pdfs(self):
        pdf = make_pdf(self.root/'열린 문서.pdf')
        upper = make_pdf(self.root/'UPPER.PDF')
        text = self.root/'notes.txt'
        text.write_text('x')
        request = valid_request({'v': 1, 'files': [pdf, upper, 'relative.pdf', str(self.root/'missing.pdf'),
                                                   str(text), 42, str(self.root), pdf + '\0'],
                                 'help': 'guide', 'update_now': True, 'sender_pid': 7})
        self.assertEqual(request, {'v': 1, 'files': [pdf, upper], 'help': 'guide', 'update_now': True,
                                   'sender_pid': 7})
        for bad in ({'v': 2, 'files': []}, {'v': 1, 'files': 'a.pdf'}, {'v': 1, 'help': 'secret'},
                    {'v': 1, 'update_now': 'yes'}, {'v': 1, 'files': [pdf] * (single_instance.MAX_FILES + 1)}, []):
            self.assertIsNone(valid_request(bad), bad)

    def test_arguments_become_one_request_with_absolute_paths(self):
        request = parse_arguments(['a.pdf', '--help-section', 'licenses', str(self.root/'b.pdf'), '--update-now'])
        self.assertEqual(request['files'], [os.path.abspath('a.pdf'), str(self.root/'b.pdf')])
        self.assertEqual((request['help'], request['update_now'], request['v']), ('licenses', True, 1))
        self.assertEqual(request['sender_pid'], os.getpid())
        self.assertEqual(parse_arguments(['--help-section=sources'])['help'], 'sources')
        self.assertEqual(parse_arguments([])['files'], [])
        for argv in (['--help-section'], ['--help-section', 'nope'], ['--unknown', 'a.pdf'], ['-x']):
            self.assertIsNone(parse_arguments(argv), argv)

    @unittest.skipUnless(WINDOWS, 'single instance is a Windows feature')
    def test_workers_tools_and_smoke_runs_never_forward(self):
        settings = QSettings(str(self.root/'settings.ini'), QSettings.Format.IniFormat)
        with patch.dict(os.environ, {'XDF_NO_SINGLE_INSTANCE': ''}):
            self.assertTrue(forwardable(['a.pdf'], settings))
            self.assertTrue(forwardable([], settings))
            self.assertTrue(forwardable(['--update-now'], settings))
            for flag in single_instance.LOCAL_FLAGS:
                for argv in ([flag], [flag, 'job.json'], [flag + '=job.json'], ['a.pdf', flag, 'b.pdf']):
                    self.assertFalse(forwardable(argv, settings), argv)
            self.assertFalse(forwardable(['--files-from', 'x'], settings))
            settings.setValue(single_instance.SETTING, False)
            self.assertFalse(forwardable(['a.pdf'], settings), 'the setting turns it off')
            settings.setValue(single_instance.SETTING, True)
        with patch.dict(os.environ, {'XDF_NO_SINGLE_INSTANCE': '1'}):
            self.assertFalse(forwardable(['a.pdf'], settings))
        with patch('adf.single_instance.sys.platform', 'darwin'):
            self.assertFalse(forwardable(['a.pdf'], settings), 'macOS sends FileOpen events instead')

    def test_instance_key_is_short_and_stable(self):
        with patch.dict(os.environ, {'XDF_INSTANCE_KEY': ''}):
            key = single_instance.instance_key()
            self.assertEqual(len(key), 20)
            int(key, 16)
            self.assertEqual(single_instance.instance_key(), key)
            self.assertEqual(single_instance.server_name(), 'XDF-' + key)
            self.assertEqual(single_instance.mutex_name(), 'Local\\XDF-instance-' + key)
        with patch.dict(os.environ, {'XDF_INSTANCE_KEY': 'my test/../key'}):
            self.assertEqual(single_instance.instance_key(), 'mytestkey')


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adf-instance-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = unique_key()
        self.reason = None
        self.server = InstanceServer(single_instance.server_name(self.key), refuse=lambda: self.reason)
        self.addCleanup(self.server.deleteLater)
        self.addCleanup(self.server.close)
        self.assertTrue(self.server.listen())
        self.received = []
        self.server.requested.connect(self.received.append)

    def send(self, request):
        return client('send', single_instance.server_name(self.key), request)

    def test_round_trip_delivers_the_checked_request(self):
        pdf = make_pdf(self.root/'하나.pdf')
        reply = self.send({'v': 1, 'files': [pdf, 'relative.pdf'], 'help': None, 'update_now': False,
                           'sender_pid': 99})
        self.assertEqual(reply, {'ok': True})
        QTest.qWait(20)
        self.assertEqual(self.received, [{'v': 1, 'files': [pdf], 'help': None, 'update_now': False,
                                          'sender_pid': 99}])

    def test_a_closing_xdf_refuses(self):
        self.reason = 'closing'
        self.assertEqual(self.send({'v': 1, 'files': []}), {'ok': False, 'reason': 'closing'})
        QTest.qWait(20)
        self.assertEqual(self.received, [])

    def test_malformed_requests_are_refused(self):
        self.assertEqual(self.send({'v': 9}), {'ok': False, 'reason': 'invalid'})

        self.assertEqual(client('raw', single_instance.server_name(self.key)), {'ok': False, 'reason': 'invalid'})
        QTest.qWait(20)
        self.assertEqual(self.received, [])

    def test_no_server_means_no_reply(self):
        self.assertIsNone(single_instance.send_request(single_instance.server_name(unique_key()), {'v': 1}))

    @unittest.skipUnless(WINDOWS, 'the session mutex is a Windows object')
    def test_forwarder_gives_up_after_the_retry_window_while_the_mutex_is_held(self):
        key = unique_key()
        self.addCleanup(single_instance.release_primary)
        with HeldMutex(key) as holder, patch('adf.single_instance.RETRY_WINDOW', 0.5):
            primary, handle = single_instance.claim_primary(key)
            self.assertFalse(primary)
            started = time.monotonic()
            self.assertFalse(single_instance.forward_if_running(['a.pdf'], key, handle))
            self.assertGreaterEqual(time.monotonic() - started, 0.5)
            self.assertFalse(single_instance.is_primary())
            # The holder quits before it listens: the waiting start takes over.
            holder.release()
            self.assertFalse(single_instance.forward_if_running(['a.pdf'], key, handle))
            self.assertTrue(single_instance.is_primary())

    @unittest.skipUnless(WINDOWS, 'the session mutex is a Windows object')
    def test_startup_forwards_to_a_running_primary(self):
        key = unique_key()
        settings = QSettings(str(self.root/'settings.ini'), QSettings.Format.IniFormat)
        settings.sync()
        server = InstanceServer(single_instance.server_name(key))
        self.addCleanup(server.deleteLater)
        self.addCleanup(server.close)
        self.assertTrue(server.listen())
        received = []
        server.requested.connect(received.append)
        pdf = make_pdf(self.root/'둘.pdf')
        with HeldMutex(key):
            self.assertEqual(client('startup', key, [pdf], str(self.root/'settings.ini')), [True, 1, False])
        QTest.qWait(20)
        self.assertEqual([request['files'] for request in received], [[pdf]])
        self.assertFalse(single_instance.is_primary())
        # Nobody else holds it: this start is the primary and opens its files itself.
        with patch.dict(os.environ, {'XDF_NO_SINGLE_INSTANCE': ''}):
            self.assertFalse(single_instance.startup([pdf], key, settings))
        self.assertTrue(single_instance.is_primary())
        single_instance.release_primary()


class RequestTests(unittest.TestCase):
    """WindowManager.handle_request: forwarded starts open in the primary's windows."""
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from adf.app import MainWindow
        from adf.window_manager import WindowManager
        for target, value in [('adf.fullscreen.motion_enabled', False), ('adf.agent.running', False)]:
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ('offer_update', 'offer_new_version'):
            patcher = patch.object(MainWindow, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='adf-instance-')
        self.root = Path(self.temp.name)
        self.paths = [make_pdf(self.root/f'{name}.pdf', pages) for name, pages in
                      (('alpha', 1), ('bravo', 2), ('charlie', 3), ('delta', 4))]
        self.manager = WindowManager(smoke=True)
        self.manager.settings.remove('tabs/mode')
        self.host = self.manager.new_host()
        self.home = self.manager.new_tab(self.host)
        self.host.show()
        self.app.processEvents()

    def tearDown(self):
        from adf.app import MainWindow
        from adf.tabs import DocumentHost
        with patch.object(MainWindow, 'maybe_save', return_value=True), \
                patch.object(DocumentHost, 'ask_dirty_tabs', return_value='discard'):
            for host in list(self.manager.hosts):
                for tab in host.tabs():
                    tab.installing_update = False
                    if tab.loading is not None:
                        tab.cancel_loading()
                    for timer in tab.findChildren(QTimer):
                        timer.stop()
                host.close()
        self.app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.manager.settings.remove('tabs/mode')
        self.manager.settings.sync()
        self.manager.deleteLater()
        self.temp.cleanup()

    def wait_for(self, condition, timeout=8.0):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, 'timed out')
            QTest.qWait(10)

    def opened(self):
        return sorted(tab.document.path for tab in self.manager.all_tabs() if tab.document.page_count)

    def request(self, files=(), **extra):
        return {'v': 1, 'files': list(files), 'help': None, 'update_now': False, 'sender_pid': 1, **extra}

    def test_requests_arriving_together_open_as_tabs_of_one_window(self):
        for path in self.paths[:3]:
            self.manager.handle_request(self.request([path]))
        QTest.qWait(100)
        self.assertEqual(self.opened(), [], 'requests within 300 ms are gathered first')
        self.wait_for(lambda: len(self.opened()) == 3 and all(t.loading is None for t in self.manager.all_tabs()))
        self.assertEqual(self.opened(), sorted(self.paths[:3]))
        self.assertEqual(self.manager.hosts, [self.host])
        self.assertIs(self.host.tabs()[0], self.home, 'the blank home tab takes the first file')

    def test_windows_mode_opens_forwarded_files_in_new_windows(self):
        (first,) = self.manager.open_paths([self.paths[0]], origin=self.home)
        self.wait_for(lambda: first.loading is None)
        self.manager.set_mode('windows')
        self.manager.handle_request(self.request(self.paths[1:3]))
        self.wait_for(lambda: len(self.opened()) == 3 and all(t.loading is None for t in self.manager.all_tabs()))
        self.assertEqual(len(self.manager.hosts), 3)
        self.assertEqual(sorted(len(host.tabs()) for host in self.manager.hosts), [1, 1, 1])

    def test_reopening_a_detached_pdf_restores_its_window_and_selects_its_tab(self):
        first, second = self.manager.open_paths(self.paths[:2], origin=self.home)
        self.wait_for(lambda: all(t.document.page_count for t in (first, second)))
        detached = self.manager.detach_to_new_window(second)
        blank = self.manager.new_tab(detached)
        detached.showMaximized()
        detached.showMinimized()
        self.manager.activate(first)
        self.app.processEvents()
        self.assertIs(detached.current_tab(), blank)
        self.assertTrue(detached.isMinimized())
        self.assertIs(self.manager.active_host(), self.host)

        server = single_instance.serve(self.manager, single_instance.server_name(unique_key()))
        self.addCleanup(server.close)
        self.assertEqual(client('send', server.name, self.request([self.paths[1]])), {'ok': True})
        self.wait_for(lambda: self.manager.active_host() is detached and not detached.isMinimized())
        self.assertIs(detached.current_tab(), second)
        self.assertTrue(detached.isMaximized())
        self.assertEqual(self.host.tabs(), [first])
        self.assertEqual(detached.tabs(), [second, blank])

    def test_a_request_during_a_dialog_opens_after_it_closes(self):
        box = QMessageBox(QMessageBox.Icon.Information, 'XDF', '잠시만요', parent=self.home)
        box.setWindowModality(Qt.WindowModality.ApplicationModal)
        box.show()
        self.wait_for(lambda: QApplication.activeModalWidget() is box)
        self.manager.handle_request(self.request([self.paths[0]]))
        QTest.qWait(800)
        self.assertEqual(self.opened(), [])
        box.done(0)
        box.deleteLater()
        self.wait_for(lambda: self.opened() == [self.paths[0]])

    def test_requests_wait_while_an_update_installs_and_the_server_refuses(self):
        self.home.installing_update = True
        self.manager.installer = self.home
        self.assertTrue(self.manager.installing())
        server = single_instance.serve(self.manager, single_instance.server_name(unique_key()))
        self.assertIsNotNone(server)
        self.addCleanup(server.close)
        reply = client('send', server.name, self.request([self.paths[0]]))
        self.assertEqual(reply, {'ok': False, 'reason': 'closing'})
        self.manager.handle_request(self.request([self.paths[1]]))
        QTest.qWait(700)
        self.assertEqual(self.opened(), [])
        self.home.installing_update = False
        self.manager.installer = None
        self.wait_for(lambda: self.opened() == [self.paths[1]])
        reply = client('send', server.name, self.request([self.paths[2]]))
        self.assertEqual(reply, {'ok': True})
        self.wait_for(lambda: self.opened() == sorted(self.paths[1:3]))

    def test_an_empty_request_brings_xdf_forward_and_help_and_update_now_reach_a_tab(self):
        from adf.app import MainWindow
        self.host.showMinimized()
        self.app.processEvents()
        with patch.object(MainWindow, 'show_help') as show_help:
            self.manager.handle_request(self.request())
            self.wait_for(lambda: not self.host.isMinimized())
            self.manager.handle_request(self.request(help='licenses'))
            self.wait_for(lambda: show_help.called)
        show_help.assert_called_once_with('licenses')
        self.assertTrue(self.host.isVisible())
        # No tab owns updates yet: the next owner installs at once.
        self.manager.handle_request(self.request(update_now=True))
        self.wait_for(lambda: self.manager.update_now)
        owner = self.home
        self.manager.update_owner = owner
        owner.update_offered = '0.3.99'
        self.manager.handle_request(self.request(update_now=True))
        self.wait_for(lambda: MainWindow.offer_update.called)
        self.assertTrue(owner.update_now)
        self.assertIsNone(owner.update_offered)
        self.manager.update_owner = None

    def test_setting_checkbox_turns_forwarding_off(self):
        from PySide6.QtWidgets import QCheckBox
        label = '탐색기에서 연 PDF를 실행 중인 XDF로 보내기'
        seen = []

        def untick(dialog):
            boxes = [box for box in dialog.findChildren(QCheckBox) if box.text() == label]
            seen.append([box.isChecked() for box in boxes])
            for box in boxes:
                box.setChecked(False)
            return QDialog.DialogCode.Accepted
        self.manager.settings.remove(single_instance.SETTING)
        self.addCleanup(self.manager.settings.remove, single_instance.SETTING)
        with patch.object(QDialog, 'exec', untick):
            self.home.view_settings()
        if not WINDOWS:
            self.assertEqual(seen, [[]])
            return
        self.assertEqual(seen, [[True]], 'on by default')
        self.assertFalse(single_instance.enabled(self.manager.settings))
        with patch.dict(os.environ, {'XDF_NO_SINGLE_INSTANCE': ''}):
            self.assertFalse(forwardable(['a.pdf'], self.manager.settings))


PRIMARY_SCRIPT = textwrap.dedent('''
    import json, os, sys, threading, time
    sys.path.insert(0, {root!r})
    report, expected, files = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
    # A primary that hangs must not hang the test run.
    threading.Timer(60, lambda: os._exit(5)).start()
    from PySide6.QtCore import QSettings
    from adf import single_instance
    settings = QSettings({ini!r}, QSettings.Format.IniFormat)
    if single_instance.startup(files, settings=settings):
        os._exit(3)
    from PySide6.QtCore import QTimer
    from adf.app import ADFApplication
    from adf.window_manager import WindowManager
    app = ADFApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    manager = WindowManager(smoke=True, settings=settings)
    app.manager = manager
    primary = single_instance.is_primary()
    server = single_instance.serve(manager) if primary else None
    host = manager.new_host()
    tab = manager.new_tab(host)
    host.show()
    QTimer.singleShot(0, lambda: manager.open_paths(files, origin=tab))
    deadline = time.monotonic() + 40
    def check():
        tabs = manager.all_tabs()
        done = [t.document.path for t in tabs if t.document.page_count and t.loading is None]
        if len(done) >= expected or time.monotonic() > deadline:
            with open(report, 'w', encoding='utf-8') as out:
                json.dump({{'primary': primary, 'served': server is not None, 'tabs': len(tabs),
                           'hosts': len(manager.hosts), 'paths': sorted(done)}}, out)
            os._exit(0)
    timer = QTimer()
    timer.timeout.connect(check)
    timer.start(100)
    app.exec()
''')


@unittest.skipUnless(WINDOWS, 'single instance is a Windows feature')
class ConcurrentStartTests(unittest.TestCase):
    def test_four_starts_at_once_end_in_one_primary_with_four_tabs(self):
        temp = tempfile.TemporaryDirectory(prefix='adf-instance-')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        paths = [make_pdf(root/f'문서 {i}.pdf', i + 1) for i in range(4)]
        script = root/'primary.py'
        script.write_text(PRIMARY_SCRIPT.format(root=str(ROOT), ini=str(root/'settings.ini')), encoding='utf-8')
        env = dict(os.environ, QT_QPA_PLATFORM='offscreen', XDF_INSTANCE_KEY=unique_key(),
                   XDF_NO_SINGLE_INSTANCE='')
        reports = [root/f'report-{i}.json' for i in range(4)]
        processes = [subprocess.Popen([sys.executable, str(script), str(reports[i]), '4', paths[i]],
                                      env=env, cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                     for i in range(4)]
        codes, errors = [], []
        try:
            for process in processes:
                _, error = process.communicate(timeout=90)
                codes.append(process.returncode)
                errors.append(error.decode('utf-8', 'replace')[-2000:])
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
        self.assertEqual(sorted(codes), [0, 3, 3, 3], errors)
        written = [json.loads(report.read_text(encoding='utf-8')) for report in reports if report.exists()]
        self.assertEqual(len(written), 1, errors)
        (result,) = written
        self.assertTrue(result['primary'])
        self.assertTrue(result['served'])
        self.assertEqual((result['tabs'], result['hosts']), (4, 1))
        self.assertEqual(result['paths'], sorted(paths))


if __name__ == '__main__':
    unittest.main()
