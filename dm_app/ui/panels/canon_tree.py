"""Read-only DM campaign file browser."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QMessageBox, QSplitter, QTextBrowser, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)


class CanonTree(QWidget):
    def __init__(self, storage):
        super().__init__()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabel("Campaign files (read-only)")
        self.viewer = QTextBrowser()
        self.viewer.setOpenExternalLinks(False)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.tree)
        splitter.addWidget(self.viewer)
        layout = QVBoxLayout(self)
        layout.addWidget(splitter)
        self.load_campaign(storage)
        self.tree.itemClicked.connect(self._open)

    def load_campaign(self, storage):
        self.tree.clear()
        self.viewer.clear()
        for root in (storage.paths.base_canon, storage.paths.dynamic):
            item = QTreeWidgetItem([root.name])
            self.tree.addTopLevelItem(item)
            self._populate(item, root)

    def _populate(self, parent, directory):
        for path in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
            if path.is_symlink():
                continue
            if path.is_dir():
                item = QTreeWidgetItem([path.name])
                parent.addChild(item)
                self._populate(item, path)
            elif path.suffix.casefold() in {".md", ".txt", ".yaml", ".json"}:
                item = QTreeWidgetItem([path.name])
                item.setData(0, Qt.ItemDataRole.UserRole, str(path))
                parent.addChild(item)

    def _open(self, item, _column):
        value = item.data(0, Qt.ItemDataRole.UserRole)
        if not value:
            return
        try:
            path = Path(value)
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
                raise ValueError("Symbolic links cannot be opened.")
            with path.open("rb") as stream:
                data = stream.read(65537)
            if len(data) > 65536:
                raise ValueError("File exceeds the 64 KiB browser limit.")
            self.viewer.setPlainText(data.decode("utf-8-sig"))
        except (OSError, UnicodeError, ValueError) as exc:
            QMessageBox.warning(self, "Cannot open campaign file", str(exc))
