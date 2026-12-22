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
$env:AUTO_CAPTURE_GENERATED = "false"
.\.venv\Scripts\python.exe -m unittest -q test_core test_main test_telemetry test_desktop
```

## Project structure

- `core/` contains frontend-independent game state, character and tracking
  operations, story prompt assembly, and history rewriting. Importing it does
  not initialize Discord or require Discord credentials.
- `src/discord_frontend/` contains Discord events, commands, configuration,
  persistence, and turn orchestration. `main.py` remains the Discord entry point.
- `dm_app/` contains the separate desktop engine, session storage, and PySide6
  interface; its core does not import Qt or Discord.
- `Campaigns/`, `.env`, and `logs/` remain at the project root.

## Desktop application

The separate PySide6 application does not require Discord credentials:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m dm_app
```

Select an existing campaign directory, then choose Player or DM mode.
**This is a trusted-local display setting, not authentication**: anyone who can
access this computer or the campaign files can choose DM mode or read those
files. Player mode hides the DM browser, model controls, usage and scene
details. Do not use it to protect secrets from local users. Character selection
is also local and is not tied to Discord identity.

The desktop session is saved separately to
`DynamicContent/desktop/session.json`; it neither imports nor changes Discord
channel sessions. Use Save and avoid opening the same desktop session in two
processes at once. BaseCanon and the campaign browser are read-only; approved
campaign content is used for model context. Set `OPENROUTER_API_KEY` in `.env`
for narration; `OPENROUTER_MODEL` selects the initial model. The DM can change
the model in the toolbar. Usage is shown for the latest request when the
provider supplies it.

Enter `!help` for desktop commands. Create a character using
`!character create Name | Class | STR DEX CON INT WIS CHA | Description | Race | Background`;
roll with `!roll strength` (or another ability). The roll is added to the
conversation; submit another action to continue. DMs can use the existing
`!dm scene`, `!dm entity`, and `!dm party` tracking commands, and select a
scene image. Scene and party commands accept an exact character name; if a
character and entity have the same name, rename the entity to disambiguate.
Desktop narration streams but does not automatically apply model
state changes, enforce pending checks, or implement the complete Discord
command set. Conditions are not currently tracked. Review model rulings and
update tracked state explicitly. Entity details are DM-only. Scene images are
private until the DM explicitly selects **Share image with players**; selecting
a different image makes it private again. The chat history is shared between
local modes, so do not put DM secrets in chat.

## Campaign file layout

- `Campaigns/<CampaignName>/BaseCanon/` contains durable campaign reference
  material, such as character sheets, canonical stories, and images. It is the
  primary model context.
- `Campaigns/<CampaignName>/DynamicContent/` contains content generated or
  changed during gameplay, including campaign notes, history, saved history
  snapshots, and game state.
- Each campaign has `BaseCanon/characters/{pcs,npcs}`, `factions/`,
  `locations/{regions,settlements,sites}`, `lore/`, `items/`, `plot/quests/`,
  `encounters/`, and `rules/`. Missing template files and directories are
  created without replacing existing canon.
- Runtime notes, game state, and runtime snapshots live under
  `DynamicContent/state/`; transcripts and numbered history saves live under
  `DynamicContent/sessions/`. Review entries live under
  `DynamicContent/generated/{npcs,locations,lore}/` and `deltas/`.
  - Review entries belong to their campaign and are not copied by the
    channel-specific `!dm campaign save` command.
- Stop older bot processes before upgrading. On the first load of each existing
  campaign, its old `DynamicContent/` root JSON files are copied to these
  subdirectories without deleting the originals or replacing existing
  destinations. Existing destinations take precedence; a conflict is logged.
  `.layout-copy-complete` marks completion, so old files are not recopied after
  a later deletion. The old copies are not kept in sync.
- JSON files in the project root or its `DynamicContent/` directory are not
  automatically moved or read; campaign data is read from the active campaign.

The local First Campaign includes filled examples for every campaign folder.
See `Campaigns/First Campaign/README.md` for the template inventory and copying
instructions. Public canon examples are selectable model context; replace them
before using a different setting. Generated/delta samples remain unreviewed,
and `example_*.json` files do not replace active runtime storage. Campaign files
remain git-ignored, so back up these templates locally if you want to reuse them.

### Campaign metadata and private canon

`BaseCanon/campaign.yaml` is read on each request. It accepts only the following
optional fields (unknown or duplicate keys are errors):

