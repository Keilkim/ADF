"""Open PDFs without blocking the viewer.

PdfLoader is the in-process path: a QThread only reads the file's bytes, and
MuPDF opens them on the GUI thread (MuPDF is not thread-safe). prepare_pdf,
loading_worker and load_pdf are the older cancelable worker-process path.
"""
import atexit
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

import pymupdf
from PySide6.QtCore import QObject, QThread, QTimer, Signal

from .document import PdfDocument, PasswordRequired, _open_pdf
from .task_progress import ProgressWriter, write_result

READ_CHUNK = 4*1024*1024
# Test hook: seconds the read thread sleeps after each chunk.
READ_CHUNK_DELAY = 0.0
CHANGED_WHILE_READING = '파일을 읽는 동안 PDF가 변경되었습니다. 다시 열어 주세요.'


class LoadCanceled(Exception):
    """The person canceled opening the PDF."""


def read_pdf_bytes(path, progress=None, canceled=None):
    """Read a whole file into one preallocated buffer, in 4 MB slices.

    `progress(dict)` receives measured byte counts; `canceled()` is checked
    before every slice and raises LoadCanceled. A size or modification time
    that changes during the read raises OSError, as the worker path does.
    """
    source = Path(path)
    with source.open('rb') as stream:
        before = os.fstat(stream.fileno())
        total = before.st_size
        data = bytearray(total)
        done = 0
        detail = f'{source.name} · 바이트'
        if progress:
            progress(dict(stage='파일 읽기', completed=0, total=total, detail=detail))
        with memoryview(data) as view:
            while done < total:
                if canceled is not None and canceled():
                    raise LoadCanceled()
                count = stream.readinto(view[done:done+READ_CHUNK])
                if not count:
                    break
                done += count
                if progress:
                    progress(dict(stage='파일 읽기', completed=done, total=total, detail=detail))
                if READ_CHUNK_DELAY:
                    time.sleep(READ_CHUNK_DELAY)
        grew = bool(stream.read(1))
        after = os.fstat(stream.fileno())
        if done != total or grew or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError(CHANGED_WHILE_READING)
    return data


class _ReadThread(QThread):
    """Python file I/O only; no MuPDF call ever runs here."""
    progressed = Signal(dict)
    done = Signal(object)
    error = Signal(object)

    def __init__(self, path, canceled):
        super().__init__()
        self.path = path
        self.canceled = canceled

    def run(self):
        try:
            data = read_pdf_bytes(self.path, self.progressed.emit, self.canceled.is_set)
        except BaseException as error:
            self.error.emit(error)
        else:
            self.done.emit(data)


# Read threads stay referenced until they have ended, even when their loader
# is canceled and deleted first; a QThread must never be destroyed mid-run.
# Finished ones are joined and released on the GUI thread by the next start().
_threads = set()


def _release_finished_threads():
    for thread in list(_threads):
        if thread.isFinished():
            thread.wait()
            _threads.discard(thread)


@atexit.register
def _stop_reads():
    for thread in list(_threads):
        thread.canceled.set()
        thread.wait(3000)


class PdfLoader(QObject):
    """Read a PDF on a thread, then open it on the GUI thread.

    Exactly one of finished(PdfDocument), finished(None) after cancel() and
    failed(error) is emitted. passwordNeeded(incorrect) may come first, any
    number of times; answer it with retry(password) or cancel().
    """
    progress = Signal(dict)
    finished = Signal(object)
    failed = Signal(object)
    passwordNeeded = Signal(bool)

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.path = str(path)
        self.password = None
        self._data = None
        self._thread = None
        self._settled = False
        self._canceled = threading.Event()

    @property
    def active(self):
        """Started and not yet finished, failed or canceled."""
        return self._thread is not None and not self._settled

    def start(self):
        if self._thread is not None or self._settled:
            return
        _release_finished_threads()
        thread = _ReadThread(self.path, self._canceled)
        self._thread = thread
        _threads.add(thread)
        thread.progressed.connect(self._read_progress)
        thread.done.connect(self._read_done)
        thread.error.connect(self._read_failed)
        thread.start()

    def retry(self, password):
        """Open the bytes already read with another password; no second read."""
        if self._settled or self._data is None:
            return
        self.password = password
        QTimer.singleShot(0, self, self._open)

    def cancel(self):
        self._canceled.set()
        if self._settled:
            return
        self._settled = True
        self._data = None
        self.finished.emit(None)

    def _read_progress(self, data):
        if not self._settled:
            self.progress.emit(data)

    def _read_failed(self, error):
        if self._settled:
            return
        if isinstance(error, LoadCanceled):
            self.cancel()
            return
        self._fail(error)

    def _read_done(self, data):
        # A done queued before cancel() arrives afterwards; it is dropped.
        if self._settled:
            return
        self._data = data
        self._open()

    def _open(self):
        if self._settled or self._data is None:
            return
        self.progress.emit(dict(stage='PDF 구조 확인', detail='암호와 문서 구조를 확인합니다.'))
        document = PdfDocument()
        try:
            document.open_bytes(self._data, self.path, self.password)
        except PasswordRequired as error:
            self.passwordNeeded.emit(error.incorrect)
            return
        except Exception as error:
            self._fail(error)
            return
        self._settled = True
        self._data = None
        self.finished.emit(document)

    def _fail(self, error):
        self._settled = True
        self._data = None
        self.failed.emit(error)


