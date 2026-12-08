"""Module entry point for ``python -m archive_of_our_inbox``."""

import sys

from archive_of_our_inbox.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
