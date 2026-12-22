"""Launch the standalone desktop application."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

from dm_app.core.engine import DesktopEngine
from dm_app.core.storage import DesktopStorage
from dm_app.ui.main_window import MainWindow
from core.gamestate import GameStateManager


def choose_campaign(campaigns_dir: Path) -> DesktopStorage | None:
    while True:
        choice = QMessageBox()
        choice.setWindowTitle("Choose campaign")
        choice.setText("Open an existing campaign or create a new one.")
        open_button = choice.addButton("Open existing", QMessageBox.ButtonRole.AcceptRole)
        new_button = choice.addButton("Create new", QMessageBox.ButtonRole.ActionRole)
        choice.addButton(QMessageBox.StandardButton.Cancel)
        choice.exec()
        if choice.clickedButton() is open_button:
            campaign = QFileDialog.getExistingDirectory(None, "Open a campaign", str(campaigns_dir))
            if not campaign:
                continue
            try:
                return DesktopStorage(Path(campaign))
            except (OSError, ValueError) as exc:
                QMessageBox.warning(None, "Cannot open campaign", str(exc))
        elif choice.clickedButton() is new_button:
            name, accepted = QInputDialog.getText(None, "Create campaign", "Campaign name:")
            if not accepted:
                continue
            try:
                campaigns_dir.mkdir(exist_ok=True)
                return DesktopStorage.create(campaigns_dir, name)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(None, "Cannot create campaign", str(exc))
        else:
            return None


def choose_session(storage: DesktopStorage):
    if storage.directory.is_symlink() or storage.session.is_symlink():
        raise ValueError("Desktop session must not be a symbolic link.")
    has_desktop = storage.session.exists()
    channels = storage.discord_channels()
    sheets = storage.character_sheets()
    if not channels and not sheets:
        return (None, [])
    choices = []
    if has_desktop:
        choices.append(("Continue desktop session", "desktop", None))
    choices.extend((f"Import saved channel {channel} (copy)", "discord", channel) for channel in channels)
    if sheets:
        choices.append(("Import BaseCanon character sheets (copy)", "sheets", None))
    choices.append(("Start an empty desktop session", "empty", None))
    while True:
        label, accepted = QInputDialog.getItem(
            None, "Choose saved session",
            "Choose what to load. Imports are copied; Discord saves and BaseCanon are not changed.",
            [item[0] for item in choices], 0, False,
        )
        if not accepted:
            return None
        _, kind, channel = next(item for item in choices if item[0] == label)
        if kind == "desktop":
            return (None, [])
        if has_desktop:
            response = QMessageBox.question(
                None, "Replace desktop session?",
                "Saving this selection will replace the existing desktop session. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if response != QMessageBox.StandardButton.Yes:
                continue
        try:
            if kind == "discord":
                state, history, warnings, metadata = storage.load_discord_session(channel)
                return ((state, history, False, metadata), warnings)
            if kind == "sheets":
                return ((storage.load_character_sheets(), [], False), [])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            QMessageBox.warning(None, "Cannot import session", str(exc))
            continue
        return ((GameStateManager(), [], False), [])


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env")
    app = QApplication(sys.argv)
    storage = choose_campaign(root / "Campaigns")
    if storage is None:
        return 0
    role = QMessageBox()
    role.setWindowTitle("Local access mode")
    role.setText("Choose a local access mode.")
    role.setInformativeText(
        "This is a trusted-computer display setting, not authentication. "
        "Anyone with access to the computer or campaign files can view DM information."
    )
    player = role.addButton("Player", QMessageBox.ButtonRole.AcceptRole)
    dm = role.addButton("DM", QMessageBox.ButtonRole.AcceptRole)
    role.addButton(QMessageBox.StandardButton.Cancel)
    role.exec()
    if role.clickedButton() not in (player, dm):
        return 0
    try:
        selection = choose_session(storage)
        if selection is None:
            return 0
        session, warnings = selection
        if warnings:
            QMessageBox.warning(None, "Imported campaign", "\n".join(warnings))
        engine = DesktopEngine(
            storage, is_dm=role.clickedButton() is dm,
            model=os.getenv("OPENROUTER_MODEL", "openrouter/free"), session=session,
        )
        window = MainWindow(engine)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        QMessageBox.critical(None, "Cannot open campaign", str(exc))
        return 1
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
