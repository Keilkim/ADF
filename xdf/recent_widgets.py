"""The recent documents shown on the empty workspace."""
import os
from pathlib import Path

import pymupdf
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPainter
from PySide6.QtWidgets import (QButtonGroup, QGridLayout, QHBoxLayout, QLabel,
                               QScrollArea, QSizePolicy, QStackedWidget, QToolButton,
                               QVBoxLayout, QWidget)

from .theme import ACCENT, icon
from .viewer import page_pixmap

HISTORY_KEY = 'recent'
VIEW_KEY = 'home/recent_view'
HISTORY_LIMIT = 48
GALLERY_COLUMNS = 5
GALLERY_ROWS = 2
VISIBLE_RECENT = GALLERY_COLUMNS * GALLERY_ROWS
MIN_PREVIEW_SIDE = 160
PREVIEW_PIXELS = 768
PREVIEW_INSET = 12
GALLERY_GAP = 12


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
            bounds = page.rect
            if bounds.is_empty or bounds.is_infinite:
                return None
            return page_pixmap(page, PREVIEW_PIXELS / max(bounds.width, bounds.height))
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


class RecentPreview(QWidget):
    def __init__(self):
        super().__init__()
        self.page = None
        self.placeholder = icon('doc', '#728097').pixmap(24, 24)
        self.setObjectName('recentPreview')
        self.setMinimumHeight(MIN_PREVIEW_SIDE)
        self.setContentsMargins(PREVIEW_INSET, PREVIEW_INSET, PREVIEW_INSET, PREVIEW_INSET)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_page(self, pixmap):
        self.page = pixmap
        self.update()

    def paintEvent(self, event):
        bounds = self.contentsRect()
        if bounds.isEmpty():
            return
        if self.page is None:
            pixmap = self.placeholder
            size = pixmap.deviceIndependentSize().toSize()
        else:
            pixmap = self.page
            size = pixmap.size().scaled(bounds.size(), Qt.AspectRatioMode.KeepAspectRatio)
            size = size.expandedTo(QSize(1, 1))
        target = QRect(QPoint(), size)
        target.moveCenter(bounds.center())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(target, pixmap)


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
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        self.preview = RecentPreview()
        layout.addWidget(self.preview, 1)
        self.filename = ElidedLabel(source.name, 'recentName')
        layout.addWidget(self.filename)
        layout.addWidget(ElidedLabel(str(source.parent), 'recentPath'))
        self.set_gallery(gallery)

    def set_gallery(self, gallery):
        self.preview.setVisible(gallery)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding if gallery else QSizePolicy.Policy.Fixed)

    def update_filename(self, hovered):
        color = f'color: {ACCENT};' if hovered and self.isEnabled() else ''
        focus = 'text-decoration: underline;' if self.hasFocus() else ''
        self.filename.setStyleSheet(color + focus)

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
            self.preview.set_page(pixmap)

    def release_preview(self):
        if self.preview_version is not None:
            self.preview.set_page(None)
            self.preview_version = None
        self.preview_pending = True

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
        self.hovered_entry = None
        self.gallery = True
        self.setObjectName('emptyWorkspace')
        self.empty = empty
        self.addWidget(empty)
        self.recent = QWidget()
        layout = QVBoxLayout(self.recent)
        layout.setContentsMargins(24, 18, 24, 0)
        layout.setSpacing(10)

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
            view_icon = icon(glyph)
            view_icon.addPixmap(view_icon.pixmap(24, 24, QIcon.Mode.Active),
                                QIcon.Mode.Normal, QIcon.State.On)
            button.setIcon(view_icon)
            button.setIconSize(QSize(17, 17))
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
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
        self.grid = QGridLayout(self.content)
        self.grid.setContentsMargins(0, 0, 0, 24)
        self.grid.setHorizontalSpacing(GALLERY_GAP)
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
        # Previews stay in memory with their file version; showing home again
        # re-renders only the visible files that changed on disk.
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

    def update_entries(self):
        shown = self.paths[:VISIBLE_RECENT]
        old, self.entries = self.entries, {}
        for path in shown:
            entry = old.pop(path, None)
            if entry is None:
                entry = RecentEntry(path, self.gallery, self.content)
                entry.installEventFilter(self)
                entry.clicked.connect(lambda _checked, path=path: self.openRequested.emit(path))
                entry.show()
            else:
                entry.set_gallery(self.gallery)
            if not self.gallery:
                entry.release_preview()
            self.entries[path] = entry
        for entry in old.values():
            entry.hide()
            entry.deleteLater()
        self.reflow(self.scroll.viewport().width())
        focus_order = [*self.view_buttons.values(), *self.entries.values()]
        for previous, following in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(previous, following)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.Type.Resize and watched is self.scroll.viewport():
            width = event.size().width()
            if self.column_count(width) != self.columns:
                self.reflow(width)
            self.queue_previews()
        elif isinstance(watched, RecentEntry):
            if kind == QEvent.Type.Enter:
                if self.hovered_entry is not None and self.hovered_entry is not watched:
                    self.hovered_entry.update_filename(False)
                self.hovered_entry = watched
            elif kind in (QEvent.Type.Leave, QEvent.Type.Hide) and self.hovered_entry is watched:
                self.hovered_entry = None
            if kind in (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.EnabledChange,
                        QEvent.Type.FocusIn, QEvent.Type.FocusOut):
                watched.update_filename(watched is self.hovered_entry)
        return super().eventFilter(watched, event)

    def column_count(self, width):
        if not self.gallery:
            return 1
        return max(1, min(GALLERY_COLUMNS, (width + GALLERY_GAP) // (MIN_PREVIEW_SIDE + GALLERY_GAP)))

    def reflow(self, width):
        while self.grid.count():
            self.grid.takeAt(0)
        self.columns = self.column_count(width)
        self.grid.setAlignment(Qt.AlignmentFlag(0) if self.gallery else Qt.AlignmentFlag.AlignTop)
        self.grid.setVerticalSpacing(GALLERY_GAP if self.gallery else 7)
        # Keep a short history on the same grid as a full gallery.
        rows = max(GALLERY_ROWS, (len(self.entries) + self.columns - 1) // self.columns)
        for column in range(GALLERY_COLUMNS):
            self.grid.setColumnStretch(column, int(column < self.columns))
        for row in range(max(rows, self.grid.rowCount())):
            self.grid.setRowStretch(row, int(self.gallery and row < rows))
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
