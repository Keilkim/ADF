"""The comparison picks its files from open tabs and recent documents."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pymupdf
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QWidget

from xdf.compare_widgets import RECENT_CHOICES, CompareDialog, compare_candidates
from xdf.recent_widgets import remember_recent


class FakeDocument:
    def __init__(self, path):
        self.path, self.page_count = path, 1 if path else 0


class FakeTab(QWidget):
    def __init__(self, path, settings, manager=None):
        super().__init__()
        self.document, self.settings, self.manager = FakeDocument(path), settings, manager


class FakeManager:
    def __init__(self):
        self.tabs = []

    def all_tabs(self):
        return self.tabs


class CompareChoiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='xdf-compare-choices-')
        self.root = Path(self.temp.name).resolve()
        self.settings = QSettings(str(self.root/'settings.ini'), QSettings.Format.IniFormat)
        self.files = {}
        for name in ['open-a', 'open-b', 'detached'] + [f'recent{n:02}' for n in range(14)]:
            path = self.root/f'{name}.pdf'
            with pymupdf.open() as doc:
                doc.new_page()
                doc.save(path)
            self.files[name] = str(path)
        (self.root/'same').mkdir()
        twin = self.root/'same'/'open-a.pdf'
        twin.write_bytes(Path(self.files['open-a']).read_bytes())
        self.files['twin'] = str(twin)
        for n in reversed(range(14)):
            remember_recent(self.settings, self.files[f'recent{n:02}'])
        remember_recent(self.settings, self.files['open-b'])  # Recent and open: listed once.
        remember_recent(self.settings, str(self.root/'gone.pdf'))  # Missing files are left out.
        self.manager = FakeManager()
        self.manager.tabs = [FakeTab(self.files[name], self.settings, self.manager)
                             for name in ('open-a', 'open-b', 'detached')] + [FakeTab(None, self.settings, self.manager)]
        self.window = self.manager.tabs[0]
        self.dialog = CompareDialog(self.window, self.files['open-a'])

    def tearDown(self):
        self.dialog.reject()
        self.dialog.deleteLater()
        for tab in self.manager.tabs:
            tab.deleteLater()
        self.app.processEvents()
        self.settings.sync()
        del self.settings
        self.temp.cleanup()

    def listed(self, side):
        chooser = self.dialog.paths[side]
        return [chooser.itemData(i) for i in range(chooser.count())]

    def test_open_tabs_then_ten_recent_files(self):
        candidates = compare_candidates(self.window)
        opened = [self.files[name] for name in ('open-a', 'open-b', 'detached')]
        self.assertEqual([path for path, is_open in candidates if is_open], opened)
        recent = [path for path, is_open in candidates if not is_open]
        self.assertEqual(recent, [self.files[f'recent{n:02}'] for n in range(RECENT_CHOICES)])
        self.assertEqual(self.dialog.paths[0].text(), self.files['open-a'])
        self.assertEqual(self.dialog.paths[1].text(), '')
        self.assertEqual(self.dialog.paths[1].placeholderText(), '비교할 PDF 파일을 선택하세요')
        self.assertIn('열린 탭', self.dialog.paths[0].currentText())
        self.assertEqual([button.text() for button in self.dialog.browse], ['파일 찾기', '파일 찾기'])

    def test_a_chosen_file_leaves_the_other_list(self):
        self.assertNotIn(self.files['open-a'], self.listed(1))
        self.assertIn(self.files['open-a'], self.listed(0))
        right = self.dialog.paths[1]
        right.setCurrentIndex(right.findData(self.files['detached']))
        self.assertEqual(right.text(), self.files['detached'])
        self.assertNotIn(self.files['detached'], self.listed(0))
        self.assertNotIn(self.files['open-a'], self.listed(1))
        self.assertTrue(self.dialog.start.isEnabled())
        # Picking another file on the left gives the old one back to the right.
        left = self.dialog.paths[0]
        left.setCurrentIndex(left.findData(self.files['recent03']))
        self.assertIn(self.files['open-a'], self.listed(1))
        self.assertNotIn(self.files['recent03'], self.listed(1))
        self.assertEqual(right.text(), self.files['detached'])

    def test_swap_exchanges_the_two_versions(self):
        self.dialog.paths[1].setText(self.files['recent01'])
        self.dialog.swap.click()
        self.assertEqual(self.dialog.paths[0].text(), self.files['recent01'])
        self.assertEqual(self.dialog.paths[1].text(), self.files['open-a'])
        self.assertNotIn(self.files['open-a'], self.listed(0))
        self.assertNotIn(self.files['recent01'], self.listed(1))
        self.assertTrue(self.dialog.start.isEnabled())

    def test_find_file_adds_a_file_from_disk_and_names_same_files_apart(self):
        with patch('xdf.compare_widgets.QFileDialog.getOpenFileName', return_value=(self.files['twin'], '')):
            self.dialog.browse[1].click()
        self.assertEqual(self.dialog.paths[1].text(), self.files['twin'])
        # With open-a free again, both open-a.pdf files share the right list.
        left = self.dialog.paths[0]
        left.setCurrentIndex(left.findData(self.files['recent03']))
        texts = [self.dialog.paths[1].itemText(i) for i in range(self.dialog.paths[1].count())]
        named = [text for text in texts if text.startswith('open-a.pdf')]
        self.assertEqual(len(named), 2, texts)
        self.assertTrue(all('—' in text for text in named), named)
        left.setCurrentIndex(left.findData(self.files['open-a']))
        with patch('xdf.compare_widgets.QFileDialog.getOpenFileName', return_value=('', '')):
            self.dialog.browse[0].click()
        self.assertEqual(self.dialog.paths[0].text(), self.files['open-a'])
        # Finding the file already on the other side swaps instead of doubling it.
        with patch('xdf.compare_widgets.QFileDialog.getOpenFileName', return_value=(self.files['open-a'], '')):
            self.dialog.browse[1].click()
        self.assertEqual(self.dialog.paths[0].text(), self.files['twin'])
        self.assertEqual(self.dialog.paths[1].text(), self.files['open-a'])

    def test_recent_files_are_checked_only_until_ten_are_found(self):
        checked = []
        real = os.path.isfile
        with patch('xdf.compare_widgets.os.path.isfile', side_effect=lambda p: checked.append(p) or real(p)):
            compare_candidates(self.window)
        self.assertEqual(len(checked), RECENT_CHOICES + 1)  # The missing gone.pdf, then ten.


if __name__ == '__main__':
    unittest.main()
