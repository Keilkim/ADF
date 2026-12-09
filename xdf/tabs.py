"""Document tabs: one DocumentHost window holds MainWindow pages behind a tab bar.

The tab bar is the source of truth for order; each tab's MainWindow is kept
in the host's stack and shown with setCurrentWidget. A DocumentHost is never
a MainWindow, so code that looks for document windows keeps its meaning.
"""
import itertools
import json
import os
from pathlib import Path
import sys
import time

from PySide6.QtCore import QByteArray, QEvent, QMimeData, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QDrag, QGuiApplication, QIcon, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QMainWindow, QMenu, QMessageBox,
                               QStackedWidget, QStyle, QTabBar, QToolButton, QToolTip, QVBoxLayout, QWidget)

from .brand import ACCENT

# Mime type of a dragged tab. It carries only {pid, tab serial}, never URLs,
# so no other program (or a page view) mistakes a tab for files.
TAB_MIME = 'application/x-xdf-tab'
DIRTY_COLOR = '#d93025'
BLANK_TITLE = '새 탭'
DRAG_PIXMAP_WIDTH = 320
SERIALS = itertools.count(1)


def pdf_paths(mime):
    """Local .pdf paths carried by a drag, in order."""
    if mime is None or not mime.hasUrls():
        return []
    return [url.toLocalFile() for url in mime.urls()
            if url.isLocalFile() and url.toLocalFile().lower().endswith('.pdf')]


# Tab drag-out and drag-back. QDrag.exec cannot run offscreen, so every
# decision around it is a plain function that the tests call directly.
def tab_serial(tab):
    """A process-unique number for a tab, given on first use."""
    serial = getattr(tab, 'tab_serial', None)
    if serial is None:
        serial = tab.tab_serial = next(SERIALS)
    return serial


def tear_off_distance(bar_height, start_distance=None):
    """How far from the bar's middle the pointer goes before a tab leaves the bar."""
    if start_distance is None:
        start_distance = QApplication.startDragDistance()
    return bar_height/2 + max(24, 3*start_distance)


def tears_off(y, bar_height, start_distance=None):
    """Whether a press-and-move at height `y` (bar coordinates) pulls the tab out."""
    return abs(y - bar_height/2) > tear_off_distance(bar_height, start_distance)


def tab_mime(tab, pid=None):
    mime = QMimeData()
    payload = {'pid': os.getpid() if pid is None else pid, 'tab': tab_serial(tab)}
    mime.setData(TAB_MIME, QByteArray(json.dumps(payload).encode('utf-8')))
    return mime


def tab_payload(mime):
    """The {pid, tab} a tab drag carries, or None for anything else."""
    if mime is None or not mime.hasFormat(TAB_MIME) or mime.hasUrls():
        return None
    try:
        payload = json.loads(bytes(mime.data(TAB_MIME)).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get('pid'), int) or not isinstance(payload.get('tab'), int):
        return None
    return payload


def dragged_tab(mime, source, manager):
    """The tab a drop would move: only a tab dragged from a tab bar of this process."""
    payload = tab_payload(mime)
    if payload is None or manager is None or payload['pid'] != os.getpid():
        return None
    tab = manager.tab_by_serial(payload['tab'])
    if tab is None:
        return None
    if source is None:
        # Native drag backends can omit the QObject source. Only accept the
        # missing source while this exact tab is in its own bar's drag loop.
        bar = manager.host_of(tab).bar
        return tab if bar.dragging is tab else None
    if not isinstance(source, DocumentTabBar) or source.index_of(tab) < 0:
        return None
    return tab


def drag_outcome(action, button_down, window_under_cursor):
    """What a finished tab drag does: 'dropped', 'tear' (a new window) or 'restore'.

    A drop nobody took tears the tab off only when the button was really
    released (Esc leaves it pressed) and the pointer is not over an XDF window.
    Drops on a document window are handled by DocumentHost.
    """
    if action != Qt.DropAction.IgnoreAction:
        return 'dropped'
    if button_down or isinstance(window_under_cursor, DocumentHost):
        return 'restore'
    return 'tear'


