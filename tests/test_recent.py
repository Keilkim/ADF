import os
from pathlib import Path
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
import pytest
from PySide6.QtCore import QEvent, QPoint, QRect, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

from adf.recent_widgets import GALLERY_GAP, HISTORY_KEY, PREVIEW_INSET, VIEW_KEY
from adf.theme import ACCENT, WORKSPACE, apply_theme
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


def test_recent_gallery_shows_the_latest_ten_and_switches_to_a_text_list(workspace, tmp_path):
    manager, host, tab, settings = workspace
    first = make_pdf(tmp_path / ('A very long report title ' * 5 + '.pdf'))
    paths = [first, *(make_pdf(tmp_path / f'{i}.pdf') for i in range(11))]
    settings.setValue(HISTORY_KEY, paths)
    host.show()
    home = tab.empty_workspace
    wait_for(lambda: first in home.entries and not home.entries[first].preview_pending)
    assert list(home.entries) == paths[:10]
    entry = home.entries[first]
    assert entry.preview.page is not None
    assert entry.height() > entry.preview.height()
    name = entry.findChild(QLabel, 'recentName').text()
    assert name.endswith('.pdf') and ('…' in name or '...' in name)
    assert entry.toolTip() == first
    assert entry.accessibleDescription() == str(Path(first).parent)

    assert home.findChild(QPushButton, 'recentMore') is None
    QTest.mouseClick(home.view_buttons[False], Qt.MouseButton.LeftButton)
    assert list(home.entries) == paths[:10]
    assert all(item.preview.isHidden() for item in home.entries.values())
    assert entry.preview.page is None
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


def test_gallery_fills_five_columns_and_two_rows_and_only_the_hovered_name_changes(workspace, tmp_path):
    _, host, tab, settings = workspace
    apply_theme(QApplication.instance())
    paths = [make_pdf(tmp_path / f'document {i}.pdf') for i in range(10)]
    settings.setValue(HISTORY_KEY, paths)
    host.show()
    home = tab.empty_workspace
    wait_for(lambda: paths[0] in home.entries and not any(e.preview_pending for e in home.entries.values()))
    entries = list(home.entries.values())
    for width, height in ((1020, 700), (1920, 1080)):
        host.resize(width, height)
        QApplication.processEvents()
        viewport = home.scroll.viewport()
        for index, entry in enumerate(entries):
            row, col = divmod(index, 5)
            assert home.grid.itemAtPosition(row, col).widget() is entry
            assert abs(entry.width() - (viewport.width() - 4 * GALLERY_GAP) / 5) <= 1
            assert entry.preview.width() == entry.width()
        assert entries[0].pos() == QPoint(0, 0)
        assert entries[4].geometry().right() == viewport.width() - 1
        assert entries[5].y() == entries[0].height() + GALLERY_GAP
        assert entries[-1].geometry().bottom() + 1 == viewport.height() - home.grid.contentsMargins().bottom()
        assert home.scroll.verticalScrollBar().maximum() == 0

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


@pytest.mark.parametrize('width,height,rotation', [(240, 400, 0), (400, 240, 0), (240, 400, 90), (300, 300, 0)])
def test_full_page_and_corner_marks_fit_inside_the_preview(workspace, tmp_path, width, height, rotation):
    _, host, tab, settings = workspace
    apply_theme(QApplication.instance())
    path = str(tmp_path / 'corners.pdf')
    with pymupdf.open() as document:
        page = document.new_page(width=width, height=height)
        for x, y, color in ((0, 0, (1, 0, 0)), (.9, 0, (0, 1, 0)),
                            (0, .9, (0, 0, 1)), (.9, .9, (1, 1, 0))):
            page.draw_rect((x * width, y * height, (x + .1) * width, (y + .1) * height),
                           color=None, fill=color)
        page.set_rotation(rotation)
        document.save(path)
    settings.setValue(HISTORY_KEY, [path])
    host.show()
    home = tab.empty_workspace
    wait_for(lambda: path in home.entries and home.entries[path].preview.page is not None)
    preview = home.entries[path].preview
    image = preview.grab().toImage().scaled(preview.size())
    background = image.pixelColor(0, 0)
    xs = [x for x in range(image.width()) if image.pixelColor(x, image.height() // 2) != background]
    ys = [y for y in range(image.height()) if image.pixelColor(image.width() // 2, y) != background]
    left, right = xs[0], image.width() - 1 - xs[-1]
    top, bottom = ys[0], image.height() - 1 - ys[-1]
    assert abs(left - right) <= 2 and abs(top - bottom) <= 2
    assert min(left, right, top, bottom) == pytest.approx(PREVIEW_INSET, abs=1)
    expected_ratio = height / width if rotation == 90 else width / height
    assert len(xs) / len(ys) == pytest.approx(expected_ratio, rel=.015)
    corners = [image.pixelColor(xs[int(x * len(xs))], ys[int(y * len(ys))]).name()
               for y in (.05, .95) for x in (.05, .95)]
    expected = ['#ff0000', '#00ff00', '#0000ff', '#ffff00']
    if rotation == 90:
        expected = [expected[2], expected[0], expected[3], expected[1]]
    assert corners == expected


def test_startup_open_button_and_recent_view_selection(workspace, tmp_path):
    _, host, tab, settings = workspace
    apply_theme(QApplication.instance())
    settings.setValue(HISTORY_KEY, [make_pdf(tmp_path / 'sample.pdf')])
    host.show()
    host.activateWindow()
    QTest.qWaitForWindowActive(host)
    home = tab.empty_workspace
    heading = home.findChild(QLabel, 'recentHeading')
    QTest.mouseMove(heading)
    open_button = tab.toolbar.file_items[0]
    assert not open_button.hasFocus()
    QTest.keyClick(tab, Qt.Key.Key_Tab)
    assert open_button.hasFocus()
    image = open_button.grab().toImage()
    assert image.pixelColor(image.width() // 2, 0).name() != ACCENT

    def capture(button):
        return host.grab(QRect(button.mapTo(host, QPoint()), button.size())).toImage()

    gallery, listing = home.view_buttons[True], home.view_buttons[False]
    gallery_on, list_off = capture(gallery), capture(listing)
    QTest.mouseClick(listing, Qt.MouseButton.LeftButton)
    QTest.mouseMove(heading)
    for selected, unselected in ((gallery_on, capture(gallery)), (capture(listing), list_off)):
        width, height = selected.width(), selected.height()
        assert selected.pixelColor(width // 2, 2).name() == WORKSPACE
        assert selected.copy(width // 2, 0, width - width // 2, height) == unselected.copy(
            width // 2, 0, width - width // 2, height)
        for image, active in ((selected, True), (unselected, False)):
            colors = [image.pixelColor(x, y) for x in range(width // 2) for y in range(height)]
            assert any(c.red() > 200 and c.green() < 145 and c.blue() < 120 for c in colors) == active
