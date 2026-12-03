"""Home previews and range-picker thumbnails only draw what is on screen."""
import ctypes
import math
import os
import sys
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
import pytest
from PySide6.QtCore import QEvent, QPoint, QRect, QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from adf import recent_widgets
from adf.dialogs import MergePageRangeDialog, PagePickerDialog, SplitDialog
from adf.document import PdfDocument
from adf.raster_cache import visible_rows
from adf.recent_widgets import HISTORY_KEY, VIEW_KEY, RecentDocuments


@pytest.fixture(scope='module')
def app():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


def wait_for(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        QTest.qWait(5)


def make_pdf(path, pages=1):
    with pymupdf.open() as document:
        for number in range(pages):
            document.new_page(width=200, height=280).insert_text((20, 40), f'page {number + 1}')
        document.save(path)
    return os.path.normpath(str(path))


# ---- home: recent documents ----

@pytest.fixture
def home(app, tmp_path, monkeypatch):
    calls = []
    real = recent_widgets.first_page_preview
    monkeypatch.setattr(recent_widgets, 'first_page_preview', lambda path: (calls.append(path), real(path))[1])
    paths = [make_pdf(tmp_path / f'{index}.pdf') for index in range(8)]
    settings = QSettings(str(tmp_path / 'settings.ini'), QSettings.Format.IniFormat)
    settings.setValue(HISTORY_KEY, paths)
    widget = RecentDocuments(settings, QWidget())
    # Two gallery columns and roughly two rows on screen; the last rows start off screen.
    widget.resize(560, 420)
    yield widget, paths, calls, settings
    widget.hide()
    widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def settle(home):
    def idle():
        if home.preview_timer.isActive():
            return False
        QTest.qWait(30)
        return not home.preview_timer.isActive()
    wait_for(idle)


def on_screen(home):
    viewport = home.scroll.viewport()
    visible = QRect(home.content.mapFrom(viewport, QPoint()), viewport.size())
    return [path for path, entry in home.entries.items() if entry.geometry().intersects(visible)]


def has_preview(entry):
    return entry.preview.pixmap().size() != entry.placeholder.size()


def test_gallery_draws_only_cards_inside_the_viewport(home):
    widget, paths, calls, _ = home
    widget.show()
    settle(widget)
    shown = on_screen(widget)
    assert 0 < len(shown) < len(paths)
    assert sorted(calls) == sorted(shown)
    assert all(has_preview(widget.entries[path]) for path in shown)
    hidden = [path for path in paths if path not in shown]
    assert not any(has_preview(widget.entries[path]) for path in hidden)

    calls.clear()
    bar = widget.scroll.verticalScrollBar()
    bar.setValue(bar.maximum())
    settle(widget)
    assert paths[-1] in calls and not set(calls) & set(shown)


def test_returning_home_keeps_unchanged_previews_and_redraws_changed_files(home):
    widget, paths, calls, _ = home
    widget.show()
    bar = widget.scroll.verticalScrollBar()
    settle(widget)
    bar.setValue(bar.maximum())
    settle(widget)
    bar.setValue(0)
    settle(widget)
    assert sorted(calls) == sorted(paths)

    calls.clear()
    for _ in range(2):
        widget.hide()
        widget.show()
        settle(widget)
    assert calls == []
    assert all(has_preview(widget.entries[path]) for path in on_screen(widget))

    first, last = paths[0], paths[-1]
    for path in (first, last):
        stat = os.stat(path)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    widget.hide()
    widget.show()
    settle(widget)
    # The changed card off screen waits until it scrolls into view.
    assert calls == [first]
    bar.setValue(bar.maximum())
    settle(widget)
    assert calls == [first, last]


def test_missing_and_locked_files_show_the_document_icon(home, tmp_path):
    widget, paths, calls, settings = home
    missing, locked = paths[0], paths[1]
    os.remove(missing)
    handle = None
    if sys.platform == 'win32':
        kernel = ctypes.windll.kernel32
        kernel.CreateFileW.restype = ctypes.c_void_p
        # No sharing: other processes cannot open the file, as with an app holding it.
        handle = kernel.CreateFileW(locked, 0x80000000 | 0x40000000, 0, None, 3, 0x80, None)
        assert handle not in (None, ctypes.c_void_p(-1).value)
    else:
        os.chmod(locked, 0)
    corrupt = tmp_path / 'corrupt.pdf'
    corrupt.write_bytes(b'%PDF-1.4\n garbage')
    settings.setValue(HISTORY_KEY, [missing, locked, str(corrupt)])
    try:
        widget.show()
        settle(widget)
        assert list(widget.entries) == [missing, locked, str(corrupt)]
        for entry in widget.entries.values():
            assert not entry.preview_pending
            assert not has_preview(entry)
    finally:
        if handle is not None:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
        else:
            os.chmod(locked, 0o644)
    # Once the lock is gone and the file changes, the next visit draws it.
    stat = os.stat(locked)
    os.utime(locked, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    widget.hide()
    widget.show()
    settle(widget)
    assert has_preview(widget.entries[locked])


def test_list_view_reads_only_titles_and_paths(home, monkeypatch):
    widget, paths, calls, settings = home
    opened = []
    real_open = recent_widgets.pymupdf.open
    monkeypatch.setattr(recent_widgets.pymupdf, 'open', lambda *a, **k: (opened.append(a), real_open(*a, **k))[1])
    settings.setValue(VIEW_KEY, 'list')
    widget.show()
    settle(widget)
    assert list(widget.entries) == paths
    assert calls == [] and opened == []
    assert all(entry.preview.isHidden() and not has_preview(entry) for entry in widget.entries.values())
    widget.hide()
    widget.show()
    settle(widget)
    assert calls == [] and opened == []


# ---- split / extract / merge page pickers ----

PAGES = 1000


@pytest.fixture(scope='module')
def long_pdf(tmp_path_factory):
    return make_pdf(tmp_path_factory.mktemp('long') / 'long.pdf', PAGES)


@pytest.fixture
def open_picker(app, long_pdf):
    """Build a page picker like the app does; 'selected' is the viewer selection."""
    opened = []

    def build(kind, selected=None):
        document = None
        if kind in ('split', 'extract'):
            document = PdfDocument()
            document.open(long_pdf)
            dialog = SplitDialog(document, selected_pages=selected, extract=kind == 'extract')
        elif kind == 'pick':
            dialog = PagePickerDialog(long_pdf)
        else:
            dialog = MergePageRangeDialog(long_pdf, selected_pages=selected)
        opened.append((dialog, document))
        dialog.resize(890, 710)
        return dialog

    yield build
    for dialog, document in opened:
        dialog.reject()
        if document is not None:
            document.close()
        dialog.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture
def picker(open_picker, request):
    dialog = open_picker(request.param)
    dialog.show()
    QTest.qWaitForWindowExposed(dialog)
    return dialog


def drawn(thumbnails):
    placeholder = thumbnails.placeholder.cacheKey()
    return {row for row in range(thumbnails.count()) if thumbnails.item(row).icon().cacheKey() != placeholder}


def settle_thumbnails(thumbnails):
    def idle():
        if thumbnails._timer.isActive():
            return False
        QTest.qWait(10)
        return not thumbnails._timer.isActive()
    wait_for(idle)


def retained_limit(thumbnails):
    """Rows that fit the viewport plus the one-row margin above and below."""
    top = thumbnails.visualItemRect(thumbnails.item(0)).top()
    columns = sum(thumbnails.visualItemRect(thumbnails.item(row)).top() == top for row in range(50))
    row_height = thumbnails.visualItemRect(thumbnails.item(columns)).top() - top
    rows = math.ceil((thumbnails.viewport().height() + 360) / row_height) + 1
    return columns * rows


def near(thumbnails):
    return set(visible_rows(thumbnails, thumbnails.viewport().rect().adjusted(0, -180, 0, 180)))


@pytest.mark.parametrize('picker', ['split', 'pick', 'merge'], indirect=True)
def test_scrolling_a_thousand_pages_keeps_a_screenful_of_thumbnails(picker):
    thumbnails = picker.thumbnails
    settle_thumbnails(thumbnails)
    assert thumbnails.count() == PAGES and thumbnails.item(PAGES - 1).text() == f'{PAGES} 페이지'
    limit = retained_limit(thumbnails)
    assert 0 < len(drawn(thumbnails)) <= limit
    bar = thumbnails.verticalScrollBar()
    peak = 0
    for value in range(0, bar.maximum() + 1, max(1, thumbnails.viewport().height() * 3 // 2)):
        bar.setValue(value)
        settle_thumbnails(thumbnails)
        rows = drawn(thumbnails)
        peak = max(peak, len(rows))
        assert rows <= near(thumbnails)
    bar.setValue(bar.maximum())
    settle_thumbnails(thumbnails)
    rows = drawn(thumbnails)
    assert PAGES - 1 in rows and 0 not in rows
    assert rows == thumbnails._rendered
    assert peak <= limit

    # A fast jump renders the new place; nothing is drawn for rows skipped over.
    bar.setValue(bar.maximum() // 2)
    bar.setValue(0)
    settle_thumbnails(thumbnails)
    assert 0 in drawn(thumbnails) and drawn(thumbnails) <= near(thumbnails)

    picker.reject()
    assert not thumbnails._timer.isActive()
    assert drawn(thumbnails) == set() and not thumbnails._rendered


@pytest.mark.parametrize('picker', ['split', 'merge'], indirect=True)
def test_typed_range_jumps_to_page_900_and_keeps_off_screen_selection(picker):
    thumbnails = picker.thumbnails
    bar = thumbnails.verticalScrollBar()
    settle_thumbnails(thumbnails)
    assert 0 in drawn(thumbnails)
    # Pasting a range that is entirely off screen moves there.
    picker.range_input.setText('700-710')
    assert 699 in visible_rows(thumbnails, thumbnails.viewport().rect())
    bar.setValue(0)
    settle_thumbnails(thumbnails)

    # Typing key by key: "2, 90" jumps to 90, "900" to 900, and the half-typed
    # "900-" error does not throw the list back to page 2.
    picker.range_input.selectAll()
    QTest.keyClicks(picker.range_input, '2, 900-905')
    assert picker.range_input.text() == '2, 900-905'
    assert thumbnails.selected_pages == [1, *range(899, 905)]
    assert 899 in visible_rows(thumbnails, thumbnails.viewport().rect())
    # The next render turn starts with the rows around page 900.
    wait_for(lambda: 899 in thumbnails._rendered)
    assert thumbnails._rendered <= near(thumbnails)
    assert not drawn(thumbnails) & set(range(0, 800))

    for value in (0, bar.maximum(), bar.maximum() // 3):
        bar.setValue(value)
        settle_thumbnails(thumbnails)
    assert thumbnails.selected_pages == [1, *range(899, 905)]
    assert picker.range_input.text() == '2, 900-905'

    # Clicking a page that is already on screen does not move the list.
    bar.setValue(0)
    settle_thumbnails(thumbnails)
    thumbnails.item(4).setSelected(True)
    assert bar.value() == 0
    assert thumbnails.selected_pages == [1, 4, *range(899, 905)]

    picker.reject()
    assert not thumbnails._timer.isActive()
    assert drawn(thumbnails) == set()


def on_screen_rows(thumbnails):
    return set(visible_rows(thumbnails, thumbnails.viewport().rect()))


@pytest.mark.parametrize('kind, selected', [
    ('split', [899]), ('extract', [899]), ('merge', list(range(899, 905))),
])
def test_dialog_opens_at_the_preselected_page_900(open_picker, kind, selected):
    # app.py hands over the viewer selection; the list must open there, not at page 1.
    dialog = open_picker(kind, selected)
    thumbnails = dialog.thumbnails
    assert thumbnails.selected_pages == selected
    dialog.show()
    assert 899 in on_screen_rows(thumbnails)
    QTest.qWaitForWindowExposed(dialog)
    # The visible-only renderer draws page 900 and never the rows near page 1.
    wait_for(lambda: 899 in thumbnails._rendered, 10)
    settle_thumbnails(thumbnails)
    assert 899 in on_screen_rows(thumbnails)
    assert thumbnails._rendered <= near(thumbnails)
    assert not drawn(thumbnails) & set(range(0, 800))
    assert thumbnails.selected_pages == selected

    # Scrolling away and back to the top is not undone by the opening reveal.
    bar = thumbnails.verticalScrollBar()
    bar.setValue(0)
    settle_thumbnails(thumbnails)
    assert bar.value() == 0 and 0 in drawn(thumbnails)


def test_dialog_without_preselection_opens_at_page_1(open_picker):
    dialog = open_picker('split')
    dialog.show()
    QTest.qWaitForWindowExposed(dialog)
    settle_thumbnails(dialog.thumbnails)
    assert dialog.thumbnails.verticalScrollBar().value() == 0
    assert 0 in drawn(dialog.thumbnails)


def clear_button(dialog):
    return next(button for button in dialog.findChildren(QPushButton) if button.text() == '선택 해제')


@pytest.mark.parametrize('picker', ['split', 'merge'], indirect=True)
def test_range_after_clearing_the_selection_moves_to_page_900_again(picker):
    thumbnails = picker.thumbnails
    bar = thumbnails.verticalScrollBar()
    settle_thumbnails(thumbnails)

    def back_to_top():
        bar.setValue(0)
        settle_thumbnails(thumbnails)
        assert 899 not in on_screen_rows(thumbnails)

    picker.range_input.setText('900')
    assert 899 in on_screen_rows(thumbnails)

    # 선택 해제 empties the selection on purpose; pasting 900 again goes there.
    back_to_top()
    clear_button(picker).click()
    assert thumbnails.selected_pages == [] and picker.range_input.text() == ''
    picker.range_input.setText('900')
    assert thumbnails.selected_pages == [899]
    assert 899 in on_screen_rows(thumbnails)

    # So does clearing the field by hand.
    back_to_top()
    picker.range_input.clear()
    assert thumbnails.selected_pages == []
    picker.range_input.setText('900')
    assert 899 in on_screen_rows(thumbnails)

    # A half-typed range cleared with the button is forgotten as well.
    back_to_top()
    picker.range_input.setText('900-')
    assert thumbnails.selected_pages == []
    clear_button(picker).click()
    picker.range_input.setText('900')
    assert 899 in on_screen_rows(thumbnails)

    # Finishing a half-typed range still stays around page 900.
    picker.range_input.setText('900-')
    picker.range_input.setText('900-905')
    assert thumbnails.selected_pages == list(range(899, 905))
    assert on_screen_rows(thumbnails) & set(range(899, 905))
    assert 1 not in on_screen_rows(thumbnails)
