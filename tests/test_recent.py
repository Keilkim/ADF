import os
from pathlib import Path
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
import pytest
from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

from adf.recent_widgets import HISTORY_KEY, VIEW_KEY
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


def test_recent_gallery_paginates_and_switches_to_a_text_list(workspace, tmp_path):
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

    QTest.mouseClick(home.more, Qt.MouseButton.LeftButton)
    wait_for(lambda: home.scroll.verticalScrollBar().value() > 0)
    assert list(home.entries) == paths
    assert home.more.isHidden()
    QTest.mouseClick(home.view_buttons[False], Qt.MouseButton.LeftButton)
    assert all(item.preview.isHidden() for item in home.entries.values())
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
