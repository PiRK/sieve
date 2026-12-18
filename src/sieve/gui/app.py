"""Startup of the graphical interface."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import traceback
from pathlib import Path
from types import TracebackType

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from ..database import StoreError
from ..params import NETWORKS, Network
from ..paths import default_data_dir
from ..wallet import Wallet
from .main_window import MainWindow, nodes_key
from .theme import Theme, apply_theme, logo
from .welcome import FILE_FILTER, Welcome


class Application:
    """Shows one wallet at a time."""

    def __init__(
        self,
        app: QApplication,
        data_dir: Path,
        network: Network,
        nodes: list[str] | None = None,
    ):
        self._app = app
        self._data_dir = data_dir
        self._network = network
        # Those of the command line. They are not saved
        self._given_nodes = nodes
        # Each time that we read a row of the database, the network thread can take the
        # interpreter for that long. The default of 5 ms makes the interface freeze.
        sys.setswitchinterval(0.0002)
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.settings = QSettings(str(data_dir / "gui.ini"), QSettings.Format.IniFormat)
        self.window: MainWindow | None = None
        self.apply_theme()
        app.styleHints().colorSchemeChanged.connect(lambda _: self.apply_theme())

    @property
    def default_path(self) -> Path:
        return self._data_dir / "wallet.sieve"

    def apply_theme(self) -> None:
        try:
            theme = Theme(self.settings.value("theme", "system"))
        except ValueError:
            theme = Theme.SYSTEM
        apply_theme(self._app, theme)
        if self.window:
            self.window.update_theme()

    def start(self, path: Path | None) -> bool:
        """Open this wallet or the last one, or create one. False if cancelled."""
        if path is None:
            path = Path(str(self.settings.value("wallet", self.default_path)))
            if not path.exists():
                path = self.default_path
        if path.exists():
            return self.open(path) or self.new(path)
        return self.new(path)

    def open(self, path: Path) -> bool:
        try:
            wallet = Wallet.open(path)
            nodes = str(self.settings.value(nodes_key(wallet), "")).split()
            wallet.close()
            window = MainWindow(
                path,
                self._data_dir,
                self.settings,
                nodes if self._given_nodes is None else self._given_nodes,
                lambda: self.new(self.default_path),
                self.choose,
            )
        except (StoreError, ValueError, OSError) as e:
            QMessageBox.critical(self.window, "Sieve", f"Can't open the wallet: {e}")
            return False
        if self.window:
            self.window.close()
            self.window.deleteLater()
        self.window = window
        self.settings.setValue("wallet", str(path.absolute()))
        window.show()
        window.backend.start()
        return True

    def new(self, path: Path) -> bool:
        dialog = Welcome(self.window, path, self._network, can_open=not self.window)
        return bool(dialog.exec()) and self.open(dialog.path)

    def choose(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self.window, "Open a wallet", str(self._data_dir), FILE_FILTER
        )
        if path:
            self.open(Path(path))


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="sieve-gui", description="A compact block filter wallet for eCash"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-w", "--wallet", type=Path, help="the wallet file")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    parser.add_argument(
        "--network",
        choices=NETWORKS,
        default="mainnet",
        help="the network of the wallets that are created",
    )
    parser.add_argument(
        "--peer",
        action="append",
        metavar="HOST[:PORT]",
        help="connect only to this node. Can be used several times",
    )
    args, qt_args = parser.parse_known_args(argv[1:])
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )
    app = QApplication([argv[0], *qt_args])
    app.setApplicationName("Sieve")
    app.setDesktopFileName("sieve")
    app.setStyle("Fusion")
    app.setWindowIcon(logo())
    sys.excepthook = _show_exception
    # So that Ctrl+C works in a terminal
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    application = Application(app, args.data_dir, NETWORKS[args.network], args.peer)
    return app.exec() if application.start(args.wallet) else 0


def _show_exception(
    type_: type[BaseException], value: BaseException, trace: TracebackType | None
) -> None:
    traceback.print_exception(type_, value, trace)
    QMessageBox.critical(
        None, "Sieve", f"This should not happen, please report it:\n\n{value!r}"
    )
