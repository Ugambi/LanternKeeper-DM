"""Staged review operations for manually saved desktop sessions."""

import copy

from core.review_content import (
    STATUSES, _directory, _public_target, _validate_entry, _write_entry,
    get_entry, list_entries, prepare_entry,
)


def _entries(engine, kind):
    entries = {item["id"]: item for item in list_entries(engine.storage.paths.dynamic, kind)}
    for entry_id, (entry, _) in engine.review_changes.items():
        if entry["kind"] == kind:
            entries[entry_id] = copy.deepcopy(entry)
    return list(entries.values())


def _entry(engine, kind, entry_id):
    if entry_id in engine.review_changes:
        entry = engine.review_changes[entry_id][0]
        if entry["kind"] != kind:
            raise ValueError("Review entry is in the wrong directory.")
        return copy.deepcopy(entry)
    return get_entry(engine.storage.paths.dynamic, kind, entry_id)


def _stage(engine, entry):
    previous = engine.review_changes.get(entry["id"])
    original = previous[1] if previous is not None else copy.deepcopy(
        get_entry(engine.storage.paths.dynamic, entry["kind"], entry["id"])
    )
    engine.review_changes[entry["id"]] = (entry, original)
    engine.dirty = True


def execute_review(engine, category, argument):
    parts = argument.split(maxsplit=1)
    action = parts[0].casefold() if parts else ""
    rest = parts[1].strip() if len(parts) == 2 else ""
    delta = category == "delta"
    label = "delta" if delta else "generated"
    kinds = ("npcs", "locations", "lore")
    if action == "add":
        fields = [item.strip() for item in rest.split("|", 2)]
        if len(fields) != 3:
            raise ValueError(f"Use !dm {category} add <kind or canon path> | <name> | <content>.")
        kind = "deltas" if delta else fields[0].casefold()
        if kind not in (*kinds, "deltas") or (not delta and kind == "deltas"):
            raise ValueError("Choose npcs, locations, or lore.")
        if any(item["name"].casefold() == fields[1].casefold() for item in _entries(engine, kind)):
            raise ValueError(f"A {kind} entry with that name already exists.")
        entry = prepare_entry(
            engine.storage.paths.dynamic, kind, fields[1], fields[2],
            base=engine.storage.paths.base_canon if delta else None, target=fields[0] if delta else None,
        )
        engine.review_changes[entry["id"]] = (entry, None)
        engine.dirty = True
        return f"Queued {label} {entry['id']} for review. Save the session to persist it."
    if action == "list":
        options = rest.casefold().split()
        if delta:
            if len(options) > 1:
                raise ValueError("Use !dm delta list [status].")
            selected, status = ("deltas",), options[0] if options else "unreviewed"
        else:
            if len(options) > 2:
                raise ValueError("Use !dm generated list [kind] [status].")
            selected, status = (options[0],) if options else kinds, options[1] if len(options) == 2 else "unreviewed"
            if any(kind not in kinds for kind in selected):
                raise ValueError("Choose npcs, locations, or lore.")
        if status not in STATUSES:
            raise ValueError("Choose " + ", ".join(STATUSES) + ".")
        entries = [item for kind in selected for item in _entries(engine, kind) if item["status"] == status]
        return "\n".join(f"{e['kind']} | {e['id']} | {e['name']} | {e['status']}" for e in entries) or f"No {status} {label} entries."
    if action in ("show", "review"):
        if action == "review" and not delta and "|" not in rest:
            options = rest.split()
            if len(options) == 3 and options[1].casefold() == "approve" and options[2].casefold() == "all":
                rest = f"{options[0]} | all | approve"
        fields = [item.strip() for item in rest.split("|")]
        if delta:
            fields.insert(0, "deltas")
        if len(fields) != (2 if action == "show" else 3):
            raise ValueError(f"Use !dm {category} {action} with the required fields separated by |.")
        kind, entry_id = fields[0].casefold(), fields[1]
        if kind not in (("deltas",) if delta else kinds):
            raise ValueError("Choose npcs, locations, or lore.")
        if action == "show":
            entry = _entry(engine, kind, entry_id)
            target = f"\nTarget: {entry['target']}" if entry["target"] else ""
            return f"{kind} | {entry_id} | {entry['name']} | {entry['status']}{target}\n{entry['content']}"
        decision = {"approve": "approved", "reject": "rejected"}.get(fields[2].casefold())
        if decision is None:
            raise ValueError("Choose approve or reject.")
        if not delta and (entry_id.casefold() == "all" or "," in entry_id):
            if decision != "approved":
                raise ValueError("Bulk review supports approval only.")
            if entry_id.casefold() == "all":
                entries = [item for item in _entries(engine, kind) if item["status"] == "unreviewed"]
            else:
                ids = [item.strip() for item in entry_id.split(",")]
                if any(not item for item in ids) or len(set(ids)) != len(ids):
                    raise ValueError("Provide distinct entry IDs separated by commas.")
                entries = [_entry(engine, kind, item) for item in ids]
        else:
            entries = [_entry(engine, kind, entry_id)]
        for entry in entries:
            if entry["kind"] == "deltas" and decision == "approved":
                _public_target(engine.storage.paths.base_canon, entry["target"])
        for entry in entries:
            entry["status"] = decision
            _stage(engine, entry)
        return f"Marked {len(entries)} {label} entries {decision}. Save the session to persist changes."
    raise ValueError(f"Use !dm {category} add, list, show, or review.")


def flush_review_changes(engine):
    dynamic, base = engine.storage.paths.dynamic, engine.storage.paths.base_canon
    for entry_id, (entry, original) in engine.review_changes.items():
        directory = _directory(dynamic, entry["kind"])
        path = directory / f"{entry_id}.json"
        _validate_entry(entry, path)
        if entry["kind"] == "deltas" and entry["status"] == "approved":
            _public_target(base, entry["target"])
        existing = get_entry(dynamic, entry["kind"], entry_id) if path.exists() or path.is_symlink() else None
        if existing not in (original, entry):
            raise ValueError(f"Review entry {entry_id} changed on disk; reload before saving.")
        if original is not None and existing is None:
            raise ValueError(f"Review entry {entry_id} was removed on disk; reload before saving.")
        if any(item["name"].casefold() == entry["name"].casefold() and item["id"] != entry_id
               for item in list_entries(dynamic, entry["kind"])):
            raise ValueError(f"A {entry['kind']} entry with that name already exists.")
    written = 0
    for entry_id, (entry, original) in list(engine.review_changes.items()):
        directory = _directory(dynamic, entry["kind"])
        path = directory / f"{entry_id}.json"
        existing = get_entry(dynamic, entry["kind"], entry_id) if path.exists() or path.is_symlink() else None
        if existing == entry:
            continue
        try:
            _write_entry(path, entry, replace=original is not None)
        except OSError as exc:
            raise OSError(f"Could not save review changes; {written} entries were already written: {exc}") from exc
        engine.review_changes[entry_id] = (entry, copy.deepcopy(entry))
        written += 1
