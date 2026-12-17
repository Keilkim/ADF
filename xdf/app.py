from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import traceback
from uuid import uuid4

import pymupdf
from PySide6.QtCore import Qt, QSize, QTimer, QSettings, QStandardPaths, QUrl, QProcess, QByteArray, QBuffer, QIODevice, QEvent, QObject, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QDesktopServices, QFont, QFontDatabase, QIcon, QKeySequence, QPixmap, QPainter, QPageSize, QPageLayout
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QToolButton, QButtonGroup, QStackedWidget, QFrame,
    QComboBox, QLineEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QFontComboBox, QFileDialog, QMessageBox, QInputDialog, QMenu,
    QProgressDialog, QDialog, QDialogButtonBox, QFormLayout, QCheckBox)
from PySide6.QtPrintSupport import QPrinter, QPrintDialog

from .document import PdfDocument, merge_pdfs, split_pdf, compress_pdf, extract_pdf
from . import __version__, pinch
from .theme import IconPushButton, apply_theme, icon
from .brand import NAME, ACCENT_PDF
from .viewer import PdfView, ThumbnailList, page_pixmap
from .recent_widgets import HISTORY_KEY, RecentDocuments, remember_recent
from .sidebar_widgets import PageSidebar
from .fonts import original_font, installed_font, normal_name
from .private_files import restrict_worker_directory as _restrict_worker_directory


def resource_path(name):
    return Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent)) / name


def updates_supported():
    """Installed builds update themselves; source runs and copied folders do not."""
    if not getattr(sys, 'frozen', False):
        return False
    if sys.platform == 'win32':
        return (Path(sys.executable).parent/'unins000.exe').is_file()
    return sys.platform == 'darwin'


def sample_pdf(path):
    doc = pymupdf.open()
    accent = ACCENT_PDF
    from .dialogs import resolve_font_file
    # Embed TrueType Korean fonts so the sample stays editable with its own font.
    # Apple SD Gothic Neo is CID-keyed CFF, which fonts.py does not reuse.
    fontfile = resolve_font_file('Malgun Gothic' if sys.platform=='win32' else 'AppleGothic')
    fontname = 'adfkorean' if fontfile else 'korea'
    content = [
        ('문서 작업, 가볍게.', 'XDF 시작 안내', [
            '익숙한 PDF 그대로. 필요한 편집을 한곳에서.',
            '문서를 열고, 페이지를 정리하고, 새 파일로 저장하세요.',
            '모든 작업은 이 컴퓨터 안에서 처리됩니다.']),
        ('페이지를 정리하세요.', '01  페이지 편집', [
            '왼쪽 썸네일을 드래그하면 순서가 바뀝니다.',
            'Ctrl 또는 Shift를 누르면 여러 페이지를 선택할 수 있습니다.',
            '회전, 교체, 삭제, 빈 페이지 추가를 사용해 보세요.',
            'Ctrl+Z로 되돌릴 수 있습니다.']),
        ('한 번에 마무리하세요.', '02  문서 도구', [
            '여러 PDF를 합치거나 원하는 페이지를 따로 저장하세요.',
            '페이지 번호와 도장 이미지를 넣을 수 있습니다.',
            '저용량 저장으로 이미지 품질과 파일 크기를 조절하세요.',
            '다른 이름으로 저장하면 원본은 그대로 남습니다.']),
    ]
    for i, (title, eyebrow, paragraphs) in enumerate(content):
        p = doc.new_page(width=595, height=842)
        if fontfile:
            p.insert_font(fontname=fontname,fontfile=fontfile)
        p.draw_rect(pymupdf.Rect(0,0,595,12), color=None, fill=accent)
        p.insert_text((52,72), 'XDF / WORK WITH DOCUMENTS', fontsize=10, color=accent)
        p.insert_text((52,158), eyebrow, fontname=fontname, fontsize=12, color=accent)
        p.insert_text((52,218), title, fontname=fontname, fontsize=31, color=(.13,.17,.23))
        p.draw_line((52,255),(543,255), color=(.85,.88,.92))
        for j, text in enumerate(paragraphs):
            p.insert_text((52,305+j*36), text, fontname=fontname, fontsize=12, color=(.32,.37,.44))
        p.draw_rect(pymupdf.Rect(52,525,543,670), color=None, fill=(1,.94,.92))
        p.insert_text((76,563), 'LOCAL. SIMPLE. PDF.', fontsize=17, color=accent)
        p.insert_text((76,603), '로그인 없이, 업로드 없이, 표준 PDF로.', fontname=fontname, fontsize=12, color=(.32,.37,.44))
        p.insert_text((52,790), 'XDF  /  시작 안내', fontname=fontname, fontsize=9, color=(.5,.55,.62))
        p.insert_text((524,790), f'{i+1:02}', fontsize=10, color=accent)
    doc.subset_fonts()
    doc.save(path, garbage=4, deflate=True)
    doc.close()


class DocumentFontCombo(QComboBox):
    """Show the real PDF font name while Qt uses an isolated preview family."""
    currentFontChanged = Signal(QFont)

    def __init__(self):
        super().__init__()
        for family in QFontDatabase.families():
            if not family.startswith('ADFDocument'):
                self.addItem(family, family)
        self.currentIndexChanged.connect(lambda _: self.currentFontChanged.emit(self.currentFont()))

    def currentFont(self):
        font = QFont(self.currentData() or self.currentText())
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        font.setStyleStrategy(QFont.StyleStrategy.NoFontMerging)
        font.setKerning(False)
        return font

    def setCurrentFont(self, font):
        index = self.findData(font.family())
        if index < 0:
            self.addItem(font.family(), font.family())
            index = self.count()-1
        self.setCurrentIndex(index)

    def setDocumentFont(self, source, family):
        self.clearDocumentFonts()
        self.insertItem(0, f'{source.label} ({source.source})', family)
        self.setCurrentIndex(0)

    def clearDocumentFonts(self):
        for index in range(self.count()-1, -1, -1):
            if str(self.itemData(index)).startswith('ADFDocument'):
                self.removeItem(index)


