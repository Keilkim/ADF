"""One XDF process per user session: later starts hand their PDFs to it.

Explorer starts one process per file when several PDFs are opened at once.
The first process to create a session-local mutex becomes the primary and
serves a QLocalServer; every later start sends its files there and exits, so
the files open as tabs (or windows) of the primary. main.py runs the
forwarder before adf.app is imported: this module uses only the standard
library, ctypes and QtCore/QtNetwork at module level.

Any failure, at any step, means "open locally as before".
"""
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import time

from PySide6.QtCore import QObject, QSettings, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

VERSION = 1
MAX_FRAME = 1024*1024            # bytes of JSON in one request
MAX_FILES = 4096
HELP_SECTIONS = ('guide', 'licenses', 'sources')
RETRY_INTERVAL = 0.15            # seconds between attempts to reach a starting primary
RETRY_WINDOW = 15.0              # how long a starting primary may take to listen
ACK_TIMEOUT = 3.0
CLIENT_TIMEOUT_MS = 5000         # the server drops a connection that never sends a whole request
SETTING = 'instance/single'
# Flags that run something other than a document window; they never forward.
LOCAL_FLAGS = ('--background', '--worker', '--load-worker', '--markdown-worker', '--hwpx-worker',
               '--compare-worker', '--search-worker', '--shell-request', '--merge', '--split', '--tool-smoke-test', '--smoke-test')
WAIT_OBJECT_0, WAIT_ABANDONED, ERROR_ALREADY_EXISTS = 0, 0x80, 183
ASFW_ANY = -1

_primary = None                  # the mutex handle while this process is the primary


def supported():
    return sys.platform == 'win32'


def instance_key():
    """A short name shared by the XDF processes of one user, session and installation."""
    override = os.environ.get('XDF_INSTANCE_KEY')
    if override:
        return ''.join(c for c in override if c.isalnum() or c in '-_')[:40] or 'xdf'
    try:
        import getpass
        user = getpass.getuser()
    except Exception:
        user = os.environ.get('USERNAME', '')
    session = ''
    if supported():
        try:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            number = wintypes.DWORD()
            if kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ctypes.byref(number)):
                session = str(number.value)
        except Exception:
            pass
    parts = [user, session, os.path.normcase(os.path.abspath(sys.executable))]
    if not getattr(sys, 'frozen', False):
        # A source checkout: python.exe is shared, the program is main.py.
        parts.append(os.path.normcase(os.path.abspath(Path(__file__).resolve().parent.parent/'main.py')))
    return hashlib.sha256('|'.join(parts).encode('utf-8')).hexdigest()[:20]


def server_name(key=None):
    return 'XDF-' + (key or instance_key())


def mutex_name(key=None):
    return 'Local\\XDF-instance-' + (key or instance_key())


def enabled(settings=None):
    """The '탐색기에서 연 PDF를 실행 중인 XDF로 보내기' setting (on unless turned off)."""
    try:
        settings = settings if settings is not None else QSettings('ADF', 'ADF')
        return settings.value(SETTING, True, type=bool)
    except Exception:
        return True


def parse_arguments(argv):
    """The request for a plain document start, or None when the arguments ask for anything else."""
    files, help_section, update_now = [], None, False
    arguments = list(argv)
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == '--update-now':
            update_now = True
        elif argument == '--help-section' or argument.startswith('--help-section='):
            if '=' in argument:
                value = argument.split('=', 1)[1]
            else:
                index += 1
                if index >= len(arguments):
                    return None
                value = arguments[index]
            if value not in HELP_SECTIONS:
                return None
            help_section = value
        elif argument.startswith('-'):
            return None
        else:
            files.append(os.path.abspath(argument))
        index += 1
    return {'v': VERSION, 'files': files, 'help': help_section, 'update_now': update_now,
            'sender_pid': os.getpid()}


def forwardable(argv, settings=None):
    """Whether this start may hand its request to a running XDF."""
    if not supported() or os.environ.get('XDF_NO_SINGLE_INSTANCE') == '1':
        return False
    if any(argument.split('=', 1)[0] in LOCAL_FLAGS for argument in argv):
        return False
    if parse_arguments(argv) is None:
        return False
    return enabled(settings)