def left_button_down():
    """The physical state of the primary button, which QDrag's own state does not show after Esc."""
    if sys.platform == 'win32':
        try:
            import ctypes
            user32 = ctypes.windll.user32
            key = 0x02 if user32.GetSystemMetrics(23) else 0x01   # SM_SWAPBUTTON: VK_RBUTTON / VK_LBUTTON
            return bool(user32.GetAsyncKeyState(key) & 0x8000)
        except (AttributeError, OSError):
            pass
    return bool(QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton)


class TabSpinner(QWidget):
    """A small spinner for a tab that is still opening its PDF."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self.setAccessibleName('문서를 여는 중')
        self.started = time.monotonic()
        self.timer = QTimer(self)
        self.timer.setInterval(40)
        self.timer.timeout.connect(self.update)

    def showEvent(self, event):
        from .fullscreen import motion_enabled
        if motion_enabled():
            self.timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        ring = QRectF(2.5, 2.5, 11, 11)
        painter.setPen(QPen(QColor('#dfe3e9'), 2))
        painter.drawEllipse(ring)
        painter.setPen(QPen(QColor(ACCENT), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        angle = -int((time.monotonic()-self.started)*270) if self.timer.isActive() else 90
        painter.drawArc(ring, angle*16, 105*16)


class DocumentTabBar(QTabBar):
    """Tabs of one DocumentHost; tabData(i) is the MainWindow shown for tab i."""
    filesDropped = Signal(list, int)      # PDF paths, insert index
    newTabRequested = Signal()            # a double click on the empty part of the bar
    closeOthersRequested = Signal(object)
    closeRightRequested = Signal(object)
    detachRequested = Signal(object)      # '새 창으로 분리'

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('documentTabs')
        close_hint = self.style().styleHint(QStyle.StyleHint.SH_TabBar_CloseButtonPosition, None, self)
        self.close_side = QTabBar.ButtonPosition(close_hint)
        self.spinner_side = (QTabBar.ButtonPosition.LeftSide if self.close_side == QTabBar.ButtonPosition.RightSide
                             else QTabBar.ButtonPosition.RightSide)
        self.setMovable(True)
        self.setTabsClosable(True)
        self.setDocumentMode(True)
        self.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.setUsesScrollButtons(True)
        self.setChangeCurrentOnDrag(True)
        self.setExpanding(False)
        self.setDrawBase(False)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setIconSize(QSize(16, 16))
        self.drop_index = None
        self.press_tab = None             # the tab under a left press, followed through QTabBar's own moves
        self.dragging = None              # the tab out on a QDrag

    def tabInserted(self, index):
        super().tabInserted(index)
        button = self.tabButton(index, self.close_side)
        if button is not None:
            button.setObjectName('tabCloseButton')
            button.setFixedSize(32, 20)
            button.setToolTip('')
            button.setAccessibleName('탭 닫기')
            button.installEventFilter(self)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.Enter, QEvent.Type.ToolTip) and watched.objectName() == 'tabCloseButton':
            # The tab label may already be showing its file path.
            QToolTip.hideText()
            if kind == QEvent.Type.ToolTip:
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def manager(self):
        return getattr(self.window(), 'manager', None)

    def tab(self, index):
        return self.tabData(index) if 0 <= index < self.count() else None

    def index_of(self, tab):
        for index in range(self.count()):
            if self.tabData(index) is tab:
                return index
        return -1

    def tabSizeHint(self, index):
        size = super().tabSizeHint(index)
        return QSize(max(140, min(240, size.width())), size.height())

    # Pulling a tab out of the bar.
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.press_tab = self.tab(self.tabAt(event.position().toPoint()))
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        tab = self.press_tab
        pos = event.position()
        margin = QApplication.startDragDistance()
        outside = tears_off(pos.y(), self.height()) or pos.x() < -margin or pos.x() > self.width() + margin
        if (tab is not None and self.dragging is None and event.buttons() & Qt.MouseButton.LeftButton
                and self.manager() is not None and outside):
            self.press_tab = None
            # QTabBar ends its own sliding move on a release; give it one first.
            release = QMouseEvent(QEvent.Type.MouseButtonRelease, event.position(), event.globalPosition(),
                                  Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, event.modifiers())
            super().mouseReleaseEvent(release)
            self.drag_tab(tab)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def drag_pixmap(self, tab):
        pixmap = tab.grab()
        if pixmap.width() > DRAG_PIXMAP_WIDTH:
            pixmap = pixmap.scaledToWidth(DRAG_PIXMAP_WIDTH, Qt.TransformationMode.SmoothTransformation)
        return pixmap

    def drag_tab(self, tab):
        """Run the QDrag for `tab`; afterwards tear it off, or show it again where it was."""
        manager = self.manager()
        if manager is None or self.index_of(tab) < 0:
            return
        if not manager.can_move(tab) or not tab.prepare_for_move():
            return
        drag = QDrag(self)
        drag.setMimeData(tab_mime(tab))
        pixmap = self.drag_pixmap(tab)
        drag.setPixmap(pixmap)
        drag.setHotSpot(QPoint(min(pixmap.width()//2, 60), 12))
        self.dragging = tab
        self.setTabVisible(self.index_of(tab), False)
        manager.begin_drag()
        try:
            action = drag.exec(Qt.DropAction.MoveAction)
        finally:
            self.dragging = None
            # A window the drop emptied (maybe this one) closes on a later turn, not inside exec.
            manager.end_drag()
        position = QCursor.pos()
        outcome = drag_outcome(action, left_button_down(), QApplication.topLevelAt(position))
        index = self.index_of(tab)
        if index >= 0:
            # Still ours (Esc, a refused drop, or a tear-off still to come).
            self.setTabVisible(index, True)
            host = self.window()
            if isinstance(host, DocumentHost):
                host.set_current(tab)
        if outcome == 'tear' and index >= 0:
            manager.detach_to_new_window(tab, position)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.press_tab = None
        if event.button() == Qt.MouseButton.MiddleButton:
            index = self.tabAt(event.position().toPoint())
            if index >= 0:
                self.tabCloseRequested.emit(index)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.tabAt(event.position().toPoint()) < 0:
            self.newTabRequested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def context_menu(self, index):
        tab = self.tab(index)
        menu = QMenu(self)
        close = menu.addAction('탭 닫기')
        others = menu.addAction('다른 탭 닫기')
        right = menu.addAction('오른쪽 탭 닫기')
        menu.addSeparator()
        detach = menu.addAction('새 창으로 분리')
        manager = self.manager()
        destination = manager.return_destination(tab) if manager is not None else None
        if destination is not None:
            reattach = menu.addAction('원래 창으로 복귀')
            reattach.triggered.connect(lambda: manager.move_tab(tab, *destination))
        copy = menu.addAction('경로 복사')
        others.setEnabled(self.count() > 1)
        right.setEnabled(index < self.count()-1)
        detach.setEnabled(self.count() > 1)
        path = tab_path(tab)
        copy.setEnabled(bool(path))
        close.triggered.connect(lambda: self.tabCloseRequested.emit(self.index_of(tab)))
        others.triggered.connect(lambda: self.closeOthersRequested.emit(tab))
        right.triggered.connect(lambda: self.closeRightRequested.emit(tab))
        detach.triggered.connect(lambda: self.detachRequested.emit(tab))
        copy.triggered.connect(lambda: QGuiApplication.clipboard().setText(str(Path(path))))
        return menu

    def contextMenuEvent(self, event):
        index = self.tabAt(event.pos())
        if index < 0:
            return super().contextMenuEvent(event)
        menu = self.context_menu(index)
        menu.exec(event.globalPos())
        menu.deleteLater()

    # PDFs dropped on the strip open as tabs where they are dropped.
    def insert_index(self, pos):
        index = self.tabAt(pos)
        if index < 0:
            return self.count()
        rect = self.tabRect(index)
        return index + (1 if pos.x() > rect.center().x() else 0)

    def dragged_tab(self, event):
        return dragged_tab(event.mimeData(), event.source(), self.manager())

    def set_drop_index(self, index):
        if index != self.drop_index:
            self.drop_index = index
            self.update()

    def indicator_x(self, index):
        """Where the insert line for `index` goes, between visible tabs."""
        visible = [i for i in range(self.count()) if self.isTabVisible(i)]
        if not visible:
            return 1
        after = [i for i in visible if i >= index]
        if after:
            return max(1, self.tabRect(after[0]).left())
        return min(self.width()-1, self.tabRect(visible[-1]).right() + 1)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.drop_index is None:
            return
        painter = QPainter(self)
        x = self.indicator_x(self.drop_index)
        painter.fillRect(x-1, 2, 2, self.height()-4, QColor(ACCENT))
        painter.end()

    def drag_accept(self, event):
        """Accept a tab from this process (moved) or PDFs (opened); the line shows where."""
        if self.dragged_tab(event) is not None:
            self.set_drop_index(self.insert_index(event.position().toPoint()))
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        elif pdf_paths(event.mimeData()):
            self.set_drop_index(self.insert_index(event.position().toPoint()))
            event.acceptProposedAction()
        else:
            self.set_drop_index(None)
            event.ignore()

    def dragEnterEvent(self, event):
        self.drag_accept(event)

    def dragMoveEvent(self, event):
        self.drag_accept(event)

    def dragLeaveEvent(self, event):
        self.set_drop_index(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.set_drop_index(None)
        index = self.insert_index(event.position().toPoint())
        tab = self.dragged_tab(event)
        if tab is not None:
            host = self.window()
            if self.manager().move_tab(tab, host, index):
                event.setDropAction(Qt.DropAction.MoveAction)
                event.accept()
            else:
                event.setDropAction(Qt.DropAction.IgnoreAction)
                event.ignore()
            return
        paths = pdf_paths(event.mimeData())
        if not paths:
            event.ignore()
            return
        self.filesDropped.emit(paths, index)
        event.acceptProposedAction()


def tab_path(tab):
    """The file a tab shows, or the one it is opening."""
    if tab is None:
        return None
    return tab.document.path or getattr(tab, 'loading_path', None)


def tab_label(tab):
    if tab.document.page_count:
        return tab.document_name()
    if getattr(tab, 'loading_path', None):
        return Path(tab.loading_path).name
    return BLANK_TITLE


class DocumentHost(QMainWindow):
    """A window of document tabs; the WindowManager creates and tracks it."""
    closed = Signal(object)
    activated = Signal(object)

    def __init__(self, manager=None):
        super().__init__()
        self.manager = manager
        self.tab_fullscreen = False
        self.title_connections = {}
        from .app import resource_path
        self.setWindowTitle('XDF — 문서 작업, 가볍게')
        self.setWindowIcon(QIcon(str(resource_path('assets/xdf.ico'))))
        self.resize(1320, 900)
        self.setMinimumSize(1020, 700)
        self.setAcceptDrops(True)
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.strip = QFrame()
        self.strip.setObjectName('tabStrip')
        row = QHBoxLayout(self.strip)
        row.setContentsMargins(8, 6, 8, 0)
        row.setSpacing(2)
        self.bar = DocumentTabBar(self.strip)
        row.addWidget(self.bar, 0, Qt.AlignmentFlag.AlignBottom)
        self.new_button = QToolButton(self.strip)
        self.new_button.setObjectName('newTabButton')
        from .theme import icon
        self.new_button.setIcon(icon('plus'))
        self.new_button.setIconSize(QSize(16, 16))
        self.new_button.setAutoRaise(True)
        self.new_button.setToolTip('새 탭 (Ctrl+T)')
        self.new_button.setAccessibleName('새 탭')
        self.new_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.new_button.clicked.connect(self.request_new_tab)
        row.addWidget(self.new_button, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        layout.addWidget(self.strip)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.setCentralWidget(central)
        self.bar.currentChanged.connect(self.current_changed)
        self.bar.tabCloseRequested.connect(self.close_requested)
        self.bar.newTabRequested.connect(self.open_requested)
        self.bar.filesDropped.connect(self.open_dropped)
        self.bar.closeOthersRequested.connect(self.close_others)
        self.bar.closeRightRequested.connect(self.close_right)
        self.bar.detachRequested.connect(self.detach_requested)
        self.strip.hide()

    # Tabs.
    def tabs(self):
        return [self.bar.tabData(index) for index in range(self.bar.count())]

    def current_tab(self):
        return self.bar.tab(self.bar.currentIndex())

    def add_tab(self, tab, index=-1, activate=True):
        self.stack.addWidget(tab)
        index = self.bar.insertTab(index if index is not None else -1, tab_label(tab))
        self.bar.setTabData(index, tab)
        self.title_connections[tab] = tab.windowTitleChanged.connect(lambda _title, tab=tab: self.refresh_tab(tab))
        self.refresh_tab(tab)
        if activate or self.bar.count() == 1:
            self.set_current(tab)
        else:
            tab.set_tab_active(False)
        self.update_strip()
        return index

    def take_tab(self, tab):
        """Remove `tab` from this host without deleting it."""
        index = self.bar.index_of(tab)
        if index < 0:
            return None
        connection = self.title_connections.pop(tab, None)
        if connection is not None:
            tab.windowTitleChanged.disconnect(connection)
        spinner = self.bar.tabButton(index, self.bar.spinner_side)
        self.bar.removeTab(index)
        if spinner is not None:
            spinner.deleteLater()
        self.stack.removeWidget(tab)
        self.update_strip()
        return tab

    def set_current(self, tab):
        index = self.bar.index_of(tab)
        if index < 0:
            return
        if self.bar.currentIndex() == index:
            self.current_changed(index)
        else:
            self.bar.setCurrentIndex(index)

    def current_changed(self, index):
        tab = self.bar.tab(index)
        if tab is None:
            return
        for other in self.tabs():
            if other is not tab:
                if other.fullscreen.active:
                    # A tab opened from fullscreen (a drop, a merge) ends it first.
                    other.fullscreen.exit()
                other.set_tab_active(False)
        self.stack.setCurrentWidget(tab)
        tab.set_tab_active(True)
        self.setWindowTitle(tab.windowTitle())
        focus = tab.view if tab.document.page_count else tab
        focus.setFocus(Qt.FocusReason.OtherFocusReason)

    def refresh_tab(self, tab):
        index = self.bar.index_of(tab)
        if index < 0:
            return
        label = tab_label(tab)
        dirty = bool(tab.document.page_count and tab.document.dirty)
        self.bar.setTabText(index, ('● ' if dirty else '') + label)
        self.bar.setTabTextColor(index, QColor(DIRTY_COLOR) if dirty else QColor())
        path = tab_path(tab)
        self.bar.setTabToolTip(index, str(Path(path).resolve()) if path else BLANK_TITLE)
        loading = getattr(tab, 'loading', None) is not None
        spinner = self.bar.tabButton(index, self.bar.spinner_side)
        if loading and not isinstance(spinner, TabSpinner):
            self.bar.setTabButton(index, self.bar.spinner_side, TabSpinner())
        elif not loading and spinner is not None:
            self.bar.setTabButton(index, self.bar.spinner_side, None)
            spinner.deleteLater()
        if tab is self.current_tab():
            self.setWindowTitle(tab.windowTitle())
        self.update_strip()

    def update_strip(self):
        tabs = self.tabs()
        lone_blank = (len(tabs) == 1 and not tabs[0].document.page_count
                      and getattr(tabs[0], 'loading', None) is None and tabs[0].detached_from is None)
        self.strip.setVisible(bool(tabs) and not lone_blank and not self.tab_fullscreen)

    # Requests from the strip.
    def request_new_tab(self):
        if self.manager is not None:
            self.manager.new_tab(self)

    def open_requested(self):
        tab = self.current_tab()
        if tab is not None:
            tab.open_dialog()

    def open_dropped(self, paths, index):
        if self.manager is not None:
            self.manager.open_paths(paths, target=self, index=index)

    def close_requested(self, index):
        tab = self.bar.tab(index)
        if tab is not None and self.manager is not None:
            self.manager.close_tab(tab)

    def close_others(self, keep):
        for tab in [tab for tab in self.tabs() if tab is not keep]:
            if not self.manager.close_tab(tab):
                return

    def close_right(self, tab):
        index = self.bar.index_of(tab)
        for other in self.tabs()[index+1:]:
            if not self.manager.close_tab(other):
                return

    def detach_requested(self, tab):
        if self.manager is not None and self.bar.index_of(tab) >= 0:
            self.manager.detach_to_new_window(tab)

    # Fullscreen: FullscreenReader calls these on the window that holds the tab.
    def enter_tab_fullscreen(self):
        self.tab_fullscreen = True
        self.bar.setEnabled(False)
        self.update_strip()

    def exit_tab_fullscreen(self):
        self.tab_fullscreen = False
        self.bar.setEnabled(True)
        self.update_strip()

    def changeEvent(self, event):
        super().changeEvent(event)
        kind = event.type()
        if kind == QEvent.Type.WindowStateChange and not self.isFullScreen():
            tab = self.current_tab()
            if tab is not None and tab.fullscreen.active:
                QTimer.singleShot(0, tab, tab.fullscreen.exit)
        elif kind == QEvent.Type.ActivationChange and self.isActiveWindow():
            self.activated.emit(self)

    def dragEnterEvent(self, event):
        if dragged_tab(event.mimeData(), event.source(), self.manager) is not None:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        elif pdf_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def drop_tab(self, event, global_pos):
        tab = dragged_tab(event.mimeData(), event.source(), self.manager)
        if tab is None:
            event.ignore()
            return False
        on_strip = self.strip.isVisible() and self.strip.rect().contains(self.strip.mapFromGlobal(global_pos))
        if on_strip:
            index = self.bar.insert_index(self.bar.mapFromGlobal(global_pos))
            moved = self.manager.move_tab(tab, self, index)
        elif self.bar.index_of(tab) >= 0:
            moved = self.manager.detach_to_new_window(tab, global_pos) is not None
        else:
            moved = self.manager.move_tab(tab, self)
        if moved:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.setDropAction(Qt.DropAction.IgnoreAction)
            event.ignore()
        return True

    def dropEvent(self, event):
        if self.drop_tab(event, self.mapToGlobal(event.position().toPoint())):
            return
        paths = pdf_paths(event.mimeData())
        if paths:
            self.open_dropped(paths, self.bar.count())
            event.acceptProposedAction()

    # Closing.
    def ask_dirty_tabs(self, dirty):
        """One prompt for several unsaved documents: 'save', 'each', 'discard' or 'cancel'."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle('변경한 문서를 저장할까요?')
        box.setText(f'저장하지 않은 문서가 {len(dirty)}개 있습니다.')
        names = [tab.document_name() for tab in dirty]
        box.setInformativeText('\n'.join(names[:8]) + (f'\n외 {len(names)-8}개' if len(names) > 8 else ''))
        save = box.addButton('모두 저장', QMessageBox.ButtonRole.AcceptRole)
        each = box.addButton('하나씩 확인', QMessageBox.ButtonRole.ActionRole)
        discard = box.addButton('저장하지 않고 닫기', QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton('취소', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(save)
        box.setEscapeButton(cancel)
        box.exec()
        return {save: 'save', each: 'each', discard: 'discard'}.get(box.clickedButton(), 'cancel')

    def close_tabs(self, keep=None):
        """Close every tab but `keep`, asking about unsaved changes; False when one stays open."""
        tabs = [tab for tab in self.tabs() if tab is not keep]
        busy = [tab for tab in tabs if tab.worker]
        if busy:
            self.set_current(busy[0])
            busy[0].notice.showMessage('진행 중인 작업을 완료하거나 취소한 뒤 닫아주세요', 5000)
            return False
        dirty = [tab for tab in tabs if tab.document.page_count and tab.document.dirty]
        discard = False
        if len(dirty) >= 2:
            current = self.current_tab()
            if current in dirty:
                dirty.remove(current)
                dirty.insert(0, current)
            choice = self.ask_dirty_tabs(dirty)
            if choice == 'cancel':
                return False
            if choice == 'save':
                for tab in dirty:
                    self.set_current(tab)
                    if not tab.save():
                        return False
            discard = choice == 'discard'
        for tab in [tab for tab in self.tabs() if tab is not keep]:
            self.set_current(tab)
            tab.close_without_saving = discard
            try:
                closed = tab.close()
            finally:
                tab.close_without_saving = False
            if not closed:
                self.set_current(tab)
                return False
            if not tab.installing_update:
                self.take_tab(tab)
                tab.deleteLater()
        if keep is not None:
            self.set_current(keep)
        return True

    def document_tabs(self):
        """Tabs holding a document or loading one; a blank home tab is not one."""
        if self.manager is None:
            return self.tabs()
        return [tab for tab in self.tabs() if not self.manager.is_blank(tab)]

    def ask_close_scope(self):
        """With several documents, ask whether closing the window means 'tab', 'all' or 'cancel'."""
        documents = self.document_tabs()
        if len(documents) < 2:
            return 'all'
        current = self.current_tab()
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle('창 닫기')
        box.setText(f'이 창에 문서 {len(documents)}개가 열려 있습니다.')
        name = current.document_name() if current is not None else ''
        box.setInformativeText(f'지금 보는 「{name}」 탭만 닫을까요, 창과 모든 탭을 닫을까요?')
        only = box.addButton('이 탭만 닫기', QMessageBox.ButtonRole.AcceptRole)
        every = box.addButton(f'모든 탭 닫기 ({len(documents)}개)', QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton('취소', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(only)
        box.setEscapeButton(cancel)
        box.exec()
        return {only: 'tab', every: 'all'}.get(box.clickedButton(), 'cancel')

    def close_scope_chosen(self):
        """Ask how far a person's window close goes; True when the whole window should close."""
        scope = self.ask_close_scope()
        if scope == 'tab':
            tab = self.current_tab()
            if self.manager is not None and tab is not None:
                # The window stays and shows the next tab.
                self.manager.close_tab(tab)
        return scope == 'all'

    def request_close(self):
        """The 창 닫기 command: one tab or every tab. False when the window stays open."""
        # close() is not spontaneous, so closeEvent does not ask again.
        return self.close_scope_chosen() and self.close()

    def closeEvent(self, event):
        # A close from the window frame (X, Alt+F4) asks first; XDF's own
        # closes (updates, a window left empty) never stop to ask. Another
        # XDF closing this window for an update reaches here as a frame close.
        from .updates import closing_for_update
        if event.spontaneous() and not closing_for_update() and not self.close_scope_chosen():
            event.ignore()
            return
        if not self.close_tabs():
            event.ignore()
            return
        if self.manager is not None and not self.manager.smoke:
            self.manager.settings.setValue('geometry', self.saveGeometry())
        event.accept()
        self.closed.emit(self)
