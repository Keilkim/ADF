"""The process-wide owner of document windows, their tabs and shared services.

One WindowManager is created in main(). It keeps the DocumentHost windows in
most-recently-used order, opens paths as tabs (or as windows, per the
'tabs/mode' setting), applies the close rules, hands the single update
service's notification UI to exactly one tab and lets only the first tab show
the first-run introduction.
"""
import json
import os
from pathlib import Path
import tempfile
import time
import weakref

from PySide6.QtCore import QObject, QPoint, QSettings, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

MODES = ('tabs', 'windows')
CASCADE = 30
ALREADY_OPEN = '이미 열려 있는 문서로 이동했습니다'
MOVE_REFUSED = '작업이 끝난 뒤 탭을 옮길 수 있습니다'
# Requests from later XDF starts that arrive this close together open as one batch.
REQUEST_COALESCE_MS = 300
# An update reopens the documents of a session file only this soon after writing it.
SESSION_FRESH = 30*60
SESSION_NAME = 'update-session.json'
# Where the pointer sits on a torn-off window: over its first tab.
GRAB_OFFSET = QPoint(120, 18)


def path_key(path):
    """Compare files the way Windows does: by resolved path, ignoring case."""
    try:
        return os.path.normcase(os.path.realpath(os.fspath(path)))
    except (OSError, TypeError, ValueError):
        return os.path.normcase(os.fspath(path))