```yaml
name: Northlands
description: A frontier campaign
system: D&D 5e
tone: Hopeful adventure
safety:
  lines: [graphic violence]
  veils: [romance]
```

The four text fields are limited to 4,000 characters each. `lines` and `veils`
are lists of at most 50 nonempty strings, each at most 500 characters. The
configuration is sent to the model as campaign context; model compliance is
not guaranteed.

Files named `secrets.md` or `secrets.txt` are excluded from model context.
To exclude another entire Markdown or text file, start it with:

```yaml
---
visibility: dm
---
```

`dm-only` and `private` are also accepted; `public` is the default. Malformed
front matter fails closed. Put public and secret material in separate files:
the bot cannot identify unmarked secrets within public text, images, player
messages, notes, or prior transcripts. It cannot guarantee that a model will
not infer or reveal information provided elsewhere. DM commands and their
replies are visible to everyone in the play channel, not only DMs.

### Adding BaseCanon context

1. Use `!dm campaign create <name>` or load the campaign you want to edit.
2. On the machine running the bot, open `Campaigns\<name>\BaseCanon\` and add
   UTF-8 `.md` or `.txt` files. For example:

   ```text
   BaseCanon/
     campaign.yaml
     overview.md
     characters/pcs/Aria.md
     characters/npcs/Mayor.md
     locations/settlements/Ashford.md
     images/Ashford map.md
     images/Ashford map.webp
   ```

3. Put broadly relevant setting, starting story, and house rules in `overview.md`.
   Put character backstories and other focused material in files named after the
   character, place, or subject. For example, `characters/pcs/Aria.md` might say
   `Aria is a former royal cartographer seeking her missing mentor.`
4. Changes are read on the next request; no restart is needed. The loader always
   selects `overview.md` or `overview.txt`, then selects other files when their
   complete filename stem matches the request, a saved character name, or an active
   scene name (case-insensitive; spaces, hyphens, and underscores are interchangeable).
   For example, mention `Ashford map` to select `Ashford map.md`. Filenames are
   labels only; folder names do not make a file load automatically.

Selected excerpts are supplied to story, `!dm direct`, and OOC model requests;
character creation's equipment extraction also receives matching character
context. Text canon does not automatically create characters or modify their
saved stats or inventory; a DM can explicitly import a JSON sheet as described
under **DM character management**. Character descriptions and backgrounds,
not canon files, remain the evidence for inferred starting equipment. Enforced
rules, current character stats, and existing event-override behavior still apply.

For an image, put a `.png`, `.jpg`, `.jpeg`, or `.webp` in an `images` folder
with a same-named `.md` or `.txt` description. Select it by mentioning its stem.
Vision models receive the image and description; text-only models receive the
description. Images are limited to 5 MiB each and at most five total, including
existing saved or attached campaign images. Files such as PDFs and standalone
images without descriptions are not loaded or OCR'd.

Selected text is capped at 16,000 characters per request, including file labels;
each text file is limited to 65,536 bytes. Truncation and omitted images are
logged; selected unreadable, invalid UTF-8, oversized, or invalid image files
cause the request to fail with an error. Avoid symlinks in `BaseCanon`.
Everything selected can be sent to OpenRouter and its providers, logged, and
potentially revealed in model responses. Do not store credentials in campaign
files; only properly flagged private files are excluded from canon loading.

### Generated content and deltas

DMs can submit generated material for review. These commands do not change
BaseCanon:

```text
!dm generated add npcs | Mira | A traveling smith.
!dm generated list npcs unreviewed
!dm generated show npcs | <id>
!dm generated review npcs | <id> | approve
!dm generated review npcs | <id1>, <id2> | approve
!dm generated review npcs approve all
!dm delta add locations/sites/Tower.md | Tower fire | The tower burned.
!dm delta list unreviewed
!dm delta show <id>
!dm delta review <id> | approve
```

Generated kinds are `npcs`, `locations`, and `lore`; decisions are `approve`
or `reject`. Bulk approval can select comma-separated IDs, or all unreviewed
entries of one kind with `!dm generated review <kind> approve all` (also
`!dm generated review <kind> | all | approve`). Previously rejected entries
are not included in "all". Lists default to unreviewed entries. A delta must reference an
existing public Markdown or text file within BaseCanon; it describes a current
world change without modifying that file. Only approved entries enter model
context, when their name or the delta target's filename matches the current
request, a player name, or an active scene. Approved deltas are layered over
the canon baseline; enforced rules, saved character stats, and existing DM
event overrides still apply. Review entries are capped at 8,000 context
characters per request, and omissions are logged. Newer matching entries take
priority within that budget; later deltas supersede conflicting older changes
to the same target.

Set `AUTO_CAPTURE_GENERATED=true` to make an additional model request after
completed story turns to suggest named NPCs, locations, and lore. Suggestions
are unreviewed and excluded from context until approved. Extraction can add
latency and cost, may miss or misclassify details, and reports failures after
the story is delivered.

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
| `OPENROUTER_TEXT_ONLY_MODELS` | Comma-separated models that cannot receive images; defaults to `meta-llama/llama-3.1-70b-instruct,gryphe/mythomax-l2-13b,cognitivecomputations/dolphin-mistral-24b-venice-edition`. |
| `OPENROUTER_STRICT_ROLE_MODELS` | Comma-separated models requiring alternating roles; default `gryphe/mythomax-l2-13b`. |
| `DISCORD_MEMBERS_INTENT` | Set to `true` and enable Server Members Intent in Discord for `!dm privileges list`. |
| `AUTO_CAPTURE_GENERATED` | Set to `true` to request review candidates after story turns; off by default. |
| `LOG_RAW_PROMPTS` | Persist redacted submitted messages, tool schemas and responses in LLM traces; default `false`. |
| `LOG_LLM_BLOBS` | Write redacted oversized payloads to trace blobs; default `false`. Requires raw logging for messages/tools/responses. |
| `LLM_TRACE_INLINE_CHARS` | Inline payload limit; default `65536`, minimum `256`. Larger fields are hashed/omitted unless blobs are enabled. |
| `LLM_TRACE_ARCHIVE_DAYS` | Gzip daily trace files after this many UTC days; default `7`. |
| `LLM_TRACE_RETENTION_DAYS` | Delete expired traces, blobs, and indexed metrics; default `90`, at least the archive interval. |
| `OPENROUTER_MAX_RETRIES` | Additional audited HTTP attempts for connection errors, 408/409/429, or 5xx; default `2`. |

Model calls send player messages and campaign context to OpenRouter and its
model providers and can incur charges. Requests, responses, and errors can
contain private information. The files `game_state.json`, `campaign_notes.json`,
`campaign_history.json`, `campaign_saves.json`, campaign backups, images, and
`logs/` can contain player information or campaign content. Back them up
privately. Audit metadata is always recorded; raw prompt/response persistence is
off by default. Old `lanternkeeper.log` and `model_io.log` files are not modified
or cleaned automatically and may contain unredacted historical content.

The `.gitignore` uses a root-level allowlist: Python source, this README,
`requirements.txt`, `.env.example`, `.gitignore`, and named First Campaign
template files are included; runtime data, personal campaigns, maps, and other
files are ignored by default. Copy the example campaign before playing so its
tracked templates remain examples. Review source and any deliberately added
exceptions for secrets and personal information before publishing. Ignore rules
do not remove files already tracked, and force-adding bypasses them. Inspect
`git status --short` and `git diff --cached` before every push. If secrets have
already been committed or shared, revoke/rotate them and address the Git history
before publishing; ignoring a file does not erase it.

Set `OPENROUTER_PLANNING_MODEL` to a second OpenRouter model ID to enable
planning mode. `OPENROUTER_MODEL` remains the acting model. Choose
specific model IDs rather than `openrouter/free` when comparing responses.

Text-only models receive saved image descriptions, not image data. If another
model rejects image input with OpenRouter's specific no-image-endpoints error,
the bot logs a warning and retries once with descriptions only. Saved images
are retained for vision-capable models; unrelated errors still propagate.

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
- `!dm campaign create <name>` — create a campaign folder with `BaseCanon/` and
  `DynamicContent/` and make it active.
- `!dm campaign save <name>` — save this channel's campaign state, notes,
  history, numbered saves, and live transcript into the named campaign.
- `!dm campaign load <name>` — load the named campaign's saved data for this
  channel. Resolve pending checks first.
- `!dm campaign list` — list created campaigns and mark the active one.
  If Discord disconnects while sending a campaign-command confirmation, the
  operation may already have completed. Check the logs and use this command
  after reconnecting before trying again.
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

Story prompts ask the model to continue from recent events rather than replay a
scene. If a reply repeats a long verbatim passage from recent DM narration, the
bot retries once without saving staged changes. If the retry also repeats, it
reports the problem without saving the turn. Explicit requests to repeat or recap
a previous response are allowed. This check catches close textual reuse, not
every paraphrased or conceptually repeated scene; models can still make continuity
mistakes. Existing campaign history is not rewritten.

### Centralized model audit and request counters

- `logs/app.log`: credential-redacted operational messages, queued to a rotating
  writer (10 MiB, five backups). Model payloads are not written by the HTTP logger.
- `logs/llm_traces/YYYY-MM-DD.jsonl`: append-only UTC audit events. Each call has
  one durable `started` event before SDK submission and one finalized
  `success`/`error` event. They share a `trace_id`; inspection coalesces them into
  one logical call. A crash can leave only `started`, never a fabricated success.
- `logs/telemetry.sqlite`: one upserted row per call and per Discord request,
  with request/time/route-model indexes. A queued worker performs JSONL and SQLite
  disk I/O off the Discord event loop. A failed start write prevents submission
  and is explicitly logged; final-write errors are not silently discarded.
- `logs/llm_traces/blobs/`: optional redacted overflow payloads, referenced by hash.

Every HTTP attempt counts, including explicit SDK-equivalent retries, model
fallbacks, validation retries, tool-loop followups, timeouts and cancellations.
`call_index` increases within the request. Retry and tool-loop flags can overlap;
route/model breakdowns count actual calls, not just successful story turns.
Routes include `worldgen` (scene selection), `tavern_chat` (narration),
`state_extract` (split-model tracking, equipment/gold/generated extraction),
`dm_direct`, `dm_ooc`, history, scene description, and image generation.
Call status describes the SDK/stream outcome: a successfully returned response
that later fails gameplay validation remains a successful HTTP call, while its
replacement is marked as a retry. Reasoning and cached tokens are subsets of
completion and prompt tokens; they are not added to totals twice.

The centralized wrapper records the exact submitted messages hash after metadata,
image and role normalization. `canon_ids_json` identifies selected BaseCanon files
and approved DynamicContent entry files, including fallback narration. Private
canon filtering still applies. Raw messages, responses and schemas are stored
only with `LOG_RAW_PROMPTS=true` and are redacted first. Authorization fields,
Bearer credentials, known bot/player keys and `sk-or-` key patterns are removed.
Keys have only SHA-256 fingerprints (16 hex characters); `is_byok` means a
player's OpenRouter key override was used, not necessarily provider-level BYOK.
Key-setup messages and all key-exchange DMs never enter request or call traces.
Redaction does not anonymize players or remove unmarked campaign secrets.

Usage comes from OpenRouter's returned accounting, including reasoning/cached
tokens, credit cost, generation ID, and provider when supplied. Unavailable
accounting remains `NULL`, not a guessed cost; summary totals sum known values
only. The CLI also reports calls with unknown costs. No extra generation lookup
requests are made. For streaming, consume the stream within `async with` and
request usage from OpenRouter (`stream_options={"include_usage": True}`).
Aborted/incomplete streams and streams missing usage finalize as `error`.

`ContextVar` scopes wrap accepted guild messages and slash review handlers and
reset in `finally`. `asyncio.wait_for` tasks inherit the request. Any future
detached model task must be created with
`core.request_tracker.spawn_request_task(coroutine, audit_store)` before the
handler exits; it keeps the parent summary open until child work finishes.

In the configured play channel, DMs (delegated DM privileges or Manage Server/
Administrator) can use `/usage request [request_id]` and `/trace <trace_id>`.
Results are ephemeral, scoped to that guild/channel, and never posted publicly.
Commands are synced at startup; the bot needs Discord's `applications.commands`
scope. Omit the request ID to review the latest non-review interaction.

Offline, without loading Discord configuration or keys:

```powershell
python .\scripts\inspect_telemetry.py top --limit 10
python .\scripts\inspect_telemetry.py totals --by all
python .\scripts\inspect_telemetry.py lookup --request-id REQUEST_ID
python .\scripts\inspect_telemetry.py lookup --trace-id TRACE_ID
```

`totals --by route|model|date` changes aggregation. `--logs-dir` before the
subcommand selects another log directory. Rotation/retention runs at startup
and on the first write of each UTC day; old traces are compressed, then deleted
at the retention threshold along with old SQLite rows and blobs. These local
files are sensitive, not tamper-proof or encrypted; restrict filesystem access
and back them up privately. A JSONL/SQLite write interrupted between stores is
not a cross-file transaction; the durable JSONL event remains available.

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
!dm character import @user | Aria.json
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
can be replaced with JSON arrays; `[]` clears them. For normally created
characters, class and ability changes must remain compatible with the current
learned abilities. Imported characters allow custom abilities as described below.
HP and mana must remain within their maxima; reduce them first if needed. Class
changes do not replace inventory.

Health and mana maxima can be set using `max_health` and `max_mana`, or reset to
their ability-derived values using `default`; lower current health or mana
first if necessary. XP and level are edited independently. The Discord owner is
not editable; to change owners, delete and recreate the character. DM-created
characters use the DM's configured player API key, if any, for equipment
extraction; otherwise they use the bot's configured key.

#### Importing a BaseCanon character

Create `Campaigns\<campaign>\BaseCanon\characters\pcs\Aria.json` as UTF-8 JSON
(the older `characters\Aria.json` location is also supported):

```json
{
  "name": "Aria",
  "class": "wizard",
  "scores": [10, 14, 12, 18, 13, 8],
  "description": "Silver-haired, with a green cloak",
  "race": "Elf",
  "background": "Former royal cartographer",
  "personality": "Curious and loyal",
  "inventory": ["Quarterstaff", "Spellbook"]
}
```

In the character-creation phase, a DM runs
`!dm character import @user | Aria.json`, replacing `@user` with a Discord
mention. The six scores are STR, DEX, CON, INT, WIS, CHA; the same class and
stat validation used by `!dm character create` applies. `name`, `class`,
`scores`, `description`, `race`, and `background` are required. Optional
fields are `personality`, `alignment`, `health`, `mana`, `experience`, `level`,
`inventory`, `gold`, `learned_abilities`, `max_health_override`, and
`max_mana_override`, `initiative`, and `speed`. Unknown fields are rejected.
Initiative defaults to the Dexterity modifier and speed to 30; both are saved
with the character, including for previously saved characters when next saved.
If `inventory` is omitted,
the existing starter kit and equipment-extraction process is used; an explicit
array, including `[]`, is used as written.

Imports may specify any number of custom `learned_abilities`, including names
outside the class list. Each must be a nonempty, single-line string of at most
100 characters. These are stored as descriptions, not automatically implemented
mechanical effects. The normal `!character learn` command still offers only the
class list and follows its existing level-based progression. A DM may also edit
an imported character's custom abilities using `!dm character set`.

If imported `health` or `mana` exceeds its ability-derived maximum and the
corresponding maximum override is absent or `null`, the import sets that maximum
override to the supplied current value. An explicit lower maximum is rejected;
negative or non-integer values remain invalid. Imported maxima persist with the
character and can later be changed through the normal DM controls.

An import for a user with a character first previews the replacement. The same
DM must confirm with `!dm character import @user | Aria.json | confirm` within
10 minutes. Replacement permanently removes the old character from the party
and scenes; pending checks must be resolved first. If the sheet, campaign, or
game state changes after the preview, request a new preview. The JSON file
is not changed or automatically reimported, and edits to it do not change saved
gameplay state. JSON sheets are for import, not model reference context; add a
same-named `.md` file separately for narrative details.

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

Characters, exemptions, and campaign phase save automatically to
`DynamicContent/state/game_state.json` and are restored on restart. Campaign instructions are also saved
there and included in future story requests; they are separate from notes.

Notes are sent to the model as campaign context and saved in
`DynamicContent/state/campaign_notes.json`. Commands and notes are visible in the
play channel, so do not put GM secrets or sensitive information there.
Notes are saved automatically in `campaign_notes.json`. History is saved only
when a GM uses `!dm history save`, in `DynamicContent/sessions/campaign_history.json`.
`!dm history clear` resets only the current channel's campaign. It does not
delete Discord messages, separately created backups, or generated-content
and delta review entries. If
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

### Source modules

- `main.py` starts the Discord bot and registers its events.
- `src/discord_frontend/message_handlers.py` routes messages and story requests.
- `src/discord_frontend/story_management.py` dispatches DM commands through a
  command tree and visitor; its handlers and `ooc_management.py` handle DM and
  OOC actions. `character_management.py` handles character commands.
- `src/discord_frontend/bot_context.py` holds configuration, runtime state, and
  JSON persistence; `campaign_tracking.py` handles Discord tracking commands.
- `core/gamestate.py`, `character_options.py`, and `starter_kits.py` define
  game rules and character data.
- `core/character_management.py`, `campaign_tracking.py`, and
  `story_management.py` provide shared game and story operations.
- `core/campaign_images.py` validates and formats campaign reference images;
  `core/message_utils.py` provides message formatting and splitting.

