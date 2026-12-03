import sys

# Worker processes import only their own module. Loading adf.app (Qt widgets,
# the viewer and every dialog) costs about half a second per worker start.
WORKER_FLAGS = ('--load-worker', '--markdown-worker', '--hwpx-worker', '--compare-worker', '--search-worker')


def worker_entry(arguments):
    """The (function, path) for an exact `[flag, path]` worker call, or None."""
    if len(arguments) != 2 or arguments[0] not in WORKER_FLAGS:
        return None
    flag, path = arguments
    # Each import is written literally so PyInstaller still finds the module.
    if flag == '--load-worker':
        from adf.loading import loading_worker as function
    elif flag == '--markdown-worker':
        from adf.markdown_export import markdown_worker as function
    elif flag == '--hwpx-worker':
        from adf.hwpx_export import hwpx_worker as function
    elif flag == '--search-worker':
        from adf.search_worker import search_worker as function
    else:
        from adf.comparison import comparison_worker as function
    return function, path


if __name__ == '__main__':
    # The background agent skips the editor's imports and stays small.
    if sys.argv[1:] == ['--background']:
        from adf.agent import main
        raise SystemExit(main())
    worker = worker_entry(sys.argv[1:])
    if worker is not None:
        function, path = worker
        raise SystemExit(function(path))
    # A PDF opened while XDF runs goes to that XDF, as a tab (or a window).
    # This runs before adf.app loads, so a forwarded start stays quick.
    from adf.single_instance import startup
    if startup(sys.argv[1:]):
        raise SystemExit(0)
    from adf.app import main
    raise SystemExit(main())
