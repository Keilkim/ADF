"""A single, local meaning-search process shared by XDF's documents."""
from collections import OrderedDict
from dataclasses import dataclass, field
from itertools import count
import json
from pathlib import Path
import sys
from uuid import uuid4
import weakref

import numpy as np
from PySide6.QtCore import QCoreApplication, QObject, QProcess, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from . import semantic_search


INDEX_BYTES = 64 * 1024 * 1024
INDEX_COUNT = 8
# Limits for one command in flight, after which only the search process is
# stopped: starting it, loading the model (about 470 MB), and one unit of work
# (a query or a batch of passages). A cancel takes effect when the unit in flight
# finishes, so only a unit that runs past its limit stops the process; a cancel on
# its own never makes the next search load the model again.
START_SECONDS = 60
LOAD_SECONDS = 180
WORK_SECONDS = 60
STALLED = '뜻 찾기가 응답하지 않아 멈췄습니다 · 다시 찾으면 새로 시작합니다'


def _closest(query, chunk, best):
    offset, vectors, locations = chunk
    scores = vectors @ query
    indices = np.argsort(-scores, kind='stable')[:semantic_search.LIMIT]
    candidates = [(-float(scores[i]), offset + int(i), locations[i]) for i in indices]
    return sorted(best + candidates)[:semantic_search.LIMIT]


@dataclass
class _Index:
    key: str
    text: str
    query: np.ndarray | None = None
    chunks: list = field(default_factory=list)
    best: list = field(default_factory=list)
    offset: int = 0
    size: int = 0
    cacheable: bool = True


class SearchEngine:
    """Rank streamed batches even when an index is too large to keep."""

    def __init__(self):
        self.encoder = None
        self.indexes = OrderedDict()
        self.index_bytes = 0
        self.building = None

    def drop(self, key):
        index = self.indexes.pop(key, None)
        if index is not None:
            self.index_bytes -= index[1]

    def encode_query(self, text):
        if self.encoder is None:
            self.encoder = semantic_search.Encoder()
        return self.encoder.encode([text], 'query')[0]

    def lookup(self, key, text):
        self.building = None
        if key in self.indexes:
            self.indexes.move_to_end(key)
            chunks = self.indexes[key][0]
            if not chunks:
                return {'matches': []}
            query = self.encode_query(text)
            best = []
            for chunk in chunks:
                best = _closest(query, chunk, best)
            return {'matches': [entry[2] for entry in best]}
        self.building = _Index(key, text)
        return {'needs_passages': True, 'reset': True}

    def append(self, passages, final):
        index = self.building
        if passages:
            if index.query is None:
                index.query = self.encode_query(index.text)
            vectors = self.encoder.encode([text for _, _, text in passages], 'passage')
            locations = [(number, rect, text[:40]) for number, rect, text in passages]
            chunk = (index.offset, vectors, locations)
            index.best = _closest(index.query, chunk, index.best)
            index.offset += len(locations)
            # Include coordinates, snippets and container overhead in the budget.
            size = vectors.nbytes + len(locations) * 640
            if index.cacheable and index.size + size <= INDEX_BYTES:
                # Other documents make room only once this one is known to fit.
                index.chunks.append(chunk)
                index.size += size
            elif index.cacheable:
                index.cacheable = False
                index.chunks.clear()
                index.size = 0
        if not final:
            return {'needs_passages': True}
        self.building = None
        if index.cacheable:
            while self.indexes and (len(self.indexes) >= INDEX_COUNT
                                    or self.index_bytes + index.size > INDEX_BYTES):
                self.drop(next(iter(self.indexes)))
            self.indexes[index.key] = index.chunks, index.size
            self.index_bytes += index.size
        return {'matches': [entry[2] for entry in index.best]}

    def handle(self, request):
        drops = request.get('drop', ())
        for key in drops:
            self.drop(key)
        if request.get('abort') or (self.building is not None and self.building.key in drops):
            self.building = None
        if request['op'] == 'load':
            # Its own command, so a slow load is never mistaken for a stalled unit.
            if self.encoder is None:
                self.encoder = semantic_search.Encoder()
            return {'loaded': True}
        if request['op'] == 'lookup':
            return self.lookup(request['key'], request['query'])
        if request['op'] == 'append':
            return self.append(request['passages'], request['final'])
        return {}