# Framing: a 4-byte big-endian length, then that many bytes of UTF-8 JSON.
def encode_frame(message):
    data = json.dumps(message, ensure_ascii=False).encode('utf-8')
    if len(data) > MAX_FRAME:
        raise ValueError('request too large')
    return struct.pack('>I', len(data)) + data


def decode_frame(buffer):
    """(message, rest) once `buffer` holds a whole frame, (None, buffer) before that.

    A frame over MAX_FRAME or one that is not a JSON object raises ValueError.
    """
    if len(buffer) < 4:
        return None, buffer
    (size,) = struct.unpack('>I', bytes(buffer[:4]))
    if size > MAX_FRAME:
        raise ValueError('request too large')
    if len(buffer) < 4 + size:
        return None, buffer
    message = json.loads(bytes(buffer[4:4+size]).decode('utf-8'))
    if not isinstance(message, dict):
        raise ValueError('request is not an object')
    return message, buffer[4+size:]


def valid_request(message):
    """The request with only absolute, existing .pdf paths kept; None when it is malformed."""
    if not isinstance(message, dict) or message.get('v') != VERSION:
        return None
    files = message.get('files', [])
    if not isinstance(files, list) or len(files) > MAX_FILES:
        return None
    help_section = message.get('help')
    if help_section is not None and help_section not in HELP_SECTIONS:
        return None
    update_now = message.get('update_now', False)
    if not isinstance(update_now, bool):
        return None
    checked = []
    for path in files:
        if not isinstance(path, str) or '\0' in path:
            continue
        candidate = Path(path)
        try:
            if candidate.is_absolute() and candidate.suffix.lower() == '.pdf' and candidate.is_file():
                checked.append(str(candidate))
        except (OSError, ValueError):
            continue
    pid = message.get('sender_pid')
    return {'v': VERSION, 'files': checked, 'help': help_section, 'update_now': update_now,
            'sender_pid': pid if isinstance(pid, int) else None}


# The mutex that elects the primary.
def _kernel():
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return ctypes, kernel


def claim_primary(key=None):
    """(primary, handle): primary is True when no other XDF of this session holds the mutex.

    The handle stays open either way; a secondary waits on it to notice a
    primary that quits before it listens.
    """
    global _primary
    ctypes, kernel = _kernel()
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, True, mutex_name(key))
    error = ctypes.get_last_error()
    if not handle:
        raise OSError(error, 'CreateMutexW failed')
    if error == ERROR_ALREADY_EXISTS:
        # Someone else created it; it is ours only if they left without it.
        if kernel.WaitForSingleObject(handle, 0) in (WAIT_OBJECT_0, WAIT_ABANDONED):
            _primary = handle
            return True, handle
        return False, handle
    _primary = handle
    return True, handle


def take_over(handle):
    """Become the primary when the one holding the mutex has gone."""
    global _primary
    _, kernel = _kernel()
    if kernel.WaitForSingleObject(handle, 0) in (WAIT_OBJECT_0, WAIT_ABANDONED):
        _primary = handle
        return True
    return False


def is_primary():
    return _primary is not None


def release_primary():
    global _primary
    handle, _primary = _primary, None
    if handle:
        _, kernel = _kernel()
        kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def close_handle(handle):
    if handle and handle != _primary:
        _, kernel = _kernel()
        kernel.CloseHandle(handle)


def allow_foreground():
    """Let the primary bring its window forward; Windows keeps focus with the started process otherwise."""
    try:
        import ctypes
        ctypes.WinDLL('user32').AllowSetForegroundWindow(ASFW_ANY)
    except Exception:
        pass


