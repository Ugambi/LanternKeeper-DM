# First Campaign template collection

These examples describe a small frontier adventure around Ashford, the Lantern
Guild, and the Old Watchtower. Replace the example names, hooks, and rules when
creating your own campaign. They are templates, not a record of completed play.

Only named template files are intended for version control. Maps, saved game
state, notes, transcripts, and backups remain local and are ignored by Git.
Copy this campaign before playing so its tracked templates remain examples.

## Folder examples

| Folder | Example | Purpose |
| --- | --- | --- |
| `BaseCanon/` | `campaign.yaml` | Global metadata, tone, and agreed safety boundaries. |
| `BaseCanon/characters/` | `characters.md` | Character index and public/private separation. |
| `BaseCanon/characters/pcs/` | `example_character.json`, `Example Character.md` | Importable sheet and public backstory, bonds, and goals. |
| `BaseCanon/characters/npcs/` | `Elian Reed.md`, `Mara Vale.md` | Motives, relationships, voice, and stat-reference notes. |
| `BaseCanon/factions/` | `Lantern Guild.md` | Resources, goals, allies, rivals, and reputation. |
| `BaseCanon/locations/` | `locations.md` | Region/settlement/site index. |
| `BaseCanon/locations/regions/` | `Greyfen Reach.md` | Geography, travel, hazards, and regional customs. |
| `BaseCanon/locations/settlements/` | `Ashford.md` | Settlement services, leaders, and adventure hooks. |
| `BaseCanon/locations/sites/` | `Old Watchtower.md` | A specific site, entrances, clues, and baseline condition. |
| `BaseCanon/lore/` | `timeline.md`, `cosmology.md`, `myths.md`, `lore.md` | Public history, beliefs, magic, and lore index. |
| `BaseCanon/items/` | `Wayfinder Lantern.md` | Unique item description, limits, and ownership. |
| `BaseCanon/plot/` | `arcs.md`, `secrets.md` | Planned arc structure and separate DM-only reveals. |
| `BaseCanon/plot/quests/` | `The Missing Scout.md` | Trigger, objectives, clues, possible outcomes, and rewards. |
| `BaseCanon/encounters/` | `Watchtower Crossing.md` | A flexible social/exploration encounter and alternatives. |
| `BaseCanon/rules/` | `voice_and_tone.md` | Naming, magic prevalence, narration, and table conventions. |
| `DynamicContent/` | `dynamic_content.md` | Runtime storage rules and template safety. |
| `DynamicContent/sessions/` | `example_session.md`, `example_campaign_history.json` | Human-readable recap and bot-compatible transcript shape. |
| `DynamicContent/state/` | `example_state.md`, `example_game_state.json`, `example_campaign_notes.json` | Human-readable current facts, empty runtime schema, and sample notes. |
| `DynamicContent/generated/` | `generated.md` | Review workflow and JSON field explanations. |
| `DynamicContent/generated/npcs/` | `00000000000000000000000000000001.json` | Unreviewed improvised NPC. |
| `DynamicContent/generated/locations/` | `00000000000000000000000000000002.json` | Unreviewed improvised location. |
| `DynamicContent/generated/lore/` | `00000000000000000000000000000003.json` | Unreviewed rumor, not confirmed truth. |
| `DynamicContent/deltas/` | `00000000000000000000000000000004.json` | Unreviewed change to a public canon target; never edits canon. |

## Use in a new campaign

1. Create the campaign with `!dm campaign create <name>`.
2. Copy the desired `BaseCanon` examples into its `BaseCanon` directory. Edit
   `campaign.yaml`, replace sample lore, and agree on safety boundaries with the
   table. Do not copy real runtime state or another party's transcripts.
3. Keep public character information in Markdown. The bot reads matching `.md`
   and `.txt` files by filename stem; an index does not recursively load its links.
   `campaign.yaml` is global context. An optional root `overview.md` would load
   on every request; only create it when you intend that.
4. Put hidden truths in `plot/secrets.md` or in a separate Markdown/text file
   whose first lines are `---`, `visibility: dm`, `---`. Inline headings such as
   "Secret" do not provide privacy. JSON sheets are for explicit imports, not
   automatic canon context.
5. To import the sample PC, use
   `!dm character import @player | example_character.json`. The copy under
   `characters/pcs` takes precedence over the preserved legacy copy. Replace the
   placeholder player mention with a real player and review any import preview.
6. `example_*.json` state/session files are demonstrations, not active storage.
   Their `"123"` channel key is a placeholder. Do not rename them over live
   `game_state.json`, `campaign_notes.json`, or `campaign_history.json`.
7. Prefer the bot's generated/delta commands for real entries; they assign fresh
   IDs. The four all-zero-prefix IDs here are fixed teaching examples. Delete
   those specific example entries from a new campaign if you do not want them
   listed in its review queue. Do not reuse them for different entries.

The generated examples are schema-valid and appear in the DM review queue, but
remain `unreviewed`. Only approved matching entries enter model context. Public
BaseCanon examples can enter context immediately when selected; replace them
before continuing a campaign whose established setting differs from Ashford.

Example review commands (DM commands and replies are visible in the play channel):

```text
!dm generated list npcs unreviewed
!dm generated show npcs | 00000000000000000000000000000001
!dm delta show 00000000000000000000000000000004
```

Approval is an explicit decision, not a setup step. Approved generated content
and deltas stay in DynamicContent; they are never promoted into BaseCanon.