def _message(value):
    return json.dumps(value, ensure_ascii=True).encode('ascii') + b'\n'


def search_worker(name):
    application = QCoreApplication([])
    socket = QLocalSocket(application)
    socket.connectToServer(name)
    if not socket.waitForConnected(5000):
        return 1
    engine = SearchEngine()
    while socket.canReadLine() or socket.waitForReadyRead(-1):
        if not socket.canReadLine():
            continue
        try:
            reply = engine.handle(json.loads(bytes(socket.readLine())))
        except Exception as error:
            engine.building = None
            reply = {'error': str(error)}
        socket.write(_message(reply))
        while socket.bytesToWrite() and socket.waitForBytesWritten(1000):
            pass
    return 0


@dataclass
class _Request:
    number: int
    owner: weakref.ReferenceType
    key: str
    query: str
    cancelled: bool = False
    needs_passages: bool = False
    reset: bool = False
    batch: tuple | None = None  # read from the tab, waiting for the model to load


class SearchService(QObject):
    """Keep one command in flight and only the newest queued request per tab."""

    finished = Signal(int, object)

    def __init__(self, parent=None, command=None):
        super().__init__(parent)
        if command is None:
            command = [sys.executable]
            if not getattr(sys, 'frozen', False):
                command.append(str(Path(__file__).resolve().parent.parent / 'main.py'))
            command.append('--search-worker')
        self.command = command
        self.pending = OrderedDict()
        self.drops = set()
        self.numbers = count(1)
        self.active = None
        self.wire = None
        self.loading = False      # the command in flight loads the model
        self.model_ready = False  # the running process has loaded the model
        self.failure = None       # why the process is being stopped
        self.closed = False
        self.socket = None
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._connect_worker)
        self.process = QProcess(self)
        self.process.readyReadStandardOutput.connect(self.process.readAllStandardOutput)
        self.process.readyReadStandardError.connect(self.process.readAllStandardError)
        self.process.errorOccurred.connect(self._process_error)
        self.process.finished.connect(self._process_finished)
        self.dispatch = QTimer(self)
        self.dispatch.setSingleShot(True)
        self.dispatch.timeout.connect(self._advance)
        self.watchdog = QTimer(self)
        self.watchdog.setSingleShot(True)
        self.watchdog.timeout.connect(self._stalled)

    def submit(self, owner, key, query):
        self.cancel(owner)
        request = _Request(next(self.numbers), weakref.ref(owner), key, query)
        self.pending[id(owner)] = request
        self.dispatch.start(0)
        return request.number

    def cancel(self, owner, drop=None):
        self.pending.pop(id(owner), None)
        if self.active is not None and self.active.owner() is owner:
            # The unit in flight finishes (or meets its watchdog) before the next
            # command; stopping it would only make the next request load the model again.
            self.active.cancelled = True
        if drop is not None and self.process.state() != QProcess.ProcessState.NotRunning:
            self.drops.add(drop)
        if not self.closed:
            self.dispatch.start(0)

    def queued(self, owner):
        """Whether `owner`'s request waits for another tab's, so it can still be replaced."""
        return id(owner) in self.pending

    def _advance(self):
        if self.closed or self.wire is not None:
            return
        abort = self.active is not None and (self.active.cancelled or self.active.owner() is None)
        if abort:
            self.active = None
        command = None
        if self.active is None:
            while self.pending:
                _, request = self.pending.popitem()
                if request.owner() is not None:
                    self.active = request
                    command = dict(op='lookup', key=request.key, query=request.query, abort=abort)
                    break
            if command is None and (abort or self.drops):
                command = dict(op='clear', abort=abort)
        elif self.active.needs_passages:
            request = self.active
            if request.batch is None:
                try:
                    request.batch = request.owner().semantic_batch(request.reset)
                except Exception as error:
                    self.drops.add(request.key)
                    self._finish({'error': str(error)})
                    return
            passages, final = request.batch
            if passages and not self.model_ready:
                # The batch waits; the load has a limit of its own and is never cancelled.
                command = dict(op='load')
                self.loading = True
            else:
                request.batch = None
                command = dict(op='append', passages=passages, final=final)
        if command is None:
            return
        command['drop'] = sorted(self.drops)
        self.drops.clear()
        self.wire = _message(command)
        if self.socket is not None:
            self._write_command()
        elif self.process.state() == QProcess.ProcessState.NotRunning:
            name = 'xdf-search-' + uuid4().hex
            self.model_ready = False
            if self.server.listen(name):
                self.watchdog.start(int(START_SECONDS * 1000))
                self.process.start(self.command[0], [*self.command[1:], name])
            else:
                self._process_finished()

    def _connect_worker(self):
        socket = self.server.nextPendingConnection()
        self.server.close()
        if socket is None:
            return
        self.socket = socket
        socket.readyRead.connect(self._read_reply)
        self._write_command()

    def _write_command(self):
        if self.wire:
            self.socket.write(self.wire)
            self.wire = b''  # An empty buffer still represents an outstanding reply.
            self.watchdog.start(int((LOAD_SECONDS if self.loading else WORK_SECONDS) * 1000))

    def _read_reply(self):
        if not self.socket.canReadLine():
            return
        self.watchdog.stop()
        self.wire = None
        self.loading = False
        try:
            result = json.loads(bytes(self.socket.readLine()))
        except (ValueError, UnicodeError):
            result = {'error': '검색 작업의 응답을 읽을 수 없습니다.'}
        if result.get('loaded'):
            # The waiting batch follows, or a cancelled request gives way.
            self.model_ready = True
            self.dispatch.start(0)
        elif self.active is not None and result.get('needs_passages'):
            self.active.needs_passages = True
            self.active.reset = bool(result.get('reset'))
            self.dispatch.start(0)
        else:
            self._finish(result)

    def _finish(self, reply):
        request, self.active = self.active, None
        if request is not None and not request.cancelled and request.owner() is not None:
            self.finished.emit(request.number, reply)
        if not self.closed:
            self.dispatch.start(0)

    def _process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._process_finished()

    def _stalled(self):
        """A start, load or unit ran past its limit: stop only the search process."""
        if self.wire is not None:
            self._stop_process(STALLED)

    def _stop_process(self, failure=None):
        self.failure = failure
        # A reply that still arrives must not let another command onto the dying process.
        self._drop_socket()
        if self.process.state() == QProcess.ProcessState.NotRunning:
            self._process_finished()
        else:
            self.process.kill()

    def _drop_socket(self):
        if self.socket is not None:
            socket, self.socket = self.socket, None
            socket.readyRead.disconnect(self._read_reply)
            socket.abort()
            socket.deleteLater()

    def _process_finished(self, *_):
        self.watchdog.stop()
        self.server.close()
        self._drop_socket()
        self.wire = None
        self.loading = False
        self.model_ready = False
        self.drops.clear()
        failure, self.failure = self.failure, None
        # The next request starts a new process.
        self._finish({'error': failure or '검색 작업이 종료되었습니다.'})

    def shutdown(self):
        self.closed = True
        self.dispatch.stop()
        self.watchdog.stop()
        self.pending.clear()
        self.active = None
        if self.socket is not None:
            self.socket.disconnectFromServer()
        if self.process.state() != QProcess.ProcessState.NotRunning and not self.process.waitForFinished(200):
            self.process.kill()
            self.process.waitForFinished(1000)


def search_service():
    application = QCoreApplication.instance()
    service = getattr(application, 'xdf_search_service', None)
    if service is None or service.closed:
        service = SearchService(application)
        application.xdf_search_service = service
        application.aboutToQuit.connect(service.shutdown)
    return service
