"""PyInstaller entry point: import app.main as a package so relative imports work."""
from __future__ import annotations

import sys

from app.main import main

if __name__ == "__main__":
    sys.exit(main())