def prepare_pdf(task):
    source = Path(task['source'])
    folder = Path(task['result']).parent
    progress = ProgressWriter(task['progress'])
    prepared = folder/'document.pdf'
    progress('파일 읽기', 0, source.stat().st_size, source.name)
    with source.open('rb') as original, prepared.open('wb') as target:
        import os
        before = os.fstat(original.fileno())
        done = 0
        while chunk := original.read(4*1024*1024):
            target.write(chunk)
            done += len(chunk)
            progress('파일 읽기', done, before.st_size, f'{source.name} · 바이트')
        after = os.fstat(original.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError('파일을 읽는 동안 PDF가 변경되었습니다. 다시 열어 주세요.')
    progress('PDF 구조 확인', detail='암호와 문서 구조를 확인합니다.')
    with _open_pdf(prepared, task.get('password')) as document:
        sizes = []
        for index in range(document.page_count):
            rect = document[index].rect
            sizes.append([rect.width, rect.height])
            progress('페이지 확인', index+1, document.page_count, '페이지 수와 크기를 확인합니다.')
        progress('첫 페이지 준비', detail='문서의 첫 화면을 그리고 있습니다.')
        page = document[0]
        scale = min(1.5, (4_000_000/max(1, page.rect.get_area()))**.5)
        page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False).save(folder/'preview.png')
    return dict(prepared=str(prepared), sizes=sizes, bytes=done)


def loading_worker(request):
    task = json.loads(Path(request).read_text(encoding='utf-8'))
    try:
        result = prepare_pdf(task)
    except Exception as error:
        result = dict(error=str(error), password_required=isinstance(error, PasswordRequired),
                      incorrect=getattr(error, 'incorrect', False))
    write_result(task['result'], result)
    return int('error' in result)


def load_pdf(path, password, parent):
    """Nested Qt event loop keeps existing open_path callers transactional."""
    from PySide6.QtCore import QProcess, QTimer
    from PySide6.QtWidgets import QDialog
    from .app import resource_path, _restrict_worker_directory, _kill_worker_process_tree
    from .progress_widgets import TaskProgressDialog

    with tempfile.TemporaryDirectory(prefix='adf-open-') as directory:
        folder = Path(directory)
        _restrict_worker_directory(folder)
        task = dict(source=str(Path(path).resolve()), password=password,
                    result=str(folder/'result.json'), progress=str(folder/'progress.json'))
        request = folder/'task.json'
        request.write_text(json.dumps(task, ensure_ascii=False), encoding='utf-8')
        dialog = TaskProgressDialog('PDF 열기', parent)
        parent.loading_dialog = dialog
        process = QProcess(dialog)
        process.setProgram(sys.executable)
        process.setArguments(([] if getattr(sys, 'frozen', False) else [str(resource_path('main.py'))])+
                             ['--load-worker', str(request)])
        poll = QTimer(dialog)
        poll.setInterval(80)
        state = dict(result=None, file=None, data=bytearray(), document=None, settled=False)

        def update():
            try:
                dialog.update_progress(json.loads(Path(task['progress']).read_text(encoding='utf-8')))
            except (OSError, ValueError):
                pass

        def end(code):
            state['settled'] = True
            poll.stop()
            if state['file'] is not None:
                state['file'].close()
                state['file'] = None
            dialog.done(code)

        def cancel():
            if process.state() != QProcess.ProcessState.NotRunning:
                if process.processId():
                    try:
                        _kill_worker_process_tree(process.processId())
                    except Exception:
                        process.kill()
                else:
                    process.kill()
            else:
                end(QDialog.DialogCode.Rejected)

        def read_next():
            if state['settled']:
                return
            if dialog.canceled:
                end(QDialog.DialogCode.Rejected)
                return
            try:
                chunk = state['file'].read(4*1024*1024)
                if chunk:
                    state['data'].extend(chunk)
                    dialog.update_progress(dict(stage='편집할 문서 준비', completed=len(state['data']),
                                                total=state['result']['bytes'], detail='확인한 PDF를 작업 화면으로 옮깁니다. · 바이트'))
                    QTimer.singleShot(0, read_next)
                else:
                    state['file'].close()
                    state['file'] = None
                    document = PdfDocument()
                    document.open_prepared(state['data'], path, password, state['result']['sizes'])
                    document.opening_preview = (document.revision, (folder/'preview.png').read_bytes())
                    state['document'] = document
                    end(QDialog.DialogCode.Accepted)
            except Exception as error:
                state['result'] = dict(error=str(error))
                end(QDialog.DialogCode.Rejected)

        def finished(code, status):
            if state['settled']:
                return
            poll.stop()
            if dialog.canceled:
                end(QDialog.DialogCode.Rejected)
                return
            try:
                result = json.loads(Path(task['result']).read_text(encoding='utf-8'))
                state['result'] = result
                if code != 0 or 'error' in result:
                    end(QDialog.DialogCode.Rejected)
                    return
                state['file'] = Path(result['prepared']).open('rb')
                read_next()
            except Exception as error:
                state['result'] = dict(error=str(error))
                end(QDialog.DialogCode.Rejected)

        def failed(error):
            if error == QProcess.ProcessError.FailedToStart:
                state['result'] = dict(error='문서 열기 작업을 시작하지 못했습니다. '+process.errorString())
                end(QDialog.DialogCode.Rejected)

        def start():
            if not dialog.canceled:
                process.start()
                poll.start()

        process.finished.connect(finished)
        process.errorOccurred.connect(failed)
        dialog.cancelRequested.connect(cancel)
        poll.timeout.connect(update)
        QTimer.singleShot(0, start)
        try:
            dialog.exec()
            if dialog.canceled:
                return None
            result = state['result'] or {}
            if result.get('password_required'):
                raise PasswordRequired(str(path), result.get('incorrect', False))
            if 'error' in result:
                raise RuntimeError(result['error'])
            return state['document']
        finally:
            poll.stop()
            if state['file'] is not None:
                state['file'].close()
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
                process.waitForFinished(3000)
            parent.loading_dialog = None
            dialog.deleteLater()
