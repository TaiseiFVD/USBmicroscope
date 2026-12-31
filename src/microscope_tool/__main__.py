"""Module entry point for `python3 -m microscope_tool`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
