"""The recent documents shown on the empty workspace."""
import os
from pathlib import Path

import pymupdf
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QGridLayout, QHBoxLayout, QLabel, QPushButton,
                               QScrollArea, QSizePolicy, QStackedWidget, QToolButton,
                               QVBoxLayout, QWidget)

from .theme import icon
from .viewer import page_pixmap

HISTORY_KEY = 'recent'
VIEW_KEY = 'home/recent_view'
HISTORY_LIMIT = 48
PAGE_SIZE = 8
PREVIEW_SIZE = QSize(190, 128)


def recent_paths(settings):
    """Read the same list of paths written by earlier versions of XDF."""
    paths = {}
    for value in settings.value(HISTORY_KEY, [], type=list):
        if isinstance(value, str) and value and '\0' not in value:
            path = os.path.normpath(value)
            paths.setdefault(os.path.normcase(path), path)
    return list(paths.values())[:HISTORY_LIMIT]


def remember_recent(settings, path):
    path = os.path.abspath(path)
    key = os.path.normcase(path)
    others = [p for p in recent_paths(settings) if os.path.normcase(p) != key]
    settings.setValue(HISTORY_KEY, [path, *others[:HISTORY_LIMIT-1]])


def first_page_preview(path):
    try:
        with pymupdf.open(path) as document:
            if not document.is_pdf or document.is_encrypted or not document.page_count:
                return None
            page = document[0]
            scale = min(PREVIEW_SIZE.width() / page.rect.width, PREVIEW_SIZE.height() / page.rect.height)
            preview = page_pixmap(page, scale * 2)
            preview.setDevicePixelRatio(2)
            return preview
    except (OSError, RuntimeError, ValueError, ZeroDivisionError):
        return None


class ElidedLabel(QLabel):
    def __init__(self, text, name):
        super().__init__(text)
        self.full_text = text
        self.setObjectName(name)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self.full_text, Qt.TextElideMode.ElideMiddle,
                                                  self.contentsRect().width()))


class RecentEntry(QToolButton):
    def __init__(self, path, gallery, parent):
        super().__init__(parent)
        self.path = path
        self.preview_pending = True
        self.preview_version = None
        source = Path(path)
        self.setObjectName('recentEntry')
        self.setToolTip(path)
        self.setAccessibleName(source.name)
        self.setAccessibleDescription(str(source.parent))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(3)
        self.preview = QLabel()
        self.preview.setObjectName('recentPreview')
        self.preview.setFixedHeight(148)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.preview.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.placeholder = icon('doc', '#728097').pixmap(24, 24)
        self.preview.setPixmap(self.placeholder)
        self.preview.setVisible(gallery)
        layout.addWidget(self.preview)
        layout.addWidget(ElidedLabel(source.name, 'recentName'))
        layout.addWidget(ElidedLabel(str(source.parent), 'recentPath'))

    def sizeHint(self):
        layout = self.layout()
        return layout.sizeHint() if layout is not None else super().sizeHint()

    def minimumSizeHint(self):
        layout = self.layout()
        return layout.minimumSize() if layout is not None else super().minimumSizeHint()

    def update_preview(self):
        self.preview_pending = False
        try:
            stat = Path(self.path).stat()
            version = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            version = None
        if version != self.preview_version:
            self.preview_version = version
            pixmap = first_page_preview(self.path) if version is not None else None
            self.preview.setPixmap(self.placeholder if pixmap is None else pixmap)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            event.accept()
        else:
            super().keyPressEvent(event)


