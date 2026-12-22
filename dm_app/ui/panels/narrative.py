"""Narrative and action entry."""

from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPushButton, QTextBrowser, QVBoxLayout, QWidget


class HistoryLineEdit(QLineEdit):
    def __init__(self):
        super().__init__()
        self._history: list[str] = []
        self._index = 0
        self._draft = ""

    def set_history(self, history: list[str]) -> None:
        self._history = history.copy()
        self._index = len(self._history)
        self._draft = ""

    def keyPressEvent(self, event):
        if event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if event.key() == Qt.Key.Key_Up:
                if self._history:
                    if self._index == len(self._history):
                        self._draft = self.text()
                    self._index = max(0, self._index - 1)
                    self.setText(self._history[self._index])
                event.accept()
                return
            if event.key() == Qt.Key.Key_Down:
                if self._index < len(self._history):
                    self._index += 1
                    self.setText(self._draft if self._index == len(self._history) else self._history[self._index])
                event.accept()
                return
        super().keyPressEvent(event)


class NarrativePanel(QWidget):
    submitted = Signal(str)

    def __init__(self):
        super().__init__()
        self.history = QTextBrowser()
        self.history.setOpenExternalLinks(False)
        self.entry = HistoryLineEdit()
        self.entry.setPlaceholderText("Enter an action or !help")
        self.entry.setToolTip("Use Up and Down to recall submitted messages.")
        self.send = QPushButton("Send")
        self.entry.returnPressed.connect(self._submit)
        self.send.clicked.connect(self._submit)
        controls = QHBoxLayout()
        controls.addWidget(self.entry)
        controls.addWidget(self.send)
        layout = QVBoxLayout(self)
        layout.addWidget(self.history)
        layout.addLayout(controls)

    def _submit(self):
        text = self.entry.text().strip()
        if text:
            self.entry.clear()
            self.submitted.emit(text)

    def render(self, history, *, streaming=""):
        labels = {
            "user": "Player", "assistant": "Dungeon Master", "event": "Roll",
            "notice": "Notice", "partial": "Dungeon Master (incomplete)",
        }
        sections = [
            f"**{labels[turn['role']]}**\n\n{escape(turn['content'], quote=False).replace('&gt;', '>')}"
            for turn in history
        ]
        if streaming:
            sections.append(f"**Dungeon Master**\n\n{escape(streaming, quote=False).replace('&gt;', '>')}")
        self.history.setMarkdown("\n\n---\n\n".join(sections) or "The adventure awaits. Enter `!help` to begin.")
        scrollbar = self.history.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def set_busy(self, busy: bool):
        self.entry.setEnabled(not busy)
        self.send.setEnabled(not busy)