def send_request(name, request, timeout=ACK_TIMEOUT):
    """Send one request to the server `name`; its reply, or None when it is not there or does not answer."""
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(int(RETRY_INTERVAL*1000)):
        socket.abort()
        return None
    try:
        socket.write(encode_frame(request))
        socket.flush()
        # Nothing left to write means the pipe took it all already.
        while socket.bytesToWrite() > 0:
            if not socket.waitForBytesWritten(int(timeout*1000)):
                return {'ok': False, 'reason': 'write'}
        buffer = b''
        deadline = time.monotonic() + timeout
        while True:
            reply, _ = decode_frame(buffer)
            if reply is not None:
                return reply
            left = deadline - time.monotonic()
            if left <= 0 or not socket.waitForReadyRead(max(1, int(left*1000))):
                return {'ok': False, 'reason': 'timeout'}
            buffer += bytes(socket.readAll())
    except (ValueError, UnicodeDecodeError):
        return {'ok': False, 'reason': 'reply'}
    finally:
        socket.abort()


def forward_if_running(argv, key=None, handle=None):
    """True once a running XDF accepted this start's files; False means open locally.

    While another process holds the mutex its server may still be starting,
    so this retries every RETRY_INTERVAL for up to RETRY_WINDOW. When the
    holder quits first, this process takes the mutex and becomes the primary.
    """
    request = parse_arguments(argv)
    if request is None:
        return False
    name = server_name(key)
    allow_foreground()
    deadline = time.monotonic() + RETRY_WINDOW
    while True:
        reply = send_request(name, request)
        if reply is not None:
            return reply.get('ok') is True
        if handle is not None and take_over(handle):
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(RETRY_INTERVAL)


def startup(argv, key=None, settings=None):
    """Called by main.py before adf.app loads: True when a running XDF took this start."""
    try:
        if not forwardable(argv, settings):
            return False
        primary, handle = claim_primary(key)
        if primary:
            return False
        forwarded = forward_if_running(argv, key, handle)
        if not is_primary():
            close_handle(handle)
        return forwarded
    except Exception:
        return False


class InstanceServer(QObject):
    """The primary's end: accepts requests from later starts and emits them as dicts.

    `refuse` returns a reason ('closing' while an update installs) or None.
    """
    requested = Signal(dict)

    def __init__(self, name=None, refuse=None, parent=None):
        super().__init__(parent)
        self.name = name or server_name()
        self.refuse = refuse
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self.accept)
        self.buffers = {}

    def listen(self):
        return self.server.listen(self.name)

    def close(self):
        self.server.close()
        for socket in list(self.buffers):
            socket.abort()
        self.buffers.clear()

    def accept(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            self.buffers[socket] = b''
            socket.readyRead.connect(lambda socket=socket: self.read(socket))
            socket.disconnected.connect(lambda socket=socket: self.drop(socket))
            QTimer.singleShot(CLIENT_TIMEOUT_MS, socket, socket.abort)

    def drop(self, socket):
        if socket in self.buffers:
            del self.buffers[socket]
            try:
                socket.deleteLater()
            except RuntimeError:
                pass  # The server went first and took its connections along.

    def read(self, socket):
        if self.buffers.get(socket) is None:
            socket.readAll()  # answered already; one request per connection
            return
        self.buffers[socket] += bytes(socket.readAll())
        try:
            message, _ = decode_frame(self.buffers[socket])
        except (ValueError, UnicodeDecodeError):
            self.reply(socket, {'ok': False, 'reason': 'invalid'})
            return
        if message is None:
            return
        request = valid_request(message)
        if request is None:
            self.reply(socket, {'ok': False, 'reason': 'invalid'})
            return
        reason = self.refuse() if self.refuse is not None else None
        if reason:
            self.reply(socket, {'ok': False, 'reason': reason})
            return
        self.reply(socket, {'ok': True})
        self.requested.emit(request)

    def reply(self, socket, message):
        # The client hangs up once it has read this: Windows drops what a
        # pipe still holds when the server end disconnects first.
        self.buffers[socket] = None
        socket.write(encode_frame(message))
        socket.flush()


def serve(manager, name=None):
    """Start the primary's server and hand its requests to `manager`; None when it cannot listen."""
    server = InstanceServer(name, refuse=lambda: 'closing' if manager.installing() else None, parent=manager)
    server.requested.connect(manager.handle_request)
    if not server.listen():
        server.deleteLater()
        return None
    return server
