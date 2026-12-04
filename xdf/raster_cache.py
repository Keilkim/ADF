"""Reusable pixmaps share a budget across the application's viewers."""
from collections import OrderedDict
from itertools import count
from weakref import WeakSet


PAGE_CACHE_BYTES = 96 * 1024 * 1024
# A view raises its own limit to the pages it plans to show at once;
# the byte budgets still bound memory.
PAGE_CACHE_ENTRIES = 18
THUMB_CACHE_BYTES = 24 * 1024 * 1024
RASTER_CACHE_BYTES = PAGE_CACHE_BYTES + THUMB_CACHE_BYTES


def pixmap_bytes(pixmap):
    return pixmap.width() * pixmap.height() * max(1, pixmap.depth() // 8)


class RasterCache:
    """Keep recently used artwork. The widgets own the images on screen."""

    _caches = WeakSet()
    _clock = count()

    def __init__(self, entries, byte_limit):
        self.entries = OrderedDict()
        self.byte_count = 0
        self.entry_limit = entries
        self.byte_limit = byte_limit
        self._caches.add(self)

    def __len__(self):
        return len(self.entries)

    def __iter__(self):
        return iter(self.entries)

    def get(self, key):
        entry = self.entries.pop(key, None)
        if entry is None:
            return None
        value, size, _ = entry
        self.entries[key] = value, size, next(self._clock)
        return value

    def put(self, key, value, size):
        self.discard(key)
        if size > self.byte_limit:
            return
        self.entries[key] = value, size, next(self._clock)
        self.byte_count += size
        while len(self) > self.entry_limit or self.byte_count > self.byte_limit:
            self.evict_oldest()
        caches = tuple(cache for cache in self._caches if len(cache))
        excess = sum(cache.byte_count for cache in caches) - RASTER_CACHE_BYTES
        while excess > 0:
            oldest = min((cache for cache in caches if len(cache)),
                         key=lambda cache: next(iter(cache.entries.values()))[2])
            excess -= oldest.evict_oldest()

    def discard(self, key):
        entry = self.entries.pop(key, None)
        if entry is not None:
            self.byte_count -= entry[1]

    def evict_oldest(self):
        _, (_, size, _) = self.entries.popitem(last=False)
        self.byte_count -= size
        return size

    def clear(self):
        self.entries.clear()
        self.byte_count = 0


def visible_rows(view, rect):
    """Find the rows intersecting a rectangle in a left-to-right icon list."""
    first, end = 0, view.count()
    while first < end:
        middle = (first + end) // 2
        cell = view.visualItemRect(view.item(middle))
        if cell.isValid() and cell.bottom() < rect.top():
            first = middle + 1
        else:
            end = middle
    for row in range(first, view.count()):
        cell = view.visualItemRect(view.item(row))
        if not cell.isValid() or cell.top() > rect.bottom():
            break
        if cell.intersects(rect):
            yield row
