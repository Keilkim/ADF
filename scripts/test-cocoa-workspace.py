"""Exercise the XDF document workspace with an actual pointer on a Cocoa desktop."""
from pathlib import Path
import os
import sys

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


def main():
    if sys.platform != 'darwin' or os.environ.get('QT_QPA_PLATFORM') != 'cocoa':
        raise RuntimeError('A native macOS Cocoa desktop is required')
    sys.path.insert(0, str(Path.cwd()))
    app = QApplication.instance() or QApplication([])
    original_move = QTest.mouseMove

    def move_pointer(widget, pos=None, delay=-1):
        # WindowServer delivers real cursor transitions asynchronously on macOS.
        # Wait before the tests sample hover pixels or move to the next control.
        point = pos if pos is not None else widget.rect().center()
        if app.mouseButtons() & Qt.MouseButton.LeftButton:
            # A drop can schedule deletion of its source window before release.
            original_move(widget, point, delay)
            return
        window = widget.window()
        window.raise_()
        window.activateWindow()
        app.processEvents()
        destination = widget.mapToGlobal(point)
        if not widget.screen().geometry().contains(destination):
            window.move(window.pos() + widget.screen().availableGeometry().center() - destination)
            app.processEvents()
            destination = widget.mapToGlobal(point)
        QCursor.setPos(destination)
        original_move(widget, point, delay)
        QTest.qWait(90)
        hit = QApplication.widgetAt(QCursor.pos())
        print(f'Pointer on {widget.objectName()!r} at {QCursor.pos().toTuple()}: '
              f'hit={hit.objectName() if hit else None!r}, underMouse={widget.underMouse()}')

    QTest.mouseMove = staticmethod(move_pointer)
    try:
        return pytest.main(['-q', 'tests/test_recent.py', 'tests/test_tabs.py', 'tests/test_ui.py',
                            '-k', 'gallery_fills_five_columns or close_button_has_an_inset or only_enabled_reader_icons '
                                  'or drag_out_over_the_document or detached_blank_tab_can_return',
                            '--junitxml=.tools/verification/cocoa-workspace.xml'])
    finally:
        QTest.mouseMove = staticmethod(original_move)


if __name__ == '__main__':
    sys.exit(main())
