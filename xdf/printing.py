"""Page selection and physical print sizing, independent of printer drivers."""

from PySide6.QtCore import QRectF

from .document import parse_ranges


def print_pages(mode, page_count, current, selected=(), ranges=''):
    if mode == 'all':
        pages = list(range(page_count))
    elif mode == 'current':
        pages = [current]
    elif mode == 'selected':
        pages = sorted(set(selected))
    elif mode == 'range':
        pages = list(dict.fromkeys(page for group in parse_ranges(ranges, page_count) for page in group))
    else:
        raise ValueError('인쇄할 페이지를 선택해 주세요.')
    if not pages or any(page < 0 or page >= page_count for page in pages):
        raise ValueError('인쇄할 페이지를 확인해 주세요.')
    return pages


def print_rect(page_size, printable, resolution, mode='fit', percent=100):
    """Center a page in painter coordinates, preserving its physical aspect ratio."""
    width = page_size.width() * resolution / 72
    height = page_size.height() * resolution / 72
    fit = min(printable.width() / width, printable.height() / height)
    if mode == 'fit':
        factor = fit
    elif mode == 'shrink':
        factor = min(1, fit)
    elif mode == 'actual':
        factor = 1
    elif mode == 'custom' and percent > 0:
        factor = percent / 100
    else:
        raise ValueError('인쇄 배율을 확인해 주세요.')
    width, height = width * factor, height * factor
    return QRectF(printable.center().x() - width / 2, printable.center().y() - height / 2, width, height)


# Pages per sheet offered in the print dialog, with the grids each may use.
# A grid is (columns, rows); the one that prints the pages largest wins.
SHEET_GRIDS = {
    1: ((1, 1),),
    2: ((2, 1), (1, 2)),
    3: ((3, 1), (1, 3)),
    4: ((2, 2),),
    6: ((3, 2), (2, 3)),
    9: ((3, 3),),
}


def sheet_grid(count, sheet_width, sheet_height, page_width, page_height):
    """Pick the (columns, rows) grid that prints `count` pages largest on a sheet."""
    if count not in SHEET_GRIDS:
        raise ValueError('한 장에 인쇄할 쪽수를 확인해 주세요.')

    def scale(grid):
        columns, rows = grid
        return min(sheet_width / columns / page_width, sheet_height / rows / page_height)

    # max() keeps the first grid on ties, so wide layouts win for square pages.
    return max(SHEET_GRIDS[count], key=scale), max(scale(grid) for grid in SHEET_GRIDS[count])


def sheet_landscape(count, paper_width, paper_height, page_width, page_height):
    """Choose the automatic sheet orientation that prints the pages largest."""
    # Qt's landscape swaps the paper exactly as its size is given, so a paper
    # that is already wide (Ledger) turns tall in landscape.
    _, portrait = sheet_grid(count, paper_width, paper_height, page_width, page_height)
    _, landscape = sheet_grid(count, paper_height, paper_width, page_width, page_height)
    return landscape > portrait


def sheet_cells(printable, columns, rows, gap=0):
    """Split the printable area into reading-order cells separated by `gap`."""
    width = (printable.width() - gap * (columns - 1)) / columns
    height = (printable.height() - gap * (rows - 1)) / rows
    return [QRectF(printable.x() + column * (width + gap), printable.y() + row * (height + gap), width, height)
            for row in range(rows) for column in range(columns)]


def sheets(pages, count):
    """Group pages in print order, `count` to a sheet."""
    return [pages[start:start + count] for start in range(0, len(pages), count)]


def sheet_order(groups, reverse=False, duplex=False):
    """Sides in the order they are sent to the printer.

    Reversed output starts from the last paper, for printers that stack pages
    face up. Two-sided printing keeps each paper's front before its back, so a
    lone last front gets an empty back (an empty list prints a blank side)."""
    if not reverse:
        return list(groups)
    if not duplex:
        return list(reversed(groups))
    papers = [list(groups[start:start + 2]) for start in range(0, len(groups), 2)]
    if papers and len(papers[-1]) == 1:
        papers[-1].append([])
    return [side for paper in reversed(papers) for side in paper]
