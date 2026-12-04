"""Exercise the XDF document workspace with an actual pointer on a Cocoa desktop."""
import ctypes
from pathlib import Path
import os
import sys

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


def activate_cocoa_application():
    """Bring the test process forward when the runner has no active Qt window."""
    runtime = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
    pointer = ctypes.c_void_p
    for lookup in (runtime.objc_getClass, runtime.sel_registerName):
        lookup.argtypes = [ctypes.c_char_p]
        lookup.restype = pointer
    get_object = ctypes.CFUNCTYPE(pointer, pointer, pointer)(('objc_msgSend', runtime))
    activate = ctypes.CFUNCTYPE(None, pointer, pointer, ctypes.c_bool)(('objc_msgSend', runtime))
    application = get_object(runtime.objc_getClass(b'NSApplication'), runtime.sel_registerName(b'sharedApplication'))
    activate(application, runtime.sel_registerName(b'activateIgnoringOtherApps:'), True)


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
        if app.applicationState() != Qt.ApplicationState.ApplicationActive:
            activate_cocoa_application()
        window.raise_()
        window.activateWindow()
        if not window.isActiveWindow():
            QTest.qWaitForWindowActive(window, 500)
        app.processEvents()
        destination = widget.mapToGlobal(point)
        available = window.screen().availableGeometry().adjusted(8, 8, -8, -8)
        if not available.contains(destination):
            # The Dock and menu bar can cover a control inside the full screen rectangle.
            chrome = window.frameGeometry().size() - window.size()
            client_size = available.size() - chrome
            window.setMinimumSize(window.minimumSize().boundedTo(client_size))
            window.resize(window.size().boundedTo(client_size))
            window.move(available.topLeft())
            app.processEvents()
            destination = widget.mapToGlobal(point)
        QCursor.setPos(destination)
        original_move(widget, point, delay)
        for _ in range(5):
            QTest.qWait(60)
            cursor = QCursor.pos()
            hit = QApplication.widgetAt(cursor)
            if not widget.isEnabled() or (hit is widget and widget.underMouse()):
                break
            destination = widget.mapToGlobal(point)
            # A warp to the current point does not generate a new cursor move.
            if cursor == destination:
                QCursor.setPos(destination + QPoint(1, 0))
                QTest.qWait(15)
            QCursor.setPos(destination)
        label = widget.accessibleName() or widget.objectName()
        hit_label = (hit.accessibleName() or hit.objectName()) if hit is not None else None
        print(f'Pointer on {label!r} at {QCursor.pos().toTuple()} in {available.getRect()}: '
              f'target={destination.toTuple()}, hit={hit_label!r}, underMouse={widget.underMouse()}')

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
