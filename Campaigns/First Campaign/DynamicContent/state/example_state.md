# Example current-state worksheet

Template human-readable worksheet, not a bot-supported JSON state schema.

- Current location: Old Watchtower exterior.
- Active quest: The Missing Scout, accepted but incomplete.
- Party inventory note: Wayfinder Lantern on loan only if the DM recorded it.
- Confirmed clue: red thread at the south maintenance hatch.
- Flags: scout_located = false; beacon_restored = false; gate_repaired = false.
- Last public event: the party arrived and inspected the exterior.
- Pending action: no outcome yet; the party must choose an approach.
- Open questions: where Mara is, who used the hatch, and why the beacon failed.

The names above are worksheet labels, not automatically recognized state keys.
The bot persists scenes, characters, inventory, and supported tracking fields in
`game_state.json`; it does not import arbitrary quest/flag fields from this file.
Use `example_game_state.json` only to understand the empty supported structure.