class RecentDocuments(QStackedWidget):
    openRequested = Signal(str)
    viewChanged = Signal()

    def __init__(self, settings, empty):
        super().__init__()
        self.settings = settings
        self.paths = []
        self.entries = {}
        self.limit = PAGE_SIZE
        self.gallery = True
        self.setObjectName('emptyWorkspace')
        self.empty = empty
        self.addWidget(empty)
        self.recent = QWidget()
        layout = QVBoxLayout(self.recent)
        layout.setContentsMargins(36, 28, 36, 0)
        layout.setSpacing(16)

        header = QHBoxLayout()
        title = QLabel('최근 문서')
        title.setObjectName('recentHeading')
        header.addWidget(title)
        header.addStretch(1)
        views = QButtonGroup(self)
        self.view_buttons = {}
        for mode, label, glyph, hint in ((True, '갤러리', 'grid', '갤러리로 보기'),
                                         (False, '목록', 'list', '목록으로 보기')):
            button = QToolButton()
            button.setObjectName('recentView')
            button.setText(label)
            button.setToolTip(hint)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            button.setIcon(icon(glyph))
            button.setIconSize(QSize(17, 17))
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.clicked.connect(lambda _checked, mode=mode: self.set_view(mode))
            views.addButton(button)
            header.addWidget(button)
            self.view_buttons[mode] = button
        layout.addLayout(header)

        self.scroll = QScrollArea()
        self.scroll.setObjectName('recentScroll')
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.content.setObjectName('recentContent')
        content_layout = QVBoxLayout(self.content)
        content_layout.setContentsMargins(0, 0, 0, 24)
        content_layout.setSpacing(16)
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(16)
        content_layout.addLayout(self.grid)
        self.more = QPushButton('더 보기')
        self.more.setObjectName('recentMore')
        self.more.clicked.connect(self.show_more)
        content_layout.addWidget(self.more, 0, Qt.AlignmentFlag.AlignHCenter)
        content_layout.addStretch(1)
        self.scroll.setWidget(self.content)
        layout.addWidget(self.scroll, 1)
        self.addWidget(self.recent)

        self.columns = 0
        self.preview_timer = QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.timeout.connect(self.render_next_preview)
        self.scroll.viewport().installEventFilter(self)
        self.scroll.verticalScrollBar().valueChanged.connect(self.queue_previews)

    def showEvent(self, event):
        super().showEvent(event)
        for entry in self.entries.values():
            entry.preview_pending = True
        self.refresh()

    def hideEvent(self, event):
        self.preview_timer.stop()
        super().hideEvent(event)

    def refresh(self):
        if not self.isVisible():
            return
        paths = recent_paths(self.settings)
        gallery = self.settings.value(VIEW_KEY, 'gallery') != 'list'
        if (paths, gallery) != (self.paths, self.gallery):
            if gallery != self.gallery or not paths:
                self.scroll.verticalScrollBar().setValue(0)
            self.paths, self.gallery = paths, gallery
            if not paths:
                self.limit = PAGE_SIZE
            self.view_buttons[gallery].setChecked(True)
            self.setCurrentWidget(self.recent if paths else self.empty)
            self.update_entries()
        self.queue_previews()

    def set_view(self, gallery):
        if gallery == self.gallery:
            return
        self.settings.setValue(VIEW_KEY, 'gallery' if gallery else 'list')
        self.settings.sync()
        self.refresh()
        self.viewChanged.emit()

    def show_more(self):
        previous = len(self.entries)
        if previous >= len(self.paths):
            return
        self.limit += PAGE_SIZE
        self.update_entries()
        first_added = self.entries[self.paths[previous]]
        first_added.setFocus(Qt.FocusReason.OtherFocusReason)
        QTimer.singleShot(0, first_added, lambda: self.scroll.ensureWidgetVisible(first_added, 0, 12))

    def update_entries(self):
        shown = self.paths[:self.limit]
        old, self.entries = self.entries, {}
        for path in shown:
            entry = old.pop(path, None)
            if entry is None:
                entry = RecentEntry(path, self.gallery, self.content)
                entry.clicked.connect(lambda _checked, path=path: self.openRequested.emit(path))
                entry.show()
            entry.preview.setVisible(self.gallery)
            self.entries[path] = entry
        for entry in old.values():
            entry.hide()
            entry.deleteLater()
        self.more.setVisible(len(shown) < len(self.paths))
        self.reflow(self.scroll.viewport().width())
        focus_order = [*self.view_buttons.values(), *self.entries.values(), self.more]
        for previous, following in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(previous, following)

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            width = event.size().width()
            if self.column_count(width) != self.columns:
                self.reflow(width)
            self.queue_previews()
        return super().eventFilter(watched, event)

    def column_count(self, width):
        return max(1, min(4, (width + 16) // 224)) if self.gallery else 1

    def reflow(self, width):
        while self.grid.count():
            self.grid.takeAt(0)
        self.columns = self.column_count(width)
        self.grid.setVerticalSpacing(16 if self.gallery else 7)
        for column in range(4):
            self.grid.setColumnStretch(column, int(column < self.columns))
        for index, entry in enumerate(self.entries.values()):
            row, column = divmod(index, self.columns)
            self.grid.addWidget(entry, row, column)
        self.queue_previews()

    def queue_previews(self):
        if self.gallery and self.entries and self.scroll.isVisible() and not self.preview_timer.isActive():
            self.preview_timer.start(16)

    def render_next_preview(self):
        if not self.gallery or not self.scroll.isVisible():
            return
        viewport = self.scroll.viewport()
        visible = QRect(self.content.mapFrom(viewport, QPoint()), viewport.size())
        for entry in self.entries.values():
            if entry.preview_pending and entry.geometry().intersects(visible):
                # MuPDF stays on the GUI thread, one visible document per event turn.
                entry.update_preview()
                self.queue_previews()
                break
