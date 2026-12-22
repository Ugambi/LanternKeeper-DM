# DynamicContent

Template storage guide. This Markdown file is not active bot state.

- `state`: current saved game state, channel notes, and runtime snapshots.
- `sessions`: transcripts and saved history, plus human-readable session recaps.
- `generated`: improvised NPC/location/lore entries awaiting DM review.
- `deltas`: proposed or approved changes relative to public BaseCanon files.

Files prefixed `example_` demonstrate shapes only and must not overwrite live
JSON files. Existing root JSON copies are legacy backups and are not kept in
sync with `state` or `sessions`.

The four sample review entries use fixed IDs and `unreviewed` status. They can
appear in review listings but are excluded from approved model context. Real
commands generate fresh IDs. Approved deltas describe changes without editing
BaseCanon, and cannot target DM-private files.
