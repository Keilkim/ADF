"""Measure where a PDF should stop being read into memory.

For each PDF, opened as the loader does it, either into one in-memory buffer
or through a private working copy, this reports the time until the first
page is rendered and the peak memory of the process. Every case runs in its
own process so peaks do not carry over. The result decides
PDF_MEMORY_FILE_BYTES and PDF_MEMORY_TOTAL_BYTES in xdf/private_files.py.

    python scripts/bench_pdf_memory.py --folder <scratch> [--sizes 16,32,64,128,256] [--repeat 3]
    python scripts/bench_pdf_memory.py --files a.pdf b.pdf

Generated PDFs hold incompressible images, so their size on disk is the size
that has to be read. Keep them out of the repository.
"""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 * 1024


def memory():
    """(peak working set, peak private bytes, current private bytes) of this process."""
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        info = psutil.Process().memory_info()
        return (getattr(info, 'peak_wset', info.rss), getattr(info, 'peak_pagefile', info.vms),
                getattr(info, 'private', info.vms))
    if os.name != 'nt':
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        return peak, peak, peak
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                    ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                    ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                    ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    process = ctypes.WinDLL('kernel32').GetCurrentProcess
    process.restype = wintypes.HANDLE
    query = ctypes.WinDLL('psapi').GetProcessMemoryInfo
    query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not query(process(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError()
    return counters.PeakWorkingSetSize, counters.PeakPagefileUsage, counters.PagefileUsage


def generate(path, size):
    import pymupdf
    side = 1024  # 3 MiB of random RGB per page: stored, not compressed away
    with pymupdf.open() as doc:
        while True:
            page = doc.new_page(width=595, height=842)
            page.insert_text((40, 60), f'Benchmark page {doc.page_count}', fontsize=24)
            pixels = pymupdf.Pixmap(pymupdf.csRGB, side, side, os.urandom(side * side * 3), False)
            page.insert_image(pymupdf.Rect(40, 100, 555, 615), pixmap=pixels)
            if doc.page_count * side * side * 3 >= size:
                break
        doc.save(path)


def case(path, mode):
    """Child process: open like PdfLoader and render the first page as the viewer does."""
    sys.path.insert(0, str(ROOT))
    import pymupdf
    from xdf.document import PdfDocument
    from xdf.loading import _read_pdf
    from xdf.private_files import WorkingPdf
    _, _, before = memory()
    started = time.perf_counter()
    size = Path(path).stat().st_size
    document = PdfDocument()
    if mode == 'memory':
        document.open_bytes(_read_pdf(path, None, None, size), path)
    else:
        working = WorkingPdf()
        with working.path.open('wb') as target:
            _read_pdf(path, None, None, size, target)
        document.open_working_pdf(working, path)
    opened = time.perf_counter()
    # viewer.page_raster minus the QPixmap, which needs a GUI application.
    document.doc[0].get_pixmap(matrix=pymupdf.Matrix(1.5, 1.5), alpha=False, colorspace=pymupdf.csRGB)
    shown = time.perf_counter()
    peak_set, peak_private, _ = memory()
    document.close()
    print(json.dumps(dict(open=opened - started, first_page=shown - started,
                          peak_working_set=peak_set, peak_private=peak_private, baseline=before)))


def run(path, mode):
    output = subprocess.run([sys.executable, __file__, '--case', mode, str(path)],
                            capture_output=True, text=True, check=True).stdout
    return json.loads(output.strip().splitlines()[-1])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--folder', type=Path, help='where generated PDFs are written')
    parser.add_argument('--sizes', default='16,32,64,128,256', help='MiB, comma separated')
    parser.add_argument('--files', nargs='*', type=Path, default=[], help='existing PDFs instead')
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--case', nargs=2, metavar=('MODE', 'PDF'), help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    if arguments.case:
        case(arguments.case[1], arguments.case[0])
        return
    files = list(arguments.files)
    if not files:
        if arguments.folder is None:
            parser.error('--folder or --files is required')
        arguments.folder.mkdir(parents=True, exist_ok=True)
        for size in (int(value) for value in arguments.sizes.split(',')):
            path = arguments.folder / f'bench-{size}MiB.pdf'
            if not path.is_file() or abs(path.stat().st_size - size * MIB) > 8 * MIB:
                generate(path, size * MIB)
            files.append(path)
    print('size MiB | mode    | open s | first page s | peak private MiB | over baseline | peak working set MiB')
    for path in files:
        for mode in ('memory', 'working'):
            # Run once to warm the file cache, as a recently saved file is.
            run(path, mode)
            results = [run(path, mode) for _ in range(arguments.repeat)]
            middle = {key: statistics.median(result[key] for result in results) for key in results[0]}
            print(f'{path.stat().st_size / MIB:8.0f} | {mode:7} | {middle["open"]:6.3f} | {middle["first_page"]:12.3f} | '
                  f'{middle["peak_private"] / MIB:16.0f} | {(middle["peak_private"] - middle["baseline"]) / MIB:+13.0f} | '
                  f'{middle["peak_working_set"] / MIB:20.0f}', flush=True)


if __name__ == '__main__':
    main()
