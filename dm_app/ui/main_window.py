"""Main desktop window and privilege-aware dock layout."""

import copy
import os
import re
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import (
    QComboBox, QDockWidget, QFileDialog, QLabel, QMainWindow, QMessageBox, QPushButton, QToolBar,
)

from core.campaign_images import MAX_IMAGE_BYTES
from dm_app.ui.bridge import Bridge
from dm_app.ui.panels.canon_tree import CanonTree
from dm_app.ui.panels.narrative import NarrativePanel
from dm_app.ui.panels.player_sheet import PlayerSheet
from dm_app.ui.panels.scene_panel import ScenePanel
from dm_app.ui.panels.telemetry import TelemetryPanel


class MainWindow(QMainWindow):
    def __init__(self, engine):
        super().__init__()
        self.engine = engine
        self.pending_action = ""
        self.pending_dm_only = False
        self.pending_command = False
        self.streamed = ""
        self.notice = ""
        self.bridge = Bridge(self)
        self.setWindowTitle(f"LanternKeeper - {engine.storage.campaign.name}[*]")
        self.resize(1450, 900)
        self.setDockNestingEnabled(True)

        toolbar = QToolBar("Campaign")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        self.campaign_label = QLabel(f"  {engine.storage.campaign.name}  |  {'DM' if engine.is_dm else 'Player'}  ")
        toolbar.addWidget(self.campaign_label)
        self.model = QComboBox()
        self.model.setEditable(True)
        models = [engine.model]
        for key in (
            "OPENROUTER_MODEL", "OPENROUTER_PLANNING_MODEL", "OPENROUTER_CONVERSATION_MODEL",
            "OPENROUTER_TOOL_MODEL", "OPENROUTER_IMAGE_MODEL",
        ):
            model = os.getenv(key, "").strip()
            if model and model not in models:
                models.append(model)
        self.model.addItems(models)
        self.model.setToolTip("Configured models; image-only models may not support narration.")
        self.model.setMinimumWidth(220)
        self.counter = QLabel("  Calls: 0 | Tokens: unavailable  ")
        if engine.is_dm:
            toolbar.addWidget(QLabel("Model: "))
            toolbar.addWidget(self.model)
            toolbar.addWidget(self.counter)
        self.save_button = QPushButton("Save")
        toolbar.addWidget(self.save_button)
        self.save_button.clicked.connect(self.save)

        self.narrative = NarrativePanel()
        self.narrative.entry.set_history(engine.previous_inputs())
        self.setCentralWidget(self.narrative)
        self.sheet = PlayerSheet()
        self.scene = ScenePanel(engine.is_dm)
        self._dock("Player Sheet", self.sheet, Qt.DockWidgetArea.LeftDockWidgetArea)
        self._dock("Visuals & Scene", self.scene, Qt.DockWidgetArea.RightDockWidgetArea)
        if engine.is_dm:
            self.canon = CanonTree(engine.storage)
            self.telemetry = TelemetryPanel()
            self._dock("Campaign Browser", self.canon, Qt.DockWidgetArea.RightDockWidgetArea)
            self._dock("Model Usage", self.telemetry, Qt.DockWidgetArea.BottomDockWidgetArea)

        self.narrative.submitted.connect(self.submit)
        self.sheet.selected.connect(self.select_player)
        self.sheet.portrait_button.clicked.connect(self.select_portrait)
        self.scene.image_button.clicked.connect(self.select_image)
        self.scene.share_image.toggled.connect(self.share_image)
        self.bridge.chunk.connect(self._chunk)
        self.bridge.completed.connect(self._completed)
        self.bridge.failed.connect(self._failed)
        self.bridge.finished.connect(self._finished)
        self.refresh()

    def _dock(self, title, widget, area):
        dock = QDockWidget(title, self)
        dock.setObjectName(title)
        dock.setWidget(widget)
        self.addDockWidget(area, dock)

    def select_player(self, player_id):
        if player_id is not None:
            self.engine.player_id = player_id
            self.refresh()

    def select_image(self):
        filename, _ = QFileDialog.getOpenFileName(self, "Select scene image", "", "Images (*.png *.jpg *.jpeg *.webp)")
        if filename:
            try:
                self.engine.set_image(Path(filename))
                self.refresh()
            except (OSError, ValueError, PermissionError) as exc:
                QMessageBox.warning(self, "Cannot load image", str(exc))

    def select_portrait(self):
        filename, _ = QFileDialog.getOpenFileName(self, "Select character portrait", "", "Images (*.png *.jpg *.jpeg *.webp)")
        if filename:
            try:
                path = Path(filename)
                if path.stat().st_size > MAX_IMAGE_BYTES:
                    raise ValueError("Each image must be no larger than 5 MiB.")
                reader = QImageReader(str(path))
                if reader.read().isNull():
                    raise ValueError(f"Cannot decode image: {reader.errorString()}")
                self.engine.set_portrait(path)
                self.refresh()
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Cannot load portrait", str(exc))

    def save(self):
        try:
            self.engine.save()
            self.statusBar().showMessage("Desktop session saved.", 5000)
            return True
        except (OSError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, "Save failed", str(exc))
            return False

    def share_image(self, checked):
        try:
            self.engine.set_image_public(checked)
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "Cannot share image", str(exc))
        self.refresh()

    def submit(self, text):
        text = text.strip()
        if not text:
            return
        self.notice = ""
        dm_only = self.engine.is_dm and bool(re.match(r"(?i)^!dm(?:\s|$)", text))
        self.engine.record_chat("user", text, dm_only=dm_only)
        self.narrative.entry.set_history(self.engine.previous_inputs())
        from core.campaign_images import image_request
        natural_image = not text.startswith("!") and image_request(text) is not None
        player_creation = bool(re.match(r"(?i)^!character\s+create\s", text))
        model_command = (natural_image or player_creation
                         or (self.engine.is_dm and self.engine.requires_model(text)))
        if model_command and re.match(r"(?i)^!(?:dm\s+)?character\s+(?:create|import)\s", text):
            try:
                copy.deepcopy(self.engine).command(text)
            except (OSError, ValueError, PermissionError) as exc:
                self.notice = str(exc)
                self.engine.record_chat("notice", self.notice, dm_only=dm_only)
                self.refresh()
                return
        if text.startswith("!") and not model_command:
            try:
                self.notice = self.engine.command(text)
                if self.engine.is_dm and re.match(r"(?i)^!dm\s+model(?:\s|$)", text):
                    self.model.setCurrentText(self.engine.model)
                role = "event" if text.casefold().startswith(("!roll ", "!character roll ")) else "notice"
            except (OSError, ValueError, PermissionError) as exc:
                self.notice = str(exc)
                role = "notice"
            self.engine.record_chat(role, self.notice, dm_only=dm_only)
            if self.engine.campaign_request is not None:
                self._switch_campaign()
            self.refresh()
            return
        if (not model_command and not self.engine.state.players.get(self.engine.player_id)
                and 1 not in self.engine.state.character_exemptions):
            self.notice = "Select or create a character first. Enter !help for commands."
            self.engine.record_chat("notice", self.notice)
            self.narrative.entry.setText(text)
            self.refresh()
            return
        api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        if not api_key or api_key == "replace-with-openrouter-api-key":
            self.notice = "Set OPENROUTER_API_KEY in .env before requesting narration."
            self.engine.record_chat("notice", self.notice)
            self.narrative.entry.setText(text)
            self.refresh()
            return
        if self.engine.is_dm:
            model = self.model.currentText().strip()
            if not model:
                self.notice = "Enter a model name."
                self.engine.record_chat("notice", self.notice)
                self.narrative.entry.setText(text)
                self.refresh()
                return
            self.engine.model = model
        self.pending_action = text
        self.pending_dm_only = model_command and dm_only and not re.match(r"(?i)^!dm\s+act\s", text)
        self.pending_command = self.pending_dm_only
        self.streamed = ""
        self.narrative.set_busy(True)
        self.sheet.selector.setEnabled(False)
        self.scene.image_button.setEnabled(False)
        self.scene.share_image.setEnabled(False)
        self.save_button.setEnabled(False)
        self.model.setEnabled(False)
        self.refresh()
        self.bridge.start(self.engine, text, api_key, command=model_command)

    def _switch_campaign(self):
        action, name = self.engine.campaign_request
        discard = False
        if action != "save" and self.engine.dirty:
            answer = QMessageBox.question(
                self, "Unsaved session", f"Save the current session before switching to {name}?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                self.engine.campaign_request = None
                return
            if answer == QMessageBox.StandardButton.Save:
                if not self.save():
                    self.engine.campaign_request = None
                    return
            else:
                discard = True
        try:
            selection = None
            if action == "load":
                from dm_app.__main__ import choose_session
                from dm_app.core.storage import DesktopStorage
                storage = DesktopStorage(self.engine.storage.campaign.parent / DesktopStorage.validate_name(name))
                selection = choose_session(storage)
                if selection is None:
                    self.engine.campaign_request = None
                    return
            engine = self.engine.open_requested_campaign(discard=discard, selection=selection)
        except (OSError, ValueError, TypeError) as exc:
            self.engine.campaign_request = None
            self.notice = f"Cannot switch campaign: {exc}"
            self.engine.record_chat("notice", self.notice, dm_only=True)
            return
        self.engine = engine
        self.setWindowTitle(f"LanternKeeper - {engine.storage.campaign.name}[*]")
        self.campaign_label.setText(f"  {engine.storage.campaign.name}  |  {'DM' if engine.is_dm else 'Player'}  ")
        if engine.is_dm:
            self.canon.load_campaign(engine.storage)
        self.narrative.entry.set_history(engine.previous_inputs())
        if selection and selection[1]:
            QMessageBox.warning(self, "Imported campaign", "\n".join(selection[1]))
        message = (f"Saved session snapshot as {name}; campaign canon and content files were not copied."
                   if action == "save" else f"Opened campaign {name}.")
        self.statusBar().showMessage(message, 10000)

    def _chunk(self, text):
        self.streamed += text
        self.refresh_narrative()

    def _completed(self, result):
        self.engine.record_chat("notice" if self.pending_dm_only else "assistant", result, dm_only=self.pending_dm_only)
        self.pending_action = ""
        self.streamed = ""
        self.refresh()

    def _failed(self, message):
        key = os.getenv("OPENROUTER_API_KEY", "")
        if self.streamed:
            self.engine.record_chat("partial", self.streamed, dm_only=self.pending_dm_only)
        self.notice = "Request failed; the turn was not saved to model history. " + (message.replace(key, "[redacted]") if key else message)
        self.engine.record_chat("notice", self.notice, dm_only=self.pending_dm_only or self.pending_command)
        self.narrative.entry.setText(self.pending_action)
        self.pending_action = ""
        self.streamed = ""
        self.refresh()

    def _finished(self):
        self.pending_dm_only = False
        self.pending_command = False
        self.narrative.set_busy(False)
        self.sheet.selector.setEnabled(True)
        self.scene.image_button.setEnabled(True)
        self.scene.share_image.setEnabled(True)
        self.save_button.setEnabled(True)
        self.model.setEnabled(True)
        self.refresh()

    def refresh_narrative(self):
        self.narrative.render(self.engine.visible_chat(), streaming=self.streamed)

    def refresh(self):
        self.refresh_narrative()
        self.sheet.refresh(self.engine.state, self.engine.player_id,
                           busy=bool(self.pending_action) or self.bridge.thread is not None)
        self.scene.refresh(self.engine.state, self.engine.public_image, busy=bool(self.pending_action))
        if self.engine.is_dm:
            usage = self.engine.telemetry
            self.telemetry.refresh(usage)
            tokens = usage.total_tokens if usage.total_tokens is not None else "unavailable"
            self.counter.setText(f"  Calls: {usage.calls} | Tokens: {tokens}  ")
        self.setWindowModified(self.engine.dirty)

    def closeEvent(self, event):
        if self.bridge.thread is not None:
            QMessageBox.information(self, "Request in progress", "Wait for the model request to finish before closing.")
            event.ignore()
            return
        if self.engine.dirty:
            answer = QMessageBox.question(
                self, "Unsaved session", "Save changes before closing?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Cancel or (
                answer == QMessageBox.StandardButton.Save and not self.save()
            ):
                event.ignore()
                return
        event.accept()
