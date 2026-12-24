"""Desktop application entry point with a friendly PySide6 import guard."""
from __future__ import annotations

import sys
import traceback

PYSIDE_MISSING_MESSAGE = (
    "PerfCattle desktop requires PySide6. "
    "Install it with: pip install PySide6-Essentials"
)


def main(argv=None):
    """Run the desktop application and return a process exit code."""
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        print(PYSIDE_MISSING_MESSAGE, file=sys.stderr)
        return 2

    try:
        from logzero import logger

        from perfcattle.application.service import PerfCattleService
        from perfcattle.desktop.main_window import MainWindow
        from perfcattle.desktop.service import DesktopService

        args = list(sys.argv if argv is None else argv)
        app = QApplication.instance() or QApplication(args)
        app.setApplicationName("PerfCattle")
        app.setOrganizationName("PerfCattle")
        core = PerfCattleService()
        service = DesktopService(core)
        window = MainWindow(service)
        window.show()
        try:
            return int(app.exec())
        finally:
            try:
                service.close()
            except Exception:
                logger.exception("failed to close desktop service")
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
