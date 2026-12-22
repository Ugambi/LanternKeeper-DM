"""Scene overview with DM-only entity details."""

import base64

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QHeaderView, QLabel, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)


class ScenePanel(QWidget):
    def __init__(self, is_dm: bool):
        super().__init__()
        self.is_dm = is_dm
        self.image = QLabel("No image selected" if is_dm else "No player handout available")
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumHeight(150)
        self.image.setWordWrap(True)
        self.image_button = QPushButton("Select scene image")
        self.image_button.setVisible(is_dm)
        self.share_image = QCheckBox("Share image with players")
        self.share_image.setVisible(is_dm)
        self.title = QLabel("Scene")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Entity", "HP", "AC", "Conditions"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout = QVBoxLayout(self)
        layout.addWidget(self.image)
        layout.addWidget(self.image_button)
        layout.addWidget(self.share_image)
        layout.addWidget(self.title)
        layout.addWidget(self.table)
        if not is_dm:
            self.table.hide()
            self.title.setText("Scene details are available to the DM.")

    def refresh(self, state, public_image, busy=False):
        if self.is_dm:
            self.share_image.blockSignals(True)
            self.share_image.setChecked(public_image)
            self.share_image.setEnabled(bool(state.images) and not busy)
            self.share_image.blockSignals(False)
        if state.images and (self.is_dm or public_image):
            pixmap = QPixmap()
            pixmap.loadFromData(base64.b64decode(state.images[0]["data"], validate=True))
            self.image.setPixmap(pixmap.scaled(
                300, 220, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            ))
        else:
            self.image.clear()
            self.image.setText("No image selected" if self.is_dm else "No player handout available")
        if not self.is_dm:
            return
        scenes = [state.scenes[key] for key in sorted(state.active_scenes)]
        self.title.setText(", ".join(scene.name for scene in scenes) or "No active scene")
        rows = []
        for scene in scenes:
            for ref in scene.entities:
                if ref.startswith("entity:"):
                    entity = state.entities[ref[7:]]
                    hp = f"{entity.hp if entity.hp is not None else '?'}/{entity.max_hp if entity.max_hp is not None else '?'}"
                    rows.append((entity.name, hp, str(entity.ac) if entity.ac is not None else "?", "Not tracked"))
                elif ref.startswith("player:"):
                    player = state.players[int(ref[7:])]
                    rows.append((player.name, f"{player.health}/{player.max_health}", str(player.armour_class), "Not tracked"))
        self.table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))
