"""Exercise print choices through PDF output and extraction through the worker."""
import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pymupdf
from PySide6.QtCore import QMarginsF, QRectF, QSettings, QSizeF, QTimer, Qt
from PySide6.QtGui import QPageLayout, QPageSize
from PySide6.QtPrintSupport import QPrinter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox

from xdf.app import MainWindow
from xdf.dialogs import PrintOptionsDialog, SplitDialog
from xdf.printing import print_pages, print_rect, sheet_cells, sheet_grid, sheet_landscape, sheet_order, sheets
from xdf.theme import STYLE


class PrintGeometryTests(unittest.TestCase):
    def test_disjoint_ranges_and_current_are_exact(self):
        self.assertEqual(print_pages('range', 12, 4, ranges='1,3,5-6,3,12-끝'), [0, 2, 4, 5, 11])
        self.assertEqual(print_pages('current', 12, 4), [4])
        self.assertEqual(print_pages('selected', 12, 4, [8, 2]), [2, 8])
        for value in ('', '0', '13', '8-3', '1,,3', 'abc'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                print_pages('range', 12, 4, ranges=value)

    def test_physical_size_fit_shrink_and_custom_preserve_ratio(self):
        area = QRectF(20, 40, 500, 700)
        page = QSizeF(250, 350)
        for dpi in (72, 300, 600):
            with self.subTest(dpi=dpi):
                scaled_area = QRectF(area.x(), area.y(), area.width()*dpi/72, area.height()*dpi/72)
                fit = print_rect(page, scaled_area, dpi)
                self.assertEqual(fit.size(), scaled_area.size())
                for mode, factor in (('shrink', 1), ('actual', 1), ('custom', .5)):
                    rect = print_rect(page, scaled_area, dpi, mode, 50)
                    self.assertAlmostEqual(rect.width(), 250*dpi/72*factor)
                    self.assertEqual(rect.center(), scaled_area.center())
                    self.assertAlmostEqual(rect.width()/rect.height(), 250/350)
        large = QSizeF(1000, 1400)
        self.assertEqual(print_rect(large, area, 72, 'shrink'), area)


    def test_pages_per_sheet_choose_the_largest_grid_and_orientation(self):
        a4 = (595, 842)
        # Portrait pages: 2 and 3 go side by side on landscape, 4 stays portrait.
        self.assertTrue(sheet_landscape(2, *a4, *a4))
        self.assertTrue(sheet_landscape(3, *a4, *a4))
        self.assertFalse(sheet_landscape(4, *a4, *a4))
        # Landscape pages stack on a portrait sheet; one page follows itself.
        self.assertFalse(sheet_landscape(2, *a4, 842, 595))
        self.assertTrue(sheet_landscape(1, *a4, 842, 595))
        self.assertFalse(sheet_landscape(1, *a4, *a4))
        # Ledger is defined wide; Qt's landscape would turn it tall.
        ledger = (1224, 792)
        self.assertFalse(sheet_landscape(2, *ledger, *a4))
        self.assertFalse(sheet_landscape(3, *ledger, *a4))
        self.assertTrue(sheet_landscape(4, *ledger, *a4))
        self.assertTrue(sheet_landscape(1, *ledger, *a4))
        self.assertEqual(sheet_grid(2, 842, 595, *a4)[0], (2, 1))
        self.assertEqual(sheet_grid(2, 595, 842, 842, 595)[0], (1, 2))
        self.assertEqual(sheet_grid(3, 842, 595, *a4)[0], (3, 1))
        self.assertEqual(sheet_grid(4, 595, 842, *a4)[0], (2, 2))
        with self.assertRaises(ValueError):
            sheet_grid(5, 595, 842, *a4)

    def test_sheet_cells_read_left_to_right_and_group_pages(self):
        cells = sheet_cells(QRectF(10, 20, 210, 100), 2, 2, 10)
        self.assertEqual([(c.x(), c.y(), c.width(), c.height()) for c in cells],
                         [(10, 20, 100, 45), (120, 20, 100, 45), (10, 75, 100, 45), (120, 75, 100, 45)])
        self.assertEqual(sheets([4, 1, 2, 7, 9], 2), [[4, 1], [2, 7], [9]])
        self.assertEqual(sheets([3], 4), [[3]])

    def test_reversed_order_keeps_two_sided_papers_together(self):
        groups = [[0], [1], [2], [3], [4]]
        self.assertEqual(sheet_order(groups), groups)
        self.assertEqual(sheet_order(groups, duplex=True), groups)
        self.assertEqual(sheet_order(groups, reverse=True), [[4], [3], [2], [1], [0]])
        # The last paper's lone front gets a blank back, then papers run backwards.
        self.assertEqual(sheet_order(groups, reverse=True, duplex=True), [[4], [], [2], [3], [0], [1]])
        self.assertEqual(sheet_order(groups[:4], reverse=True, duplex=True), [[2], [3], [0], [1]])
        self.assertEqual(sheet_order([[0, 1, 2, 3]], reverse=True, duplex=True), [[0, 1, 2, 3], []])
        self.assertEqual(sheet_order([], reverse=True, duplex=True), [])
        self.assertEqual(groups, [[0], [1], [2], [3], [4]])


class PrintAndExtractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls.app.setStyle('Fusion')
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adf-print-test-')
        self.root = Path(self.temp.name)
        self.source = self.root/'source.pdf'
        self.colors = [(1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0), (1, 0, 1), (0, 1, 1)]
        with pymupdf.open() as doc:
            for i, color in enumerate(self.colors):
                page = doc.new_page(width=360, height=480)
                page.draw_rect((40, 40, 320, 440), color=color, fill=color)
                page.insert_text((50, 60), f'Page {i+1}')
            doc.save(self.source)
        self.original_hash = hashlib.sha256(self.source.read_bytes()).digest()
        self.window = MainWindow(smoke=True)
        self.errors = []
        self.window.error = lambda error: self.errors.append(str(error))
        self.window.show()
        self.window.open_path(self.source)
        self.app.processEvents()

    def tearDown(self):
        if self.window.worker:
            self.window.worker.kill()
            self.window.worker.waitForFinished(3000)
        for timer in self.window.findChildren(QTimer):
            timer.stop()
        with patch.object(self.window, 'maybe_save', return_value=True):
            self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), self.original_hash)
        self.temp.cleanup()
        self.assertEqual(self.errors, [])

    def print_pdf(self, target, ranges='', scale='fit', percent=100, reverse=False, per_sheet=1,
                  order=False, duplex=False):
        output = self.root/f'{target}-{scale}-{percent}-{reverse}-{per_sheet}-{order}-{duplex}.pdf'

        def choose(dialog):
            dialog.target.setCurrentIndex(dialog.target.findData(target))
            dialog.ranges.setText(ranges)
            dialog.scale.setCurrentIndex(dialog.scale.findData(scale))
            dialog.percent.setValue(percent)
            dialog.per_sheet.setCurrentIndex(dialog.per_sheet.findData(per_sheet))
            dialog.order.setCurrentIndex(dialog.order.findData(order))
            dialog.native = True
            dialog.accept()
            return dialog.result()

        def printer(dialog):
            device = dialog.printer()
            device.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            device.setOutputFileName(str(output))
            device.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
            device.setPageMargins(QMarginsF(12, 16, 20, 24), QPageLayout.Unit.Millimeter)
            if reverse:
                device.setPageOrder(QPrinter.PageOrder.LastPageFirst)
            return QDialog.DialogCode.Accepted

        # Installed printers (and their colour defaults) must not leak in.
        # PDF output has no second side, so a two-sided device is stood in for.
        side = QPrinter.DuplexMode.DuplexLongSide if duplex else QPrinter.DuplexMode.DuplexNone
        with patch.object(PrintOptionsDialog, 'exec', choose), patch('xdf.app.QPrintDialog.exec', printer), \
             patch('PySide6.QtPrintSupport.QPrinterInfo.availablePrinterNames', return_value=[]), \
             patch.object(QPrinter, 'duplex', return_value=side):
            self.window.print_document()
        return output

    def assert_artwork(self, output, expected_pages):
        with pymupdf.open(output) as doc:
            self.assertEqual(doc.page_count, len(expected_pages))
            for page, index in zip(doc, expected_pages):
                self.assertAlmostEqual(page.rect.width, 595, delta=1)
                self.assertAlmostEqual(page.rect.height, 842, delta=1)
                if index is None:
                    self.assertEqual(page.get_image_info(), [])
                    continue
                pm = page.get_pixmap(colorspace=pymupdf.csRGB)
                color = pm.pixel(pm.width//2, pm.height//2)
                for observed, expected in zip(color, self.colors[index]):
                    self.assertAlmostEqual(observed, expected*255, delta=8)

    def test_disjoint_current_and_selected_print_the_requested_artwork(self):
        self.assert_artwork(self.print_pdf('range', '1,3,5-6'), [0, 2, 4, 5])
        self.window.view.goto(3)
        self.assert_artwork(self.print_pdf('current'), [3])
        self.window.thumbnails.clearSelection()
        for index in (1, 4):
            self.window.thumbnails.item(index).setSelected(True)
        self.assert_artwork(self.print_pdf('selected', reverse=True), [4, 1])

    def assert_sheets(self, output, expected_sheets, landscape):
        with pymupdf.open(output) as doc:
            self.assertEqual(doc.page_count, len(expected_sheets))
            for page, expected in zip(doc, expected_sheets):
                self.assertEqual(page.rect.width > page.rect.height, landscape)
                images = sorted((pymupdf.Rect(info['bbox']) for info in page.get_image_info()),
                                key=lambda r: (round(r.y0), r.x0))
                self.assertEqual(len(images), len(expected))
                pm = page.get_pixmap(colorspace=pymupdf.csRGB)
                for rect, index in zip(images, expected):
                    # Each page keeps its 3:4 ratio and sits apart from the others.
                    self.assertAlmostEqual(rect.width/rect.height, 360/480, delta=.01)
                    color = pm.pixel(int((rect.x0+rect.x1)/2), int((rect.y0+rect.y1)/2))
                    for observed, want in zip(color, self.colors[index]):
                        self.assertAlmostEqual(observed, want*255, delta=8)
                for a, b in zip(images, images[1:]):
                    self.assertFalse(a.intersects(b))

    def test_pages_per_sheet_print_in_reading_order(self):
        self.assert_sheets(self.print_pdf('all', per_sheet=2), [[0, 1], [2, 3], [4, 5]], True)
        self.assert_sheets(self.print_pdf('all', per_sheet=3), [[0, 1, 2], [3, 4, 5]], True)
        self.assert_sheets(self.print_pdf('all', per_sheet=4), [[0, 1, 2, 3], [4, 5]], False)
        self.assert_sheets(self.print_pdf('range', '2,4,6,1,3', per_sheet=4), [[1, 3, 5, 0], [2]], False)
        # Reversed output reverses sheets, not the pages printed on each one.
        self.assert_sheets(self.print_pdf('all', per_sheet=4, reverse=True), [[4, 5], [0, 1, 2, 3]], False)

    def test_last_page_first_order_prints_backwards(self):
        self.assert_artwork(self.print_pdf('all', order=True), [5, 4, 3, 2, 1, 0])
        self.assert_artwork(self.print_pdf('range', '2,4,6,1', order=True), [0, 5, 3, 1])
        self.assert_sheets(self.print_pdf('all', per_sheet=4, order=True), [[4, 5], [0, 1, 2, 3]], False)
        # Two-sided: each paper keeps its front first, and an odd last front gets a blank back.
        self.assert_artwork(self.print_pdf('all', order=True, duplex=True), [4, 5, 2, 3, 0, 1])
        self.assert_artwork(self.print_pdf('range', '1-5', order=True, duplex=True), [4, None, 2, 3, 0, 1])
        self.assert_artwork(self.print_pdf('range', '1-5', duplex=True), [0, 1, 2, 3, 4])

    def test_print_order_is_remembered_for_each_printer(self):
        settings = QSettings(str(self.root/'print.ini'), QSettings.Format.IniFormat)
        names = ['Face up', r'\\server\Face down']
        with patch.object(self.window, 'settings', settings), \
             patch('PySide6.QtPrintSupport.QPrinterInfo.availablePrinterNames', return_value=names), \
             patch('PySide6.QtPrintSupport.QPrinterInfo.defaultPrinterName', return_value=names[1]):
            dialog = PrintOptionsDialog(6, 0, [0], self.window)
            self.assertEqual(dialog.printer.currentText(), names[1])
            self.assertFalse(dialog.reverse)
            dialog.printer.setCurrentText(names[0])
            dialog.order.setCurrentIndex(dialog.order.findData(True))
            self.assertIn('마지막 쪽부터 인쇄합니다', dialog.summary.text())
            dialog.accept()
            dialog.deleteLater()
            self.assertEqual(dialog._reverse_printers(), [names[0]])
            reopened = PrintOptionsDialog(6, 0, [0], self.window)
            self.assertEqual(reopened.printer.currentText(), names[0])
            self.assertTrue(reopened.reverse)
            # Another printer keeps its own order, and switching back restores it.
            reopened.printer.setCurrentText(names[1])
            self.assertFalse(reopened.reverse)
            self.assertNotIn('마지막 쪽부터', reopened.summary.text())
            reopened.printer.setCurrentText(names[0])
            self.assertTrue(reopened.reverse)
            # A printer picked later in the system dialog follows its own order.
            self.assertTrue(reopened.reverse_for(names[0]))
            self.assertFalse(reopened.reverse_for(names[1]))
            self.assertFalse(reopened.reverse_for('Other printer'))
            self.assertTrue(reopened.reverse_for(''))
            reopened.printer.setCurrentText(names[1])
            self.assertTrue(reopened.reverse_for(names[0]))
            self.assertFalse(reopened.reverse_for(names[1]))
            reopened.printer.setCurrentText(names[0])
            reopened.order.setCurrentIndex(reopened.order.findData(False))
            reopened.accept()
            reopened.deleteLater()
            self.assertFalse(PrintOptionsDialog(6, 0, [0], self.window).reverse)

    def test_pages_per_sheet_disables_scaling_and_explains_sheet_count(self):
        dialog = PrintOptionsDialog(6, 2, [2], self.window)
        dialog.scale.setCurrentIndex(dialog.scale.findData('custom'))
        self.assertTrue(dialog.percent.isEnabled())
        dialog.per_sheet.setCurrentIndex(dialog.per_sheet.findData(4))
        self.assertFalse(dialog.scale.isEnabled())
        self.assertFalse(dialog.percent.isEnabled())
        self.assertIn('용지 2장', dialog.summary.text())
        dialog.per_sheet.setCurrentIndex(dialog.per_sheet.findData(1))
        self.assertTrue(dialog.scale.isEnabled())
        self.assertTrue(dialog.percent.isEnabled())
        self.assertEqual([dialog.per_sheet.itemData(i) for i in range(dialog.per_sheet.count())], [1, 2, 3, 4, 6, 9])
        dialog.deleteLater()

    def test_actual_and_custom_size_are_preserved_in_pdf_output(self):
        for mode, percent, factor in (('actual', 100, 1), ('shrink', 100, 1), ('custom', 50, .5)):
            with self.subTest(mode=mode):
                with pymupdf.open(self.print_pdf('current', scale=mode, percent=percent)) as doc:
                    image = doc[0].get_image_info()[0]
                    rect = pymupdf.Rect(image['bbox'])
                    self.assertAlmostEqual(rect.width, 360*factor, delta=.1)
                    self.assertAlmostEqual(rect.height, 480*factor, delta=.1)
                    printable = pymupdf.Rect(12*72/25.4, 16*72/25.4,
                                             doc[0].rect.width-20*72/25.4, doc[0].rect.height-24*72/25.4)
                    self.assertAlmostEqual((rect.x0+rect.x1)/2, (printable.x0+printable.x1)/2, delta=.2)
                    self.assertAlmostEqual((rect.y0+rect.y1)/2, (printable.y0+printable.y1)/2, delta=.2)

    def test_mixed_a3_pages_fit_inside_a4_printable_area(self):
        source = self.root/'large.pdf'
        with pymupdf.open() as doc:
            for width, height in ((842, 1191), (1191, 842)):
                doc.new_page(width=width, height=height).draw_rect((0, 0, width, height), fill=(1, 0, 0))
            doc.save(source)
        self.window.open_path(source)
        with pymupdf.open(self.print_pdf('all')) as doc:
            self.assertEqual(doc.page_count, 2)
            for page in doc:
                self.assertAlmostEqual(page.rect.width, 595, delta=1)
                self.assertAlmostEqual(page.rect.height, 842, delta=1)
                rect = pymupdf.Rect(page.get_image_info()[0]['bbox'])
                self.assertGreaterEqual(rect.x0, 12*72/25.4-.2)
                self.assertGreaterEqual(rect.y0, 16*72/25.4-.2)
                self.assertLessEqual(rect.x1, page.rect.width-20*72/25.4+.2)
                self.assertLessEqual(rect.y1, page.rect.height-24*72/25.4+.2)

    def test_invalid_range_and_cancel_never_open_the_printer(self):
        dialog = PrintOptionsDialog(6, 2, [2], self.window)
        dialog.target.setCurrentIndex(dialog.target.findData('range'))
        for value in ('', '7', '4-1', '1,,3'):
            dialog.ranges.setText(value)
            self.assertFalse(dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled())
            dialog.accept()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        dialog.deleteLater()
        with patch.object(PrintOptionsDialog, 'exec', return_value=QDialog.DialogCode.Rejected), \
             patch('xdf.app.QPrintDialog.exec') as native:
            self.window.print_document()
            native.assert_not_called()

    def test_print_choices_apply_without_the_system_dialog(self):
        output = self.root/'direct.pdf'
        configure = PrintOptionsDialog.configure
        applied = {}

        def choose(dialog):
            dialog.target.setCurrentIndex(dialog.target.findData('current'))
            dialog.orientation.setCurrentIndex(dialog.orientation.findData('landscape'))
            dialog.copies.setValue(3)
            dialog.accept()
            return dialog.result()

        def redirect(dialog, printer):
            configure(dialog, printer)
            applied.update(copies=printer.copyCount(), orientation=printer.pageLayout().orientation())
            # Stand in for a real device; the chosen layout must survive.
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(str(output))
            printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
            printer.setPageOrientation(applied['orientation'])

        with patch.object(PrintOptionsDialog, 'exec', choose), \
             patch.object(PrintOptionsDialog, 'configure', redirect), \
             patch('xdf.app.QPrintDialog.exec') as native, \
             patch('PySide6.QtPrintSupport.QPrinterInfo.availablePrinterNames', return_value=['Test printer']):
            self.window.print_document()
            native.assert_not_called()
        self.assertEqual(applied, dict(copies=3, orientation=QPageLayout.Orientation.Landscape))
        with pymupdf.open(output) as doc:
            self.assertGreater(doc[0].rect.width, doc[0].rect.height)

    def test_navigation_grows_to_fit_large_page_numbers(self):
        spin = self.window.page_spin
        spin.blockSignals(True)
        for count in (100, 1000, 10000):
            spin.setMaximum(count)
            spin.setValue(count)
            self.app.processEvents()
            edit = spin.lineEdit()
            self.assertGreaterEqual(edit.width()-4, edit.fontMetrics().horizontalAdvance(str(count)))
        spin.blockSignals(False)

    def test_extract_uses_sidebar_selection_and_unsaved_edits(self):
        self.window.edit(lambda: self.window.document.rotate([2], 90))
        self.window.thumbnails.clearSelection()
        for index in (0, 2, 4):
            self.window.thumbnails.item(index).setSelected(True)
        output = self.root/'chosen-name.pdf'

        def accept(dialog):
            self.assertEqual(dialog._get_groups(), [[0, 2, 4]])
            self.assertTrue(dialog.extract)
            dialog.accept()
            return dialog.result()

        with patch.object(SplitDialog, 'exec', accept), patch.object(self.window, 'output_path', return_value=str(output)):
            self.window.actions['extract'].trigger()
            deadline = time.monotonic()+10
            while self.window.worker and time.monotonic() < deadline:
                QTest.qWait(15)
        self.assertIsNone(self.window.worker)
        with pymupdf.open(output) as doc:
            self.assertEqual(doc.page_count, 3)
            self.assertEqual([page.get_text().strip() for page in doc], ['Page 1', 'Page 3', 'Page 5'])
            self.assertEqual(doc[1].rotation, 90)
        self.assertTrue(self.window.document.dirty)
        self.assertEqual(self.window.document.page_count, 6)


if __name__ == '__main__':
    unittest.main()
