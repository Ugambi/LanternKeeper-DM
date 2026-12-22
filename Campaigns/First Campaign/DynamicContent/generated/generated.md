# Generated review templates

Each child folder contains one schema-valid, unreviewed teaching example.

Required JSON fields:

- `id`: 32 lowercase hexadecimal characters, identical to the filename stem.
- `kind`: `npcs`, `locations`, or `lore` matching the child folder.
- `name`: a nonempty, single-line name.
- `content`: established description or an explicitly unconfirmed rumor.
- `target`: `null` for generated entries.
- `status`: initially `unreviewed`; the DM can mark `approved` or `rejected`.
- `source`: `manual` or `model`; these hand-authored examples use `manual`.
- `created_at`: UTC timestamp; the sample date is a placeholder, not a session date.

Prefer commands instead of hand-writing real IDs:

```text
!dm generated add npcs | Tessa Quill | A ferryman's apprentice who knows the northern crossing.
!dm generated add locations | Reed Shelter | A dry raised shelter beside the marked road.
!dm generated add lore | Marsh Lights | An unconfirmed rumor that a second light appears below the watchtower.
```

Reviewing an entry does not promote it into BaseCanon. Approval of a rumor only
approves its existence as a rumor; it does not establish the rumor's claim as truth.
