"""Startup cost: workers skip the editor's imports, the viewer skips numpy."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FLAGS = ('--load-worker', '--markdown-worker', '--hwpx-worker', '--compare-worker')


def run_python(code, *arguments):
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen')
    process = subprocess.run([sys.executable, '-c', code, *arguments], cwd=ROOT, env=env, capture_output=True,
                             text=True, encoding='utf-8', timeout=120,
                             creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if process.returncode != 0:
        raise AssertionError(process.stderr)
    return json.loads(process.stdout.strip().splitlines()[-1])


# Runs main.py as a script, then reports which heavy modules it imported.
WORKER_PROBE = r'''
import json, runpy, sys
sys.argv = ['main.py', sys.argv[1], sys.argv[2]]
code = None
try:
    runpy.run_path('main.py', run_name='__main__')
except SystemExit as exit:
    code = exit.code
except BaseException as error:
    code = type(error).__name__
print(json.dumps(dict(code=code, modules=[m for m in ('adf.app', 'adf.viewer', 'PySide6.QtWidgets')
                                              if m in sys.modules])))
'''


class StartupTests(unittest.TestCase):
    def test_viewer_and_app_do_not_import_numpy_or_http(self):
        for module in ('adf.viewer', 'adf.app'):
            with self.subTest(module=module):
                loaded = run_python(f'import json, sys, {module}; '
                                    'print(json.dumps([m for m in ("numpy", "http.client") if m in sys.modules]))')
                self.assertEqual(loaded, [])

    def test_workers_do_not_import_the_editor(self):
        with tempfile.TemporaryDirectory(prefix='adf-startup-test-') as folder:
            missing = str(Path(folder)/'missing'/'task.json')
            for flag in FLAGS:
                with self.subTest(flag=flag):
                    result = run_python(WORKER_PROBE, flag, missing)
                    self.assertNotEqual(result['code'], 0)
                    self.assertEqual(result['modules'], [])

    def test_worker_entry_matches_only_an_exact_flag_and_path(self):
        sys.path.insert(0, str(ROOT))
        try:
            import main
        finally:
            sys.path.remove(str(ROOT))
        from adf.comparison import comparison_worker
        from adf.loading import loading_worker
        self.assertEqual(main.worker_entry(['--compare-worker', 'a.json']), (comparison_worker, 'a.json'))
        self.assertEqual(main.worker_entry(['--load-worker', 'b.json']), (loading_worker, 'b.json'))
        for arguments in (['--worker', 'a.json'], ['--load-worker'], ['--load-worker', 'a', 'b'],
                          ['file.pdf', '--load-worker'], [], ['--background']):
            self.assertIsNone(main.worker_entry(arguments), arguments)

    def test_converter_names_load_on_first_use(self):
        loaded = run_python(
            'import json, sys\n'
            'import adf.pdf2hwpx as package\n'
            'before = "adf.pdf2hwpx.ai" in sys.modules\n'
            'from adf.pdf2hwpx import ConversionError, DEFAULT_MODEL, convert_document\n'
            'names = all(hasattr(package, name) for name in package.__all__)\n'
            'try:\n'
            '    package.missing_name\n'
            '    missing = False\n'
            'except AttributeError:\n'
            '    missing = True\n'
            'print(json.dumps([before, names, missing, set(package.__all__) <= set(dir(package))]))')
        self.assertEqual(loaded, [False, True, True, True])


if __name__ == '__main__':
    unittest.main()