class ParagraphEditor(QTextEdit):
    applyRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptRichText(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setTabChangesFocus(True)
        self.setMinimumSize(1, 1)
        self.setStyleSheet('QTextEdit { background: transparent; border: none; padding: 0; }')
        self.document().setDocumentMargin(0)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.applyRequested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class AdaptiveToolbar(QFrame):
    """One toolbar that reflows its tool groups into two rows when needed."""

    def __init__(self, parent=None):
        from PySide6.QtWidgets import QSizePolicy

        super().__init__(parent)
        self.setObjectName('unifiedToolbar')
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(12, 5, 12, 5)
        self.rows.setSpacing(3)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.file_items = []
        self.edit_items = []
        self.tail_items = []
        self.edit_groups = [[]]
        self.dividers = []
        self.separator = QFrame()
        self.separator.setObjectName('toolbarSeparator')
        self.separator.setFrameShape(QFrame.Shape.VLine)
        self._two_rows = None
        self._arrangement = None

    def button(self, action, label, group='edit', icon_only=False, options=None):
        if options is not None:
            from .pen_widgets import ToolOptionsButton
            button = ToolOptionsButton(self)
            button.optionsRequested.connect(options)
            button.options.setAccessibleName(label+' 옵션')
            button.options.setToolTip(label+' 옵션')
        else:
            button = QToolButton(self)
        button.setDefaultAction(action)
        button.setAccessibleName(action.text())
        button.setText(label)
        # QAction changes otherwise restore its longer menu label on the button.
        action.changed.connect(lambda: button.setText(label))
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly if icon_only else Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        button.setAutoRaise(True)
        self._add(button, group)
        return button

    def widget(self, widget, group='tail'):
        self._add(widget, group)
        return widget

    def _add(self, widget, group):
        getattr(self, group + '_items').append(widget)
        if group == 'edit':
            self.edit_groups[-1].append(widget)

    def section(self):
        """Start the next group of editing tools, set apart by a faint divider."""
        if self.edit_groups[-1]:
            self.edit_groups.append([])

    def reflow(self, width):
        tool_groups = [group for group in self.edit_groups if group]
        while len(self.dividers) < len(tool_groups):
            divider = QFrame(self)
            divider.setObjectName('toolbarDivider')
            divider.setFrameShape(QFrame.Shape.VLine)
            divider.hide()
            self.dividers.append(divider)
        dividers = iter(self.dividers)

        def joined(row):
            widgets = []
            for group in row:
                widgets += ([next(dividers)] if widgets else []) + group
            return widgets

        gap = 12  # a divider with its margins
        items = self.file_items + self.edit_items + self.tail_items
        required = sum(widget.sizeHint().width() for widget in items) + len(items)*3 + len(tool_groups)*gap + 50
        two_rows = bool(tool_groups) and width < max(1180, required)
        if two_rows:
            groups = [self.file_items + [None] + self.tail_items]
            row, used = [], 0
            # Wrap only between groups so that related tools stay together.
            for group in tool_groups:
                size = sum(widget.sizeHint().width()+3 for widget in group)
                if row and used+gap+size > width-24:
                    groups.append(joined(row)+[None])
                    row, used = [], 0
                used += size + (gap if row else 0)
                row.append(group)
            groups.append(joined(row)+[None])
        else:
            groups = [self.file_items + ([self.separator] if tool_groups else []) + joined(tool_groups) + [None] + self.tail_items]
        arrangement = tuple(tuple(id(w) if w else 0 for w in row) for row in groups)
        if arrangement == self._arrangement:
            return
        self._arrangement = arrangement
        self._two_rows = two_rows
        while self.rows.count():
            row = self.rows.takeAt(0).layout()
            while row.count():
                item = row.takeAt(0)
                if item.widget():
                    item.widget().hide()
            row.deleteLater()
        for widgets in groups:
            row = QHBoxLayout()
            row.setSpacing(3)
            for widget in widgets:
                if widget is None:
                    row.addStretch()
                else:
                    row.addWidget(widget)
                    widget.show()
            self.rows.addLayout(row)
        self.setFixedHeight(46+38*(len(groups)-1))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow(event.size().width())


class MainWindow(QMainWindow):
    # Emitted with the LoadingSkeleton each time a PDF starts to open.
    loadingStarted = Signal(object)
    # Emitted once each load ends: True when the new document is shown.
    loadingEnded = Signal(bool)

    def __init__(self, smoke=False, manager=None):
        super().__init__()
        self.smoke = smoke
        # A WindowManager makes this window a tab of a DocumentHost; the manager
        # then decides geometry, the first-run introduction and updates.
        self.manager = manager
        self.detached_from = None
        self.close_without_saving = False
        self.floating_stamps_hidden = False
        self.view_unsettled = False
        if manager is not None:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.document = PdfDocument()
        if manager is not None:
            self.settings = manager.settings
        else:
            self.settings = QSettings('ADF', 'ADF') if not smoke else QSettings(str(Path(tempfile.gettempdir())/'adf-smoke-settings.ini'), QSettings.Format.IniFormat)
        self.intro_dialog = None
        self.help_dialogs = {}
        self.intro_timer = QTimer(self)
        self.intro_timer.setSingleShot(True)
        self.intro_timer.timeout.connect(self.show_first_run_intro)
        self.current = 0
        self.clip_text = ''
        self.image_data = None
        self.stamp_dock = None
        self.stamp_library = None
        self.stamp_temp = None
        self.active_stamp_id = None
        self.selected_image = None
        self.text_selection = None
        self.text_selection_dirty = False
        self._updating_text_controls = False
        self.worker = None
        self.worker_temp = None
        # While a PDF opens: its PdfLoader and path. loading_dialog is the
        # LoadingSkeleton then, so every "busy" check also covers loading.
        self.loading_dialog = None
        self.loading = None
        self.loading_path = None
        self.loading_result = None
        self.loading_return = 0
        self.loading_loop = None
        self.loading_reveal = QTimer(self)
        self.loading_reveal.setSingleShot(True)
        self.loading_reveal.timeout.connect(self.show_loading_page)
        self.markdown_progress = None
        self.search_matches = []
        self.search_index = -1
        self.search_page = 0
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.timeout.connect(self.search_step)
        # MuPDF reads passages here. An application-owned process embeds them.
        self.semantic_index = None
        self.semantic_service = None
        self.semantic_job = None
        self.semantic_query = None
        self.semantic_batches = None
        self.semantic_delay = QTimer(self)
        self.semantic_delay.setSingleShot(True)
        self.semantic_delay.setInterval(700)
        self.semantic_delay.timeout.connect(self.run_semantic_search)
        self.setWindowTitle('XDF — 문서 작업, 가볍게')
        self.setWindowIcon(QIcon(str(resource_path('assets/xdf.ico'))))
        self.resize(1320, 900)
        self.setMinimumSize(1020, 700)
        self.setAcceptDrops(True)
        self.actions = {}
        self.create_actions()
        self.create_menus()
        self.create_toolbar()
        self.stack = QStackedWidget()
        shell = QWidget()
        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)
        shell_layout.addWidget(self.toolbar)
        shell_layout.addWidget(self.stack, 1)
        self.setCentralWidget(shell)
        self.build_home()
        self.build_editor()
        from .skeleton import LoadingSkeleton
        self.loading_page = LoadingSkeleton()
        self.loading_page.cancelRequested.connect(self.cancel_loading)
        self.stack.addWidget(self.loading_page)
        from .fullscreen import FullscreenReader
        self.fullscreen = FullscreenReader(self)
        from .notice import MenuCorner, Notice
        # There is no status bar: notices float above the page navigation, and
        # the save state and update button end the menu bar, so the pages get
        # the height. A native (macOS) menu bar cannot hold widgets; there they
        # end the page navigation instead.
        self.notice = Notice(self, self.page_nav)
        self.document_state = MenuCorner()
        state_row = QHBoxLayout(self.document_state)
        state_row.setContentsMargins(0, 0, 6, 0)
        state_row.setSpacing(0)
        self.save_state = QLabel()
        self.save_state.setObjectName('saveState')
        state_row.addWidget(self.save_state)
        self.update_button = QPushButton()
        self.update_button.setObjectName('updateButton')
        self.update_button.clicked.connect(self.update_clicked)
        self.update_button.hide()
        state_row.addWidget(self.update_button)
        if self.menuBar().isNativeMenuBar():
            self.page_nav.layout().addWidget(self.document_state)
        else:
            self.menuBar().setCornerWidget(self.document_state, Qt.Corner.TopRightCorner)
        self.updates = None
        self.update_notifier = None
        self.update_toast = None
        self.update_snooze_timer = None
        # Connections to the update service and the application, so a tab can
        # stop following a service that other tabs keep using.
        self.update_connections = []
        self.app_state_connection = None
        self.update_offered = None
        self.update_checked = False
        self.update_when_ready = None     # the progress dialog of an update the user started
        self.installing_update = False
        self.update_now = False
        self.closed_document = None
        self.refresh_actions()
        if not smoke and manager is None:
            geometry = self.settings.value('geometry')
            if geometry:
                self.restoreGeometry(geometry)
            self.intro_timer.start(300)
            if updates_supported():
                self.start_updates()

    def action(self, key, label, callback, shortcut=None, glyph=None, checkable=False):
        a = QAction(icon(glyph) if glyph else QIcon(), label, self)
        a.setCheckable(checkable)
        if shortcut:
            a.setShortcut(shortcut)
        a.triggered.connect(callback)
        self.actions[key] = a
        self.addAction(a)
        return a

    def create_actions(self):
        a = self.action
        a('open', '열기', self.open_dialog, QKeySequence.StandardKey.Open, 'open')
        a('save', '저장', self.save, QKeySequence.StandardKey.Save, 'save')
        a('save_as', '다른 이름으로 저장…', self.save_as, 'Ctrl+Shift+S', 'save_as')
        a('close', '문서 닫기', self.close_document, 'Ctrl+W')
        a('undo', '실행 취소', self.undo, QKeySequence.StandardKey.Undo, 'undo')
        a('redo', '다시 실행', self.redo, QKeySequence.StandardKey.Redo, 'redo')
        self.actions['redo'].setShortcuts(QKeySequence.keyBindings(QKeySequence.StandardKey.Redo)+[QKeySequence('Ctrl+Shift+Z')])
        a('merge', '파일을 페이지로 추가…', self.add_pdf, None, 'plus')
        a('combine', 'PDF 병합…', self.standalone_merge, None, 'merge')
        a('split', '분할', self.split, None, 'split')
        a('extract', '선택 페이지 추출…', self.extract_pages, None, 'extract')
        a('markdown', 'OCR · Markdown 내보내기…', self.export_markdown, None, 'ocr')
        a('hwpx', '한글(HWPX)로 변환…', self.export_hwpx, None, 'hwpx')
        a('number', '페이지 번호 및 머리말 편집', self.number, None, 'number_edit')
        a('number_remove', '페이지 번호 및 머리말 제거', self.remove_numbers, None, 'number_remove')
        self.actions['number'].setToolTip('페이지 번호 및 머리말 편집 · 추가·수정·제거')
        self.actions['number_remove'].setToolTip('XDF가 넣은 페이지 번호와 머리말·꼬리말을 지웁니다.')
        a('compress', '저용량 저장', self.compress, None, 'compress')
        a('image', '이미지 추가', self.insert_image, None, 'image')
        a('stamps', '도장 보관함', self.show_stamps, None, 'stamp')
        a('compare', 'PDF 두 버전 비교…', self.compare_versions, None, 'compare')
        a('paste', '이미지 붙여넣기', self.paste_image, QKeySequence.StandardKey.Paste)
        a('text', '텍스트 추가 및 편집', self.toggle_text, None, 'text', True)
        self.actions['text'].setToolTip('기존 글을 클릭하면 수정 · 빈 곳을 클릭하면 새 글 추가')
        a('text_add', '텍스트 쓰기', lambda checked: self.toggle_text(checked, add=True), None, 'text_add', True)
        self.actions['text_add'].setToolTip('페이지를 클릭한 곳에 새 글을 씁니다 · Esc로 끝내기')
        a('select_image', '기존 이미지 선택', self.toggle_image_select, None, 'image', True)
        snap = a('snap', '오브젝트 스냅', self.toggle_snap, None, 'magnet', True)
        snap.setChecked(self.settings.value('object_snap', True, type=bool))
        snap.setToolTip('페이지와 오브젝트의 가장자리·중앙에 정렬합니다. Alt를 누르면 잠시 해제합니다.')
        a('copy', '선택 내용 복사', self.copy_text, QKeySequence.StandardKey.Copy)
        a('copy_region', '선택 영역을 이미지로 복사', self.copy_region, 'Ctrl+Shift+C', 'capture')
        a('rotate', '오른쪽 회전', lambda: self.edit(lambda: self.document.rotate(self.selected_pages(),90)), 'Ctrl+R', 'rotate')
        a('rotate_left', '왼쪽 회전', lambda: self.edit(lambda: self.document.rotate(self.selected_pages(),-90)), 'Ctrl+Shift+R', 'rotate_left')
        a('delete', '삭제', self.delete_selection, 'Delete', 'trash')
        a('blank', '페이지 추가', lambda: self.show_page_add_menu(), None, 'plus')
        a('replace', '페이지 교체', self.replace_pages, None, 'replace')
        a('up', '페이지 앞으로 이동', lambda: self.move_pages(-1), 'Alt+Up')
        a('down', '페이지 뒤로 이동', lambda: self.move_pages(1), 'Alt+Down')
        a('find', '문서 검색', self.show_search, QKeySequence.StandardKey.Find, 'search')
        a('print', '인쇄', self.print_document, QKeySequence.StandardKey.Print, 'print')
        a('fullscreen', '전체 화면', self.toggle_fullscreen, 'F11', 'fullscreen', True)
        a('escape', '선택 취소', self.escape, 'Escape')
        a('next', '다음 페이지', lambda: self.view.navigate(1), 'PgDown')
        a('previous', '이전 페이지', lambda: self.view.navigate(-1), 'PgUp')
        a('settings', '보기 설정…', self.view_settings)
        a('default', '기본 PDF 앱 설정', self.default_app)
        a('about', 'XDF 정보', self.about)
        a('intro', '기능 둘러보기', self.show_intro)
        a('help', '사용 안내', lambda: self.show_help('guide'), 'F1')
        a('licenses', '오픈소스 라이선스', lambda: self.show_help('licenses'))
        a('sources', '소스코드', lambda: self.show_help('sources'))
        auto_update = a('auto_update', '업데이트 자동 확인', self.toggle_auto_update, checkable=True)
        auto_update.setChecked(self.settings.value('updates/auto', True, type=bool))
        auto_update.setToolTip('인터넷에 연결되면 새 버전을 확인하고 뒤에서 받아 둡니다. 문서는 보내지 않습니다.')
        from . import agent
        background = a('background', '로그인할 때 백그라운드 실행', self.toggle_background, checkable=True)
        background.setChecked(agent.enabled(self.settings))
        background.setVisible(agent.supported())
        background.setToolTip('창을 닫아도 작업 표시줄 오른쪽 아래 아이콘으로 남아 새 버전을 알려 줍니다.\n'
                              '아이콘을 우클릭하면 메뉴가 열립니다.')
        self.pointer_actions = QActionGroup(self)
        self.pointer_mode = 'select_tool'
        self.pointer_actions.addAction(a('select_tool', '선택 도구', lambda: self.change_pointer('select_tool'), checkable=True))
        self.pointer_actions.addAction(a('hand_tool', '손 도구', self.toggle_hand_tool, None, 'hand', checkable=True))
        self.hand_return = None
        self.actions['select_tool'].setChecked(True)
        self.actions['select_tool'].setToolTip('텍스트를 드래그하거나 이미지를 클릭해서 선택합니다.')
        self.actions['hand_tool'].setToolTip('손 도구 · 문서를 끌어서 이동 · Esc로 해제\n'
                                             'Space나 휠 버튼을 누르고 있는 동안에도 끌어서 이동합니다')
        self.pointer_actions.addAction(a('object_tool', '도형 선택', lambda: self.toggle_drawing_tool('object_tool'),
                                        None, 'object_select', checkable=True))
        self.actions['object_tool'].setToolTip('도형·이미지·필기를 클릭해서 선택 · 끌어서 이동 · Delete로 삭제')
        self.pointer_actions.addAction(a('pen', '펜', self.activate_pen, None, 'pen', checkable=True))
        self.actions['pen'].setToolTip('펜 켜기 / 끄기 · 작은 화살표로 옵션 열기')
        self.pointer_actions.addAction(a('eraser', '지우개', lambda: self.toggle_drawing_tool('eraser'),
                                        None, 'eraser', checkable=True))
        self.actions['eraser'].setToolTip('지우개 켜기 / 끄기 · 작은 화살표로 크기 설정')
        self.pointer_actions.addAction(a('region_tool', '영역 복사', lambda: self.toggle_drawing_tool('region_tool'),
                                        None, 'capture', checkable=True))
        self.actions['region_tool'].setToolTip('드래그한 영역을 그림으로 복사합니다 · 표·그래프·글 포함')
        if self.manager is not None:
            # A tab: Ctrl+W closes the tab, and the tabs get their own keys.
            self.actions['close'].setText('탭 닫기')
            self.actions['close'].setShortcuts([QKeySequence('Ctrl+W'), QKeySequence('Ctrl+F4')])
            a('new_tab', '새 탭', self.new_tab, 'Ctrl+T', 'plus')
            a('next_tab', '다음 탭', lambda: self.cycle_tab(1))
            self.actions['next_tab'].setShortcuts(QKeySequence.keyBindings(QKeySequence.StandardKey.NextChild)
                                                  + [QKeySequence('Ctrl+PgDown')])
            a('previous_tab', '이전 탭', lambda: self.cycle_tab(-1))
            self.actions['previous_tab'].setShortcuts(QKeySequence.keyBindings(QKeySequence.StandardKey.PreviousChild)
                                                      + [QKeySequence('Ctrl+PgUp')])
            a('reopen_tab', '닫은 탭 다시 열기', self.reopen_tab, 'Ctrl+Shift+T')
            a('close_window', '창 닫기', self.close_window, 'Ctrl+Shift+W')

    def create_menus(self):
        groups = [('파일', ['open','save','save_as','close',None,'compare','merge','combine','split','extract','compress','markdown','hwpx',None,'print','default']),
                  ('편집',['undo','redo',None,'copy','copy_region','region_tool','paste','image','stamps','text','object_tool','select_image']),
                  ('페이지',['rotate','rotate_left','blank','replace','delete',None,'up','down','number']),
                  ('보기',['find','fullscreen',None,'select_tool','hand_tool','pen','eraser',None,'snap','settings']),
                  ('도움말',['help','licenses','sources',None,'intro','auto_update','background','about'])]
        if self.manager is not None:
            groups.insert(4, ('창', ['new_tab','next_tab','previous_tab',None,'reopen_tab',None,'close','close_window']))
        for title, keys in groups:
            menu = self.menuBar().addMenu(title)
            for key in keys:
                menu.addAction(self.actions[key]) if key else menu.addSeparator()

    def create_toolbar(self):
        self.toolbar = AdaptiveToolbar(self)
        for key, label, icon_only in [
            ('open','열기',True), ('save','저장',True), ('save_as','다른 이름 저장',True), ('compress','저용량 저장',True),
            ('print','인쇄',True), ('undo','실행 취소',True), ('redo','다시 실행',True), ('find','찾기',True),
            ('compare','비교',True), ('markdown','OCR · MD',True), ('hwpx','한글 변환',False),
            ('number','페이지 번호 및 머리말 편집',True),
        ]:
            button = self.toolbar.button(self.actions[key], label, 'file', icon_only)
            if key in ('number', 'hwpx'):
                button.setIconSize(QSize(24,24))
        self.toolbar.reflow(self.width())

    def build_home(self):
        empty = QWidget()
        layout = QVBoxLayout(empty)
        layout.setContentsMargins(32, 32, 32, 32)
        layout.setSpacing(12)
        layout.addStretch()
        mark = QLabel()
        mark.setObjectName('brandWordmark')
        mark.setAccessibleName('XDF')
        mark.setPixmap(QIcon(str(resource_path('assets/xdf-wordmark.png'))).pixmap(QSize(188, 64), self.devicePixelRatioF()))
        layout.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        title = QLabel('열린 문서가 없습니다')
        title.setObjectName('emptyTitle')
        layout.addWidget(title, 0, Qt.AlignmentFlag.AlignHCenter)
        hint = QLabel('PDF 파일을 여기에 놓거나 열어주세요')
        hint.setObjectName('muted')
        layout.addWidget(hint, 0, Qt.AlignmentFlag.AlignHCenter)
        button = IconPushButton('PDF 열기')
        button.setObjectName('primary')
        button.setIcon(icon('open'))
        button.setMinimumWidth(130)
        button.clicked.connect(self.open_dialog)
        layout.addSpacing(6)
        layout.addWidget(button, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch()
        self.empty_workspace = RecentDocuments(self.settings, empty)
        self.empty_workspace.openRequested.connect(self.open_recent_document)
        if self.manager is not None:
            self.empty_workspace.viewChanged.connect(self.manager.recentChanged)
            self.manager.recentChanged.connect(self.empty_workspace.refresh)
        self.stack.addWidget(self.empty_workspace)

    def build_editor(self):
        editor = QWidget()
        outer = QVBoxLayout(editor)
        outer.setContentsMargins(0,0,0,0)
        outer.setSpacing(0)
        self.page_nav = self.build_page_nav()
        self.textbar = QFrame()
        self.textbar.setObjectName('contextToolbar')
        text_layout = QVBoxLayout(self.textbar)
        text_layout.setContentsMargins(16, 7, 16, 9)
        text_layout.setSpacing(6)
        tr = QHBoxLayout()
        tr.setSpacing(7)
        self.text_value = ParagraphEditor(self)
        self.text_value.setAccessibleName('선택한 문단 내용')
        self.text_value.hide()
        self.text_value.textChanged.connect(self.update_text_preview)
        self.text_value.applyRequested.connect(self.apply_text)
        self.edit_font = None
        self.new_text_style = (None, 11, 0x222222)
        self.font_choices = {}
        self.edit_font_id = -1
        self.edit_font_family = None
        self.font_check_timer = QTimer(self)
        self.font_check_timer.setSingleShot(True)
        self.font_check_timer.timeout.connect(self.check_text_font)
        self.text_font = DocumentFontCombo()
        self.text_font.setAccessibleName('글꼴')
        self.text_font.setMaximumWidth(205)
        self.text_font.currentFontChanged.connect(self.update_text_preview)
        tr.addWidget(self.text_font)
        self.text_size = QDoubleSpinBox()
        self.text_size.setRange(4, 144)
        self.text_size.setDecimals(1)
        self.text_size.setSuffix(' pt')
        self.text_size.setValue(11)
        self.text_size.setFixedWidth(105)
        self.text_size.setAccessibleName('글자 크기')
        self.text_size.valueChanged.connect(self.update_text_preview)
        tr.addWidget(self.text_size)
        from .dialogs import ColorButton
        self.text_color = ColorButton(QColor('#222222'))
        self.text_color.setToolTip('글자 색')
        self.text_color.changed.connect(self.update_text_preview)
        tr.addWidget(self.text_color)
        tr.addStretch()
        self.text_apply = QPushButton('완료')
        self.text_apply.clicked.connect(self.finish_text_selection)
        tr.addWidget(self.text_apply)
        text_layout.addLayout(tr)
        outer.addWidget(self.textbar)
        self.textbar.hide()
        self.set_text_controls_enabled(False)
        self.searchbar = QWidget()
        sr = QHBoxLayout(self.searchbar)
        sr.setContentsMargins(20,7,20,7)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText('문서에서 찾을 텍스트')
        self.search_input.setMaximumWidth(340)
        self.search_input.textChanged.connect(self.start_search)
        self.search_input.returnPressed.connect(self.search_return)
        sr.addWidget(self.search_input)
        from .semantic_search import available
        self.semantic_toggle = QToolButton()
        self.semantic_toggle.setText('뜻으로')
        self.semantic_toggle.setCheckable(True)
        self.semantic_toggle.setEnabled(available())
        self.semantic_toggle.setToolTip('비슷한 뜻의 문단을 가까운 순서로 찾습니다 · 이 PC에서 처리합니다' if available()
                                        else '뜻 검색 모델이 없습니다 · scripts/prepare-ocr.py로 준비하세요')
        self.semantic_toggle.toggled.connect(self.search_mode_changed)
        sr.addWidget(self.semantic_toggle)
        self.search_count = QLabel()
        sr.addWidget(self.search_count)
        for text, callback in [('이전',lambda: self.next_match(-1)),('다음',self.next_match),('닫기',self.close_search)]:
            b = QPushButton(text)
            b.clicked.connect(callback)
            sr.addWidget(b)
        sr.addStretch()
        outer.addWidget(self.searchbar)
        self.searchbar.hide()
        self.imagebar = QWidget()
        ir = QHBoxLayout(self.imagebar)
        ir.setContentsMargins(20,7,20,7)
        ir.addWidget(QLabel('끌어서 이동 · 오른쪽 아래 모서리로 크기 조절 · Alt로 스냅 잠시 해제'))
        ir.addStretch()
        for text, callback in [('취소',self.cancel_image),('이미지 적용',self.commit_image)]:
            b = QPushButton(text)
            b.clicked.connect(callback)
            ir.addWidget(b)
        outer.addWidget(self.imagebar)
        self.imagebar.hide()
        sidebar = QFrame()
        self.sidebar = sidebar
        sidebar.setObjectName('sidebar')
        sidebar.setMinimumWidth(248)
        sl = QVBoxLayout(sidebar)
        sl.setContentsMargins(0,14,0,8)
        sh = QHBoxLayout()
        sh.setContentsMargins(17,0,17,0)
        sh.addWidget(QLabel('페이지'))
        sh.addStretch()
        self.page_total = QLabel()
        self.page_total.setObjectName('muted')
        sh.addWidget(self.page_total)
        sl.addLayout(sh)
        self.thumbnails = ThumbnailList()
        self.thumbnails.itemClicked.connect(lambda item: self.view.goto(item.data(Qt.ItemDataRole.UserRole)))
        self.thumbnails.itemClicked.connect(lambda item: self.clear_content_selection())
        self.thumbnails.itemSelectionChanged.connect(self.refresh_selection_status)
        self.thumbnails.reordered.connect(lambda order: self.edit(lambda: self.document.reorder(order)))
        self.thumbnails.filesInserted.connect(lambda paths, index: self.add_pdf(paths=paths, insert_index=index))
        self.thumbnails.page_drop_handler = self.receive_dropped_pages
        self.thumbnails.pagesMovedOut.connect(self.remove_moved_pages)
        self.thumbnails.insertionRequested.connect(self.show_page_add_menu)
        self.thumbnails.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.thumbnails.customContextMenuRequested.connect(self.page_context_menu)
        self.thumbnails.renderError.connect(lambda e: self.notice.showMessage('미리보기를 만들 수 없습니다: '+e,10000))
        sl.addWidget(self.thumbnails)
        side_tools = QHBoxLayout()
        side_tools.setContentsMargins(12,0,12,0)
        side_tools.setSpacing(6)
        side_tools.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.side_buttons = {}
        for key in ['split','extract','blank','replace','delete']:
            b = QToolButton()
            b.setDefaultAction(self.actions[key])
            b.setFixedSize(36, 34)
            b.setStyleSheet('QToolButton { padding: 5px; }')
            side_tools.addWidget(b)
            self.side_buttons[key] = b
        sl.addLayout(side_tools)
        self.view = PdfView()
        # The paragraph editor returns to this window, even when it is a tab.
        self.view.editor_home = self
        self.thumbnails.follow_view(self.view)
        from .toolbox_widgets import FloatingToolbox
        self.toolbox = FloatingToolbox(self.view, self.actions, self.settings, self.show_pen_options)
        from .shape_widgets import ShapeProperties
        self.shape_properties = ShapeProperties(self.view, self.toolbox, self.shape_defaults())
        self.view.shape_style = dict(self.shape_properties.defaults)
        self.shape_properties.changed.connect(self.style_selected_object)
        self.shape_properties.defaultsChanged.connect(self.save_shape_defaults)
        self.shape_properties.drawKindChanged.connect(self.choose_shape_kind)
        self.view.objectSelectionChanged.connect(self.shape_properties.set_target)
        self.toolbox.objectOptionsRequested.connect(self.show_shape_options)
        self.toolbox.cancelRequested.connect(self.escape)
        self.view.escapeRequested.connect(self.escape)
        self.pen_button = self.toolbox.buttons['pen']
        self.eraser_button = self.toolbox.buttons['eraser']
        self.view.set_snap_enabled(self.actions['snap'].isChecked())
        # Old rtl/cover preferences described a different layout; do not carry
        # their reversed order or centered cover into the new starting-side UI.
        self.view.start_right = self.settings.value('spread_start_right',False,type=bool)
        self.sync_view_buttons()
        self.view.pageChanged.connect(self.page_changed)
        self.view.zoomChanged.connect(self.zoom_changed)
        self.view.textRequested.connect(self.edit_text)
        self.view.textFinished.connect(self.finish_text_selection)
        self.view.textGeometryChanged.connect(self.text_geometry_changed)
        self.view.textPreviewError.connect(lambda e: self.notice.showMessage('텍스트 미리보기: ' + e, 6000))
        self.view.imageSelected.connect(self.select_image)
        self.view.filesDropped.connect(self.drop_files)
        self.view.selectedText.connect(self.set_selected_text)
        self.view.selectionCleared.connect(self.clear_content_selection)
        self.view.renderError.connect(lambda e: self.notice.showMessage('페이지를 표시할 수 없습니다: '+e,10000))
        self.view.pen.strokeReady.connect(self.apply_ink)
        self.view.pen.eraseReady.connect(self.apply_eraser)
        self.view.pen.failed.connect(self.error)
        self.view.regionCopied.connect(self.copy_region)
        self.view.pen.canceled.connect(lambda: self.change_pointer('select_tool'))
        self.view.pan.changed.connect(self.show_temporary_pan)
        self.view.inkTransformed.connect(self.transform_ink)
        self.view.objectTransformed.connect(self.transform_object)
        self.view.nodesChanged.connect(self.reshape_object)
        self.view.shapeDrawn.connect(self.draw_shape)
        self.view.objectDeleteRequested.connect(self.delete_selection)
        reader_pane = QWidget()
        reader_layout = QVBoxLayout(reader_pane)
        reader_layout.setContentsMargins(0,0,0,0)
        reader_layout.setSpacing(0)
        reader_layout.addWidget(self.view,1)
        self.page_sidebar = PageSidebar(sidebar, reader_pane)
        self.reader_splitter = self.page_sidebar.splitter
        self.page_sidebar.expandedChanged.connect(lambda expanded: self.thumbnails.timer.start(0) if expanded else None)
        outer.addWidget(self.page_sidebar,1)
        reader_layout.addWidget(self.page_nav)
        # No fixed minimum width: the page navigation, which carries every view
        # option, sets it, and it grows with the page count label.
        self.stack.addWidget(editor)

    def build_page_nav(self):
        """The bar below the pages: view options on both sides of the page navigation."""
        nav = QWidget()
        nav.setObjectName('pageNavigation')
        nav.setStyleSheet('QToolButton { padding: 4px; }')
        row = QHBoxLayout(nav)
        row.setContentsMargins(12, 5, 12, 5)
        row.setSpacing(2)

        def separator():
            line = QFrame()
            line.setObjectName('viewGroupSeparator')
            line.setFixedSize(1, 20)
            row.addSpacing(5)
            row.addWidget(line)
            row.addSpacing(5)

        def view_button(label, mode):
            button = QToolButton()
            button.setIcon(icon(mode))
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.setCheckable(True)
            self.view_button_group.addButton(button)
            button.setChecked(mode == 'continuous')
            button.clicked.connect(lambda checked=False, value=mode: self.set_view_mode(value))
            row.addWidget(button)
            self.view_buttons[mode] = button

        self.view_buttons = {}
        self.view_button_group = QButtonGroup(self)
        row.addStretch()
        self.hand_button = QToolButton()
        self.hand_button.setDefaultAction(self.actions['hand_tool'])
        self.hand_button.setAccessibleName('손 도구')
        row.addWidget(self.hand_button)
        self.rotation_buttons = {}
        for key in ('rotate_left', 'rotate'):
            button = QToolButton()
            button.setDefaultAction(self.actions[key])
            button.setAccessibleName(self.actions[key].text())
            row.addWidget(button)
            self.rotation_buttons[key] = button
        separator()
        view_button('한 쪽씩 보기', 'single')
        view_button('한 쪽 연속 보기', 'continuous')
        separator()
        view_button('두 쪽씩 보기', 'spread')
        view_button('두 쪽 연속 보기', 'spread_continuous')
        self.direction_buttons = {}
        for label, start_right in [('첫 페이지를 왼쪽에 놓기', False), ('첫 페이지를 오른쪽에 놓기', True)]:
            button = QToolButton()
            name = 'start_right' if start_right else 'start_left'
            button_icon = icon(name)
            muted = icon(name, '#c4cbd5').pixmap(24, 24)
            for state in (QIcon.State.Off, QIcon.State.On):
                button_icon.addPixmap(muted, QIcon.Mode.Disabled, state)
            button.setIcon(button_icon)
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.setCheckable(True)
            button.clicked.connect(lambda checked=False, value=start_right: self.set_start_side(value))
            row.addWidget(button)
            self.direction_buttons[start_right] = button
        separator()
        previous = QToolButton()
        previous.setIcon(icon('left'))
        previous.setToolTip('이전 페이지 (PgUp)')
        previous.clicked.connect(lambda: self.view.navigate(-1))
        row.addWidget(previous)
        self.page_spin = QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setMinimumWidth(76)
        self.page_spin.setAccessibleName('현재 페이지')
        self.page_spin.setKeyboardTracking(False)
        self.page_spin.valueChanged.connect(lambda i: self.view.goto(i-1))
        row.addWidget(self.page_spin)
        self.nav_total = QLabel()
        row.addWidget(self.nav_total)
        following = QToolButton()
        following.setIcon(icon('right'))
        following.setToolTip('다음 페이지 (PgDn)')
        following.clicked.connect(lambda: self.view.navigate(1))
        row.addWidget(following)
        separator()
        view_button('전체 보기', 'grid')
        self.zoom = QComboBox()
        self.zoom.setEditable(True)
        self.zoom.addItems(['50%','75%','100%','125%','150%','200%'])
        self.zoom.setFixedWidth(104)
        self.zoom.setAccessibleName('확대 배율')
        self.zoom.activated.connect(self.zoom_selected)
        self.zoom.lineEdit().returnPressed.connect(self.zoom_selected)
        row.addSpacing(4)
        row.addWidget(self.zoom)
        separator()
        # Stays pressed while the pages follow the window; any other zoom releases it.
        self.fit_buttons = {}
        for mode, label in [('width', '폭 맞춤'), ('page', '페이지 맞춤')]:
            button = QToolButton()
            button.setIcon(icon('fit_' + mode))
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.setCheckable(True)
            button.setChecked(mode == 'page')
            button.clicked.connect(lambda checked=False, value=mode: self.fit_pages(value))
            row.addWidget(button)
            self.fit_buttons[mode] = button
        self.fit_button = self.fit_buttons['page']
        # Follows the action: '전체 화면', and '전체 화면 해제' while full screen.
        self.fullscreen_button = QToolButton()
        self.fullscreen_button.setDefaultAction(self.actions['fullscreen'])
        self.fullscreen_button.setAccessibleName('전체 화면')
        row.addWidget(self.fullscreen_button)
        row.addStretch()
        return nav

    def document_name(self):
        return Path(self.document.path).name if self.document.path else '새 문서.pdf'

    def error(self, error):
        # Keep the failing operation's traceback, without PDF contents, so a
        # platform-specific MuPDF failure can be diagnosed after the dialog.
        try:
            log = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)) / 'error.log'
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open('a', encoding='utf-8') as stream:
                from datetime import datetime
                stream.write(f'\n{datetime.now().isoformat()} XDF {__version__}\n')
                stream.write(''.join(traceback.format_exception(error)) if isinstance(error, BaseException) else str(error) + '\n')
        except OSError:
            pass
        QMessageBox.warning(self,'작업을 완료하지 못했습니다',str(error))

    def selected_pages(self):
        return sorted(i.data(Qt.ItemDataRole.UserRole) for i in self.thumbnails.selectedItems()) or [self.current]

    def toggle_snap(self, enabled):
        self.view.set_snap_enabled(enabled)
        self.settings.setValue('object_snap', enabled)
        self.notice.showMessage('오브젝트 스냅 켜짐 · Alt를 누르면 잠시 해제됩니다' if enabled else '오브젝트 스냅 꺼짐', 3500)

    def refresh_selection_status(self):
        # A notice over the pages on every thumbnail click would be noise; only
        # a multi-page selection needs the hint.
        count = len(self.thumbnails.selectedItems())
        if count > 1:
            self.notice.showMessage(f'{count}개 페이지 선택 · 끌어서 순서를 바꾸거나 다른 문서로 옮길 수 있습니다')

    def refresh_actions(self):
        loaded = bool(self.document.page_count)
        self.actions['select_tool'].setEnabled(loaded)
        self.actions['hand_tool'].setEnabled(loaded)
        can_copy = loaded and (getattr(self.document.doc, '_adf_owner_authenticated', False) or
                               self.document.permissions & pymupdf.PDF_PERM_COPY)
        self.actions['region_tool'].setEnabled(bool(can_copy))
        self.actions['copy_region'].setEnabled(bool(can_copy))
        editable = loaded and getattr(self.document,'editable',True)
        self.actions['pen'].setEnabled(editable)
        self.actions['eraser'].setEnabled(editable)
        self.actions['object_tool'].setEnabled(editable)
        if not editable:
            self.stop_pen()
        if not editable and self.active_stamp_id:
            self.stop_stamp()
        if self.stamp_dock:
            self.stamp_dock.set_editable(editable)
        # While another PDF opens, the document still shown is about to be
        # replaced; nothing may change or save it in the meantime.
        opening = self.loading is not None
        for key in ['save','save_as','close','split','extract','compress','markdown','hwpx','find','print','copy','next','previous','fullscreen']:
            self.actions[key].setEnabled(loaded and not opening)
        # View settings also hold app-wide choices, such as how documents open.
        self.actions['settings'].setEnabled(not opening)
        if self.manager is not None:
            # Closing a tab also cancels its load; an empty tab closes too.
            self.actions['close'].setEnabled(True)
        for key in ['merge','number','number_remove','image','paste','text','text_add','select_image','rotate','rotate_left','delete','blank','replace','up','down']:
            self.actions[key].setEnabled(editable and not opening)
        if opening:
            for key in ['pen','eraser','object_tool','region_tool','copy_region']:
                self.actions[key].setEnabled(False)
        self.actions['undo'].setEnabled(loaded and not opening and self.document.can_undo)
        self.actions['redo'].setEnabled(loaded and not opening and self.document.can_redo)
        if loaded:
            name = self.document_name()
            self.save_state.setText('저장 안 됨' if self.document.dirty else ('저장됨' if editable else '읽기 전용'))
            self.save_state.setToolTip(str(self.document.path or name))
            if self.save_state.property('unsaved') != self.document.dirty:
                self.save_state.setProperty('unsaved', self.document.dirty)
                self.save_state.style().unpolish(self.save_state)
                self.save_state.style().polish(self.save_state)
            self.setWindowTitle(f'{"● " if self.document.dirty else ""}{name} — XDF')
            self.page_total.setText(f'{self.document.page_count}쪽')
            self.nav_total.setText(f'/ {self.document.page_count}')
            self.page_spin.setMaximum(self.document.page_count)
        else:
            self.save_state.setText('')
            self.setWindowTitle('XDF — 문서 작업, 가볍게')
        if self.manager is not None:
            self.manager.tab_changed(self)

    def maybe_save(self):
        if not self.resolve_placement():
            return False
        if not self.document.dirty:
            return True
        box = QMessageBox(self)
        box.setWindowTitle('변경한 문서를 저장할까요?')
        box.setText('저장하지 않은 변경 사항이 있습니다.')
        save = box.addButton('저장',QMessageBox.ButtonRole.AcceptRole)
        discard = box.addButton('저장하지 않음',QMessageBox.ButtonRole.DestructiveRole)
        box.addButton('취소',QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(save)
        box.exec()
        return self.save() if box.clickedButton()==save else box.clickedButton()==discard

    def resolve_placement(self):
        if getattr(self.view, 'text_placement', None):
            if self.text_selection_dirty and not self.apply_text():
                return False
            self.clear_text_selection()
        if not self.view.placement:
            return True
        answer = QMessageBox.question(self,'삽입 중인 이미지','배치 중인 이미지를 문서에 적용할까요?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No|QMessageBox.StandardButton.Cancel)
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Yes:
            return self.commit_image()
        self.cancel_image()
        return True

    def open_dialog(self):
        if self.manager is not None:
            # A tab opens every chosen PDF in its own tab (or window).
            paths,_ = QFileDialog.getOpenFileNames(self,'PDF 열기',str(Path.home()),'PDF 문서 (*.pdf)')
            return bool(self.manager.open_paths(paths, origin=self)) if paths else False
        path,_ = QFileDialog.getOpenFileName(self,'PDF 열기',str(Path.home()),'PDF 문서 (*.pdf)')
        return self.open_path(path) if path else False

    def open_recent_document(self, path):
        if self.manager is not None:
            self.manager.open_paths([path], origin=self)
        else:
            self.open_path(path)

    def refresh_recent_documents(self):
        if self.manager is not None:
            self.manager.recentChanged.emit()
        else:
            self.empty_workspace.refresh()

    # Tabs (only when a WindowManager hosts this window).
    def new_tab(self):
        host = self.manager.host_of(self)
        tab = self.manager.new_tab(host)
        tab.setFocus(Qt.FocusReason.OtherFocusReason)
        return tab

    def cycle_tab(self, step):
        host = self.manager.host_of(self)
        if host is None or host.bar.count() < 2:
            return
        index = (host.bar.index_of(self) + step) % host.bar.count()
        host.set_current(host.bar.tab(index))

    def reopen_tab(self):
        if not self.manager.reopen_closed():
            self.notice.showMessage('다시 열 탭이 없습니다', 3000)

    def close_window(self):
        host = self.manager.host_of(self)
        if host is not None:
            host.request_close()

    def set_tab_active(self, active):
        """A tab moved to the back hides its floating stamp library, and gets it back on return."""
        if active and self.view_unsettled:
            QTimer.singleShot(0, self, self.settle_view)
        dock = self.stamp_dock
        if dock is None:
            return
        if not active and dock.isFloating() and dock.isVisible():
            self.floating_stamps_hidden = True
            dock.hide()
        elif active and self.floating_stamps_hidden:
            self.floating_stamps_hidden = False
            dock.show()

    def settle_view(self):
        if not self.view_unsettled or not self.view.isVisible():
            return
        self.view_unsettled = False
        if self.document.page_count:
            self.view.apply_fit()
            self.view.goto(self.current)

    def open_path(self,path):
        """Open `path` in place of the current document and wait until it is shown.

        The load runs as open_path_async does, the skeleton included; a local
        event loop waits for it, so no modal dialog appears. Returns whether
        the new document was adopted; on cancel or failure the previous
        document stays exactly as it was.
        """
        if not self.open_path_async(path):
            return False
        loader = self.loading
        if loader is not None:
            from PySide6.QtCore import QEventLoop
            loop = QEventLoop()
            self.loading_loop = loop
            try:
                # The loader may already have settled (a cancel from a
                # loadingStarted listener); then there is nothing to wait for.
                if self.loading is loader:
                    loop.exec()
            finally:
                self.loading_loop = None
        result, self.loading_result = self.loading_result, None
        return bool(result)

    def open_path_async(self, path):
        """Start opening `path`; the skeleton shows while the file is read.

        Returns False, without starting, while a task or another load runs or
        when the person keeps the current changes. The current document is
        replaced only once the new one opened; loadingStarted announces the
        LoadingSkeleton before any progress arrives.
        """
        if self.worker or self.loading_dialog is not None or not self.maybe_save():
            return False
        from .loading import PdfLoader
        loader = PdfLoader(path, self)
        self.loading = loader
        self.loading_path = str(path)
        self.loading_result = None
        self.loading_return = self.stack.currentIndex()
        page = self.loading_page
        page.reset(Path(path).name)
        self.loading_dialog = page
        loader.progress.connect(page.update_progress)
        loader.passwordNeeded.connect(lambda incorrect, loader=loader: self.ask_open_password(incorrect, loader))
        loader.finished.connect(lambda document, loader=loader: self.loading_finished(loader, document))
        loader.failed.connect(lambda error, loader=loader: self.loading_failed(loader, error))
        if self.document.page_count:
            # A quick open replaces the document without flashing placeholders.
            self.loading_reveal.start(150)
        else:
            self.show_loading_page()
        self.refresh_actions()
        self.loadingStarted.emit(page)
        if self.loading is loader:
            loader.start()
        return True

    def show_loading_page(self):
        if self.loading is None:
            return
        self.fullscreen.exit()
        self.stack.setCurrentWidget(self.loading_page)
        self.loading_page.setFocus(Qt.FocusReason.OtherFocusReason)

    def cancel_loading(self):
        """Stop opening; the document that was open before stays untouched."""
        if self.loading is not None:
            self.loading.cancel()

    def ask_open_password(self, incorrect, loader=None):
        loader = loader or self.loading
        if loader is None or loader is not self.loading:
            return
        # The static dialog keeps the existing prompt; it is the same one
        # every PDF password question in XDF uses.
        password, ok = QInputDialog.getText(self, '암호로 보호된 PDF', '문서 열람 암호', QLineEdit.EchoMode.Password)
        if loader is not self.loading:
            return
        if ok:
            loader.retry(password)
        else:
            loader.cancel()

    def end_loading(self, loader):
        """Forget `loader`; returns False when it is not the current load."""
        if loader is not self.loading:
            return False
        self.loading_reveal.stop()
        self.loading = None
        self.loading_dialog = None
        self.loading_path = None
        loader.deleteLater()
        return True

    def leave_loading_page(self):
        if self.stack.currentWidget() is self.loading_page:
            self.stack.setCurrentIndex(self.loading_return if self.loading_return in (0, 1) else 0)

    def wake_open_path(self):
        if self.loading_loop is not None:
            self.loading_loop.quit()

    def loading_finished(self, loader, document):
        path = self.loading_path
        if not self.end_loading(loader):
            if document is not None:
                document.close()
            return
        if document is None:
            self.loading_result = False
            self.leave_loading_page()
            self.refresh_actions()
            self.notice.showMessage('문서 열기를 취소했습니다', 5000)
        else:
            self.loading_result = self.adopt_document(document, path)
            if not self.loading_result:
                self.leave_loading_page()
        self.wake_open_path()
        self.loadingEnded.emit(bool(self.loading_result))

    def loading_failed(self, loader, error):
        if not self.end_loading(loader):
            return
        self.loading_result = False
        self.leave_loading_page()
        self.refresh_actions()
        self.wake_open_path()
        self.error(error)
        # After the message: a tab opened only for this file may now go away.
        self.loadingEnded.emit(False)

    def adopt_document(self, candidate, path):
        """Show `candidate`, a freshly opened PdfDocument, in place of the current one."""
        try:
            self.search_timer.stop()
            self.cancel_semantic_search(forget=True)
            self.stop_stamp()
            self.document.close()
            self.document = candidate
            self.font_choices.clear()
            self.current = 0
            self.search_input.clear()
            self.clip_text = ''
            self.selected_image = None
            self.text_selection = None
            self.text_selection_dirty = False
            self.refresh_document()
            self.stack.setCurrentIndex(1)
            self.view.apply_fit()
            self.view.setFocus(Qt.FocusReason.OtherFocusReason)
            # A tab that opened behind another one fits its pages when first shown.
            self.view_unsettled = self.manager is not None and not self.view.isVisible()
            if not self.smoke:
                remember_recent(self.settings, candidate.path or path)
                self.refresh_recent_documents()
            self.notice.showMessage('문서를 열었습니다 · Ctrl+S 저장 · Ctrl+Shift+S 다른 이름 저장',6000)
            QTimer.singleShot(300, self, self.offer_update)
            return True
        except Exception as e:
            if candidate is not None:
                candidate.close()
            self.error(e)
            return False

    def refresh_document(self):
        self.search_timer.stop()
        self.current = min(self.current,max(0,self.document.page_count-1))
        self.view.load(self.document,self.current)
        self.release_edit_font()
        self.thumbnails.load(self.document,self.current)
        self.selected_image = None
        self.text_selection = None
        self.text_selection_dirty = False
        self.textbar.hide()
        if hasattr(self, 'text_value'):
            self._updating_text_controls = True
            self.text_value.clear()
            self._updating_text_controls = False
            self.set_text_controls_enabled(False)
        self.clip_text = ''
        self.refresh_actions()
        if self.search_input.text():
            self.start_search()

    def edit(self,callback):
        if self.worker or self.loading is not None or not self.document.page_count or not self.resolve_placement():
            return False
        try:
            callback()
            self.refresh_document()
            self.notice.showMessage('변경했습니다 · Ctrl+Z로 실행 취소할 수 있습니다',4000)
            return True
        except Exception as e:
            self.error(e)
            return False

    def undo(self):
        self.edit(self.document.undo)

    def redo(self):
        self.edit(self.document.redo)

    def output_path(self,suffix):
        source = Path(self.document.path) if self.document.path else Path.home()/'문서.pdf'
        path,_ = QFileDialog.getSaveFileName(self,'PDF로 저장',str(source.with_name(source.stem+suffix+'.pdf')),'PDF 문서 (*.pdf)')
        if path and not path.lower().endswith('.pdf'):
            path += '.pdf'
        return path

    def save(self):
        if self.worker or not self.document.page_count or not self.resolve_placement():
            return False
        if not self.document.path:
            return self.save_as()
        try:
            self.document.save(self.document.path)
            self.refresh_actions()
            self.notice.showMessage(f'저장 완료 · {self.document.path}', 6000)
            return True
        except Exception as error:
            self.error(error)
            return False

    def save_as(self):
        if not self.document.page_count or not self.resolve_placement():
            return False
        path = self.output_path('_편집')
        if not path:
            return False
        if self.document.path and Path(path).resolve()==Path(self.document.path).resolve():
            if QMessageBox.question(self,'원본 덮어쓰기','원본 PDF를 변경된 내용으로 덮어쓸까요?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                return False
        try:
            self.document.save(path)
            self.refresh_actions()
            self.notice.showMessage(f'저장 완료 · {path}',10000)
            return True
        except Exception as e:
            self.error(e)
            return False

    def close_document(self):
        if self.manager is not None:
            # '탭 닫기': the manager applies the tab rules and the save prompt.
            return self.manager.close_tab(self)
        if self.worker or not self.maybe_save():
            return
        self.show_empty_workspace()
        self.notice.clearMessage()

    def show_empty_workspace(self):
        self.fullscreen.exit()
        self.stop_stamp()
        self.search_timer.stop()
        self.cancel_semantic_search(forget=True)
        self.search_input.clear()
        self.search_matches = []
        self.searchbar.hide()
        self.clip_text = ''
        self.selected_image = None
        self.document.close()
        self.view.text_mode = False
        self.font_choices.clear()
        self.actions['text'].setChecked(False)
        self.actions['text_add'].setChecked(False)
        self.textbar.hide()
        self.clear_text_selection()
        self.view.load(self.document)
        self.thumbnails.load(self.document)
        self.stack.setCurrentIndex(0)
        self.refresh_actions()

    def page_changed(self,index):
        if index != self.current and self.view.selection_start is None:
            self.clear_content_selection()
        self.current = index
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(index+1)
        self.page_spin.blockSignals(False)
        if self.thumbnails.count() > index and len(self.thumbnails.selectedItems()) <= 1:
            self.thumbnails.blockSignals(True)
            self.thumbnails.setCurrentRow(index)
            self.thumbnails.blockSignals(False)

    def sync_view_buttons(self):
        for mode, button in self.view_buttons.items():
            button.setChecked(self.view.mode == mode)
        for start_right, button in self.direction_buttons.items():
            button.setChecked(self.view.start_right == start_right)
            button.setEnabled(self.view.is_spread)

    def set_view_mode(self, mode):
        if self.resolve_placement():
            self.view.set_mode(mode)
        self.sync_view_buttons()

    def set_start_side(self, start_right):
        if self.view.is_spread and self.resolve_placement():
            self.view.start_right = start_right
            self.settings.setValue('spread_start_right', start_right)
            self.view.set_mode(self.view.mode)
        self.sync_view_buttons()

    def zoom_changed(self,zoom):
        self.zoom.blockSignals(True)
        self.zoom.setEditText(f'{round(zoom*100)}%')
        self.zoom.blockSignals(False)
        for mode, button in self.fit_buttons.items():
            button.setChecked(self.view.fit_mode == mode)

    def fit_pages(self, mode):
        self.view.fit(mode)
        self.zoom_changed(self.view.transform().m11())

    def zoom_selected(self,*args):
        try:
            self.view.set_zoom(float(self.zoom.currentText().replace('%','').strip())/100)
        except ValueError:
            self.zoom_changed(self.view.transform().m11())

    def page_context_menu(self,pos):
        menu = QMenu(self)
        for key in ['rotate','rotate_left','blank','replace','delete','up','down','extract','split']:
            menu.addAction(self.actions[key])
        menu.exec(self.thumbnails.mapToGlobal(pos))

    def delete_selection(self):
        selection = self.view.object_selection or self.view.node_editor
        if selection is not None:
            index, object_id = selection.index, selection.object_id
            self.edit(lambda: self.document.remove_object(index,object_id))
            return
        if self.view.ink_selection is not None:
            selection = self.view.ink_selection
            index, xref = selection.index, selection.xref
            self.edit(lambda: self.document.delete_ink(index, xref))
            return
        if isinstance(QApplication.focusWidget(),QLineEdit):
            return
        if self.view.placement:
            self.cancel_image()
        elif self.selected_image:
            page,xref = self.selected_image
            self.edit(lambda: self.document.remove_image(page,xref))
        elif self.clip_text or self.view.selection_item is not None:
            self.notice.showMessage('선택한 글을 수정하려면 도구함의 텍스트를 사용하세요', 5000)
        elif self.view.hasFocus():
            self.notice.showMessage('페이지를 삭제하려면 왼쪽 페이지 목록에서 선택하세요', 5000)
        else:
            self.edit(lambda: self.document.delete(self.selected_pages()))

    def move_pages(self,direction):
        selected = set(self.selected_pages())
        order = list(range(self.document.page_count))
        scan = range(1,len(order)) if direction<0 else range(len(order)-2,-1,-1)
        for i in scan:
            j = i+direction
            if order[i] in selected and order[j] not in selected:
                order[i],order[j] = order[j],order[i]
        self.edit(lambda: self.document.reorder(order))

    def receive_dropped_pages(self, data, index):
        """Insert pages dragged from another XDF window; the source removes them only on success."""
        if not self.document.page_count or not self.document.editable:
            return False
        added = []
        if not self.edit(lambda: added.append(self.document.insert_page_bytes(data, index))):
            return False
        self.thumbnails.clearSelection()
        for row in range(index, index + added[0]):
            self.thumbnails.item(row).setSelected(True)
        self.view.goto(index)
        self.notice.showMessage(f'{added[0]}개 페이지를 가져왔습니다 · Ctrl+Z로 실행 취소할 수 있습니다', 5000)
        return True

    def remove_moved_pages(self, pages):
        if len(pages) >= self.document.page_count:
            self.notice.showMessage('문서에는 한 페이지 이상 남아야 해서 이 문서의 페이지는 그대로 두었습니다', 6000)
            return
        if self.edit(lambda: self.document.delete(pages)):
            self.notice.showMessage(f'{len(pages)}개 페이지를 다른 문서로 옮겼습니다 · Ctrl+Z로 되돌릴 수 있습니다', 5000)

    def show_page_add_menu(self, index=None, point=None):
        if not self.document.page_count or not self.document.editable:
            return
        index = max(self.selected_pages()) + 1 if index is None else index
        menu = QMenu(self)
        menu.addAction(icon('plus'), '빈 페이지 추가', lambda: self.insert_blank(index=index))
        clipboard = menu.addAction(icon('image'), '클립보드를 페이지로 추가', lambda: self.insert_clipboard_page(index))
        mime = QApplication.clipboard().mimeData()
        clipboard.setEnabled(bool(mime and (mime.hasImage() or mime.hasUrls())))
        menu.addAction(icon('open'), '파일로 추가…', lambda: self.add_pdf(insert_index=index))
        if point is None:
            button = self.side_buttons['blank']
            point = button.mapToGlobal(button.rect().topLeft())
        menu.exec(point)
        menu.deleteLater()

    def insert_clipboard_page(self, index):
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData()
        if mime and mime.hasUrls():
            paths = [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]
            if paths:
                self.add_pdf(paths=paths, insert_index=index)
                return
        image = clipboard.image()
        if image.isNull():
            self.notice.showMessage('복사한 이미지나 PDF · PNG · JPG 파일이 없습니다', 6000)
            return
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, 'PNG')
        buffer.close()
        if self.edit(lambda: self.document.insert_image_page(bytes(data), index)):
            self.view.goto(index)

    def insert_blank(self, checked=False, index=None):
        dialog = QDialog(self)
        dialog.setWindowTitle('빈 페이지 추가')
        layout = QFormLayout(dialog)
        location = QComboBox()
        location.addItems(['선택 페이지 뒤','선택 페이지 앞'])
        size = QComboBox()
        size.addItems(['현재 페이지와 동일','A4','A3','Letter'])
        current = self.selected_pages()[0] if index is None else min(max(index - 1, 0), self.document.page_count - 1)
        width, height = self.document.page_size(current)
        orientation = QComboBox()
        orientation.addItems(['세로','가로'])
        orientation.setCurrentIndex(int(width > height))
        if index is None:
            layout.addRow('위치',location)
        layout.addRow('크기',size)
        layout.addRow('방향',orientation)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec():
            i = self.selected_pages()[0]
            dimensions = [None,(595,842),(842,1191),(612,792)][size.currentIndex()]
            if dimensions is None:
                rect = self.document.doc[i].rect
                dimensions = (rect.width,rect.height)
            short, long = sorted(dimensions)
            dimensions = (long, short) if orientation.currentIndex() else (short, long)
            target = i+(location.currentIndex()==0) if index is None else index
            if self.edit(lambda: self.document.insert_blank(target,*dimensions)):
                self.view.goto(target)

    def replace_pages(self):
        from .dialogs import PagePickerDialog
        path,_ = QFileDialog.getOpenFileName(self,'가져올 PDF 선택','','PDF 문서 (*.pdf)')
        if not path:
            return
        dialog = PagePickerDialog(path,parent=self)
        if getattr(dialog,'valid',True) and dialog.exec():
            index = self.selected_pages()[0]
            self.edit(lambda: self.document.replace(index,path,dialog.selected_pages,dialog.password))

    def add_pdf(self, checked=False, paths=None, insert_index=None):
        """Add PDF or image pages at one slot; order multiple files before inserting."""
        from .dialogs import MergeDialog, PAGE_FILE_FILTER, _open_pdf
        if self.loading is not None or not self.document.page_count or not self.resolve_placement():
            return
        if paths is None:
            paths, _ = QFileDialog.getOpenFileNames(self, '파일을 페이지로 추가', '', PAGE_FILE_FILTER)
        if not paths:
            return
        index = max(self.selected_pages()) + 1 if insert_index is None else insert_index
        passwords, ranges = {}, None
        if len(paths) > 1:
            dialog = MergeDialog(parent=self, paths=paths, purpose='pages', current_page=self.current,
                                 document_pages=self.document.page_count, insert_index=index)
            if not dialog.exec():
                return
            paths, passwords, ranges = dialog.paths, dialog.passwords, dialog.selected_ranges
        elif Path(paths[0]).suffix.lower() == '.pdf':
            try:
                source, password = _open_pdf(paths[0], self)
                if source is None:
                    return
                source.close()
                passwords[str(Path(paths[0]).resolve())] = password
            except Exception as exc:
                self.error(exc)
                return
        if self.edit(lambda: self.document.insert_files(paths, index, passwords=passwords, selected_ranges=ranges)):
            self.view.goto(index)

    def standalone_merge(self, checked=False, paths=None):
        from .dialogs import MergeDialog
        dialog = MergeDialog(parent=self,paths=paths)
        if dialog.exec():
            output,_ = QFileDialog.getSaveFileName(self,'병합한 PDF 저장',str(Path.home()/'병합.pdf'),'PDF 문서 (*.pdf)')
            if output:
                if not output.lower().endswith('.pdf'):
                    output += '.pdf'
                if any(Path(output).resolve()==Path(p).resolve() for p in dialog.paths):
                    self.error('병합 결과는 원본과 다른 파일 이름으로 저장해 주세요.')
                    return
                if Path(output).exists():
                    self.error('같은 이름의 파일이 이미 있습니다. 병합 결과는 새 파일 이름으로 저장해 주세요.')
                    return
                self.run_worker({'operation':'merge','paths':dialog.paths,'output':output,'passwords':getattr(dialog,'passwords',{}),'selected_ranges':getattr(dialog,'selected_ranges',None)},'PDF를 병합하고 있습니다')

    # Kept for callers that explicitly request a new merged output, including
    # the home screen and existing automation.
    def merge(self, checked=False, paths=None):
        return self.standalone_merge(checked, paths)

    def split(self):
        from .dialogs import SplitDialog
        if not self.resolve_placement():
            return
        dialog = SplitDialog(self.document,parent=self,selected_pages=self.selected_pages())
        if dialog.exec():
            folder = QFileDialog.getExistingDirectory(self,'분리한 PDF를 저장할 폴더')
            if folder:
                self.run_worker({'operation':'split','groups':dialog.groups,'output_dir':folder,'stem':Path(self.document.path or '문서.pdf').stem,'include_remaining':dialog.include_remaining},'PDF를 분리하고 있습니다',snapshot=True)

    def extract_pages(self):
        from .dialogs import SplitDialog
        if not self.resolve_placement():
            return
        dialog = SplitDialog(self.document, parent=self, selected_pages=self.selected_pages(), extract=True)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        output = self.output_path('_추출')
        if not output:
            return
        if Path(output).exists():
            self.error('같은 이름의 파일이 이미 있습니다. 추출할 PDF는 새 파일 이름으로 저장해 주세요.')
            return
        self.run_worker({'operation': 'extract', 'pages': dialog.groups[0], 'output': output},
                        '선택한 페이지를 저장하고 있습니다', snapshot=True)

    def number(self):
        from .dialogs import NumberingDialog
        if not self.resolve_placement():
            return
        dialog = NumberingDialog(self.document, current_page=self.current, parent=self,
                                 start_right=self.view.start_right, spread=self.view.is_spread)
        if dialog.exec():
            if dialog.remove_ids:
                self.remove_number_items(dialog.remove_ids, len(self.document.page_marks()))
            else:
                self.edit(lambda: self.document.number_pages(**dialog.options))

    def remove_numbers(self):
        from .dialogs import MarkRemoveDialog
        if not self.resolve_placement():
            return
        items = self.document.page_marks()
        if not items:
            QMessageBox.information(self, '페이지 번호 및 머리말 제거', 'XDF로 넣은 페이지 번호와 머리말이 없습니다.\n'
                                    '이전 버전이나 다른 프로그램에서 넣은 번호·머리말은 지울 수 없습니다.')
            return
        dialog = MarkRemoveDialog(items, self)
        if not dialog.exec():
            return
        self.remove_number_items(dialog.ids, len(items))

    def remove_number_items(self, ids, total):
        outcome = []
        if self.edit(lambda: outcome.extend(self.document.remove_marks(ids))):
            removed, kept = outcome
            what = '페이지 번호와 머리말' if len(ids) == total else '고른 항목'
            message = f'{len(removed):,}쪽의 {what}을 지웠습니다 · Ctrl+Z로 되돌릴 수 있습니다'
            if kept:
                message += f' · 주변이 바뀐 {len(kept):,}쪽은 그대로 두었습니다'
            self.notice.showMessage(message, 8000)

    def compress(self):
        from .dialogs import CompressionDialog
        if not self.resolve_placement():
            return
        dialog = CompressionDialog(self.document,parent=self)
        if dialog.exec():
            output = self.output_path('_저용량')
            if not output:
                return
            if self.document.path and Path(output).resolve()==Path(self.document.path).resolve():
                self.error('저용량 문서는 원본과 다른 이름으로 저장해 주세요.')
                return
            if Path(output).exists():
                self.error('같은 이름의 파일이 이미 있습니다. 저용량 문서는 새 파일 이름으로 저장해 주세요.')
                return
            self.run_worker({'operation':'compress','output':output,'options':dialog.options},'파일 크기를 최적화하고 있습니다',snapshot=True)

    def home_split(self):
        if self.open_dialog():
            self.split()

    def home_compress(self):
        if self.open_dialog():
            self.compress()

    def run_worker(self,task,title,snapshot=False):
        if self.worker:
            return
        try:
            task = dict(task)
            self.worker_temp = tempfile.TemporaryDirectory(prefix='adf-job-')
            folder = Path(self.worker_temp.name)
            _restrict_worker_directory(folder)
            if snapshot:
                original = self.document.doc
                permission = pymupdf.PDF_PERM_COPY if task['operation'] in ('split', 'extract') else pymupdf.PDF_PERM_MODIFY
                if not original or not (getattr(original,'_adf_owner_authenticated',False) or original.permissions & permission):
                    raise PermissionError('이 PDF는 소유자가 편집 또는 추출을 제한했습니다. 소유자 암호로 다시 열어 주세요.')
                snapshot_path = folder/'document.pdf'
                self.document.write_snapshot(snapshot_path)
                task['source'] = str(snapshot_path)
                task['source_password'] = getattr(original,'_adf_password','')
                task['original_source'] = self.document.path
                task['original_size'] = Path(self.document.path).stat().st_size if self.document.path and Path(self.document.path).is_file() else snapshot_path.stat().st_size
            task['result'] = str(folder/'result.json')
            # Only the parent publishes completed exports. Killing a canceled
            # child therefore cannot leave partial PDFs in the user's folder.
            task['defer_publish'] = True
            request = folder/'task.json'
            request.write_text(json.dumps(task,ensure_ascii=False),encoding='utf-8')
            self.worker_task = task
            self.worker = QProcess(self)
            self.worker.setProgram(sys.executable)
            self.worker.setArguments(([] if getattr(sys,'frozen',False) else [str(resource_path('main.py'))])+['--worker',str(request)])
            self.progress = QProgressDialog(title,'취소',0,0,getattr(self,'export_parent',self))
            self.progress.setWindowTitle('XDF')
            # Blocks only the window that runs the task, so other XDF windows stay usable.
            self.progress.setWindowModality(Qt.WindowModality.WindowModal)
            self.progress.setMinimumDuration(0)
            self.progress.canceled.connect(self.cancel_worker)
            self.worker.finished.connect(self.worker_finished)
            self.worker.errorOccurred.connect(self.worker_error)
            self.worker.start()
            self.progress.show()
        except Exception as e:
            if self.worker:
                self.worker.deleteLater()
            self.worker = None
            if self.worker_temp:
                self.worker_temp.cleanup()
            self.worker_temp = None
            self.error(e)

    def worker_error(self,error):
        if error == QProcess.ProcessError.FailedToStart:
            self.worker_finished(-1,QProcess.ExitStatus.CrashExit)

    def cancel_worker(self):
        if self.worker and self.worker.processId():
            try:
                _kill_worker_process_tree(self.worker.processId())
            except Exception:
                self.worker.kill()

    def worker_finished(self,exit_code,status):
        if not self.worker:
            return
        task = self.worker_task
        canceled = self.progress.wasCanceled()
        try:
            result_path = Path(task['result'])
            result = json.loads(result_path.read_text(encoding='utf-8')) if result_path.exists() else {'error':'작업이 중단되었습니다.'}
        except Exception:
            result = {'error':'결과를 읽을 수 없습니다.'}
        if not canceled and exit_code == 0 and 'error' not in result and task['operation']=='compress':
            data = result['result']
            message = f'압축 결과를 저장할까요?\n\n{data["original_size"]/1024**2:.2f} MB → {data["output_size"]/1024**2:.2f} MB'
            if task.get('options',{}).get('target_mb') is not None:
                message += '\n목표 용량: ' + ('도달했습니다.' if data.get('target_met') else '도달하지 못했습니다.')
            if data['output_size'] >= data['original_size']:
                message += '\n이 문서는 현재 설정으로 용량이 줄어들지 않았습니다.'
            message += f'\n\n{task["output"]}'
            self.progress.hide()
            answer = QMessageBox.question(self,'저용량 저장 미리보기',message,
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save)
            canceled = answer != QMessageBox.StandardButton.Save
        if not canceled and exit_code == 0 and 'error' not in result:
            self.progress.setLabelText('완성된 PDF를 저장하고 있습니다')
            self.progress.setCancelButton(None)
            try:
                _publish_worker_outputs(result.get('pending_outputs',[]),Path(task['result']).parent)
            except Exception as error:
                result = {'error':str(error)}
        self.progress.close()
        self.progress.deleteLater()
        self.worker.deleteLater()
        self.worker = None
        self.worker_temp.cleanup()
        self.worker_temp = None
        if canceled:
            self.notice.showMessage('작업을 취소했습니다 · 저장된 파일이 없습니다',5000)
            return
        if exit_code != 0 or 'error' in result:
            self.error(result.get('error','작업을 완료하지 못했습니다.'))
            return
        if task['operation']=='compress':
            data = result['result']
            original = data['original_size']/1024**2
            output = data['output_size']/1024**2
            message = f'저장 완료\n\n{original:.2f} MB → {output:.2f} MB\n{task["output"]}'
            if data.get('target_met') is False:
                message += '\n\n설정한 목표 용량에 도달하지 못했습니다. 품질이나 DPI를 낮춰 다시 시도할 수 있습니다.'
            QMessageBox.information(self,'저용량 저장 결과',message)
        elif task['operation']=='split':
            QMessageBox.information(self,'분리 완료',f'{len(result["result"])}개 PDF를 저장했습니다.\n{task["output_dir"]}')
        elif task['operation']=='extract':
            self.notice.showMessage(f'페이지 추출 완료 · {task["output"]}', 12000)
        else:
            self.notice.showMessage(f'병합 완료 · {task["output"]}',12000)
            if self.manager is not None:
                self.manager.open_paths([task['output']], origin=self)
            else:
                self.open_path(task['output'])

    def compare_versions(self):
        from .compare_widgets import CompareDialog
        dialog = CompareDialog(self, self.document.path or '')
        dialog.exec()
        dialog.deleteLater()

    def export_markdown(self):
        if self.worker or not self.document.page_count or not self.resolve_placement():
            return
        from .document import _require_permission
        from .markdown_widgets import MarkdownOptionsDialog, export_markdown
        try:
            _require_permission(self.document.doc, pymupdf.PDF_PERM_COPY)
            dialog = MarkdownOptionsDialog(self.document, self.current, self.selected_pages(), self)
            if not dialog.exec():
                dialog.deleteLater()
                return
            options = dialog.options
            dialog.deleteLater()
            result = export_markdown(self, options)
            if result is None:
                self.notice.showMessage('Markdown 내보내기를 취소했습니다 · 결과 파일은 저장하지 않았습니다', 8000)
                return
            self.notice.showMessage(f'Markdown 내보내기 완료 · {options["output"]}', 15000)
            message = f'{result["pages"]}페이지 · 표 {result["tables"]}개 · 그림 {result["figures"]}개\n\n{options["output"]}'
            if result['warnings']:
                message += f'\n\n확인이 필요한 항목 {len(result["warnings"])}개가 있습니다. conversion.json과 원본을 비교하세요.'
            box = QMessageBox(QMessageBox.Icon.Information, 'Markdown 내보내기 완료', message,
                              QMessageBox.StandardButton.Close, self)
            folder_button = box.addButton('저장 폴더 열기', QMessageBox.ButtonRole.ActionRole)
            box.exec()
            if box.clickedButton() == folder_button:
                QDesktopServices.openUrl(QUrl.fromLocalFile(options['output']))
        except Exception as error:
            self.error(error)

    def export_hwpx(self):
        if self.worker or not self.document.page_count or not self.resolve_placement():
            return
        from .document import _require_permission
        from .hwpx_widgets import HwpxOptionsDialog, run_hwpx_job
        try:
            _require_permission(self.document.doc, pymupdf.PDF_PERM_COPY)
            dialog = HwpxOptionsDialog(self.document, self.current, self.selected_pages(), self)
            if not dialog.exec():
                dialog.deleteLater()
                return
            options = dialog.options
            dialog.deleteLater()
            result = run_hwpx_job(self, dict(operation='convert', options=options))
            if result is None:
                self.notice.showMessage('HWPX 변환을 취소했습니다', 8000)
                return
            self.notice.showMessage(f'HWPX 저장 완료 · {options["output"]}', 15000)
            message = (f'{result["pages"]}쪽 · 편집 가능한 문단 {result["paragraphs"]}개 · '
                       f'표 {result["tables"]}개 · 그림 {result["figures"]}개\n\n{options["output"]}')
            if result['warnings']:
                message += '\n\n원본과 대조할 항목:\n' + '\n'.join(
                    (f'{item["page"]}쪽: ' if item['page'] else '') + item['message']
                    for item in result['warnings'][:4])
                if len(result['warnings']) > 4:
                    message += f'\n외 {len(result["warnings"]) - 4}개 항목'
            box = QMessageBox(QMessageBox.Icon.Information, 'HWPX 변환 완료', message,
                              QMessageBox.StandardButton.Close, self)
            folder_button = box.addButton('저장 폴더 열기', QMessageBox.ButtonRole.ActionRole)
            box.exec()
            if box.clickedButton() == folder_button:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(options['output']).parent)))
        except Exception as error:
            self.error(error)

    def show_stamps(self):
        from .stamps import StampLibrary
        from .stamp_widgets import StampDock
        try:
            if self.stamp_dock is None:
                if self.stamp_library is None:
                    if self.smoke:
                        self.stamp_temp = tempfile.TemporaryDirectory(prefix='adf-stamps-test-')
                        folder = Path(self.stamp_temp.name)
                    else:
                        folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
                    self.stamp_library = StampLibrary(folder/'stamps.sqlite3')
                self.stamp_dock = StampDock(self.stamp_library, self)
                self.stamp_dock.stampSelected.connect(self.start_stamp)
                self.stamp_dock.stampRemoved.connect(self.stamp_removed)
                self.stamp_dock.stopRequested.connect(self.stop_stamp)
                self.stamp_dock.visibilityChanged.connect(self.stamp_visibility_changed)
                self.view.stampRequested.connect(self.apply_stamp)
                self.view.stampCanceled.connect(self.stop_stamp)
                self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.stamp_dock)
            self.stamp_dock.set_editable(bool(self.document.page_count and self.document.editable))
            self.stamp_dock.show()
            self.stamp_dock.raise_()
        except Exception as error:
            self.error(error)

    def stamp_visibility_changed(self, visible):
        if not visible:
            self.stop_stamp()

    def start_stamp(self, identifier):
        if not self.stamp_library or not self.document.page_count or not self.document.editable:
            return
        if not self.resolve_placement():
            return
        self.stop_pen()
        self.clear_content_selection()
        try:
            stamp = self.stamp_library.get(identifier)
            pm = QPixmap()
            if not pm.loadFromData(stamp.png):
                raise ValueError('등록된 도장 이미지를 읽을 수 없습니다.')
            self.stop_stamp()
            self.view.text_mode = False
            self.view.image_mode = False
            self.actions['text'].setChecked(False)
            self.actions['text_add'].setChecked(False)
            self.actions['select_image'].setChecked(False)
            self.selected_image = None
            self.view.clear_region_selection()
            self.view.set_highlights([])
            self.active_stamp_id = identifier
            self.view.start_stamp(pm, stamp.width_mm)
            self.stamp_dock.set_active(identifier)
            self.notice.showMessage(f'{stamp.name} · PDF를 클릭해서 찍으세요 · Esc로 종료')
        except Exception as error:
            self.stop_stamp()
            self.error(error)

    def stop_stamp(self):
        if self.active_stamp_id is None and self.view.stamp_pixmap is None:
            return
        self.active_stamp_id = None
        self.view.stop_stamp()
        self.view.setDragMode(PdfView.DragMode.ScrollHandDrag if self.pointer_mode == 'hand_tool' else PdfView.DragMode.NoDrag)
        if self.stamp_dock:
            self.stamp_dock.set_active(None)

    def stamp_removed(self, identifier):
        if identifier == self.active_stamp_id:
            self.stop_stamp()

    def apply_stamp(self, page_index, rect):
        if self.worker or not self.active_stamp_id or not self.document.editable:
            return
        try:
            # Reload by registered ID on every click; deleted/changed library
            # entries cannot leave an unregistered image active in the viewer.
            stamp = self.stamp_library.get(self.active_stamp_id)
            self.document.add_image(page_index, rect, stamp.png, rotate=self.document.doc[page_index].rotation)
            self.view.invalidate_page(page_index)
            self.thumbnails.invalidate_page(page_index)
            self.refresh_actions()
            self.notice.showMessage(f'{stamp.name} · 계속 클릭해서 찍을 수 있습니다 · Ctrl+Z 취소 · Esc 종료')
        except Exception as error:
            self.stop_stamp()
            self.error(error)

    def insert_image(self):
        path,_ = QFileDialog.getOpenFileName(self,'이미지 삽입','','이미지 (*.png *.jpg *.jpeg)')
        if path:
            try:
                self.begin_image(Path(path).read_bytes())
            except Exception as e:
                self.error(e)

    def paste_image(self):
        image = QApplication.clipboard().image()
        if image.isNull():
            self.notice.showMessage('클립보드에 이미지가 없습니다',5000)
            return
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer,'PNG')
        self.begin_image(bytes(data))

    def begin_image(self,data, width_mm=None, page_index=None, point=None):
        if not self.resolve_placement():
            return
        self.stop_pen()
        self.stop_stamp()
        self.clear_content_selection()
        pm = QPixmap()
        if not pm.loadFromData(data):
            self.error('이 이미지 파일을 읽을 수 없습니다.')
            return
        self.image_data = data
        self.view.place_image(pm, width_mm=width_mm, page_index=page_index, point=point)
        self.imagebar.show()

    def cancel_image(self):
        self.view.cancel_image()
        self.image_data = None
        self.imagebar.hide()

    def commit_image(self):
        if not self.view.placement:
            return True
        index,rect = self.view.image_rect()
        data = self.image_data
        try:
            self.document.add_image(index,rect,data,rotate=self.document.doc[index].rotation)
            self.cancel_image()
            self.refresh_document()
            return True
        except Exception as e:
            self.error(e)
            return False

    def toggle_text(self, checked, add=False):
        """Edit the paragraph under the pointer, or create text in empty space."""
        key, other = ('text_add', 'text') if add else ('text', 'text_add')
        self.stop_pen()
        self.stop_stamp()
        if not checked and self.text_selection_dirty and not self.apply_text():
            self.actions[key].setChecked(True)
            return
        if checked and self.actions[other].isChecked():
            if not self.finish_text_selection():
                self.actions[key].setChecked(False)
                return
            self.actions[other].setChecked(False)
        self.view.text_mode = checked
        self.view.text_add_mode = checked and add
        self.view.object_mode = False
        self.actions['object_tool'].setChecked(False)
        self.view.image_mode = False
        self.actions['select_image'].setChecked(False)
        self.clear_content_selection()
        self.textbar.setVisible(checked and self.text_selection is not None)
        if checked:
            self.view.setDragMode(PdfView.DragMode.NoDrag)
            if add:
                self.notice.showMessage('글을 쓸 곳을 클릭하세요 · 완료나 Esc로 반영 · 다시 누르면 끝냅니다', 6000)
            else:
                self.notice.showMessage('기존 글을 클릭하면 수정 · 빈 곳을 클릭하면 새 글 추가 · 완료나 Esc로 반영', 6000)
            self.view.update_content_cursor()
        else:
            self.clear_text_selection()
            self.view.setDragMode(PdfView.DragMode.NoDrag if self.pointer_mode == 'select_tool' else PdfView.DragMode.ScrollHandDrag)
            self.notice.showMessage('텍스트 수정 내용은 문서에 반영되었습니다 · 저장할 때 한 번에 기록됩니다')

    def toggle_image_select(self,checked):
        self.stop_pen()
        self.stop_stamp()
        if self.text_selection_dirty and not self.apply_text():
            self.actions['select_image'].setChecked(False)
            return
        self.view.image_mode = checked
        self.view.text_mode = False
        self.actions['text'].setChecked(False)
        self.actions['text_add'].setChecked(False)
        self.textbar.hide()
        self.clear_text_selection()
        self.clear_content_selection()
        self.view.setDragMode(PdfView.DragMode.NoDrag if checked or self.pointer_mode == 'select_tool' else PdfView.DragMode.ScrollHandDrag)
        self.notice.showMessage('기존 이미지를 클릭한 뒤 Delete를 누르면 삭제됩니다' if checked else '이미지 선택을 해제했습니다')

    def select_image(self,page,xref):
        self.clip_text = ''
        self.selected_image = (page,xref)
        self.notice.showMessage('이미지 선택됨 · Ctrl+C로 복사 · Delete로 삭제 · Esc로 선택 해제')

    def edit_text(self,page,span):
        if self.text_selection_dirty and not self.apply_text():
            return
        if span.get('wmode', 0) or tuple(span.get('dir', (1, 0))) != (1, 0):
            self.notice.showMessage('세로쓰기나 기울어진 텍스트는 아직 문단 편집을 지원하지 않습니다', 6000)
            return
        self.clear_text_selection()
        if span.get('new'):
            family, size, color = self.new_text_style
            span = {**span, 'size': size, 'color': color}
            source = next((font for font in map(installed_font, filter(None, [
                family, 'Malgun Gothic', 'Apple SD Gothic Neo', 'Arial', 'DejaVu Sans']))
                if font is not None and self.activate_edit_font(font)), None)
            if source is None:
                self.notice.showMessage('글을 쓸 글꼴을 찾지 못했습니다', 6000)
                return
        else:
            source = original_font(self.document.doc[page], span.get('font', ''), span.get('text', ''))
            if source is None or not self.activate_edit_font(source):
                source = installed_font(span.get('font', '').split('+')[-1])
                if source is None or source.missing(span.get('text', '')) or not self.activate_edit_font(source):
                    source = self.choose_replacement_font(span.get('font', ''), span.get('text', ''),
                                                          page=self.document.doc[page])
                    if source is None or not self.activate_edit_font(source):
                        return
        self.text_selection = (page, span)
        color_value = int(span.get('color', 0))
        color = QColor((color_value >> 16) & 255, (color_value >> 8) & 255, color_value & 255)
        self._updating_text_controls = True
        self.text_value.setPlainText(span.get('text', ''))
        self.text_size.setValue(max(4, min(144, float(span.get('size', 11)))))
        self.text_font.setToolTip(f"{source.label} · {source.source}" if span.get('new') else
                                  f"원본 글꼴: {span.get('font', '')} · {source.source}")
        self.text_color.color = color
        self.text_color._update()
        self._updating_text_controls = False
        self.text_selection_dirty = False
        self.set_text_controls_enabled(True)
        self.textbar.show()
        self.view.select_text(page, span, editor=self.text_value)
        self._updating_text_controls = True
        self.view.style_text_editor(self.text_font.currentFont(), self.text_size.value(), self.text_color.color)
        self._updating_text_controls = False
        if 'click_point' in span:
            from PySide6.QtCore import QPoint
            x, y = span['click_point']
            self.text_value.setTextCursor(self.text_value.cursorForPosition(QPoint(round(x-span['bbox'][0]), round(y-span['bbox'][1]))))
        self.text_value.setFocus()

    def set_text_controls_enabled(self, enabled):
        for widget in (getattr(self, 'text_value', None), getattr(self, 'text_font', None),
                       getattr(self, 'text_size', None), getattr(self, 'text_color', None),
                       getattr(self, 'text_apply', None)):
            if widget is not None:
                widget.setEnabled(enabled)

    def update_text_preview(self, *_):
        if self._updating_text_controls or not self.text_selection or not getattr(self.view, 'text_placement', None):
            return
        self.text_selection_dirty = True
        if not self.ensure_text_font(prompt=False):
            self.font_check_timer.start(0)
            return
        self.view.style_text_editor(self.text_font.currentFont(), self.text_size.value(), self.text_color.color)
        self.view.update_text_preview(self.text_value.toPlainText(), None,
                                      self.text_size.value(), self.text_color.rgb, fontbuffer=self.edit_font.data)

    def release_edit_font(self):
        if not hasattr(self, 'edit_font_id'):
            return
        self.font_check_timer.stop()
        previous = self._updating_text_controls
        self._updating_text_controls = True
        self.text_font.clearDocumentFonts()
        self._updating_text_controls = previous
        if self.edit_font_id >= 0:
            QFontDatabase.removeApplicationFont(self.edit_font_id)
        self.edit_font_id, self.edit_font, self.edit_font_family = -1, None, None

    def activate_edit_font(self, source):
        try:
            font_id = QFontDatabase.addApplicationFontFromData(source.preview_data())
        except Exception:
            return False
        families = QFontDatabase.applicationFontFamilies(font_id)
        if not families:
            if font_id >= 0:
                QFontDatabase.removeApplicationFont(font_id)
            return False
        self.release_edit_font()
        self.edit_font_id, self.edit_font, self.edit_font_family = font_id, source, families[0]
        previous = self._updating_text_controls
        self._updating_text_controls = True
        self.text_font.setDocumentFont(source, families[0])
        self._updating_text_controls = previous
        return True

    def choose_replacement_font(self, original, text, missing='', page=None):
        """Ask for a stand-in font, suggesting installed fonts with similar names first."""
        import dataclasses
        from .fonts import font_flags, similar_fonts
        from .font_widgets import FontSubstituteDialog
        choice_key = normal_name(original)
        remembered = self.font_choices.get(choice_key)
        if remembered is not None and not remembered.missing(text):
            return remembered
        try:
            saved = json.loads(self.settings.value('fonts/substitutes', '{}') or '{}')
        except ValueError:
            saved = {}
        flags, weight = font_flags(page, original) if page is not None else (0, None)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            candidates = similar_fonts(original, text, flags=flags, weight=weight, preferred=saved.get(choice_key))
        finally:
            QApplication.restoreOverrideCursor()
        if not candidates:
            QMessageBox.information(self, '글꼴 확인', '이 텍스트를 지원하는 글꼴을 찾지 못했습니다. 현재 문단 편집을 취소합니다.')
            return None
        dialog = FontSubstituteDialog(original, text, candidates, missing, self)
        if not dialog.exec() or dialog.choice is None:
            return None
        shown = original.split('+')[-1]
        # The text bar says which font stands in for the original, as Illustrator marks substituted text.
        choice = dataclasses.replace(dialog.choice, source=f'대체 글꼴 {dialog.choice.label}')
        if dialog.remember.isChecked():
            self.font_choices[choice_key] = choice
        if dialog.save_exception.isChecked():
            saved[choice_key] = dialog.choice.label
            self.settings.setValue('fonts/substitutes', json.dumps(saved, ensure_ascii=False))
        self.notice.showMessage(f'「{shown}」 대신 「{dialog.choice.label}」 글꼴로 편집합니다', 6000)
        return choice

    def ensure_text_font(self, prompt=True):
        if not self.text_selection:
            return False
        text = self.text_value.toPlainText()
        chosen = self.text_font.currentFont().family()
        if chosen != self.edit_font_family:
            candidate = installed_font(chosen)
            if candidate and not candidate.missing(text) and self.activate_edit_font(candidate):
                return True
            original = chosen
            missing = candidate.missing(text) if candidate else ''
        else:
            if self.edit_font and not self.edit_font.missing(text):
                return True
            original = self.edit_font.label if self.edit_font else self.text_selection[1].get('font', '')
            missing = self.edit_font.missing(text) if self.edit_font else ''
            candidate = installed_font(original)
            if candidate and not candidate.missing(text) and self.activate_edit_font(candidate):
                return True
        if not prompt:
            return False
        self.font_check_timer.stop()
        replacement = self.choose_replacement_font(original, text, missing)
        if replacement and self.activate_edit_font(replacement):
            return True
        self.clear_text_selection()
        return False

    def check_text_font(self):
        if self.ensure_text_font():
            self.update_text_preview()

    def text_geometry_changed(self):
        if self.text_selection:
            self.text_selection_dirty = True
            self.update_text_preview()

    def clear_text_selection(self):
        self.view.clear_text_selection()
        self.release_edit_font()
        self.text_selection = None
        self.text_selection_dirty = False
        self.textbar.hide()
        if hasattr(self, 'text_value'):
            self._updating_text_controls = True
            self.text_value.clear()
            self._updating_text_controls = False
            self.set_text_controls_enabled(False)

    def finish_text_selection(self):
        if self.text_selection_dirty and not self.apply_text():
            return False
        self.clear_text_selection()
        return True

    def apply_text(self):
        if not self.text_selection or not getattr(self.view, 'text_placement', None):
            return True
        if not self.text_selection_dirty:
            return True
        page, selection = self.text_selection
        source_rect = selection['bbox']
        target_rect = self.view.text_rect()
        if target_rect is None:
            return True
        if selection.get('new') and not self.text_value.toPlainText().strip():
            return True
        if not self.ensure_text_font():
            return not self.text_selection
        if selection.get('new'):
            color = self.text_color.color
            self.new_text_style = (self.edit_font.label, self.text_size.value(),
                                   (color.red() << 16) | (color.green() << 8) | color.blue())
            self.view.new_text_size = self.text_size.value()
        try:
            self.document.replace_text(page, source_rect, self.text_value.toPlainText(),
                                       font_size=self.text_size.value(), color=self.text_color.rgb,
                                       fontbuffer=self.edit_font.data, fit=True, target_rect=target_rect,
                                       source_rects=selection.get('source_rects'), lineheight=selection.get('lineheight'))
            self.refresh_document()
            self.notice.showMessage('텍스트를 문서에 반영했습니다 · 마지막에 저장하면 모든 변경이 함께 기록됩니다', 6000)
            return True
        except Exception as exc:
            self.error(exc)
            return False

    def change_pointer(self, mode):
        if mode in ('pen', 'eraser', 'object_tool') and (not self.document.editable or self.worker):
            self.actions[self.pointer_mode].setChecked(True)
            return False
        if mode == 'region_tool' and not self.copy_allowed():
            self.actions[self.pointer_mode].setChecked(True)
            return False
        if not self.resolve_placement():
            self.actions[self.pointer_mode].setChecked(True)
            return False
        if self.text_selection_dirty and not self.apply_text():
            self.actions[self.pointer_mode].setChecked(True)
            return
        self.pointer_mode = mode
        self.actions[mode].setChecked(True)
        if hasattr(self, 'pen_menu'):
            self.pen_menu.hide()
        self.stop_stamp()
        self.view.setDragMode(PdfView.DragMode.ScrollHandDrag if mode == 'hand_tool' else PdfView.DragMode.NoDrag)
        if mode in ('pen', 'eraser'):
            self.view.pen.tool = mode
        self.view.pen.set_enabled(mode in ('pen', 'eraser'))
        self.view.text_mode = False
        self.view.image_mode = False
        self.view.object_mode = mode == 'object_tool'
        if mode != 'object_tool':
            self.view.shape_kind = None
            self.shape_properties.set_draw_kind(None)
        self.view.copy_region_mode = mode == 'region_tool'
        self.actions['text'].setChecked(False)
        self.actions['text_add'].setChecked(False)
        self.textbar.hide()
        self.clear_text_selection()
        self.clear_content_selection()
        self.actions['select_image'].setChecked(False)
        self.view.update_content_cursor()
        if mode == 'region_tool':
            self.notice.showMessage('복사할 영역을 드래그하세요 · 표·그래프·글을 함께 이미지로 복사 · Esc 종료', 6000)
        elif mode == 'object_tool':
            self.notice.showMessage('도형·이미지·필기를 클릭하세요 · 끌어서 이동 · 모서리로 크기 조절 · 더블클릭 노드 편집 · Delete 삭제', 6000)
        return True

    def toggle_hand_tool(self):
        """The hand stays on until clicked again or Esc, then the previous tool returns."""
        if self.pointer_mode != 'hand_tool':
            previous = (self.pointer_mode, [key for key in ('text', 'text_add', 'select_image') if self.actions[key].isChecked()])
            if self.change_pointer('hand_tool'):
                self.hand_return = previous
            return
        mode, checked = self.hand_return or ('select_tool', [])
        self.hand_return = None
        if not self.change_pointer(mode):
            return
        restores = {'text': self.toggle_text, 'text_add': lambda on: self.toggle_text(on, add=True),
                    'select_image': self.toggle_image_select}
        for key in checked:
            if self.actions[key].isEnabled():
                self.actions[key].setChecked(True)
                restores[key](True)

    def show_temporary_pan(self, active):
        # Space or the wheel button shows the hand pressed only while held.
        self.actions['hand_tool' if active else self.pointer_mode].setChecked(True)

    def activate_pen(self):
        self.toggle_drawing_tool('pen')

    def toggle_drawing_tool(self, tool):
        self.change_pointer('select_tool' if self.pointer_mode == tool else tool)

    def show_pen_options(self, tool='pen'):
        if (hasattr(self, 'pen_menu') and self.pen_menu.isVisible() and
                self.view.pen.tool == tool):
            self.pen_menu.hide()
            return
        if not self.change_pointer(tool):
            self.actions[self.pointer_mode].setChecked(True)
            return
        from .pen import PenMenu
        if not hasattr(self, 'pen_menu'):
            self.pen_menu = PenMenu(self.view.pen, self)
        self.pen_menu.change_tool(tool)
        button = self.pen_button if tool == 'pen' else self.eraser_button
        self.pen_menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def stop_pen(self):
        if hasattr(self, 'pen_menu'):
            self.pen_menu.hide()
        if self.pointer_mode in ('pen', 'eraser', 'region_tool', 'object_tool'):
            self.pointer_mode = 'select_tool'
            self.actions['select_tool'].setChecked(True)
            self.view.pen.set_enabled(False)
            self.view.copy_region_mode = False
            self.view.object_mode = False
            self.view.setDragMode(PdfView.DragMode.NoDrag)

    def apply_eraser(self, page_index, sweeps, radius):
        if self.worker or not self.document.editable:
            return
        try:
            if self.document.erase_ink(page_index, sweeps, radius):
                self.view.invalidate_page(page_index)
                self.view.render_visible()
                self.thumbnails.invalidate_page(page_index)
                self.refresh_actions()
                self.notice.showMessage('필기를 지웠습니다 · Ctrl+Z 취소 · Ctrl+S 저장', 4000)
        except Exception as error:
            self.error(error)

    def apply_ink(self, page_index, paths, color, width, kind='pencil', pressures=None):
        if self.worker or not self.document.editable:
            return
        try:
            self.document.add_ink(page_index, paths, color, width, kind, pressures)
            self.view.invalidate_page(page_index)
            self.thumbnails.invalidate_page(page_index)
            self.refresh_actions()
            self.notice.showMessage('필기 완료 · Esc 후 필기를 클릭하면 객체 조절 · Ctrl+Z 취소 · Ctrl+S 저장', 6000)
        except Exception as error:
            self.error(error)

    def transform_ink(self, index, xref, paths, frame):
        if self.worker or not self.document.editable:
            self.view.clear_ink_selection()
            return
        try:
            updated = self.document.transform_ink(index, xref, paths, frame)
            self.view.clear_ink_selection()
            self.view.invalidate_page(index)
            self.thumbnails.invalidate_page(index)
            self.view.select_ink(index, updated)
            self.refresh_actions()
            self.notice.showMessage('필기를 조절했습니다 · Ctrl+Z 취소 · Ctrl+S 저장', 4000)
        except Exception as error:
            self.view.clear_ink_selection()
            self.error(error)

    def transform_object(self, index, object_id, transform):
        if self.worker or not self.document.editable:
            self.view.clear_object_selection()
            return
        try:
            self.document.move_object(index,object_id,transform)
            self.view.invalidate_page(index)
            self.thumbnails.invalidate_page(index)
            self.view.select_object(index,object_id)
            self.refresh_actions()
            moved = (transform.a, transform.b, transform.c, transform.d) == (1, 0, 0, 1)
            self.notice.showMessage(('객체를 이동했습니다' if moved else '크기를 바꿨습니다')
                                    +' · Delete로 삭제 · Ctrl+Z 취소 · Ctrl+S 저장', 4000)
        except Exception as error:
            self.view.clear_object_selection()
            self.error(error)

    def reshape_object(self, index, object_id, parts):
        if self.worker or not self.document.editable:
            self.view.clear_object_selection()
            return
        try:
            self.document.reshape_object(index,object_id,parts)
            self.view.invalidate_page(index)
            self.thumbnails.invalidate_page(index)
            self.view.edit_nodes(index,object_id)
            self.refresh_actions()
            self.notice.showMessage('노드를 옮겼습니다 · Esc로 노드 편집 끝내기 · Ctrl+Z 취소', 4000)
        except Exception as error:
            self.view.clear_object_selection()
            self.error(error)

    def shape_defaults(self):
        """New shapes: no fill and a thin black outline unless the user chose otherwise."""
        style = dict(fill=None, stroke=(0., 0., 0.), width=.5)
        try:
            values = json.loads(self.settings.value('shape_defaults', '') or '{}')
            for field in ('fill', 'stroke'):
                color = values.get(field, style[field])
                style[field] = None if color is None else tuple(max(0., min(1., float(v))) for v in color)
                if style[field] is not None and len(style[field]) != 3:
                    raise ValueError
            style['width'] = max(0., min(1000., float(values.get('width', .5))))
            if style['fill'] is None and style['stroke'] is None:
                raise ValueError
            return style
        except (TypeError, ValueError, AttributeError):
            return dict(fill=None, stroke=(0., 0., 0.), width=.5)

    def save_shape_defaults(self, style):
        self.view.shape_style = dict(style)
        self.settings.setValue('shape_defaults', json.dumps(style))

    def choose_shape_kind(self, kind):
        self.view.cancel_shape()
        if kind is not None and self.pointer_mode != 'object_tool' and not self.change_pointer('object_tool'):
            self.shape_properties.set_draw_kind(None)
            return
        self.view.shape_kind = kind
        self.shape_properties.set_draw_kind(kind)
        self.view.update_content_cursor()
        if kind is not None:
            self.view.clear_object_selection()
            name = {'rect': '사각형', 'ellipse': '타원', 'line': '선'}[kind]
            self.notice.showMessage(name+'을 페이지에서 끌어 그리세요 · Shift 정비율 · Esc로 그리기 끝내기', 6000)

    def draw_shape(self, index, kind, points):
        if self.worker or not self.document.editable:
            return
        style = self.view.shape_style
        try:
            object_id = self.document.draw_shape(index, kind, *points, fill=style['fill'],
                                                 stroke=style['stroke'], width=style['width'])
            self.view.invalidate_page(index)
            self.thumbnails.invalidate_page(index)
            self.view.select_object(index, object_id)
            self.refresh_actions()
            self.notice.showMessage('도형을 그렸습니다 · 계속 끌어 더 그리기 · Esc로 그리기 끝내기 · Ctrl+Z 취소', 4000)
        except Exception as error:
            self.error(error)

    def clear_content_selection(self):
        self.view.clear_object_selection()
        self.view.clear_ink_selection()
        if self.selected_image is not None:
            self.view.set_highlights([])
        self.selected_image = None
        self.clip_text = ''
        self.view.clear_region_selection()

    def show_shape_options(self):
        if self.shape_properties.isVisible():
            self.shape_properties.hide()
            self.view.setFocus()
            return
        if self.worker or not self.document.editable:
            return
        if self.pointer_mode != 'object_tool' and not self.change_pointer('object_tool'):
            return
        selection = self.view.object_selection or self.view.node_editor
        if hasattr(self, 'pen_menu'):
            self.pen_menu.hide()
        self.shape_properties.set_target(selection.target if selection is not None else None)
        self.shape_properties.popup()

    def style_selected_object(self, changes):
        selection = self.view.object_selection or self.view.node_editor
        if selection is None or self.worker or not self.document.editable:
            return
        target = selection.target
        # Choosing the already selected color should not add an undo entry.
        def unchanged(field, value):
            old = target.get(field)
            if field in ('fill','stroke'):
                if (value is not None) != target['has_'+field]:
                    return False
                return value is None or old is not None and all(abs(a-b) < 1e-6 for a,b in zip(value,old))
            return old is not None and abs(value-old) < .005
        changes = {field: value for field,value in changes.items() if not unchanged(field,value)}
        if not changes:
            self.shape_properties.set_target(target)
            return
        index, object_id = selection.index, selection.object_id
        try:
            self.document.style_object(index,object_id,**changes)
            self.view.invalidate_page(index)
            self.thumbnails.invalidate_page(index)
            if self.view.node_editor is selection:
                self.view.edit_nodes(index,object_id)
            else:
                self.view.select_object(index,object_id)
            self.refresh_actions()
            self.notice.showMessage('도형 속성을 바꿨습니다 · Ctrl+Z 취소 · Ctrl+S 저장',4000)
        except Exception as error:
            self.shape_properties.set_target(target)
            self.error(error)

    def set_selected_text(self,text):
        if getattr(self.document.doc,'_adf_owner_authenticated',False) or self.document.doc.permissions & pymupdf.PDF_PERM_COPY:
            self.clip_text = text
            self.notice.showMessage('Ctrl+C 텍스트 복사 · Ctrl+Shift+C 영역을 이미지로 복사' if text else
                                        'Ctrl+C 또는 Ctrl+Shift+C로 선택 영역을 이미지로 복사',5000)
        else:
            self.clip_text = ''
            self.notice.showMessage('이 PDF는 텍스트 복사를 허용하지 않습니다',5000)

    def copy_text(self):
        if not self.copy_allowed():
            return
        if self.view.copy_region_mode and self.view.selected_region():
            self.copy_region()
            return
        if self.selected_image:
            doc = self.document.doc
            if not (getattr(doc, '_adf_owner_authenticated', False) or doc.permissions & pymupdf.PDF_PERM_COPY):
                self.notice.showMessage('이 PDF는 이미지 복사를 허용하지 않습니다', 5000)
                return
            try:
                _, xref = self.selected_image
                pm = pymupdf.Pixmap(doc, xref)
                if pm.colorspace and pm.colorspace.n not in (1, 3):
                    pm = pymupdf.Pixmap(pymupdf.csRGB, pm)
                mask = doc.extract_image(xref).get('smask')
                if mask and not pm.alpha:
                    pm = pymupdf.Pixmap(pm, pymupdf.Pixmap(doc, mask))
                picture = QPixmap()
                if not picture.loadFromData(pm.tobytes('png')):
                    raise ValueError('이미지를 복사할 수 없습니다.')
                QApplication.clipboard().setImage(picture.toImage())
                self.notify_copied('이미지가 복사되었습니다')
            except Exception as error:
                self.error(error)
        elif self.clip_text:
            QApplication.clipboard().setText(self.clip_text)
            self.notify_copied('텍스트가 복사되었습니다')
        elif self.view.selected_region():
            self.copy_region()

    def copy_allowed(self):
        doc = self.document.doc
        if doc is None:
            return False
        if not (getattr(doc, '_adf_owner_authenticated', False) or doc.permissions & pymupdf.PDF_PERM_COPY):
            self.notice.showMessage('이 PDF는 복사를 허용하지 않습니다', 5000)
            return False
        return True

    def copy_region(self):
        if self.worker or not self.copy_allowed():
            return
        region = self.view.selected_region()
        if region is None:
            self.change_pointer('region_tool')
            return
        try:
            from .viewer import page_raster
            index, bounds = region
            # Render the PDF itself at 216 dpi, excluding selection overlays.
            picture, _ = page_raster(self.document.doc[index], 3, bounds)
            QApplication.clipboard().setImage(picture.toImage())
            self.notify_copied('캡처가 복사되었습니다')
        except Exception as error:
            self.error(error)

    def notify_copied(self, message):
        from .notice_widgets import CopyNotice
        if not hasattr(self, 'copy_notice'):
            self.copy_notice = CopyNotice(self.view.viewport())
        self.copy_notice.announce(message)
        self.notice.showMessage(message+' · 클립보드 · Ctrl+V로 붙여넣기', 4000)

    def toggle_fullscreen(self):
        if self.fullscreen.active:
            self.fullscreen.exit()
        else:
            self.fullscreen.enter()

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() == QEvent.Type.WindowStateChange and hasattr(self, 'fullscreen')
                and self.fullscreen.active and not self.window().isFullScreen()):
            QTimer.singleShot(0, self.fullscreen.exit)

    def escape(self):
        if self.loading is not None and self.stack.currentWidget() is self.loading_page:
            self.cancel_loading()
            return
        if self.view.shape_draft is not None:
            self.view.cancel_shape()
        elif self.shape_properties.isVisible():
            self.shape_properties.hide()
            self.view.setFocus()
        elif hasattr(self, 'pen_menu') and self.pen_menu.isVisible():
            self.pen_menu.hide()
        elif self.view.pen.page is not None:
            self.view.pen.cancel()
        elif self.fullscreen.active:
            self.fullscreen.exit()
        elif self.view.pen.enabled:
            self.change_pointer('select_tool')
        elif self.view.node_editor is not None:
            editor = self.view.node_editor
            self.view.select_object(editor.index, editor.object_id)
        elif self.view.shape_kind is not None:
            self.choose_shape_kind(None)
        elif self.view.copy_region_mode or self.view.object_mode or self.view.image_mode:
            self.change_pointer('select_tool')
        elif self.pointer_mode == 'hand_tool':
            self.toggle_hand_tool()
        elif self.active_stamp_id:
            self.stop_stamp()
            self.notice.showMessage('스탬프 모드를 종료했습니다', 3000)
        elif self.view.placement:
            self.cancel_image()
        elif self.text_selection:
            self.finish_text_selection()
        elif self.actions['text'].isChecked():
            self.actions['text'].setChecked(False)
            self.toggle_text(False)
        elif self.actions['text_add'].isChecked():
            self.actions['text_add'].setChecked(False)
            self.toggle_text(False, add=True)
        elif self.window().isFullScreen():
            self.window().showNormal()
        else:
            self.close_search()
            self.clear_content_selection()
            self.view.set_highlights([])

    def show_search(self):
        self.searchbar.show()
        self.fullscreen.reveal('top')
        self.search_input.setFocus()
        self.search_input.selectAll()

    def start_search(self,*args):
        self.search_matches = []
        self.search_index = -1
        self.search_page = 0
        self.search_timer.stop()
        self.semantic_delay.stop()
        self.view.set_highlights([])
        if self.search_input.text().strip() and self.document.page_count:
            if self.semantic_toggle.isChecked():
                # Each query is embedded; wait until typing pauses or Enter.
                self.search_count.setText('입력을 마치면 찾습니다')
                if not self.searchbar.isHidden():
                    self.semantic_delay.start()
            else:
                self.search_count.setText('찾는 중…')
                self.search_timer.start(150)
        else:
            self.cancel_semantic_search()
            self.search_count.clear()

    def search_step(self):
        if self.search_page >= self.document.page_count:
            self.search_count.setText(f'{len(self.search_matches)}개 결과')
            self.view.set_highlights(self.search_matches)
            if self.search_matches:
                self.next_match()
            return
        try:
            query = self.search_input.text().strip()
            self.search_matches.extend((self.search_page,r) for r in self.document.doc[self.search_page].search_for(query))
            self.search_page += 1
            self.search_timer.start(0)
        except Exception as e:
            self.search_count.setText('검색 실패')
            self.notice.showMessage(str(e),7000)

    def next_match(self,direction=1):
        if self.search_matches and self.document.page_count:
            direction = direction if type(direction) is int else 1
            self.search_index = (self.search_index+direction)%len(self.search_matches)
            index,rect = self.search_matches[self.search_index]
            self.view.goto(index)
            page = self.view.pages[index]
            r = rect*self.document.doc[index].rotation_matrix
            self.view.ensureVisible(page.mapRectToScene(r.x0,r.y0,r.width,r.height),40,40)
            self.search_count.setText(f'{self.search_index+1} / {len(self.search_matches)}')

    def search_mode_changed(self, semantic):
        self.search_input.setPlaceholderText('찾고 싶은 내용을 문장으로 입력하세요' if semantic else '문서에서 찾을 텍스트')
        self.cancel_semantic_search()
        self.start_search()
        self.search_input.setFocus()

    def search_return(self):
        if self.semantic_toggle.isChecked() and not self.search_matches:
            self.run_semantic_search()
        else:
            self.next_match()

    def close_search(self):
        self.cancel_semantic_search()
        self.searchbar.hide()

    def run_semantic_search(self):
        self.semantic_delay.stop()
        query = self.search_input.text().strip()
        if not query or not self.document.page_count:
            return
        token = (id(self.document.doc), self.document.revision)
        if self.semantic_index is None or self.semantic_index['token'] != token:
            self.cancel_semantic_search(forget=True)
            self.semantic_index = dict(token=token, key=uuid4().hex)
        if self.semantic_job is not None and (query == self.semantic_query
                                              or not self.semantic_service.queued(self)):
            # Reuse the indexing work when only the query changed; a request
            # still waiting behind another tab's is replaced by the newest query.
            return
        if self.semantic_service is None:
            from .search_worker import search_service
            self.semantic_service = search_service()
            self.semantic_service.finished.connect(self.semantic_finished)
        self.semantic_query = query
        self.semantic_job = self.semantic_service.submit(self, self.semantic_index['key'], query)
        self.search_count.setText('뜻 찾는 중…')

    def semantic_passages(self):
        from .semantic_search import page_passages
        document = self.document
        for start in range(0, document.page_count, 8):
            stop = min(start + 8, document.page_count)
            batch = []
            for number in range(start, stop):
                for rect, text in page_passages(document.doc[number]):
                    batch.append((number, rect, text))
                    if len(batch) >= 64:
                        yield batch, number + 1
                        batch = []
            yield batch, stop

    def semantic_batch(self, reset):
        if self.semantic_index['token'] != (id(self.document.doc), self.document.revision):
            raise InterruptedError('문서가 변경되었습니다.')
        if reset:
            self.semantic_batches = self.semantic_passages()
        batch = next(self.semantic_batches, None)
        if batch is None:
            return [], True
        passages, done = batch
        self.search_count.setText(f'뜻 색인 {done}/{self.document.page_count}쪽')
        return passages, False

    def semantic_finished(self, number, reply):
        if number != self.semantic_job:
            return
        self.semantic_job = None
        self.semantic_batches = None
        if self.semantic_index['token'] != (id(self.document.doc), self.document.revision):
            self.cancel_semantic_search(forget=True)
            if self.searchbar.isVisible() and self.semantic_toggle.isChecked():
                self.run_semantic_search()
            return
        if self.semantic_query != self.search_input.text().strip():
            self.run_semantic_search()
            return
        if 'error' in reply:
            self.search_count.setText('검색 실패')
            self.notice.showMessage(reply['error'], 7000)
            return
        matches = reply['matches']
        if not matches:
            self.search_count.setText('찾을 글자가 없습니다')
            self.notice.showMessage('글자가 없는 페이지는 뜻으로 찾을 수 없습니다 · 스캔 문서는 OCR · MD로 내보내 확인하세요', 8000)
            return
        self.search_matches = [(page, pymupdf.Rect(rect)) for page, rect, _ in matches]
        self.search_index = -1
        self.view.set_highlights(self.search_matches)
        self.next_match()
        page, _, text = matches[0]
        self.notice.showMessage(f'뜻이 가까운 순서로 {len(self.search_matches)}곳을 표시합니다 · 1위 {page+1}쪽: {text}', 8000)

    def cancel_semantic_search(self, forget=False):
        self.semantic_delay.stop()
        if self.semantic_service is not None:
            drop = self.semantic_index['key'] if forget and self.semantic_index is not None else None
            self.semantic_service.cancel(self, drop)
        self.semantic_job = None
        self.semantic_query = None
        self.semantic_batches = None
        if forget:
            self.semantic_index = None

    def print_document(self):
        from PySide6.QtCore import QRectF, QSizeF
        from .dialogs import PrintOptionsDialog
        from .printing import print_rect, sheet_cells, sheet_grid, sheet_landscape, sheet_order, sheets

        if not self.document.page_count:
            return
        if not (getattr(self.document.doc,'_adf_owner_authenticated',False) or self.document.doc.permissions & pymupdf.PDF_PERM_PRINT):
            self.error('이 PDF는 인쇄를 허용하지 않습니다.')
            return
        if not self.resolve_placement():
            return
        options = PrintOptionsDialog(self.document.page_count, self.current, self.selected_pages(), self)
        if options.exec() != QDialog.DialogCode.Accepted:
            return
        pages = options.pages
        per_sheet = options.per_sheet.currentData()
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setDocName(self.document_name())
        printer.setFullPage(False)
        # Automatic orientation follows the first printed page, or with several
        # pages to a sheet, whichever orientation prints them largest.
        first = self.document.doc[pages[0]].rect
        options.landscape = sheet_landscape(per_sheet, *options.paper_points(), first.width, first.height)
        options.configure(printer)
        if options.native:
            dialog = QPrintDialog(printer,self)
            # The range above supports disjoint pages on every platform. This
            # native dialog only adds driver options such as trays or quality.
            for option in (QPrintDialog.PrintDialogOption.PrintPageRange,
                           QPrintDialog.PrintDialogOption.PrintSelection,
                           QPrintDialog.PrintDialogOption.PrintCurrentPage):
                dialog.setOption(option, False)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
        printer.setFullPage(False)
        # With fullPage=False, the painter origin is already at the
        # printable area's top-left, not the physical paper corner.
        target = QRectF(0, 0, printer.width(), printer.height())
        if per_sheet == 1:
            cells, scale = [target], (options.scale.currentData(), options.percent.value())
        else:
            # The grid is chosen on the final sheet, so orientation or paper
            # changed in the system dialog still lay out correctly.
            (columns, rows), _ = sheet_grid(per_sheet, target.width(), target.height(), first.width, first.height)
            cells, scale = sheet_cells(target, columns, rows, printer.resolution()*6/72), ('fit', 100)
        # Reversed output reverses whole sheets; pages within one keep reading
        # order, and two-sided papers keep their front before their back.
        reverse = options.reverse_for(printer.printerName()) or printer.pageOrder() == QPrinter.PageOrder.LastPageFirst
        groups = sheet_order(sheets(pages, per_sheet), reverse, printer.duplex() != QPrinter.DuplexMode.DuplexNone)
        progress = QProgressDialog('인쇄 데이터를 준비하고 있습니다','취소',0,len(pages),self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        painter = QPainter()
        done = 0
        try:
            if not painter.begin(printer):
                raise RuntimeError('프린터를 시작할 수 없습니다.')
            for position, group in enumerate(groups):
                if position and not printer.newPage():
                    raise RuntimeError('다음 페이지를 인쇄할 수 없습니다.')
                for cell, i in zip(cells, group):
                    progress.setValue(done)
                    QApplication.processEvents()
                    if progress.wasCanceled():
                        printer.abort()
                        return
                    page = self.document.doc[i]
                    pm = page_pixmap(page, 200/72)
                    rect = print_rect(QSizeF(page.rect.width, page.rect.height), cell, printer.resolution(), *scale)
                    painter.setClipRect(cell)
                    painter.drawPixmap(rect,pm,QRectF(pm.rect()))
                    done += 1
        except Exception as e:
            self.error(e)
        finally:
            if painter.isActive():
                painter.end()
            progress.close()

    def view_settings(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('보기 설정')
        layout = QVBoxLayout(dialog)
        loaded = bool(self.document.page_count)
        start_right = QCheckBox('두 쪽 보기의 첫 페이지를 오른쪽에 놓기')
        start_right.setChecked(self.view.start_right)
        start_right.setEnabled(loaded and self.view.is_spread)
        layout.addWidget(start_right)
        modes = single = None
        if self.manager is not None:
            from PySide6.QtWidgets import QGroupBox, QRadioButton
            group = QGroupBox('문서 열기 방식')
            group_layout = QVBoxLayout(group)
            modes = {'tabs': QRadioButton('탭으로 열기 (기본)'), 'windows': QRadioButton('문서마다 새 창으로 열기')}
            for mode, radio in modes.items():
                radio.setChecked(self.manager.mode() == mode)
                group_layout.addWidget(radio)
            hint = QLabel('다음에 여는 문서부터 적용됩니다 · 탭은 끌어서 순서를 바꿀 수 있습니다')
            hint.setObjectName('muted')
            hint.setWordWrap(True)
            group_layout.addWidget(hint)
            from . import single_instance
            if single_instance.supported():
                single = QCheckBox('탐색기에서 연 PDF를 실행 중인 XDF로 보내기')
                single.setToolTip('끄면 탐색기에서 PDF를 열 때마다 XDF가 따로 실행됩니다')
                single.setChecked(single_instance.enabled(self.settings))
                group_layout.addWidget(single)
            layout.addWidget(group)
        clear = QPushButton('최근 문서 기록 지우기')

        def clear_history():
            self.settings.remove(HISTORY_KEY)
            self.refresh_recent_documents()
            clear.setText('기록을 지웠습니다')

        clear.clicked.connect(clear_history)
        layout.addWidget(clear)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            if modes is not None:
                self.manager.set_mode('windows' if modes['windows'].isChecked() else 'tabs')
            if single is not None:
                from .single_instance import SETTING
                self.settings.setValue(SETTING, single.isChecked())
                self.settings.sync()
            if loaded and self.view.is_spread:
                self.view.start_right = start_right.isChecked()
                self.settings.setValue('spread_start_right', self.view.start_right)
            if loaded:
                self.view.set_mode(self.view.mode)
            self.sync_view_buttons()

    def default_app(self):
        if sys.platform=='win32':
            QDesktopServices.openUrl(QUrl('ms-settings:defaultapps?registeredAppUser=ADF'))
            self.notice.showMessage('Windows 설정에서 XDF를 선택하고 .pdf의 기본 앱으로 지정하세요',15000)
        else:
            QMessageBox.information(self,'기본 PDF 앱 설정','Finder에서 PDF를 선택 → 정보 가져오기 → 다음으로 열기에서 XDF 선택 → 모두 변경을 사용하세요.')

    def open_sample(self):
        folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
        folder.mkdir(parents=True,exist_ok=True)
        path = folder/'XDF 시작 안내.pdf'
        if not path.exists():
            sample_pdf(path)
        if self.manager is not None:
            self.manager.open_paths([str(path)], origin=self)
        else:
            self.open_path(str(path))

    def show_first_run_intro(self):
        if self.settings.value('intro_seen', False, type=bool) or not self.window().isVisible():
            return
        if QApplication.activeModalWidget() is not None:
            self.intro_timer.start(500)
            return
        self.show_intro(first_run=True)

    def show_intro(self, checked=False, *, first_run=False):
        if self.intro_dialog is not None:
            self.intro_dialog.raise_()
            self.intro_dialog.activateWindow()
            return
        if self.fullscreen.active:
            self.fullscreen.exit()
        if hasattr(self, 'pen_menu'):
            self.pen_menu.hide()
        from .intro_widgets import IntroDialog
        dialog = IntroDialog(self, first_run=first_run)
        self.intro_dialog = dialog
        dialog.helpRequested.connect(self.actions['help'].trigger)
        dialog.finished.connect(self.finish_intro)
        dialog.open()

    def finish_intro(self, result):
        self.settings.setValue('intro_seen', True)
        self.settings.sync()
        self.intro_timer.stop()
        if self.intro_dialog is not None:
            self.intro_dialog.deleteLater()
            self.intro_dialog = None

    def show_help(self, section='guide'):
        if self.intro_dialog is not None:
            self.intro_dialog.accept()
        if section not in self.help_dialogs:
            from .help_widgets import HelpDialog
            dialog = HelpDialog(resource_path(''), section, self)
            dialog.sourcesRequested.connect(lambda: self.show_help('sources'))
            self.help_dialogs[section] = dialog
            dialog.finished.connect(lambda result, key=section: self.finish_help(key))
        dialog = self.help_dialogs[section]
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def finish_help(self, section):
        dialog = self.help_dialogs.pop(section, None)
        if dialog is not None:
            dialog.deleteLater()

    def about(self):
        QMessageBox.information(self,'XDF 정보',f'XDF {__version__}\n문서 작업, 가볍게.\n\n컴퓨터 안에서 동작하는 PDF 편집기입니다.\n표준 PDF 열기 · 편집 · 병합 · 분할 · 인쇄\n\nXDF: GNU AGPL v3 이상 · 보증 없이 제공\nPDF 처리: PyMuPDF / MuPDF (AGPL)\n화면 구성: Qt / PySide6 (LGPL 및 구성 요소별 조건)\n\n도움말에서 사용안내·라이선스 원문·소스코드를 확인하세요.')

    def start_updates(self, service=None, ui=True, start=None):
        """Follow an update service and show its state on this window's button.

        ui=False leaves the notification, the toast and the update prompts to
        another tab that follows the same service. A standalone window starts
        the service it follows; a hosted tab follows the service its manager
        has already started, unless start says otherwise.
        """
        created = service is None
        if created:
            from .updates import UpdateService
            folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))/'updates'
            service = UpdateService(self.settings, folder, parent=self)
        if start is None:
            start = created or getattr(self, 'manager', None) is None
        self.release_updates()
        self.updates = service
        self.update_connections = [service.changed.connect(self.show_update_state),
                                   service.changed.connect(self.follow_update_download)]
        if ui:
            self.start_update_ui()
        if start:
            service.start()
            from . import agent
            agent.ensure(self.settings)
        else:
            # Joining a running service: show what it already knows.
            self.show_update_state()

    def start_update_ui(self):
        """The notification, toast and prompts for updates; one window per process shows them."""
        service = self.updates
        if service is None or self.update_notifier is not None:
            return
        from .update_widgets import UpdateNotifier
        from .update_toast import UpdateToast
        self.update_connections.append(service.notify.connect(self.announce_update))
        # Asked after the service has started the download it found.
        self.update_connections.append(service.found.connect(self.new_version_found))
        # Returning to XDF, also after the PC wakes, checks when the last check is old.
        self.app_state_connection = QApplication.instance().applicationStateChanged.connect(
            self.application_state_changed)
        self.update_notifier = UpdateNotifier(self.windowIcon(), self)
        self.update_notifier.clicked.connect(self.update_clicked)
        self.update_toast = UpdateToast(self)
        self.update_toast.updateRequested.connect(self.toast_update)
        self.update_toast.laterRequested.connect(self.snooze_update)
        self.update_snooze_timer = QTimer(self)
        self.update_snooze_timer.setSingleShot(True)
        self.update_snooze_timer.timeout.connect(self.refresh_update_toast)
        # An update downloaded in an earlier session is offered once XDF is on screen.
        QTimer.singleShot(1500, self.offer_update)

    def new_version_found(self):
        QTimer.singleShot(0, self.offer_new_version)

    def release_updates(self):
        """Stop following the update service, which keeps running for other tabs."""
        for connection in self.update_connections:
            QObject.disconnect(connection)
        self.update_connections = []
        self.release_application_state()
        if self.update_snooze_timer is not None:
            self.update_snooze_timer.stop()
            self.update_snooze_timer.deleteLater()
            self.update_snooze_timer = None
        if self.update_toast is not None:
            self.update_toast.dismiss()
            self.update_toast.deleteLater()
            self.update_toast = None
        if self.update_notifier is not None:
            self.update_notifier.hide()
            self.update_notifier.deleteLater()
            self.update_notifier = None
        self.stop_following_update()
        self.update_button.hide()
        self.updates = None

    def release_application_state(self):
        connection, self.app_state_connection = self.app_state_connection, None
        if connection is not None:
            QObject.disconnect(connection)

    def application_state_changed(self, state):
        if state == Qt.ApplicationState.ApplicationActive and self.updates is not None:
            self.updates.check_if_stale()
            # Timers do not count sleep; a PC woken after 9 shows the snoozed notice here.
            self.refresh_update_toast()

    def toggle_background(self, checked):
        from . import agent
        self.settings.setValue('background/enabled', checked)
        if agent.supported():
            agent.set_autostart(checked)
            if checked and not agent.running():
                agent.start()
            elif not checked:
                agent.stop()

    def toggle_auto_update(self, checked):
        self.settings.setValue('updates/auto', checked)
        if self.updates is not None:
            self.updates.set_enabled(checked)

    def show_update_state(self):
        service = self.updates
        if service is None:
            self.update_button.hide()
            return
        package = service.package
        self.refresh_update_toast()
        if service.state == 'idle' or package is None:
            self.update_button.hide()
            if self.update_notifier is not None:
                self.update_notifier.hide()
            return
        mac = service.platform == 'darwin'
        texts = {
            'available': (f'새 버전 받기 · {package.version}',
                          '누르면 새 버전을 받습니다. 받는 동안 계속 작업할 수 있습니다.'),
            'downloading': (f'업데이트 받는 중 · {service.percent}%',
                            f'새 버전({package.version})을 받고 있습니다. 계속 작업할 수 있습니다.'),
            'ready': (f'업데이트 설치 · {package.version}',
                      '누르면 새 버전의 설치 화면을 엽니다. XDF를 응용 프로그램 폴더로 끌어 놓아 바꾸세요.' if mac else
                      '누르면 XDF를 다시 시작하며 업데이트합니다.\n저장하지 않은 변경은 먼저 저장 여부를 묻고, '
                      '업데이트 뒤 보던 문서를 다시 엽니다.\n배포 조건은 처음 설치할 때와 같습니다.'),
            'manual': (f'새 버전 받기 · {package.version}',
                       self.manual_update_reason()[1]+' 누르면 다운로드 페이지를 엽니다.'),
        }
        text, tip = texts.get(service.state, ('업데이트 준비 중…', ''))
        self.update_button.setText(text)
        self.update_button.setToolTip(tip)
        self.update_button.setAccessibleName(text)
        self.update_button.setEnabled(service.state in ('available', 'ready', 'manual') and not self.installing_update)
        self.update_button.show()

    def update_snoozed(self):
        """True until 9 the morning after '나중에 다시 보기'; the timer brings the notice back then."""
        from .update_toast import snooze_remaining
        remaining = snooze_remaining(self.settings)
        if remaining <= 0:
            return False
        if self.update_snooze_timer is not None and not self.update_snooze_timer.isActive():
            self.update_snooze_timer.start(min(int(remaining * 1000) + 1000, 2**31 - 1))
        return True

    def refresh_update_toast(self):
        from .update_toast import toast_content
        toast, service = getattr(self, 'update_toast', None), self.updates
        if toast is None:
            return
        content = toast_content(service) if service is not None else None
        # On Windows every notice sits at the same corner of the screen, so only one
        # process shows it: the background agent, or else the window that owns updates.
        if (content is None or self.installing_update or self.update_when_ready is not None
                or not service.owner or self.update_snoozed() or self.background_update_notified()):
            toast.dismiss()
        elif self.window().isVisible():
            toast.present(*content)

    def toast_update(self):
        service = self.updates
        self.update_toast.dismiss()
        if service is None or service.package is None or self.installing_update:
            return
        if service.state in ('available', 'downloading'):
            self.download_then_install()
        else:
            self.update_clicked()

    def snooze_update(self):
        from .update_toast import snooze
        snooze(self.settings)
        self.update_snooze_timer.stop()
        self.update_toast.dismiss()
        self.update_snoozed()
        self.notice.showMessage('내일 아침 9시에 다시 알려 드립니다', 4000)

    def manual_update_reason(self):
        from .update_toast import manual_reason
        return manual_reason(self.updates)

    def background_update_notified(self):
        """The background notice owns prompts for this version, also after it quits."""
        from . import agent
        if agent.running():
            return True
        self.settings.sync()
        package = self.updates.package if self.updates is not None else None
        return (package is not None
                and self.settings.value('updates/background_notified', '') == package.version)

    def announce_update(self):
        """Windows stacks these with other apps' notifications at the bottom right."""
        service = self.updates
        package = service.package
        if (package is None or self.update_notifier is None or self.installing_update
                or self.update_when_ready is not None or self.update_snoozed() or self.background_update_notified()):
            return
        if service.state == 'ready' and service.platform == 'darwin':
            self.update_notifier.show('XDF 새 버전 받기 완료',
                f'새 버전({package.version})을 받았습니다. 이 알림을 누르면 설치 화면을 엽니다.', '설치 화면 열기')
        elif service.state == 'ready':
            self.update_notifier.show('XDF 업데이트 준비 완료',
                f'새 버전({package.version})을 설치할 준비가 되었습니다. 이 알림을 누르면 XDF를 다시 시작하며 '
                '업데이트합니다. 배포 조건은 처음 설치할 때와 같습니다.', '지금 업데이트')
        elif service.state == 'available':
            self.update_notifier.show(f'XDF 새 버전 {package.version}',
                '이 알림을 누르면 새 버전을 받습니다.' if service.platform == 'darwin' else
                '데이터 요금제 연결이라 자동으로 받지 않았습니다. 이 알림을 누르면 받습니다.', '새 버전 받기')
        elif service.state == 'manual':
            title, reason = self.manual_update_reason()
            self.update_notifier.show(title, reason+' 이 알림을 누르면 다운로드 페이지를 엽니다.', '다운로드 페이지 열기')

    def offer_update(self):
        """Ask to install a downloaded update when XDF or a document opens.

        The background agent handles prompts when it runs or already notified
        this version. Otherwise ask once per version and session. A download
        that finishes during work only shows the notification and the menu bar
        button: a dialog appearing while the user types could take an Enter
        meant for the document.
        """
        service = self.updates
        self.refresh_update_toast()
        if (service is None or service.state != 'ready' or service.package is None or self.installing_update
                or (self.update_snoozed() and not self.update_now)
                or (self.background_update_notified() and not self.update_now)
                or self.update_offered == service.package.version or not self.window().isVisible()
                or self.worker is not None or self.loading_dialog is not None
                or QApplication.activeModalWidget() is not None):
            return
        self.update_offered = service.package.version
        if self.update_now or self.ask_to_update(service.package.version, service.platform == 'darwin'):
            self.update_now = False
            self.install_update()

    def offer_new_version(self):
        """Ask as soon as XDF finds a new version after it starts, like messengers do.

        Only the first check of a session asks this way. A version found later,
        while the user works, keeps to the notification and the menu bar button.
        """
        service = self.updates
        if service is None or service.package is None:
            return
        first, self.update_checked = not self.update_checked, True
        if (not first or service.state not in ('available', 'downloading', 'ready') or self.installing_update
                or self.update_snoozed() or self.background_update_notified()
                or self.update_offered == service.package.version or not self.window().isVisible()
                or self.worker is not None or self.loading_dialog is not None
                or QApplication.activeModalWidget() is not None):
            return
        self.update_offered = service.package.version
        if not self.ask_to_update(service.package.version, service.platform == 'darwin', found=True):
            return
        if service.state == 'ready':
            self.install_update()
            return
        self.download_then_install()

    def download_then_install(self):
        """Show the download of the new version and install it as soon as it is ready."""
        service = self.updates
        if self.update_when_ready is not None:
            return
        progress = self.update_when_ready = QProgressDialog('새 버전을 받는 중입니다…', '나중에', 0, 100, self)
        progress.setWindowTitle('XDF 업데이트')
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        # '나중에' leaves the download running; the notification and the button follow.
        progress.canceled.connect(self.stop_following_update)
        if service.state == 'available':
            service.requested = True
            service.download()
        progress.show()
        self.refresh_update_toast()
        self.follow_update_download()

    def follow_update_download(self):
        progress, service = self.update_when_ready, self.updates
        if progress is None:
            return
        if service.state == 'downloading' or (service.state == 'available' and service.download_pending):
            progress.setValue(service.percent)
        elif service.state == 'ready':
            self.stop_following_update()
            self.install_update()
        else:
            # The download stopped; the service retries and tells the user as before.
            self.stop_following_update()
            self.notice.showMessage('새 버전을 받지 못했습니다 · 잠시 뒤 다시 받습니다', 6000)

    def stop_following_update(self):
        progress, self.update_when_ready = self.update_when_ready, None
        if progress is not None:
            progress.blockSignals(True)
            progress.close()
            progress.deleteLater()

    def ask_to_update(self, version, mac, found=False):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle('XDF 업데이트')
        box.setText(f'XDF 새 버전({version})이 나왔습니다.' if found else f'새 버전({version})을 설치할 준비가 되었습니다.')
        if mac:
            detail = '지금 업데이트하면 설치 화면을 열고 XDF를 닫습니다. XDF를 응용 프로그램 폴더로 끌어 놓아 바꾸세요.'
        elif self.document.page_count or (self.manager is not None and any(
                tab.document.page_count for tab in self.manager.all_tabs())):
            detail = ('지금 업데이트하면 XDF를 잠시 닫았다가 보던 문서를 다시 엽니다.\n'
                      '저장하지 않은 변경이 있으면 먼저 저장 여부를 묻습니다.')
        else:
            detail = '지금 업데이트하면 XDF를 잠시 닫았다가 다시 엽니다.'
        if found:
            detail = detail.replace('지금 업데이트하면 ', '지금 업데이트하면 새 버전을 받아 ', 1)
        box.setInformativeText(detail)
        proceed = box.addButton('업데이트 진행하기', QMessageBox.ButtonRole.AcceptRole)
        later = box.addButton('나중에', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(proceed)
        box.setEscapeButton(later)
        box.exec()
        return box.clickedButton() is proceed

    def update_clicked(self):
        service = self.updates
        if service is None or service.package is None or self.installing_update:
            return
        # A tab brings forward the window that holds it.
        top = self.window()
        if top.isMinimized():
            top.showNormal()
        top.raise_()
        top.activateWindow()
        if service.state == 'available':
            # A finished download shows '업데이트 설치'; installing waits for that click.
            service.requested = True
            service.download()
        elif service.state == 'manual':
            from .updates import RELEASES
            QDesktopServices.openUrl(QUrl(f'{RELEASES}/tag/v{service.package.version}'))
        elif service.state == 'ready':
            self.install_update()

    def install_update(self):
        service = self.updates
        busy = self.worker is not None or self.loading_dialog is not None
        if self.manager is not None:
            # Every tab closes for the update; one that works or opens a file waits for it.
            busy = busy or self.manager.any_busy()
        if busy:
            QMessageBox.information(self, 'XDF 업데이트', '진행 중인 작업을 마치거나 취소한 뒤 다시 눌러 주세요.')
            return
        # Checks and downloads wait, so the package verified here is the one that runs,
        # also while other windows ask about saving.
        package = service.package
        service.pause()
        self.installing_update = True
        if self.manager is not None:
            self.manager.installer = self
        self.show_update_state()
        self.notice.showMessage('받은 업데이트 파일을 확인하는 중입니다…')
        service.verify_staged(package, lambda valid: self.verified_update(package, valid))

    def verified_update(self, package, valid):
        service = self.updates
        self.notice.clearMessage()
        if not valid:
            self.stop_update_install()
            QMessageBox.warning(self, 'XDF 업데이트', '받은 업데이트 파일이 손상되어 다시 받습니다. 준비되면 다시 알려 드립니다.')
            return
        if service.platform == 'darwin':
            # Finder replaces XDF in Applications only after XDF has quit.
            self.stop_update_install()
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(service.staged(package))))
            if self.manager is not None:
                self.manager.close_all()
            else:
                self.close()
            return
        if self.manager is not None and not self.manager.close_all(keep=self):
            # The other tabs and windows of this XDF ask about their changes
            # first; one 취소 keeps everything open and the update waits.
            self.stop_update_install()
            return
        from .updates import close_windows, other_windows
        try:
            windows = other_windows(sys.executable)
        except OSError:
            windows = {}  # The installer still closes XDF windows it finds.
        if not windows:
            self.finish_update_install(package)
            return
        # Each window asks about its own unsaved changes before closing.
        close_windows(windows)
        self.update_waiting = set(windows)
        self.update_deadline = time.monotonic()+120
        self.notice.showMessage('다른 XDF 창을 닫는 중입니다. 저장 여부를 묻는 창이 뜨면 답해 주세요.')
        QTimer.singleShot(300, lambda: self.wait_for_other_windows(package))

    def wait_for_other_windows(self, package):
        from .updates import running
        self.update_waiting = running(self.update_waiting)
        if not self.update_waiting:
            self.notice.clearMessage()
            self.finish_update_install(package)
        elif time.monotonic() < self.update_deadline:
            QTimer.singleShot(300, lambda: self.wait_for_other_windows(package))
        else:
            self.notice.clearMessage()
            self.stop_update_install()
            if self.manager is not None:
                self.manager.reopen_session(self)
            QMessageBox.information(self, 'XDF 업데이트', '다른 XDF 창이 아직 열려 있어 업데이트를 멈췄습니다.\n'
                                    '그 창의 작업을 마치고 닫은 뒤 다시 눌러 주세요.')

    def stop_update_install(self):
        self.installing_update = False
        if self.manager is not None and self.manager.installer is self:
            self.manager.installer = None
        self.updates.resume()
        self.show_update_state()

    def finish_update_install(self, package):
        from .updates import INSTALLER_START, installer_arguments
        service = self.updates
        app = QApplication.instance()
        app.setQuitOnLastWindowClosed(False)
        # A tab closes the window that holds it; the tab stays for a reopen.
        target = self.window() if self.manager is not None else self
        closing = target.tabs() if self.manager is not None and hasattr(target, 'tabs') else [self]
        if not target.close():
            app.setQuitOnLastWindowClosed(True)
            self.stop_update_install()
            if self.manager is not None:
                self.manager.note_closed([tab for tab in closing if tab is not self])
                self.manager.reopen_session(self)
            return
        document = self.closed_document
        if document and not Path(document).is_file():
            document = None
        if self.manager is not None:
            # Every closed document reopens after the update, the active tab's
            # first; the installer itself reopens that one (/ADFOPEN).
            self.manager.note_closed(closing)
            paths = self.manager.session_paths()
            document = paths[0] if paths else None
            self.manager.write_session(package.version, paths)
        log = service.installer_log(package)
        service.mark_attempt(package)
        # The background agent runs from the same files; the next XDF window starts it again.
        from . import agent
        agent.stop()
        # The installer reopens XDF, and the document, whether or not it succeeds.
        started, pid = QProcess.startDetached(str(service.staged(package)), installer_arguments(
            package, sys.executable, document, str(log)))
        if not started:
            service.clear_attempt()
            self.reopen_after_update(document)
            QMessageBox.warning(self, 'XDF 업데이트', '업데이트 설치 프로그램을 시작하지 못했습니다.\n'
                                '보안 프로그램이 막았을 수 있습니다. 나중에 다시 눌러 주세요.')
            return
        self.wait_for_installer(package, pid, log, document, time.monotonic()+INSTALLER_START)

    def wait_for_installer(self, package, pid, log, document, deadline):
        """Quit once the installer's setup program runs; that program reopens XDF when it ends.

        The installer unpacks the setup program to the temporary folder and starts it,
        and Windows security can stop it there. Nothing would reopen XDF then.
        """
        from .updates import running
        alive = bool(running({pid}))  # Before the log: a setup program that ran and ended left it.
        if log.is_file():
            # Quit before the setup program starts replacing XDF's files.
            QApplication.instance().quit()
        elif alive and time.monotonic() < deadline:
            QTimer.singleShot(100, lambda: self.wait_for_installer(package, pid, log, document, deadline))
        else:
            self.updates.give_up(package, 'security')
            self.reopen_after_update(document)
            QMessageBox.warning(self, 'XDF 업데이트', 'Windows 보안 설정이 업데이트 설치 프로그램을 막아 XDF를 다시 열었습니다.\n'
                                '상태 표시줄 오른쪽의 새 버전 받기 버튼을 누르면 다운로드 페이지를 엽니다.')

    def reopen_after_update(self, document):
        """XDF closed for an installer that did not run: an empty window first, then the document."""
        QApplication.instance().setQuitOnLastWindowClosed(True)
        self.show_empty_workspace()
        self.stop_update_install()
        if self.manager is not None:
            self.manager.reopen_host(self)
            # XDF is still running: the session file is not for a next start.
            self.manager.discard_session()
        else:
            self.show()
        if document:
            self.open_path(document)
        if self.manager is not None:
            # Then every other document the update closed, as before.
            self.manager.reopen_session(self)

    def tab_drag_host(self, event):
        """The window that takes a tab dragged over this tab, or None when it is no tab drag."""
        from .tabs import TAB_MIME, DocumentHost
        if self.manager is None or not event.mimeData().hasFormat(TAB_MIME):
            return None
        host = self.window()
        return host if isinstance(host, DocumentHost) else None

    def dragEnterEvent(self,event):
        from .tabs import TAB_MIME
        if event.mimeData().hasFormat(TAB_MIME):
            # A dragged tab belongs to the window, not to this document.
            host = self.tab_drag_host(event)
            if host is not None:
                host.dragEnterEvent(event)
            else:
                event.ignore()
            return
        if event.mimeData().hasUrls() and any(u.toLocalFile().lower().endswith('.pdf') for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dragMoveEvent(self,event):
        from .tabs import TAB_MIME
        if event.mimeData().hasFormat(TAB_MIME):
            host = self.tab_drag_host(event)
            if host is not None:
                host.dragMoveEvent(event)
            else:
                event.ignore()
            return
        super().dragMoveEvent(event)

    def dropEvent(self,event):
        from .tabs import TAB_MIME
        if event.mimeData().hasFormat(TAB_MIME):
            host = self.tab_drag_host(event)
            if host is not None:
                host.drop_tab(event, self.mapToGlobal(event.position().toPoint()))
            else:
                event.ignore()
            return
        self.drop_files([u.toLocalFile() for u in event.mimeData().urls() if u.toLocalFile().lower().endswith('.pdf')])
        event.acceptProposedAction()

    def prepare_for_move(self):
        """Settle what a tab leaves half done before it changes windows; False when the person cancels.

        An image being placed or a paragraph being edited is applied or
        dropped (asking first, as closing does); a pen stroke, an ink
        selection and a stamp in hand end; popups that belong to the old
        window close, and so does the notice.
        """
        if not self.resolve_placement():
            return False
        self.view.pen.cancel()
        self.view.clear_ink_selection()
        self.stop_stamp()
        if hasattr(self, 'pen_menu'):
            self.pen_menu.hide()
        self.shape_properties.hide()
        self.notice.clearMessage()
        return True

    def drop_files(self,paths):
        if self.manager is not None:
            return self.drop_hosted_files(paths)
        if self.loading is not None:
            self.notice.showMessage('문서를 여는 중입니다 · 열기가 끝난 뒤 다시 놓아 주세요', 4000)
            return
        if self.document.page_count:
            self.add_pdf(paths=paths)
        elif len(paths)>1:
            self.standalone_merge(paths=paths)
        elif paths:
            self.open_path(paths[0])

    def drop_hosted_files(self, paths):
        """A tab: PDFs dropped on an open document open as tabs, or become pages when asked."""
        paths = [str(path) for path in paths if path]
        if not paths:
            return
        if not self.document.page_count:
            self.manager.open_paths(paths, origin=self)
            return
        from PySide6.QtGui import QCursor
        menu = QMenu(self)
        new = menu.addAction('새 창으로 열기' if self.manager.mode() == 'windows' else '새 탭으로 열기')
        pages = menu.addAction('현재 문서에 페이지로 추가')
        pages.setEnabled(self.actions['merge'].isEnabled())
        menu.setDefaultAction(new)
        chosen = menu.exec(QCursor.pos())
        menu.deleteLater()
        if chosen is new:
            self.manager.open_paths(paths, origin=self)
        elif chosen is pages:
            self.add_pdf(paths=paths)

    def closeEvent(self,event):
        if self.loading is not None:
            # Closing wins over opening: drop the read and close as usual.
            self.cancel_loading()
        if self.worker:
            self.notice.showMessage('진행 중인 작업을 완료하거나 취소한 뒤 닫아주세요',5000)
            event.ignore()
            return
        if self.close_without_saving:
            # The window already asked once for all its tabs: discard.
            self.cancel_image()
            self.clear_text_selection()
        elif not self.maybe_save():
            event.ignore()
            return
        self.closed_document = self.document.path
        self.fullscreen.exit()
        self.stop_stamp()
        if self.manager is not None:
            # A tab: its window keeps the geometry, and the update service
            # stays with the other tabs (or with this one while it installs).
            if not self.installing_update:
                self.manager.release_updates(self)
        elif not self.smoke:
            self.settings.setValue('geometry',self.saveGeometry())
        self.intro_timer.stop()
        if self.intro_dialog is not None:
            self.intro_dialog.reject()
        for dialog in list(self.help_dialogs.values()):
            dialog.close()
        self.search_timer.stop()
        self.cancel_semantic_search(forget=True)
        self.view.clear_text_selection()
        self.release_edit_font()
        self.view.pen.cancel()
        self.view.clear_ink_selection()
        self.view.render_timer.stop()
        self.thumbnails.timer.stop()
        # The reuse caches share one budget with the open tabs; a closed tab
        # must not hold its share until Qt deletes the widgets.
        self.view.cache.clear()
        self.thumbnails.cache.clear()
        self.document.close()
        if self.stamp_temp:
            self.stamp_temp.cleanup()
            self.stamp_temp = None
        if self.updates is not None and not self.installing_update:
            self.updates.shutdown()
        if self.update_notifier is not None:
            self.update_notifier.hide()
        # The application outlives this window; stop hearing its state changes.
        self.release_application_state()
        event.accept()


def _kill_worker_process_tree(process_id):
    if not isinstance(process_id,int) or process_id <= 0:
        raise ValueError('중단할 작업 프로세스를 확인할 수 없습니다.')
    if os.name=='nt':
        from .windows_process import terminate_worker_tree
        terminate_worker_tree(process_id)
    else:
        import signal
        try:
            os.kill(process_id,signal.SIGKILL)
        except ProcessLookupError:
            pass


def _publish_worker_outputs(outputs,job_folder):
    """Publish a completed batch without overwriting any existing destination."""
    import shutil
    if not outputs:
        raise ValueError('저장할 PDF 결과가 없습니다.')
    root = Path(job_folder).resolve()
    checked = []
    destinations = set()
    for output in outputs:
        source = Path(output['staged']).resolve()
        target = Path(output['destination']).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError('임시 PDF 결과를 확인할 수 없습니다.')
        if target.suffix.lower() != '.pdf' or not target.parent.is_dir():
            raise ValueError('PDF를 저장할 파일 이름과 폴더를 확인해 주세요.')
        if target in destinations or target.exists():
            raise FileExistsError(f'같은 이름의 파일이 이미 있습니다: {target.name}')
        destinations.add(target)
        checked.append((source,target))
    siblings = []
    published = []
    try:
        # Copy all results fully before making even the first final file visible.
        # This also supports output folders on another volume or a network share.
        for source,target in checked:
            fd,path = tempfile.mkstemp(prefix='.adf-',suffix='.pdf',dir=target.parent)
            siblings.append((Path(path),target))
            with os.fdopen(fd,'wb') as destination,source.open('rb') as original:
                shutil.copyfileobj(original,destination,length=1024*1024)
                destination.flush()
                os.fsync(destination.fileno())
        for temporary,target in siblings:
            os.link(temporary,target)
            published.append(target)
        return [str(path) for path in published]
    except BaseException:
        for path in published:
            path.unlink(missing_ok=True)
        raise
    finally:
        for temporary,_ in siblings:
            temporary.unlink(missing_ok=True)


def execute_worker(path):
    request = Path(path).resolve()
    task = json.loads(request.read_text(encoding='utf-8'))
    # Runs only in its own worker process: whatever it or a library puts in
    # TEMP lands in the job folder, which the parent removes even after a kill.
    tempfile.tempdir = str(request.parent)
    try:
        operation = task['operation']
        if operation not in {'merge','split','compress','extract'}:
            raise ValueError('지원하지 않는 PDF 작업입니다.')
        if operation in {'merge','compress','extract'}:
            final = Path(task['output']).expanduser().resolve()
            if final.suffix.lower() != '.pdf' or not final.parent.is_dir():
                raise ValueError('PDF를 저장할 파일 이름과 폴더를 확인해 주세요.')
            if final.exists():
                raise FileExistsError(f'같은 이름의 파일이 이미 있습니다: {final.name}')
        else:
            final_folder = Path(task['output_dir']).expanduser().resolve()
            if not final_folder.is_dir():
                raise FileNotFoundError('분리한 PDF를 저장할 폴더가 없습니다.')
        staging = Path(tempfile.mkdtemp(prefix='exports-',dir=request.parent))
        outputs = []
        if operation=='merge':
            staged = staging/'merged.pdf'
            merge_pdfs(task['paths'],staged,passwords=task.get('passwords'),selected_ranges=task.get('selected_ranges'))
            result = str(final)
            outputs.append({'staged':str(staged),'destination':str(final)})
        elif operation=='compress':
            staged = staging/'compressed.pdf'
            result = compress_pdf(task['source'], staged, **task['options'],
                                  source_password=task.get('source_password'), prepared_source=True)
            result['path'] = str(final)
            if 'original_size' in task:
                result['original_size'] = task['original_size']
            outputs.append({'staged':str(staged),'destination':str(final)})
        else:
            # Reauthenticate the encrypted snapshot. The engine therefore sees
            # the original owner/user permission distinction, including PDFs
            # with an empty opening password but restricted editing/copying.
            with PdfDocument() as document:
                document.open(task['source'],password=task.get('source_password'))
                if operation=='split':
                    staged_paths = split_pdf(document,task['groups'],staging,task['stem'],
                        include_remaining=task.get('include_remaining',False))
                    result = []
                    for staged in staged_paths:
                        destination = str(final_folder/Path(staged).name)
                        if Path(destination).exists():
                            raise FileExistsError(f'같은 이름의 파일이 이미 있습니다: {Path(destination).name}')
                        result.append(destination)
                        outputs.append({'staged':staged,'destination':destination})
                else:
                    staged = staging/'extracted.pdf'
                    extract_pdf(document, task['pages'], staged)
                    result = str(final)
                    outputs.append({'staged':str(staged),'destination':str(final)})
        payload = {'result':result,'pending_outputs':outputs}
        if not task.get('defer_publish',False):
            _publish_worker_outputs(outputs,request.parent)
            payload.pop('pending_outputs')
        code = 0
    except Exception as error:
        payload = {'error':str(error)}
        code = 1
    result_path = Path(task['result'])
    temporary = result_path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(payload,ensure_ascii=False,default=str),encoding='utf-8')
    os.replace(temporary,result_path)
    return code


