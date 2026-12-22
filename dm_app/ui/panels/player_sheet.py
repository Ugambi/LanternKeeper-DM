"""Selected character sheet."""

import base64

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QComboBox, QLabel, QProgressBar, QPushButton, QTabWidget, QTextBrowser, QVBoxLayout, QWidget,
)

from core.gamestate import ABILITIES


class PlayerSheet(QWidget):
    selected = Signal(object)

    def __init__(self):
        super().__init__()
        self.selector = QComboBox()
        self.selector.currentIndexChanged.connect(self._select)
        self.portrait = QLabel("No portrait")
        self.portrait.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.portrait.setMinimumHeight(120)
        self.portrait_button = QPushButton("Change portrait")
        self.name = QLabel("No character selected")
        self.name.setTextFormat(Qt.TextFormat.PlainText)
        self.hp = QProgressBar()
        self.tabs = QTabWidget()
        self.stats = QTextBrowser()
        self.inventory = QTextBrowser()
        self.spells = QTextBrowser()
        for panel, title in ((self.stats, "Stats"), (self.inventory, "Inventory"), (self.spells, "Skills / Spells")):
            self.tabs.addTab(panel, title)
        layout = QVBoxLayout(self)
        layout.addWidget(self.selector)
        layout.addWidget(self.portrait)
        layout.addWidget(self.portrait_button)
        layout.addWidget(self.name)
        layout.addWidget(self.hp)
        layout.addWidget(self.tabs)

    def _select(self):
        self.selected.emit(self.selector.currentData())

    def refresh(self, state, selected, *, busy=False):
        self.selector.blockSignals(True)
        self.selector.clear()
        for user_id, player in state.players.items():
            self.selector.addItem(player.name, user_id)
        index = self.selector.findData(selected)
        self.selector.setCurrentIndex(index)
        self.selector.blockSignals(False)
        player = state.players.get(selected)
        self.portrait_button.setEnabled(player is not None and not busy)
        if player is None:
            self.name.setText("No character selected")
            self.portrait.clear()
            self.portrait.setText("No portrait")
            self.hp.setRange(0, 1)
            self.hp.setValue(0)
            self.hp.setFormat("HP unavailable")
            for panel in (self.stats, self.inventory, self.spells):
                panel.clear()
            return
        self.name.setText(f"{player.name} | {player.race} {player.character_class.title()} | Level {player.level}")
        self.hp.setRange(0, player.max_health)
        self.hp.setValue(player.health)
        self.hp.setFormat(f"HP {player.health}/{player.max_health}")
        if player.image:
            image = QPixmap()
            image.loadFromData(base64.b64decode(player.image, validate=True))
            self.portrait.setPixmap(image.scaled(
                160, 140, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            ))
        else:
            self.portrait.clear()
            self.portrait.setText("No portrait")
        self.stats.setPlainText(
            f"AC {player.armour_class}   Initiative {player.initiative:+d}\n"
            f"Mana {player.mana}/{player.max_mana}   Speed {player.speed}\n\n"
            + "\n".join(f"{ability.title()}: {getattr(player, ability)} ({player.modifier(ability):+d})"
                        for ability in ABILITIES)
        )
        self.inventory.setPlainText(f"Gold: {player.gold}\n\n" + ("\n".join(player.inventory) or "Empty"))
        self.spells.setPlainText("\n".join(player.learned_abilities) or "None")
