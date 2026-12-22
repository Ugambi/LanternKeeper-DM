"""Campaign storage layout and non-destructive legacy data import."""

import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path


logger = logging.getLogger("lanternkeeper")


@dataclass(frozen=True)
class CampaignPaths:
    base_canon: Path
    dynamic: Path
    notes: Path
    history: Path
    saves: Path
    game_state: Path
    runtime: Path


def campaign_paths(campaign_dir: Path) -> CampaignPaths:
    base = campaign_dir / "BaseCanon"
    dynamic = campaign_dir / "DynamicContent"
    return CampaignPaths(
        base, dynamic,
        dynamic / "state" / "campaign_notes.json",
        dynamic / "sessions" / "campaign_history.json",
        dynamic / "sessions" / "campaign_saves.json",
        dynamic / "state" / "game_state.json",
        dynamic / "state" / "campaign_runtime.json",
    )


def _ensure_directory(root: Path, relative: Path) -> None:
    current = root
    if current.is_symlink():
        raise ValueError(f"Campaign directory must not be a symbolic link: {current}")
    current.mkdir(parents=True, exist_ok=True)
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Campaign directory must not be a symbolic link: {current}")
        current.mkdir(exist_ok=True)


def _create_placeholder(path: Path, content: str = "") -> None:
    if path.is_symlink():
        raise ValueError(f"Campaign file must not be a symbolic link: {path}")
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(content)
    except FileExistsError:
        if not path.is_file():
            raise ValueError(f"Campaign file is not a regular file: {path}")


def _copy_if_missing(source: Path, destination: Path) -> None:
    if source.is_symlink() or destination.is_symlink():
        raise ValueError("Campaign data files must not be symbolic links.")
    if not source.exists():
        return
    if destination.exists():
        if not destination.is_file():
            raise ValueError(f"Campaign destination is not a regular file: {destination}")
        logger.warning("Kept existing campaign file %s; legacy file remains at %s", destination, source)
        return
    if not source.is_file():
        raise ValueError(f"Campaign data is not a regular file: {source}")
    temp_path = None
    try:
        with source.open("rb") as src, tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as tmp:
            temp_path = Path(tmp.name)
            shutil.copyfileobj(src, tmp)
        try:
            os.link(temp_path, destination)
        except FileExistsError:
            pass
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def prepare_campaign(campaign_dir: Path) -> CampaignPaths:
    """Create missing layout entries and copy legacy data without replacing either copy."""
    paths = campaign_paths(campaign_dir)
    directories = (
        Path("BaseCanon", "characters", "pcs"), Path("BaseCanon", "characters", "npcs"),
        Path("BaseCanon", "factions"), Path("BaseCanon", "locations", "regions"),
        Path("BaseCanon", "locations", "settlements"), Path("BaseCanon", "locations", "sites"),
        Path("BaseCanon", "lore"), Path("BaseCanon", "items"), Path("BaseCanon", "plot", "quests"),
        Path("BaseCanon", "encounters"), Path("BaseCanon", "rules"),
        Path("DynamicContent", "sessions"), Path("DynamicContent", "state"),
        Path("DynamicContent", "generated", "npcs"), Path("DynamicContent", "generated", "locations"),
        Path("DynamicContent", "generated", "lore"), Path("DynamicContent", "deltas"),
    )
    for directory in directories:
        _ensure_directory(campaign_dir, directory)
    for relative, content in (
        (Path("campaign.yaml"), "{}\n"),
        (Path("lore", "timeline.md"), ""),
        (Path("lore", "cosmology.md"), ""),
        (Path("lore", "myths.md"), ""),
        (Path("plot", "arcs.md"), ""),
        (Path("plot", "secrets.md"), ""),
        (Path("rules", "voice_and_tone.md"), ""),
    ):
        _create_placeholder(paths.base_canon / relative, content)
    marker = paths.dynamic / ".layout-copy-complete"
    if marker.is_symlink():
        raise ValueError(f"Campaign migration marker must not be a symbolic link: {marker}")
    if not marker.exists():
        for destination in (paths.notes, paths.history, paths.saves, paths.game_state, paths.runtime):
            _copy_if_missing(paths.dynamic / destination.name, destination)
        for source in paths.dynamic.iterdir():
            if source.suffix.casefold() == ".json" and source.name.casefold().startswith(
                ("campaign_history ", "campaign_saves ")
            ):
                _copy_if_missing(source, paths.dynamic / "sessions" / source.name)
        _create_placeholder(marker, "v1\n")
    elif not marker.is_file():
        raise ValueError(f"Campaign migration marker is not a regular file: {marker}")
    return paths