class WindowManager(QObject):
    recentChanged = Signal()

    def __init__(self, smoke=False, settings=None, parent=None):
        super().__init__(parent)
        self.smoke = smoke
        if settings is None:
            settings = (QSettings('ADF', 'ADF') if not smoke else
                        QSettings(str(Path(tempfile.gettempdir())/'adf-smoke-settings.ini'), QSettings.Format.IniFormat))
        self.settings = settings
        self.hosts = []                   # most recently used first
        self.closed_paths = []            # for Ctrl+Shift+T, newest last
        self.fresh_tabs = set()           # tabs created to open one path; removed if that open ends empty
        self.updates = None
        self.update_owner = None
        self.update_now = False
        self.intro_owner = None
        self.drags = 0                    # tab drags running (QDrag.exec)
        self.pending_empty = []           # windows a drag emptied; they close once it ends
        self.installer = None             # the tab installing an update
        self.session_tabs = []            # tabs closed for an update, the active one first
        self.session_closed = {}          # id(tab) -> the document it closed
        if smoke:
            self.session_file = Path(tempfile.gettempdir())/'adf-smoke-update-session.json'
        else:
            self.session_file = Path(QStandardPaths.writableLocation(
                QStandardPaths.StandardLocation.AppLocalDataLocation))/SESSION_NAME
        # Requests from later XDF starts (single instance), opened in batches.
        self.requests = []
        self.request_timer = QTimer(self)
        self.request_timer.setSingleShot(True)
        self.request_timer.timeout.connect(self.drain_requests)

    # Settings.
    def mode(self):
        value = self.settings.value('tabs/mode', 'tabs')
        return value if value in MODES else 'tabs'

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError(mode)
        self.settings.setValue('tabs/mode', mode)
        self.settings.sync()

    # Windows and tabs.
    def new_host(self, restore_geometry=False):
        from .tabs import DocumentHost
        host = DocumentHost(self)
        previous = self.active_host()
        geometry = self.settings.value('geometry') if restore_geometry and not self.smoke else None
        if geometry:
            host.restoreGeometry(geometry)
        elif previous is not None:
            rect = previous.normalGeometry() if previous.isMaximized() or previous.isFullScreen() else previous.geometry()
            rect.translate(CASCADE, CASCADE)
            screen = previous.screen()
            if screen is not None:
                area = screen.availableGeometry()
                if not area.contains(rect):
                    # Off the screen's edge: start the cascade again at its corner.
                    rect.moveTo(area.left() + CASCADE, area.top() + CASCADE)
            host.setGeometry(rect)
        host.activated.connect(self.host_activated)
        host.closed.connect(self.host_closed)
        self.hosts.append(host)
        return host

    def new_tab(self, host=None, index=-1, activate=True):
        from .app import MainWindow
        from .tabs import tab_serial
        if host is None:
            host = self.active_host() or self.new_host()
        tab = MainWindow(smoke=self.smoke, manager=self)
        tab_serial(tab)
        tab.loadingEnded.connect(lambda ok, tab=tab: self.loading_ended(tab, ok))
        host.add_tab(tab, -1 if index is None else index, activate)
        self.attach_tab(tab)
        if self.claim_intro(tab):
            tab.intro_timer.start(300)
        return tab

    def all_tabs(self):
        return [tab for host in self.hosts for tab in host.tabs()]

    def host_activated(self, host):
        if host in self.hosts:
            self.hosts.remove(host)
            self.hosts.insert(0, host)

    def host_closed(self, host):
        if host in self.hosts:
            self.hosts.remove(host)
        if not any(tab.installing_update for tab in host.tabs()):
            # Never delete during the close or a drag; the next turn is safe.
            QTimer.singleShot(0, host.deleteLater)

    def active_host(self):
        window = QApplication.activeWindow()
        if window in self.hosts:
            return window
        for host in self.hosts:
            if host.isVisible():
                return host
        return self.hosts[0] if self.hosts else None

    def active_tab(self):
        host = self.active_host()
        return host.current_tab() if host is not None else None

    def host_of(self, tab):
        for host in self.hosts:
            if host.bar.index_of(tab) >= 0:
                return host
        return None

    def tab_by_serial(self, serial):
        for tab in self.all_tabs():
            if getattr(tab, 'tab_serial', None) == serial:
                return tab
        return None

    def find_tab(self, path):
        key = path_key(path)
        for tab in self.all_tabs():
            for candidate in (tab.document.path if tab.document.page_count else None, tab.loading_path):
                if candidate and path_key(candidate) == key:
                    return tab
        return None

    def activate(self, tab):
        host = self.host_of(tab)
        if host is None:
            return
        host.set_current(tab)
        self.bring_forward(host)

    @staticmethod
    def is_blank(tab):
        return (tab is not None and not tab.document.page_count and tab.loading is None
                and not tab.worker)

    def open_paths(self, paths, origin=None, target=None, index=None):
        """Open each PDF as a tab (or a window); return the tabs that show or open them.

        A path that is already open activates its tab. The tab that asked
        (origin), when blank, is reused for the first path; so is a lone blank
        tab of the target window.
        """
        paths = [str(path) for path in paths or [] if path]
        host = target or (self.host_of(origin) if origin is not None else None) or self.active_host()
        if host is None:
            host = self.new_host()
        windows = self.mode() == 'windows'
        reusable = origin if self.is_blank(origin) else None
        if reusable is None and len(host.tabs()) == 1 and self.is_blank(host.tabs()[0]):
            reusable = host.tabs()[0]
        result = []
        for path in paths:
            existing = self.find_tab(path)
            if existing is not None:
                self.host_of(existing).set_current(existing)
                existing.notice.showMessage(ALREADY_OPEN, 4000)
                result.append(existing)
                continue
            if reusable is not None and self.host_of(reusable) is not None:
                tab, reusable = reusable, None
                self.host_of(tab).set_current(tab)
            elif windows:
                new = self.new_host()
                tab = self.new_tab(new)
                self.fresh_tabs.add(tab)
                new.show()
            else:
                tab = self.new_tab(host, index)
                self.fresh_tabs.add(tab)
                if index is not None:
                    index = host.bar.index_of(tab) + 1
            if not tab.open_path_async(path):
                self.fresh_tabs.discard(tab)
                self.tab_emptied(tab)
                continue
            result.append(tab)
        if result:
            self.activate(result[-1])
        return result

    def loading_ended(self, tab, ok):
        self.tab_changed(tab)
        fresh = tab in self.fresh_tabs
        self.fresh_tabs.discard(tab)
        if not ok and fresh and not tab.document.page_count:
            # Canceling or failing to open a PDF in its own new tab takes the tab away.
            QTimer.singleShot(0, lambda: self.tab_emptied(tab))

    def tab_changed(self, tab):
        host = self.host_of(tab)
        if host is not None:
            host.refresh_tab(tab)

    def tab_emptied(self, tab):
        """Remove a tab that has nothing to show, keeping one home tab in the last window."""
        host = self.host_of(tab)
        if host is None or not self.is_blank(tab):
            return
        if len(host.tabs()) > 1:
            self.discard_tab(host, tab)
        elif len(self.hosts) > 1:
            host.close()
        else:
            host.refresh_tab(tab)

    def discard_tab(self, host, tab):
        self.release_updates(tab)
        host.take_tab(tab)
        tab.close_without_saving = True
        tab.close()
        tab.deleteLater()

    def remember_closed(self, path):
        if path:
            key = path_key(path)
            self.closed_paths = [p for p in self.closed_paths if path_key(p) != key] + [str(path)]
            del self.closed_paths[:-20]

    def close_tab(self, tab):
        """Close one tab after its save prompt; False when it stays open."""
        host = self.host_of(tab)
        if host is None:
            return False
        if len(self.hosts) == 1 and len(host.tabs()) == 1:
            # The last tab of the last window turns into the home tab.
            if self.is_blank(tab):
                return True
            if tab.worker:
                tab.notice.showMessage('진행 중인 작업을 완료하거나 취소한 뒤 닫아주세요', 5000)
                return False
            if tab.loading is not None:
                tab.cancel_loading()
            if not tab.maybe_save():
                return False
            self.remember_closed(tab.document.path)
            tab.show_empty_workspace()
            tab.notice.clearMessage()
            host.refresh_tab(tab)
            return True
        if tab.document.dirty:
            # The save prompt asks about the document the person can see.
            host.set_current(tab)
        if not tab.close():
            return False
        self.remember_closed(tab.closed_document)
        self.fresh_tabs.discard(tab)
        host.take_tab(tab)
        tab.deleteLater()
        if not host.tabs():
            host.close()
        return True

    def reopen_closed(self):
        while self.closed_paths:
            path = self.closed_paths.pop()
            if Path(path).is_file():
                return self.open_paths([path])
        return []

    def reopen_host(self, tab):
        """Show a tab's window again after XDF closed for an update that did not run."""
        from .tabs import DocumentHost
        host = self.host_of(tab)
        if host is None:
            # The window closed for the update and left the list; it still holds the tab.
            top = tab.window()
            if not isinstance(top, DocumentHost) or top.bar.index_of(tab) < 0:
                return
            host = top
        if host not in self.hosts:
            self.hosts.insert(0, host)
        tab.show()
        host.set_current(tab)
        host.show()

    def bring_forward(self, host):
        """Show `host` in front, restoring it from the taskbar (maximized stays maximized)."""
        if host.isMinimized():
            host.setWindowState(host.windowState() & ~Qt.WindowState.WindowMinimized)
        host.show()
        host.raise_()
        host.activateWindow()
        self.host_activated(host)

    # Requests from later XDF starts (xdf.single_instance).
    def handle_request(self, request):
        """Queue a forwarded start; requests that arrive together open as one batch."""
        self.requests.append(dict(request))
        if not self.request_timer.isActive():
            files = request.get('files') or []
            # An existing tab can take the foreground while Explorer's launch still grants it.
            duplicate = len(files) == 1 and self.find_tab(files[0]) is not None
            self.request_timer.start(0 if duplicate else REQUEST_COALESCE_MS)

    def requests_blocked(self):
        """A dialog, a menu, a drag or an installing update holds requests back until it ends."""
        return (QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None
                or self.installing() or bool(self.drags) or not self.hosts)

    def drain_requests(self):
        if not self.requests:
            return
        if self.requests_blocked():
            self.request_timer.start(REQUEST_COALESCE_MS)
            return
        requests, self.requests = self.requests, []
        files = [path for request in requests for path in request.get('files') or []]
        section = next((request['help'] for request in reversed(requests) if request.get('help')), None)
        update_now = any(request.get('update_now') for request in requests)
        # The files open as tabs of the window used last, or in windows of
        # their own in 'windows' mode; nothing to open brings XDF forward.
        tabs = self.open_paths(files) if files else []
        host = self.host_of(tabs[-1]) if tabs else None
        if host is None:
            host = self.active_host()
            if host is None:
                return
            self.bring_forward(host)
        if section:
            tab = host.current_tab()
            if tab is not None:
                tab.show_help(section)
        if update_now:
            self.request_update_now()

    def request_update_now(self):
        """The background agent's '지금 업데이트' reached a running XDF: install without asking again."""
        owner = self.update_owner
        if owner is None:
            self.update_now = True
            return
        owner.update_now = True
        owner.update_offered = None
        owner.offer_update()

    # Updates with several documents open.
    def installing(self):
        return self.installer is not None and self.installer.installing_update

    def session_order(self):
        """Every tab, the active one first: the order an update reopens their documents in."""
        tabs = self.all_tabs()
        active = self.active_tab()
        if active in tabs:
            tabs.remove(active)
            tabs.insert(0, active)
        return tabs

    def note_closed(self, tabs):
        """Remember the documents `tabs` closed (call right after closing, before they are deleted)."""
        for tab in tabs:
            if tab not in self.session_tabs:
                self.session_tabs.append(tab)
            try:
                path = tab.closed_document
            except RuntimeError:
                continue
            if path:
                self.session_closed[id(tab)] = str(path)

    def session_paths(self):
        """The documents closed for the update that still exist, the active tab's first."""
        paths, seen = [], set()
        for tab in self.session_tabs:
            path = self.session_closed.get(id(tab))
            if path and Path(path).is_file() and path_key(path) not in seen:
                seen.add(path_key(path))
                paths.append(path)
        return paths

    def close_all(self, keep=None):
        """Close every window and tab except `keep`, asking about unsaved changes window by window.

        `keep`'s window stays open holding only that tab. False when the
        person keeps a document open; the documents closed before that open
        again. The closed documents are remembered for the update session.
        """
        self.session_tabs, self.session_closed = self.session_order(), {}
        for tab in self.session_tabs:
            tab.closed_document = None
        keep_host = self.host_of(keep) if keep is not None else None
        for host in list(self.hosts):
            if host is keep_host or host not in self.hosts:
                continue
            tabs = host.tabs()
            closed = host.close()
            self.note_closed(tabs)
            if not closed:
                self.reopen_session(keep)
                return False
        if keep_host is not None:
            tabs = [tab for tab in keep_host.tabs() if tab is not keep]
            closed = keep_host.close_tabs(keep=keep)
            self.note_closed(tabs)
            if not closed:
                self.reopen_session(keep)
                return False
        return True

    def reopen_session(self, keep=None):
        """Open again what closed for an update that stopped; return the tabs."""
        paths = [path for path in self.session_paths() if self.find_tab(path) is None]
        self.session_tabs, self.session_closed = [], {}
        if not paths:
            return []
        host = self.host_of(keep) if keep is not None else None
        if host is not None and host not in self.hosts:
            host = None
        tabs = self.open_paths(paths, target=host)
        if keep is not None and self.host_of(keep) is not None:
            self.activate(keep)
        return tabs

    def write_session(self, version, paths):
        """Leave the documents for the updated XDF: {version, time, paths}, the active one first."""
        if not paths:
            self.discard_session()
            return
        try:
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.session_file.with_suffix('.json.tmp')
            temporary.write_text(json.dumps({'version': version, 'time': time.time(), 'paths': list(paths)},
                                            ensure_ascii=False), encoding='utf-8')
            os.replace(temporary, self.session_file)
        except OSError:
            pass  # The installer still reopens the first document.

    def discard_session(self):
        try:
            self.session_file.unlink(missing_ok=True)
        except OSError:
            pass

    def read_session(self):
        """The paths an update left for this version, read once; [] when stale, foreign or missing."""
        from . import __version__
        try:
            data = json.loads(self.session_file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = None
        self.discard_session()
        if not isinstance(data, dict) or data.get('version') != __version__:
            return []
        try:
            age = time.time() - float(data.get('time'))
        except (TypeError, ValueError):
            return []
        if not 0 <= age < SESSION_FRESH:
            return []
        paths = data.get('paths')
        if not isinstance(paths, list):
            return []
        return [path for path in paths if isinstance(path, str) and Path(path).is_file()]

    def consume_session(self, first_file=None, origin=None):
        """After an update: open the other documents of the session; the first stays in front.

        The installer reopened `first_file` (the active tab's document) itself.
        """
        paths = self.read_session()
        first = path_key(first_file) if first_file else None
        rest = [path for path in paths if path_key(path) != first]
        if not rest:
            return []
        tabs = self.open_paths(rest, origin=origin)
        front = self.find_tab(first_file or rest[0])
        if front is not None:
            self.activate(front)
        return tabs

    # Moving tabs between windows.
    def move_busy(self, tab):
        """Why a tab cannot change windows right now (a running task, fullscreen, a stroke, a dialog)."""
        return (self.tab_busy(tab) or tab.installing_update or tab.fullscreen.active
                or tab.view.pen.page is not None or QApplication.activeModalWidget() is not None)

    def can_move(self, tab, notify=True):
        if self.move_busy(tab):
            if notify:
                tab.notice.showMessage(MOVE_REFUSED, 4000)
            return False
        return True

    def move_tab(self, tab, host, index=-1):
        """Move `tab` into `host` at `index` (a tab bar index; -1 or past the end appends).

        The tab keeps its document, undo history, page, zoom and search. A
        window left without tabs closes on the next event-loop turn, never
        inside a running drag.
        """
        source = self.host_of(tab)
        if source is None or host is None or host not in self.hosts:
            return False
        if not self.can_move(tab):
            return False
        count = host.bar.count()
        if index is None or index < 0 or index > count:
            index = count
        if source is host:
            # A drop back on its own bar only reorders.
            start = host.bar.index_of(tab)
            target = max(0, min(count-1, index-1 if index > start else index))
            if target != start:
                host.bar.moveTab(start, target)
            host.bar.setTabVisible(host.bar.index_of(tab), True)
            host.set_current(tab)
            return True
        if not tab.prepare_for_move():
            return False
        source.take_tab(tab)
        tab.detached_from = None
        host.add_tab(tab, index, activate=True)
        self.settle_moved(tab, host)
        if not source.tabs():
            QTimer.singleShot(0, lambda: self.close_emptied(source))
        return True

    def begin_drag(self):
        self.drags += 1

    def end_drag(self):
        """A tab drag is over: windows it emptied may close now (on the next turn)."""
        self.drags = max(0, self.drags - 1)
        if not self.drags:
            pending, self.pending_empty = self.pending_empty, []
            for host in pending:
                QTimer.singleShot(0, lambda host=host: self.close_emptied(host))

    def close_emptied(self, host):
        if self.drags:
            # The platform's drag loop may run timers; the drag source must outlive it.
            if host not in self.pending_empty:
                self.pending_empty.append(host)
            return
        if host in self.hosts and not host.tabs():
            host.close()

    def settle_moved(self, tab, host):
        """Bring the window that now holds `tab` forward and draw the tab there."""
        self.bring_forward(host)
        if tab.document.page_count:
            tab.view.schedule_render()
            tab.thumbnails.timer.start(0)
        (tab.view if tab.document.page_count else tab).setFocus(Qt.FocusReason.OtherFocusReason)

    def place_host(self, host, global_pos):
        """Put a window under the pointer, kept inside the available area of that screen."""
        screen = QGuiApplication.screenAt(global_pos) or host.screen()
        frame = host.frameGeometry()
        decoration = frame.size() - host.size()
        if screen is not None:
            area = screen.availableGeometry()
            fit = (area.size() - decoration).expandedTo(host.minimumSize())
            if host.width() > fit.width() or host.height() > fit.height():
                host.resize(host.size().boundedTo(fit))
                frame = host.frameGeometry()
        top_left = global_pos - QPoint(min(GRAB_OFFSET.x(), frame.width()//4), GRAB_OFFSET.y())
        if screen is not None:
            x = max(area.left(), min(top_left.x(), area.right() - frame.width() + 1))
            y = max(area.top(), min(top_left.y(), area.bottom() - frame.height() + 1))
            top_left = QPoint(x, y)
        host.move(top_left)

    def return_destination(self, tab):
        origin = tab.detached_from
        if origin is not None:
            host = origin[0]()
            if host in self.hosts:
                return host, origin[1]
        return None

    def detach_to_new_window(self, tab, global_pos=None):
        """Give `tab` a window of its own, the size of the one it leaves; return that window.

        A window holding only this tab is moved to the pointer instead.
        """
        source = self.host_of(tab)
        if source is None or not self.can_move(tab):
            return None
        if len(source.tabs()) == 1:
            if global_pos is not None:
                if source.isMaximized() or source.isFullScreen():
                    source.showNormal()
                self.place_host(source, global_pos)
            self.settle_moved(tab, source)
            return source
        if not tab.prepare_for_move():
            return None
        rect = source.normalGeometry() if source.isMaximized() or source.isFullScreen() else source.geometry()
        host = self.new_host()
        host.resize(rect.size())
        tab.detached_from = (weakref.ref(source), source.bar.index_of(tab))
        source.take_tab(tab)
        host.add_tab(tab)
        # Shown first, then moved, so a screen with another scale places it right.
        host.show()
        if global_pos is not None:
            self.place_host(host, global_pos)
        self.settle_moved(tab, host)
        return host

    # State shared by all tabs.
    def tab_busy(self, tab):
        return bool(tab.worker) or tab.loading is not None

    def any_busy(self):
        return any(self.tab_busy(tab) for tab in self.all_tabs())

    def claim_intro(self, tab):
        """Only the first tab of a session may show the first-run introduction."""
        if self.smoke or self.intro_owner is not None:
            return False
        self.intro_owner = tab
        return True

    # Updates: one service; the owner tab shows its notification and prompts.
    def ensure_updates(self, service=None):
        if self.updates is not None:
            return self.updates
        if service is None:
            from .updates import UpdateService
            folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))/'updates'
            service = UpdateService(self.settings, folder, parent=self)
        self.updates = service
        service.start()
        from . import agent
        agent.ensure(self.settings)
        for tab in self.all_tabs():
            self.attach_tab(tab)
        return service

    def attach_tab(self, tab):
        if self.updates is None or tab.updates is self.updates:
            return
        owner = self.update_owner is None
        tab.start_updates(self.updates, ui=owner, start=False)
        if owner:
            self.update_owner = tab
            if self.update_now:
                tab.update_now, self.update_now = True, False

    def release_updates(self, tab):
        """Stop `tab` following the service; hand the prompts on, or shut the service down."""
        if tab.updates is None:
            return
        owner = tab is self.update_owner
        offered, checked = tab.update_offered, tab.update_checked
        tab.release_updates()
        others = [other for other in self.all_tabs() if other is not tab and other.updates is self.updates]
        if owner:
            self.update_owner = None
            if others:
                active = self.active_tab()
                successor = active if active in others else others[0]
                successor.release_updates()
                successor.update_offered = successor.update_offered or offered
                successor.update_checked = successor.update_checked or checked
                successor.start_updates(self.updates, ui=True, start=False)
                self.update_owner = successor
        if not others and self.updates is not None:
            self.updates.shutdown()
            self.updates = None