class ADFApplication(QApplication):
    """Handle Finder's file-open events as well as command-line PDF paths."""
    manager = None
    pending_files = None
    instance_server = None
    _window = None

    def __init__(self,arguments):
        super().__init__(arguments)
        pinch.install(self)

    @property
    def window(self):
        """The document window in front: the active tab when a WindowManager runs."""
        if self.manager is not None:
            return self.manager.active_tab()
        return self._window

    @window.setter
    def window(self, window):
        self._window = window

    def event(self,event):
        if event.type()==QEvent.Type.FileOpen:
            path = event.file()
            if path:
                if self.manager is not None:
                    QTimer.singleShot(0,lambda p=path:self.manager.open_paths([p]))
                elif self.window:
                    QTimer.singleShot(0,lambda p=path:self.window.open_path(p))
                else:
                    if self.pending_files is None:
                        self.pending_files = []
                    self.pending_files.append(path)
                return True
        return super().event(event)


def main():
    parser = argparse.ArgumentParser(description='XDF PDF 편집기')
    parser.add_argument('files',nargs='*')
    parser.add_argument('--merge',nargs='*')
    parser.add_argument('--split')
    parser.add_argument('--shell-request')
    parser.add_argument('--tool-smoke-test')
    parser.add_argument('--worker')
    parser.add_argument('--load-worker')
    parser.add_argument('--markdown-worker')
    parser.add_argument('--hwpx-worker')
    parser.add_argument('--compare-worker')
    parser.add_argument('--search-worker')
    parser.add_argument('--smoke-test')
    parser.add_argument('--help-section', choices=['guide', 'licenses', 'sources'])
    parser.add_argument('--update-now', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.markdown_worker:
        from .markdown_export import markdown_worker
        return markdown_worker(args.markdown_worker)
    if args.hwpx_worker:
        from .hwpx_export import hwpx_worker
        return hwpx_worker(args.hwpx_worker)
    if args.load_worker:
        from .loading import loading_worker
        return loading_worker(args.load_worker)
    if args.worker:
        return execute_worker(args.worker)
    if args.compare_worker:
        from .comparison import comparison_worker
        return comparison_worker(args.compare_worker)
    if args.search_worker:
        from .search_worker import search_worker
        return search_worker(args.search_worker)
    app = ADFApplication(sys.argv[:1])
    app.setApplicationName('ADF')
    app.setOrganizationName('ADF')
    app.setApplicationDisplayName(NAME)
    apply_theme(app)
    font = QFont('Malgun Gothic' if sys.platform=='win32' else 'Apple SD Gothic Neo',10)
    app.setFont(font)
    tool_operation = None
    tool_files = []
    if args.shell_request:
        from .shell_request import read_shell_request
        try:
            tool_operation, tool_files = read_shell_request(args.shell_request)
        except Exception as exc:
            if args.tool_smoke_test:
                Path(args.tool_smoke_test).write_text(json.dumps({'ok':False,'error':str(exc)}),encoding='utf-8')
            else:
                QMessageBox.warning(None,'XDF 탐색기 요청',str(exc))
            return 1
    elif args.merge is not None:
        tool_operation, tool_files = 'merge', args.merge+args.files
    elif args.split:
        tool_operation, tool_files = 'split', [args.split]
    if tool_operation:
        from .tool_window import ToolWindowController
        app.setQuitOnLastWindowClosed(False)
        controller = ToolWindowController(tool_operation,tool_files,on_closed=app.quit)
        controller.show_tool()
        if args.tool_smoke_test:
            QTimer.singleShot(100,lambda:controller.smoke_report(args.tool_smoke_test))
        return app.exec()
    if args.smoke_test:
        # The release smoke run drives one standalone document window.
        window = MainWindow(smoke=True)
        window.update_now = args.update_now
        app.window = window
        window.show()
    else:
        from .window_manager import WindowManager
        manager = WindowManager()
        app.manager = manager
        from . import single_instance
        if single_instance.is_primary():
            # Later XDF starts (Explorer opening PDFs) hand their files here;
            # they wait while this window is created.
            app.instance_server = single_instance.serve(manager)
            if app.instance_server is None:
                # Nobody can reach this XDF: let the next start serve instead of waiting.
                single_instance.release_primary()
            else:
                app.aboutToQuit.connect(single_instance.release_primary)
        # The background agent's notice asked to install; the tab that owns
        # the update prompts does it once the update is ready.
        manager.update_now = args.update_now
        if updates_supported():
            manager.ensure_updates()
        host = manager.new_host(restore_geometry=True)
        window = manager.new_tab(host)
        host.show()
    if args.help_section:
        window.intro_timer.stop()
        QTimer.singleShot(0, lambda: window.show_help(args.help_section))
    def exception_handler(kind,error,tb):
        if args.smoke_test:
            Path(args.smoke_test).write_text(json.dumps({'ok':False,'error':str(error),
                'traceback':''.join(traceback.format_exception(kind,error,tb))}),encoding='utf-8')
            app.exit(1)
            return
        folder = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
        folder.mkdir(parents=True,exist_ok=True)
        (folder/'error.log').write_text(''.join(traceback.format_exception(kind,error,tb)),encoding='utf-8')
        (app.window or window).error(error)
    sys.excepthook = exception_handler
    if args.smoke_test:
        def smoke():
            output = Path(args.smoke_test)
            try:
                assert window.document.page_count == 0
                assert window.stack.currentWidget() is window.empty_workspace
                assert not window.actions['save'].isEnabled()
                with tempfile.TemporaryDirectory(prefix='adf-smoke-') as folder:
                    path = Path(folder)/'한글 예제.pdf'
                    sample_pdf(path)
                    window.document.open(str(path))
                    window.refresh_document()
                    window.stack.setCurrentIndex(1)
                    app.processEvents()
                    window.view.render_visible()
                    from PySide6.QtTest import QTest
                    QTest.qWait(180)
                    assert window.document.page_count==3
                    assert window.view.pages[0].pixmap is not None
                    window.grab().save(str(output.with_suffix('.png')))
                    result = {'ok':True,'version':__version__,'pages':3,'qt':True,'pdf_render':True,
                              'empty_workspace':True,'frozen':bool(getattr(sys,'frozen',False))}
                    from .text_groups import text_group_at
                    original_group = text_group_at(window.document.doc[0], (60, 302))
                    window.actions['text'].trigger()
                    window.edit_text(0, original_group)
                    assert window.edit_font is not None
                    assert window.edit_font.source == 'PDF 내장'
                    embedded_bytes = window.edit_font.data
                    window.text_value.setPlainText(original_group['text'] + '\n' + original_group['text'])
                    assert window.edit_font.data == embedded_bytes
                    assert window.apply_text()
                    embedded_saved = Path(folder) / 'embedded-saved.pdf'
                    window.document.save(embedded_saved)
                    with pymupdf.open(embedded_saved) as saved:
                        assert ' '.join(saved[0].get_text().split()).count(' '.join(original_group['text'].split())) >= 2
                    window.undo()
                    window.document.save(embedded_saved)
                    window.actions['text'].trigger()
                    result.update(embedded_font_preview=True, embedded_font_edit_save=True)
                    from .dialogs import NumberingDialog
                    numbering = NumberingDialog(window.document, current_page=1, parent=window,
                                                start_right=True, spread=True)
                    numbering.start.setValue(99)
                    numbering.zero_pad.setChecked(True)
                    numbering.affix.setCurrentIndex(1)
                    numbering.mirror.setChecked(True)
                    numbering._update_preview()
                    assert [p['index'] for p in numbering.preview.pages] == [1, 2]
                    assert [p['position'] for p in numbering.preview.pages] == ['bottom-left', 'bottom-right']
                    assert window.edit(lambda: window.document.number_pages(**numbering._options()))
                    assert 'p.099' in window.document.doc[0].get_text()
                    assert 'p.101' in window.document.doc[2].get_text()
                    left = window.document.doc[1].search_for('p.100')[0]
                    assert abs(left.x0 - 12 * 72 / 25.4) < .1
                    assert window.document.numbered_pages() == [0, 1, 2]
                    assert window.edit(lambda: window.document.remove_page_numbers([0, 1, 2]))
                    assert not window.document.numbered_pages() and 'p.099' not in window.document.doc[0].get_text()
                    assert '가볍게' in window.document.doc[0].get_text()
                    window.undo()
                    window.undo()
                    numbering.reject()
                    numbering.deleteLater()
                    result.update(numbering_preview=True, mirrored_numbering=True, automatic_padding=True, number_removal=True)
                    # Exercise paragraph editing in the installed binary too.
                    from .text_groups import text_group_at
                    paragraph_path = Path(folder) / 'paragraph.pdf'
                    with pymupdf.open() as check:
                        check.new_page().insert_text((40, 70), 'First line\nSecond line', fontsize=14, lineheight=1.4)
                        check.save(paragraph_path)
                    original = paragraph_path.read_bytes()
                    assert window.open_path(paragraph_path)
                    window.actions['text'].trigger()
                    assert window.textbar.isHidden()
                    group = text_group_at(window.document.doc[0], (45, 65))
                    assert group['text'] == 'First line\nSecond line'
                    window.edit_text(0, group)
                    assert not window.textbar.isHidden()
                    assert window.view.text_placement.proxy.widget() is window.text_value
                    QTest.keyClick(window.text_value, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
                    QTest.keyClicks(window.text_value, 'Edited first')
                    QTest.keyClick(window.text_value, Qt.Key.Key_Return)
                    QTest.keyClicks(window.text_value, 'Edited second')
                    window.view.render_text_preview()
                    assert window.view.text_preview_document is not None
                    assert not window.document.dirty
                    saved_path = Path(folder) / 'paragraph-saved.pdf'
                    window.output_path = lambda *a, **k: str(saved_path)
                    assert window.save_as()
                    with pymupdf.open(saved_path) as saved:
                        assert 'Edited first Edited second' in ' '.join(saved[0].get_text().split())
                    assert paragraph_path.read_bytes() == original
                    assert window.textbar.isHidden()
                    window.grab().save(str(output.with_name(output.stem + '-inline.png')))
                    window.set_view_mode('single')
                    assert window.view_buttons['single'].isChecked()
                    window.actions['rotate_left'].trigger()
                    assert window.document.doc[0].rotation == 270
                    window.undo()
                    from PIL import Image
                    png_path = Path(folder) / 'page.png'
                    Image.new('RGB', (100, 80), 'blue').save(png_path)
                    window.add_pdf(paths=[str(png_path)], insert_index=0)
                    assert window.document.page_count == 2
                    assert len(window.document.doc[0].get_images()) == 1
                    window.undo()
                    assert window.document.page_count == 1
                    result.update(inline_typing=True, contextual_toolbar=True, image_page_insert=True, left_rotation=True)
                    window.close_document()
                    assert window.stack.currentWidget() is window.empty_workspace
                    result.update(paragraph_edit=True, deferred_save=True, empty_after_close=True)
                    from .release_checks import check_alignment_and_sidebar, check_intro, check_stamp_and_compare, check_printing_and_extraction, check_fullscreen, check_help, check_ocr_and_loading, check_pen_and_save, check_semantic_search
                    result.update(check_stamp_and_compare(window, Path(folder), output))
                    result.update(check_alignment_and_sidebar(window, Path(folder), output))
                    result.update(check_intro(window, Path(folder), output))
                    result.update(check_help(window, Path(folder), output))
                    result.update(check_printing_and_extraction(window, Path(folder), output))
                    result.update(check_pen_and_save(window, Path(folder), output))
                    result.update(check_fullscreen(window, Path(folder), output))
                    result.update(check_ocr_and_loading(window, Path(folder), output))
                    result.update(check_semantic_search(window, Path(folder), output))
                output.write_text(json.dumps(result),encoding='utf-8')
                app.exit(0)
            except Exception as e:
                window.stop_stamp()
                output.write_text(json.dumps({'ok':False,'error':str(e),'traceback':traceback.format_exc()}),encoding='utf-8')
                app.exit(1)
        QTimer.singleShot(200,smoke)
    else:
        def open_start_files():
            # Several files open as tabs (or windows), no longer as one merge.
            files = args.files or app.pending_files or []
            if files:
                manager.open_paths(files, origin=window)
            # After an update, the other documents of that session follow.
            manager.consume_session(files[0] if files else None, origin=window)
        QTimer.singleShot(0, open_start_files)
    return app.exec()
