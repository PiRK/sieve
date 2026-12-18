"""The assistant that creates or restores a wallet."""

from __future__ import annotations

import random
import time
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..database import StoreError
from ..keys import DEFAULT_ACCOUNT_PATH, InvalidSeedPhrase, Seed, parse_path
from ..params import Network
from ..wallet import Wallet
from .dialogs import BirthdayPicker, WordGrid
from .theme import logo
from .widgets import button, label, mono_font, password_field, row

FILE_FILTER = "Sieve wallets (*.sieve);;All files (*)"


class _Step(QWidget):
    def __init__(self, title: str, text: str = ""):
        super().__init__()
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(0, 0, 0, 0)
        self.layout_.setSpacing(12)
        self.layout_.addWidget(label(title, "title"))
        if text:
            self.layout_.addWidget(label(text, wrap=True))


class Welcome(QDialog):
    """When it is accepted, path is the wallet to open."""

    def __init__(
        self, parent: QWidget | None, path: Path, network: Network, can_open: bool
    ):
        super().__init__(parent)
        self.path = path
        self._network = network
        self._seed: Seed | None = None
        self._is_new = True
        self.setWindowTitle("Sieve")
        self.setMinimumSize(620, 520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 24)
        layout.setSpacing(16)
        self._steps = QStackedWidget()
        layout.addWidget(self._steps, 1)
        self.error = label(name="error", wrap=True)
        layout.addWidget(self.error)
        self.back = button("Back", self._go_back)
        self.next = button("Next", self._go_next, primary=True)
        self.next.setDefault(True)
        layout.addLayout(row(self.back, None, self.next))

        self._make_start(can_open)
        self._make_phrase()
        self._make_check()
        self._make_restore()
        self._make_password()
        self._show(self.start)

    # Steps

    def _make_start(self, can_open: bool) -> None:
        self.start = _Step("")
        layout = self.start.layout_
        picture = QLabel()
        picture.setPixmap(logo().pixmap(96, 96))
        layout.addStretch()
        layout.addWidget(picture, 0, Qt.AlignmentFlag.AlignCenter)
        title = label("Welcome to Sieve", "title")
        text = label(
            "A wallet for eCash that finds your payments by itself in the block chain, "
            "without telling any server which addresses are yours.",
            "muted",
            wrap=True,
        )
        for line in (title, text):
            line.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(line)
        layout.addSpacing(16)
        self.create_button = button("Create a new wallet", self._create, primary=True)
        self.restore_button = button("Restore from a seed phrase", self._restore)
        self.open_button = button("Open a wallet file…", self._open)
        self.open_button.setVisible(can_open)
        for widget in (self.create_button, self.restore_button, self.open_button):
            widget.setMinimumWidth(300)
            layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignCenter)
        layout.addStretch()
        self._steps.addWidget(self.start)

    def _make_phrase(self) -> None:
        self.phrase = _Step(
            "Your seed phrase",
            "Write these words on paper, in this order. They are the only way to get "
            "your money back if you lose this computer or the password.",
        )
        self._words = QVBoxLayout()
        self.phrase.layout_.addLayout(self._words)
        self.phrase.layout_.addWidget(
            label(
                "Anyone who has these words can take all your money. Never give them "
                "to anyone.",
                "warning",
                wrap=True,
            )
        )
        self.phrase.layout_.addStretch()
        self._steps.addWidget(self.phrase)

    def _make_check(self) -> None:
        self.check = _Step(
            "Check your backup", "To make sure that it is right, write these words:"
        )
        self.answers: list[tuple[int, QLabel, QLineEdit]] = []
        for _ in range(3):
            name, field = label(name="muted"), QLineEdit()
            self.answers.append((0, name, field))
            self.check.layout_.addWidget(name)
            self.check.layout_.addWidget(field)
        self.check.layout_.addStretch()
        self._steps.addWidget(self.check)

    def _make_restore(self) -> None:
        self.restore = _Step(
            "Restore a wallet",
            "Write the seed phrase of the wallet. Those of other programs work too, if "
            "they follow the BIP39 standard.",
        )
        layout = self.restore.layout_
        self.phrase_text = QPlainTextEdit()
        self.phrase_text.setPlaceholderText("12 to 24 words, separated by spaces")
        self.phrase_text.setFixedHeight(80)
        self.phrase_text.setTabChangesFocus(True)
        self.phrase_text.setFont(mono_font())
        layout.addWidget(self.phrase_text)
        layout.addWidget(label("When was this wallet first used?", "muted"))
        self.birthday = BirthdayPicker(self._network)
        layout.addWidget(self.birthday)
        self.advanced = QCheckBox("The wallet has a passphrase, or another path")
        layout.addWidget(self.advanced)
        self.passphrase = QLineEdit()
        self.passphrase.setPlaceholderText("BIP39 passphrase (optional)")
        self.account_path = QLineEdit(DEFAULT_ACCOUNT_PATH)
        self.account_path.setToolTip("The derivation path of the account")
        for widget in (self.passphrase, self.account_path):
            widget.hide()
            self.advanced.toggled.connect(widget.setVisible)
            layout.addWidget(widget)
        layout.addStretch()
        self._steps.addWidget(self.restore)

    def _make_password(self) -> None:
        self.password = _Step(
            "Choose a password",
            "It is asked for each payment. It protects the seed phrase in the file of "
            "the wallet, but not the addresses and the transactions.",
        )
        self.password_1 = password_field()
        self.password_2 = password_field("Repeat the password")
        self._file = label(name="muted", wrap=True)
        layout = self.password.layout_
        layout.addWidget(self.password_1)
        layout.addWidget(self.password_2)
        layout.addSpacing(12)
        layout.addWidget(self._file)
        layout.addLayout(row(button("Change the file…", self._choose_file), None))
        layout.addStretch()
        self._steps.addWidget(self.password)

    # Navigation

    def _show(self, step: _Step) -> None:
        self.error.clear()
        self._steps.setCurrentWidget(step)
        is_start = step is self.start
        self.back.setVisible(not is_start)
        self.next.setVisible(not is_start)
        self.next.setText(
            "Next"
            if step is not self.password
            else ("Create the wallet" if self._is_new else "Restore the wallet")
        )
        focus = {
            self.check: self.answers[0][2],
            self.restore: self.phrase_text,
            self.password: self.password_1,
        }.get(step)
        if focus:
            focus.setFocus()

    def _create(self) -> None:
        self._is_new = True
        self._seed = Seed.generate()
        while item := self._words.takeAt(0):
            if widget := item.widget():
                widget.deleteLater()
        self._words.addWidget(WordGrid(self._seed.phrase))
        self._show(self.phrase)

    def _restore(self) -> None:
        self._is_new = False
        self._show(self.restore)

    def _open(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open a wallet", str(self.path.parent), FILE_FILTER
        )
        if path:
            self.path = Path(path)
            self.accept()

    def _choose_file(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "File of the wallet",
            str(self.path),
            FILE_FILTER,
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if path:
            self.path = Path(path)
            if not self.path.suffix:
                self.path = self.path.with_suffix(".sieve")
            self._show_file()

    def _show_file(self) -> None:
        self._file.setText(f"The wallet will be saved in {self.path}")

    def _go_back(self) -> None:
        step = self._steps.currentWidget()
        if step is self.check:
            self._show(self.phrase)
        elif step is self.password:
            self._show(self.phrase if self._is_new else self.restore)
        else:
            self._show(self.start)

    def _go_next(self) -> None:
        step = self._steps.currentWidget()
        try:
            if step is self.phrase:
                self._ask_words()
                self._show(self.check)
            elif step is self.check:
                self._check_words()
                self._ask_password()
            elif step is self.restore:
                self._read_phrase()
                self._ask_password()
            else:
                self._finish()
        except (InvalidSeedPhrase, StoreError, ValueError, OSError) as e:
            text = str(e)
            self.error.setText(text[:1].upper() + text[1:])

    def _ask_words(self) -> None:
        assert self._seed is not None
        count = len(self._seed.phrase.split())
        numbers = sorted(random.sample(range(count), len(self.answers)))
        for i, (number, (_, name, field)) in enumerate(
            zip(numbers, self.answers, strict=True)
        ):
            self.answers[i] = (number, name, field)
            name.setText(f"Word number {number + 1}")
            field.clear()

    def _check_words(self) -> None:
        assert self._seed is not None
        words = self._seed.phrase.split()
        for number, _, field in self.answers:
            if field.text().strip().lower() != words[number]:
                field.setFocus()
                raise ValueError(f"word number {number + 1} is not right")

    def _read_phrase(self) -> None:
        passphrase = path = ""
        if self.advanced.isChecked():
            passphrase, path = self.passphrase.text(), self.account_path.text().strip()
            parse_path(path)
        self._seed = Seed.from_phrase(self.phrase_text.toPlainText(), passphrase)
        # To not ask for the password if this is missing
        self.birthday.birthday()

    def _ask_password(self) -> None:
        # Never replace an existing wallet
        original, number = self.path, 2
        while self.path.exists():
            self.path = original.with_stem(f"{original.stem}-{number}")
            number += 1
        self._show_file()
        self._show(self.password)

    def _finish(self) -> None:
        assert self._seed is not None
        if not self.password_1.text():
            raise ValueError("the password can't be empty")
        if self.password_1.text() != self.password_2.text():
            raise ValueError("the passwords are different")
        path = DEFAULT_ACCOUNT_PATH
        birthday_time: int | None = int(time.time())
        birthday_height = None
        if not self._is_new:
            birthday_time, birthday_height = self.birthday.birthday()
            if self.advanced.isChecked():
                path = self.account_path.text().strip()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        Wallet.create(
            self.path,
            self._network,
            self._seed,
            self.password_1.text(),
            account_path=path,
            birthday_time=birthday_time,
            birthday_height=birthday_height,
        ).close()
        self.accept()
