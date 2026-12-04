import sys

# Worker processes import only their own module. Loading xdf.app (Qt widgets,
# the viewer and every dialog) costs about half a second per worker start.
WORKER_FLAGS = ('--load-worker', '--markdown-worker', '--hwpx-worker', '--compare-worker', '--search-worker')


def worker_entry(arguments):
    """The (function, path) for an exact `[flag, path]` worker call, or None."""
    if len(arguments) != 2 or arguments[0] not in WORKER_FLAGS:
        return None
    flag, path = arguments
    # Each import is written literally so PyInstaller still finds the module.
    if flag == '--load-worker':
        from xdf.loading import loading_worker as function
    elif flag == '--markdown-worker':
        from xdf.markdown_export import markdown_worker as function
    elif flag == '--hwpx-worker':
        from xdf.hwpx_export import hwpx_worker as function
    elif flag == '--search-worker':
        from xdf.search_worker import search_worker as function
    else:
        from xdf.comparison import comparison_worker as function
    return function, path


if __name__ == '__main__':
    # The background agent skips the editor's imports and stays small.
    if sys.argv[1:] == ['--background']:
        from xdf.agent import main
        raise SystemExit(main())
    worker = worker_entry(sys.argv[1:])
    if worker is not None:
        function, path = worker
        raise SystemExit(function(path))
    # A PDF opened while XDF runs goes to that XDF, as a tab (or a window).
    # This runs before xdf.app loads, so a forwarded start stays quick.
    from xdf.single_instance import startup
    if startup(sys.argv[1:]):
        raise SystemExit(0)
    from xdf.app import main
    raise SystemExit(main())
