"""Punto de entrada CLI para `python3 -m fase2_analizador`."""

import sys
from .analyzer import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
