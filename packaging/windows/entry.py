"""PyInstaller entry script for the PerfCattle Windows desktop application."""
from __future__ import annotations

from perfcattle.desktop.app import main


if __name__ == "__main__":
    raise SystemExit(main())
