import os
from pathlib import Path
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
import pytest
from PySide6.QtCore import QEvent, QSettings, QSize, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

from adf.recent_widgets import GALLERY_GAP, HISTORY_KEY, PREVIEW_SIDE, VIEW_KEY
from adf.theme import ACCENT, apply_theme
from adf.window_manager import WindowManager


def make_pdf(path):
    with pymupdf.open() as document:
        document.new_page().insert_text((45, 55), 'First page')
        document.save(path)
    return str(path)


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        QTest.qWait(10)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    settings = QSettings(str(tmp_path / 'settings.ini'), QSettings.Format.IniFormat)
    manager = WindowManager(settings=settings)
    monkeypatch.setattr(manager, 'claim_intro', lambda tab: False)
    host = manager.new_host()
    tab = manager.new_tab(host)
    host.resize(1020, 700)
    yield manager, host, tab, settings
    for window in list(manager.hosts):
        window.close()
    app.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_recent_gallery_shows_the_latest_eight_and_switches_to_a_text_list(workspace, tmp_path):
    manager, host, tab, settings = workspace
    first = make_pdf(tmp_path / ('A very long report title ' * 5 + '.pdf'))
    paths = [first, *(make_pdf(tmp_path / f'{i}.pdf') for i in range(9))]
    settings.setValue(HISTORY_KEY, paths)
    host.show()
    home = tab.empty_workspace
    wait_for(lambda: first in home.entries and not home.entries[first].preview_pending)
    assert list(home.entries) == paths[:8]
    entry = home.entries[first]
    assert entry.preview.pixmap().width() > entry.placeholder.width()
    assert entry.height() > entry.preview.height()
    name = entry.findChild(QLabel, 'recentName').text()
    assert name.endswith('.pdf') and ('…' in name or '...' in name)
    assert entry.toolTip() == first
    assert entry.accessibleDescription() == str(Path(first).parent)

    assert home.findChild(QPushButton, 'recentMore') is None
    QTest.mouseClick(home.view_buttons[False], Qt.MouseButton.LeftButton)
    assert list(home.entries) == paths[:8]
    assert all(item.preview.isHidden() for item in home.entries.values())
    assert entry.preview.pixmap().size() == entry.placeholder.size()
    new_settings = QSettings(settings.fileName(), QSettings.Format.IniFormat)
    assert new_settings.value(VIEW_KEY) == 'list'

    QTest.mouseClick(entry, Qt.MouseButton.LeftButton)
    wait_for(lambda: tab.loading is None and tab.document.path == first)
    assert manager.all_tabs() == [tab]

    blank = manager.new_tab(host)
    assert blank.empty_workspace.view_buttons[False].isChecked()
    blank.empty_workspace.entries[first].click()
    assert host.current_tab() is tab
    assert manager.all_tabs() == [tab, blank]


def test_last_document_returns_home_and_clearing_updates_every_home(workspace, tmp_path):
    manager, host, tab, settings = workspace
    host.show()
    home = tab.empty_workspace
    assert home.currentWidget() is home.empty
    path = make_pdf(tmp_path / 'opened.pdf')
    manager.open_paths([path], origin=tab)
    wait_for(lambda: tab.loading is None and tab.document.page_count)
    assert manager.close_tab(tab)
    assert list(home.entries) == [path]
    assert settings.value(HISTORY_KEY, type=list) == [path]

    other = manager.new_host()
    other_home = manager.new_tab(other).empty_workspace
    other.show()
    assert list(other_home.entries) == [path]
    home.view_buttons[False].click()
    assert not other_home.gallery

    def clear_and_close(dialog):
        next(button for button in dialog.findChildren(QPushButton)
             if button.text() == '최근 문서 기록 지우기').click()
        return QDialog.DialogCode.Rejected

    with patch.object(QDialog, 'exec', clear_and_close):
        tab.view_settings()
    assert home.currentWidget() is home.empty
    assert other_home.currentWidget() is other_home.empty
    assert settings.value(VIEW_KEY) == 'list'


def test_eight_square_previews_stay_in_four_columns_and_only_the_hovered_name_changes(workspace, tmp_path):
    _, host, tab, settings = workspace
    apply_theme(QApplication.instance())
    paths = [make_pdf(tmp_path / f'document {i}.pdf') for i in range(8)]
    settings.setValue(HISTORY_KEY, paths)
    host.show()
    home = tab.empty_workspace
    wait_for(lambda: paths[0] in home.entries and not any(e.preview_pending for e in home.entries.values()))
    entries = list(home.entries.values())
    for width in (1020, 1920):
        host.resize(width, 760)
        QApplication.processEvents()
        for index, entry in enumerate(entries):
            row, col = divmod(index, 4)
            assert home.grid.itemAtPosition(row, col).widget() is entry
            assert entry.x() == col * (PREVIEW_SIDE + GALLERY_GAP)
            assert entry.width() == PREVIEW_SIDE
            assert entry.preview.size() == QSize(PREVIEW_SIDE, PREVIEW_SIDE)
            assert entry.preview.pixmap().deviceIndependentSize().toSize() == entry.preview.size()

    target = entries[0]
    heading = home.findChild(QLabel, 'recentHeading')
    QTest.mouseMove(heading)
    normal = target.grab().toImage()
    QTest.mouseMove(target, target.preview.rect().center())
    hovered = target.grab().toImage()
    assert target.filename.palette().color(target.filename.foregroundRole()).name() == ACCENT
    assert entries[1].filename.palette().color(entries[1].filename.foregroundRole()).name() != ACCENT
    assert hovered != normal
    # Compare in device pixels so the check also covers high-DPI windows.
    filename_top = round(target.filename.y() * hovered.devicePixelRatio())
    filename_end = round((target.filename.y() + target.filename.height()) * hovered.devicePixelRatio())
    assert hovered.copy(0, 0, hovered.width(), filename_top) == normal.copy(0, 0, normal.width(), filename_top)
    assert hovered.copy(0, filename_end, -1, -1) == normal.copy(0, filename_end, -1, -1)
    target.setEnabled(False)
    assert target.filename.palette().color(target.filename.foregroundRole()).name() != ACCENT
    target.setEnabled(True)
    QTest.mouseMove(heading)
    assert target.grab().toImage() == normal
