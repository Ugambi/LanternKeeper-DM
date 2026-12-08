# LanternKeeper DM

LanternKeeper is an AI-assisted Discord dungeon master for a single configured
play channel. It supports character sheets, rolls, campaign history, scenes,
NPCs, images, and optional model-assisted tracking. Model output can be wrong;
a human DM should review rulings and changes.

## Setup

1. Install Python 3.10 or later (the tests have been run with Python 3.14).
2. In the [Discord Developer Portal](https://discord.com/developers/applications),
   create an application and bot, enable **Message Content Intent** under
   **Bot > Privileged Gateway Intents**, and invite the bot to your server.
   Give it access to the play channel, including View Channel, Send Messages,
   Read Message History and Attach Files.
3. Obtain an [OpenRouter](https://openrouter.ai/) API key and copy the play
   channel's numeric ID (enable Developer Mode in Discord, then right-click
   the channel and choose Copy Channel ID).
4. Open PowerShell in the project directory and run:

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   Copy-Item .env.example .env
   ```

5. Edit `.env` and replace the three placeholders with your bot token,
   channel ID, and OpenRouter key. Do not share that file. Then start the bot:

   ```powershell
   .\.venv\Scripts\python.exe main.py
   ```

Keep the process running while playing. In the configured channel, use
`!character create ...` to create a character and `!character help` for player
commands. A member with **Manage Server** can use `!dm help` and delegate DM
access. Use `!dm history save` to persist the conversation before restarting;
character and campaign state are saved separately.

Run the test suite from the project directory with:

```powershell
.\.venv\Scripts\python.exe -m unittest -q test_main
```

## Configuration and privacy

Required settings are `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, and
`OPENROUTER_API_KEY`. `DISCORD_TOKEN` is an alternative name for the bot
token. `DISCORD_SERVER_ID` is not used.

| Optional variable | Purpose and default |
| --- | --- |
| `OPENROUTER_MODEL` | Acting model; default `openrouter/free`. |
| `OPENROUTER_PLANNING_MODEL` | Enables planning mode and serves as the fallback tool model if no tool model is set. |
| `OPENROUTER_CONVERSATION_MODEL` | Conversation model; default `gryphe/mythomax-l2-13b`. |
| `OPENROUTER_TOOL_MODEL` | Tool-capable fallback for models listed as not supporting tools. |
| `OPENROUTER_IMAGE_MODEL` | Image generation model; default `google/gemini-2.5-flash-image`. |
| `OPENROUTER_NO_TOOL_MODELS` | Comma-separated models without tool support; defaults to `meta-llama/llama-3.1-70b-instruct,gryphe/mythomax-l2-13b`. |
| `OPENROUTER_TEXT_ONLY_MODELS` | Comma-separated models that cannot receive images; same default list as above. |
| `OPENROUTER_STRICT_ROLE_MODELS` | Comma-separated models requiring alternating roles; default `gryphe/mythomax-l2-13b`. |
| `DISCORD_MEMBERS_INTENT` | Set to `true` and enable Server Members Intent in Discord for `!dm privileges list`. |
| `LOG_MODEL_IO` | Model request/response logging is on by default; set to `false` to disable it. |
| `MODEL_IO_MAX_CHARS` | Maximum characters per logged model field; default `6000`. |

Model calls send player messages and campaign context to OpenRouter and its
model providers and can incur charges. Requests, responses, and errors can
contain private information. The files `game_state.json`, `campaign_notes.json`,
`campaign_history.json`, `campaign_saves.json`, campaign backups, images, and
`logs/` can contain player information or campaign content. Back them up
privately; model I/O logging is enabled by default.

The `.gitignore` uses a root-level allowlist: Python source, this README,
`requirements.txt`, `.env.example`, and `.gitignore` are included; other files
and directories are ignored by default. Review source and any deliberately added
exceptions for secrets and personal information before publishing. Ignore rules
do not remove files already tracked, and force-adding bypasses them. Inspect
`git status --short` and `git diff --cached` before every push. If secrets have
already been committed or shared, revoke/rotate them and address the Git history
before publishing; ignoring a file does not erase it.

Set `OPENROUTER_PLANNING_MODEL` to a second OpenRouter model ID to enable
planning mode. `OPENROUTER_MODEL` remains the acting model. Choose
specific model IDs rather than `openrouter/free` when comparing responses.

Any player can use `!dm setkey` in the configured play channel, then send their
OpenRouter API key in the bot's DM within 60 seconds. Enable server DMs if
needed. The key is kept only in the bot's memory until restart and is used for
that player's story requests; players without a key use the configured
`OPENROUTER_API_KEY`. GM history summaries and rewrites also use the configured
key. Sending another key replaces the previous one. The key remains visible in
Discord DM history; the bot cannot delete the player's DM. Never post a key in
the server channel. If you do, delete the message and revoke the key in
OpenRouter.

## Command reference

In the configured play channel, members with the **Manage Server** permission
and users granted DM privileges can use the following commands, except where
noted:

- `!dm privileges add @user` / `!dm privileges remove @user` — grant or
  revoke delegated DM privileges. Any DM can manage these grants, including
  revoking another DM's grant. Grants apply to this campaign and persist across
  restarts. Revocation does not remove access from members who have Discord's
  **Manage Server** permission. `grant` and `revoke` also work as aliases.
- `!dm privileges list` — list current server members with DM access, identifying
  delegated access and **Manage Server** permission. Enable **Server Members
  Intent** in the Discord Developer Portal, set `DISCORD_MEMBERS_INTENT=true` in
  `.env`, and restart the bot for this command to fetch all members. Former
  members and bots are not included.
- `!dm direct <request>` — send a request straight to the current model. It sees the recent
  conversation, the party (appearance, background, gear, level, HP, gold), scenes, entities, event
  overrides and notes, so it can draw conclusions from them. No DM persona, JSON format or roll
  rules apply, and nothing is saved to history. When the model supports tools (or tracking is on, so
  the tool model is used), it can save character changes you ask for (gold, XP, HP, inventory,
  description, personality, background…), which then show in `!character stats`. If the request asks
  for an image ("show an image of the map Dravek gave us"), it generates one. DM privileges only.
- `!dm model` — show the current mode and model.
- `!dm model acting` / `!dm model planning` / `!dm model conversation` — switch models at runtime
  (conversation uses `OPENROUTER_CONVERSATION_MODEL`, default `gryphe/mythomax-l2-13b`).
- `!dm image [details]` — or just ask, e.g. "show me an image of the current scene" — generates
  an illustration of the latest scene and its characters with `OPENROUTER_IMAGE_MODEL`
  (default `google/gemini-2.5-flash-image`). Any player can use it; it doesn't advance the story
  or change saved state.
- `!dm instruct <text>` (or `!dm ooc <text>`) — give the bot an
  out-of-character instruction or question, optionally with pasted images.
  Proposed changes require review and confirmation.
- `!dm ooc images` / `!dm ooc images remove <number>` / `!dm ooc images clear`
  — list or propose removing saved reference images.
- `!dm scene`, `!dm entity`, `!dm party` — manage tracked scenes, NPCs,
  and party membership; see the commands below.
- `!dm notes` — show the channel's campaign notes.
- `!dm notes set <text>` — replace the notes.
- `!dm notes clear` — remove the notes.
- `!dm history save` — save the channel's full conversation transcript. Each save is also
  stored under an incrementing number in `campaign_saves.json`.
- `!dm history saves` — list the numbered saves.
- `!dm history load <number>` — replace the live and saved transcript with that numbered save
  (e.g. `!dm history load 16`) and display its latest saved DM turn. Characters,
  tracking and notes are not changed.
- `!dm history show` — display the latest saved DM turn followed by a model-generated
  recap of the last saved transcript. The recap can contain mistakes.
- `!dm history clear` — start a fresh campaign in this channel, clearing saved
  and live history, notes, characters, pending checks, instructions, event
  overrides, OOC comments, saved images, scenes, entities, and party membership.
  The phase returns to character creation.
  DM privileges and the selected model are retained.
- `!dm history rewrite <instructions>` — ask the current model to propose a
  history rewrite. Review the preview, then use `!dm history rewrite confirm`
  or `!dm history rewrite cancel`. Long previews are sent as a text attachment,
  requiring the bot's **Attach Files** permission.
- `!dm instructions add <text>` — add guidance for future story responses.
- `!dm instructions show` / `!dm instructions clear` — display or clear that
  guidance.
- `!dm events overwrite <instructions>` — add a persistent story override and
  immediately generate and display a corrected current scene. The latest DM
  scene in the live transcript is replaced; use `!dm history save` to persist
  the corrected transcript. Overrides take precedence over conflicting past
  events, notes, and campaign instructions; newer overrides take precedence.
- `!dm events show` — generate a current-scene overview of characters, ongoing
  actions, and the setting using the recent transcript and campaign context.
- `!dm events list`, `!dm events remove <number>`, and `!dm events clear` —
  inspect, remove one, or clear the overrides. Resolve all pending checks
  before changing them. Removing an override does not undo a corrected scene.
- `!dm events overwrite --bypass-rules <instructions>` — also bypass the
  character-creation requirement while any override with this option remains.
  In this mode, overrides also take narrative precedence over conflicting
  character and campaign reference data. Roll requests still follow `!dm rolls`.
  Removing all bypass overrides restores normal rules.
- `!dm rolls` — show the campaign's roll frequency.
- `!dm rolls all` / `standard` / `limited` — set the roll frequency.
- `!dm state` — show the campaign's current phase.
- `!dm state creation` — return to character creation without resetting the
  campaign, characters, history, or pending checks. Players can also create
  characters without changing the phase.
- `!dm creation end` — end the initial character creation phase and start the
  prologue, even if no characters have been created.
- `!dm character skip [@user]` — exempt yourself or the mentioned player from
  character creation and required rolls.
- `!dm character require [@user]` — remove that exemption.
- `!dm character help` — show DM character-management commands for the creation phase.
- `!dm state advance` — advance from prologue through the chapters to epilogue.
  Individual chapters cannot be selected in reverse.
- `!dm xp @user <amount>` — award positive XP to that user's character.
  Levels advance automatically as cumulative XP reaches each threshold.

### Out-of-character comments

DMs can talk directly to the bot without creating story turns or resolving
pending rolls:

```text
!dm instruct Keep descriptions concise and emphasize exploration.
!dm instruct Set Aria's current health to 45.
!dm ooc confirm
!dm ooc show
```

Instructions sent with `!dm instruct` are saved as ongoing guidance only after
confirmation, even when the model proposes no other change. With `!dm ooc`,
comments without proposed changes or images are saved immediately; all others
are saved only after confirmation. Cancelling or an expired proposal does not
add them. Comments persist across
restarts and are included in story and scene requests. The bot is told not to
repeat a one-time change, but model responses can still be inaccurate. Use
`!dm ooc clear` followed by `!dm ooc clear confirm` to remove all comments.
A campaign reset also clears them.

The model can propose up to five changes per instruction: character health, mana, gold,
ability scores, XP or inventory; notes or instructions; event overrides and
the current scene; campaign phase; history; or scene, entity, and party tracking.
Specify the character's exact
name or Discord mention. The `--bypass-rules` flag must be explicitly present
in the comment to propose an event override that bypasses rules. If a request
combines a scene override, campaign reset, or history rewrite with another
change, request those changes separately. Attached images can accompany any
of these requests.

Review the preview, then use `!dm ooc confirm` or `!dm ooc cancel`. Only the
requesting DM can confirm, and they must still have DM privileges. Any DM can
cancel a proposal.
Confirm or cancel before sending another OOC comment. Proposals are kept in
memory only and are discarded on restart. Confirmation rejects and discards
a proposal if campaign data changed after its preview. Event changes require
all pending rolls to be resolved, and
preview the replacement scene. A history rewrite requires a second review and
confirmation with `!dm history rewrite confirm`, as for the normal rewrite
command. Changes are applied in preview order; if one fails, later changes
are skipped but earlier changes are not rolled back. Other existing command
validation and reset behavior still applies. The model cannot execute arbitrary
code or perform unsupported actions; review its interpretation before confirming.

OOC requests and relevant campaign context are sent to the configured
OpenRouter model; model calls may incur costs. Commands and responses are
visible in the channel, so do not include secrets.

### Campaign images

Paste or attach a PNG, JPEG, or WebP image to an instruction in the play
channel, for example:

```text
!dm instruct Set the story on the snowy northern road and use this map.
!dm ooc confirm
!dm ooc images
!dm ooc images remove 1
!dm ooc confirm
```

Paste the image into the same message as the instruction. Images are sent
to the model for the instruction and scene preview, and saved only after
confirmation. Up to five images, each at most 5 MiB, are stored in
`game_state.json` with the instruction as their description; they persist across
restarts and are sent with later OOC, story, and scene requests. Remove one by
number or propose removing all with `!dm ooc images clear`, then confirm.
Discord attachments remain visible in the channel even if cancelled or removed.
Existing local map paths are ignored; the old map commands have been removed.

Use an image-capable OpenRouter model in each active mode; the default free
model may not support images. Image requests can increase usage or cost, and
model interpretations may be inaccurate. Images and instructions are sent to
the provider and saved locally, so do not include sensitive information.

### Scenes, entities, and party

DMs can maintain multiple active scenes, reusable NPC entities, and a party
containing NPCs and existing player characters. For example:

```text
!dm scene create Northern road | A snowy mountain pass
!dm entity create Wolf | A grey wolf
!dm entity set Wolf | max_hp | 20
!dm entity set Wolf | hp | 15
!dm entity set Wolf | ac | 13
!dm entity set Wolf | stat:strength | 14
!dm entity set Wolf | skill:perception | 4
!dm entity set Wolf | inventory_add | Bone
!dm scene enter Northern road | Wolf
!dm scene enter Northern road | @player
!dm party add @player
!dm party add Wolf
!dm scene show
!dm scene show Northern road
!dm party
```

Mention the Discord user for a player character; use the entity name for an
NPC. Names are case-insensitively unique within scenes or within entities.
Creation activates a scene; `!dm scene activate <name>` and `!dm scene
deactivate <name>` change its active status. `!dm scene` lists scenes;
`!dm scene show` (or `!dm scene current`) shows all active scenes and their
members; `!dm scene show <name>` also works for inactive scenes.
`!dm scene describe <name> | <description>`, `!dm scene rename <name> |
<new name>`, `!dm scene enter <name> | <member>`, and `!dm scene leave <name> |
<member>` update one. `!dm scene delete <name>` removes a scene but not its
entities.

`!dm entity` lists NPCs and `!dm entity show <name>` shows details. The `set`
fields are `name`, `description`, `hp`, `max_hp`, `ac`, `stat:<name>`,
`skill:<name>`, `inventory_add`, and `inventory_drop`. Numeric HP and AC can
be set to `?` for unknown; stats and skills are integers and can be removed
with `remove`. NPC deletion removes it from all scenes and the party.
`!dm party add <member>` and `!dm party remove <member>` change the roster.
Player entries refer to their existing character sheet, not a copied set of
stats; deleting a character removes its scene and party memberships.
Descriptions and names must be single-line and cannot contain `|`.

Scene, entity, and party data are saved automatically in `game_state.json` and
included in story and OOC context; scene overviews also receive them. When
tracking is enabled, story models can use OpenRouter tools to update this
data, character gold, XP, level, mana, abilities, inventory and skills, and
the current HP of a player or NPC after resolved damage or healing.
HP is bounded by zero and the known maximum; unknown NPC HP must be set first.
The model can create an established NPC or scene and add a character to that
scene before applying health changes. The model gets one batch of tool calls per
turn; the bot orders the batch (creations, then edits, then health changes),
applies every valid call, and skips invalid ones without another model round.
Health targets and scene names accept unambiguous partial matches, and entering
an unrecorded scene creates it. Repeating an automatic
scene activation or membership update that is already satisfied is harmless.
The bot posts only the tracking changes after successful tool updates.
Pending checks must resolve before tool changes apply.
The model is instructed to use recorded stats and inventory, but its judgments
and updates can be wrong: review the dashboard and correct mistakes with DM
commands. When tracking is enabled, before a story turn with no active scene,
the model uses the action, campaign
context, and history to create or reactivate a scene. If it cannot determine
the location, it asks for one rather than inventing it; a completed roll remains
saved, and the player can reply with the location to continue. For ambiguous
actions, the model is instructed to make a plausible interpretation and state its
assumption, without inventing tracked stats, inventory, or rolls.
With tracking enabled, a separate scene-selection request is also made after a
completed story turn if no scene is active, and for a confirmed DM event
override. Selection can create or reactivate a scene and may be inaccurate;
DMs can correct scene records with the commands above. For an OOC override,
selection happens after confirmation. Invalid selections are retried once and
requests may increase cost. Select models supporting OpenRouter function
calling with a forced tool choice and JSON responses; not every free model
supports these features.
Valid tool changes are saved before the story turn is recorded; invalid
individual calls are skipped. Story history still requires a manual save.
Story generation, tracking retries, and automatic scene selection share a
60-second deadline per turn. If tracking or selection fails or times out, the
bot attempts a plain fallback reply as described below. Automatic scene selection also has a
60-second deadline when invoked separately for a DM override.

### Creating a character

In the configured play channel, each player can create one character, including
after the campaign has started. For example:

```text
!character create Aria | Wizard | 10 14 12 18 13 8 | Silver-haired, with a green cloak | Elf | Former royal cartographer | Curious and loyal
!character sheet
```

The fields in that command are, in order:

| Field | Example | Meaning |
| --- | --- | --- |
| Name | Aria | The character's name. |
| Class | Wizard | The character's class. |
| Ability scores | 10 14 12 18 13 8 | The six scores, in the order below. |
| Description | Silver-haired, with a green cloak | What the character looks like. |
| Race | Elf | The character's race. |
| Background | Former royal cartographer | The character's past, origins, or former occupation. |
| Personality | Curious and loyal | How the character tends to think and behave. |

The six scores are strength, dexterity, constitution, intelligence, wisdom,
and charisma, in that order. Choose each independently from 1–30. Classes are
barbarian, bard, cleric, druid, fighter, monk, paladin, ranger, rogue,
sorcerer, warlock, and wizard. Players without a character cannot send story
actions until they create one or a GM grants an exemption. Creating a character
removes the player's exemption and restores normal roll rules.

Description, race, and background are required; personality is optional. Use
`|` to separate fields. For example, without a personality:

```text
!character create Aria | Wizard | 10 14 12 18 13 8 | Silver-haired | Elf | Cartographer
```

Don't use `|` inside a detail when creating a character. Each detail must fit on
one line. Description, race, background, and personality can each be up to
1,000 characters. Discord's message limit still
applies to the entire command. Players can add or replace their
description and personality later, including for characters created before
this feature. Existing saved characters are unaffected by the new requirements:

```text
!character description Silver-haired, with a green cloak
!character personality Curious, cautious, and loyal
!character image          (attach a PNG, JPEG, or WebP up to 5 MiB)
!character image clear
!character image <@user>  (DMs only: set another player's image)
!character sheet
```

A character's image is stored separately from its text description and is
shown with `!character stats`.

These details are saved automatically in the character sheet and included in
future story requests. The model may still make mistakes. Commands and sheets
are visible in the channel. At any point in the campaign, a DM can use `!dm character list|show|set` (create and delete are creation-only) to edit race,
background, and other fields as described below.

`!character stats` and `!character sheet` show your current health, mana, gold,
experience, ability scores, and other character details. `!character list`
lists campaign characters. To permanently delete your own character, use
`!character delete` followed by `!character delete confirm`; resolve any
pending check first. Deletion does not erase past campaign history.
`!character edit` is not implemented; use the description and personality
commands above to change those fields.

### Narration and tracking modes

Tracking is **off** by default: the bot gives plain narrative replies with no tool calls, so it is fast and cannot hit tracking errors. Use `!dm tracking on` for combat or whenever you want HP, entities and scenes updated automatically, and `!dm tracking off` to return to plain narration. `!dm tracking` shows the current mode. The setting is saved per channel. Manual `!dm scene`, `!dm entity` and `!dm party` commands work in either mode.

### Model request logging

Every request sent to a model and every response (message roles and content, tools, tool-call arguments, finish reason, token usage, and error bodies) is written to `logs/model_io.log`, numbered `REQUEST #n` / `RESPONSE #n`. Use it to see why a model returned bad JSON. Long fields are clipped at 6000 characters (`MODEL_IO_MAX_CHARS`); set `LOG_MODEL_IO=false` to turn it off. The file contains player messages and prompts, so treat it as private.

### Acting for another character and fallback replies

Members with DM privileges can act for a player's character with `!dm act @player | action`. The action is narrated as that character. If it needs a check, the bot pings the assigned player, who rolls with `!character roll <ability>`; the roll resolves the saved action.

If tracking updates or scene selection fail or hang (60 seconds), the bot makes
one plain DM request without tracking tools (30 second limit) and replies from
the context it has. Failed tool updates are discarded; a scene selected before
the tracking attempt can still be saved. If the fallback also fails, retry.

### DM character management

During the character-creation phase, a DM can review and manage each player's
one saved character. Use `!dm state creation` to return to this phase without
resetting the campaign. For example:

```text
!dm character list
!dm character show @user
!dm character create @user | Aria | Wizard | 10 14 12 18 13 8 | Silver-haired | Elf | Cartographer | Curious
!dm character set @user | race | Corvum
!dm character set @user | intelligence | 18
!dm character set @user | inventory_add | Silver Key
!dm character set @user | inventory_drop | Silver Key
!dm character set @user | inventory | ["Quarterstaff", "Spellbook"]
!dm character set @user | learned_abilities | ["Arcane Bolt"]
!dm character delete @user confirm
```

Replace `@user` with a Discord mention. Deletion is permanent, removes the
character from scenes and the party, and requires confirmation. Editing or
deleting a character with a pending check is blocked until it is resolved.
`!dm character help` lists all editable fields. Inventory and learned abilities
can be replaced with JSON arrays; `[]` clears them. Class and ability changes
must remain compatible with the character's current learned abilities and HP
or mana. Reduce those first if needed. Class changes do not replace inventory.

Health and mana maxima can be set using `max_health` and `max_mana`, or reset to
their ability-derived values using `default`; lower current health or mana
first if necessary. XP and level are edited independently. The Discord owner is
not editable; to change owners, delete and recreate the character. DM-created
characters use the DM's configured player API key, if any, for equipment
extraction; otherwise they use the bot's configured key.

### Inventory and progression

Players can manage their own inventory in the play channel:

```text
!character inventory
!character inventory add Silver Key
!character inventory drop Silver Key
```

`!character inventory show` also displays the inventory. Item names must fit
on one line and be at most 100 characters. Duplicate items are allowed; dropping
an item removes one matching copy, ignoring case. Inventories display repeated
items as quantities (for example, `20x Bolt`); individual copies remain tracked.
After the starter kit, items
are player-entered, not validated against the world or automatically awarded by
the model.

New characters receive their class's starter kit automatically, using the first
option in each equipment choice. Where that option allows any martial weapon,
the starter kit uses a longsword; the warlock's additional simple weapon is a
club. Players can customize their equipment with the inventory commands above.
After a character is created, the bot shows these commands so the player can
immediately add or drop starting items.
Packs are tracked as single items, while ammunition and other repeated items
are recorded individually. Existing characters' inventories are not changed.

During creation, the configured model examines the description and background
for items the character currently possesses and adds them to the starter kit.
To replace a starter item, explicitly name both items, for example:

```text
!character create Borin | Barbarian | 16 12 14 10 10 8 | Broad-shouldered | Dwarf | My special maul replaces my Greataxe
``` 

The model may miss or misinterpret items; check `!character inventory` and
correct it with the inventory commands. This makes an additional OpenRouter
request using the current model and the player's key if configured, and may
incur cost. An invalid equipment response is retried once. If the second response
suggests additions not present in the description or background, those additions
are ignored and the player is warned to check their inventory. If the request
fails or the response is otherwise invalid, no character is saved; retry creation.
Description and background text are sent to the
model provider, so do not include sensitive information.

A DM awards XP using `!dm xp @user <amount>`. Cumulative thresholds for levels
1–20 are 0, 300, 900, 2,700, 6,500, 14,000, 23,000, 34,000, 48,000,
64,000, 85,000, 100,000, 120,000, 140,000, 165,000, 195,000, 225,000,
265,000, 305,000, and 355,000 XP. Awards can grant multiple levels at once;
levels stop at 20, and unused choices remain available.

Each level, including level 1, grants one skill **or** spell choice:

```text
!character skills
!character learn Arcane Bolt
```

The list includes general adventuring skills and homebrew choices for the
character's class; learn each choice only once. Existing characters receive one
choice per existing level up to 20; any existing level above 20 is preserved,
but the catalog has 20 choices per class. Inventory, XP, level, and learned choices persist
across restarts and appear on the sheet and in story context. Skills and spells
are recorded for the DM to adjudicate: the bot does not enforce spell effects,
uses, mana costs, or full D&D class progression.

To roll an ability check when needed, use:

```text
!character roll intelligence
```

This is a simple homebrew system, not full D&D combat: each ability modifier is
`(score - 10) // 2`; maximum health is `max(1, 100 + 5 * constitution modifier)`
and maximum mana is `max(0, 50 + 5 * intelligence modifier)`. Checks roll a d20
plus the chosen ability's modifier. Character sheets are included in DM model
context, and bot-rolled checks are included in subsequent conversation history.
The model may update HP through the tracking tools after resolved damage or
healing. It does not automatically apply mana costs or other character stats.
The default `standard` roll frequency requests checks for uncertain,
consequential actions. `all` requests a check for every in-character action,
including dialogue, but not out-of-character discussion; submit one action per
message in this mode. `limited` requests checks only for uncertain actions or
decisions pivotal to major events. The setting is saved per campaign; changing
it does not cancel checks already pending.

The acting player must use the requested `!character roll <ability>` command,
and the bot automatically resolves the pending action after the roll. If
resolution fails, retry the same roll command; the saved roll is reused, not
rolled again. That player cannot continue without rolling; other players can
still act. Pending checks and rolls persist across restarts, while conversation
history still requires a manual save. Manual rolls without a pending check do
not trigger a story response.
The model decides whether a check is needed and can make mistakes, so the
frequency setting is guidance rather than a guaranteed rules engine. Configured
models must support OpenRouter's JSON response format and tool calling.
Event overrides guide future model responses; models may not always follow
them. They do not modify saved character data, campaign phase, or past Discord
messages. The corrected scene replaces the latest DM scene in the live transcript
but is not saved to history until `!dm history save`; the override itself is
saved immediately. `!dm history show` summarizes saved history, and the
separate history rewrite feature can revise older entries. Event correction
and scene overview each make model requests and may incur costs.
Without `--bypass-rules`, enforced character and roll rules still take precedence
over conflicting overrides. Even with bypass, the required response format is
enforced. Model tool calls can still update HP and campaign tracking.
If a story response is empty, truncated, or invalid, the bot retries once with
an explicit JSON instruction. A retry makes another model request and may cost
more; if it fails, the turn is not saved and the player can retry or a GM can
switch models.
Exempt players never receive a pending check, even in `all` mode. If the model
requests one anyway, the bot retries within the same one-retry limit and ignores
the check if the retry still requests one. The model can also mistakenly mention a roll in its narrative;
the no-roll instruction is guidance, not a guarantee about its wording.
LanternKeeper is prompted to use standard D&D rules for narration and rulings
where they do not conflict with the implemented homebrew mechanics, while
encouraging creative actions. The model's rule interpretations are not enforced
by the bot; the DM can make the final ruling.

Characters, exemptions, and campaign phase save automatically to `game_state.json` beside
the script and are restored on restart. Campaign instructions are also saved
there and included in future story requests; they are separate from notes.

Notes are sent to the model as campaign context and saved in
`campaign_notes.json` beside the script. Commands and notes are visible in the
play channel, so do not put GM secrets or sensitive information there.
Notes are saved automatically in `campaign_notes.json`. History is saved only
when a GM uses `!dm history save`, in `campaign_history.json` beside the script.
`!dm history clear` resets only the current channel's campaign. It does not
delete Discord messages or separately created backups. If
the bot reports an incomplete reset, fix the storage error and retry the command.
Save first to include recent turns in `!dm history show`. Long histories and
retries after incomplete responses require multiple model requests, which may
increase cost; the saved transcript is sent to the configured model provider.
Long recaps are sent as multiple Discord messages and carried forward without
the previous 4,000-character limit, which can increase context usage and cost.
Both files contain campaign text; keep them private and back them up as needed.
History rewrites include unsaved turns and, once confirmed, save the full
revised transcript and update the current model context. They change entry
text only, not entry order or speakers; long transcripts are processed in
separate batches and incur model requests. An individual serialized entry over
6,000 characters is rejected rather than truncated. Rewrites are blocked while
checks are pending, and a preview
expires if history changes or the bot restarts. They do not change Discord
messages, notes, character sheets, or game state. Preview text and instructions
and preview attachments are visible in the play channel.
After a restart, the saved transcript is restored and only recent turns are sent
to the model. Turns since the last save are lost on restart. Model selections
reset to acting mode when the bot restarts. Application logs include model, timing, token usage when available, and finish
reason. The separate model I/O log can include prompt and response text.
Free models may be rate-limited or temporarily unavailable; choose another
model with `OPENROUTER_MODEL` if needed.

### Project structure

- `main.py` starts the bot and registers its Discord events.
- `message_handlers.py` handles Discord events, message routing, and story requests.
- `story_management.py` handles DM commands, campaign history, and scene management.
- `ooc_management.py` handles OOC comments, previews, and confirmed character changes.
- `campaign_images.py` validates and formats attached campaign reference images.
- `campaign_tracking.py` manages scenes, entities, party membership, and model tools.
- `character_management.py` handles character commands and character summaries.
- `bot_context.py` holds configuration, shared runtime state, and JSON persistence.
- `gamestate.py` and `character_options.py` define game rules and character data.
- `starter_kits.py` defines the initial inventory for each class.
- `message_utils.py` provides Discord message splitting.

