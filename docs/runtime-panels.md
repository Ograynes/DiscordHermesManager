# Native Discord runtime panels

Use a non-production Hermes profile and Discord test guild first. Run the [provisioning bootstrap](bootstrap.md) in that profile, assign its exact Hermes Manager role to authorized humans, and configure Hermes’s native Discord gateway for **the same bot/application** through Hermes’s normal local credential setup. This in-process plugin requires the native `register_platform_handler` and `spawn_task` APIs and discord.py 2.7.1 as shipped by the tested Hermes 0.23.4 checkout. No new slash commands, OAuth scopes, or credentials are needed. The native gateway has its own configuration and allowlists; the panel role does not grant or constrain regular Hermes chat or slash commands.

The handler registration is public; the data projections use Hermes CLI internals because the plugin context does not expose scoped config and board summaries. Re-run the native tests before upgrading Hermes. An incompatible data API makes the affected panel unavailable rather than selecting another store.

When the native gateway is ready, the plugin mounts one Components V2 message in `hermes-config` and one starter message in a `Hermes Kanban` post in the provisioned `kanban` forum. It checks the provisioned bot/application, current guild owner, exact role, channel identity, and private overwrites before publishing. It records each confirmed message in `<profile>/plugin-data/discord-hermes-manager/panels.json`. Restarts do not repost recorded panels; an uncertain publish is not retried by the plugin. If a panel is missing or publication is uncertain, inspect the Discord messages and audit log with the guild owner and preserve `panels.json`; there is no automatic replacement or rebind yet. Keep this file with the two provisioning files in backups. Restart the gateway after provisioning if it was already running.

Replies are private and require both the exact role and effective view permission at the canonical message. Administrator alone does not qualify. Project/session modes, execution details, agent actions, and editing Hermes tasks from Discord is not mounted.

## Change models and fallbacks

Use **Configuration** in `hermes-config` to open a private editor. Its menus can set a main model, append an ordered fallback, remove a fallback, or move one up one position. A selection saves immediately. Reopen **Configuration** for each additional change, or if the editor expires (five minutes), the gateway restarts, or someone else changes the profile. Previously posted landing messages keep their original text, but their **Configuration** button opens the new editor.

This edits the same profile's native `config.yaml` as Desktop and reads back the effective settings before reporting success. It does not hot-swap existing sessions or check provider availability, credentials, or pricing. Choices are a small allowlisted subset of Hermes's shipped model catalog; the panel does not fetch a catalog, invoke providers, or accept a typed provider, model, URL, or credential. Only allowlisted route names are shown. Other routes are numbered and marked **Private route**. You can reorder or remove existing private fallback entries without seeing their values; you cannot create new custom routes here. On a fallback edit the legacy `fallback_model` list is folded into `fallback_providers`, retaining untouched route data and secret references.

Remote Config, symlinked config files, managed keys, custom primaries, and unsupported or over-limit fallback lists must be edited through the deployment's own tools. Discord writes serialize with one another and use Hermes's native in-process config locks and atomic writer. A save rejects a changed snapshot; Hermes's file backend does not provide an atomic compare-and-swap against independent Desktop/CLI processes. Avoid simultaneous edits from different applications. If a change cannot be confirmed, check Desktop before retrying.

## Map a Kanban board

Create or select an existing **named**, non-archived Hermes board you intend to share with holders of the provisioned role. In the same plugin-data directory, create `kanban-board.json` with the exact guild and forum IDs from `provisioned.json`, and the native Hermes board slug:

```json
{"guild_id": "YOUR_GUILD_ID", "forum_id": "YOUR_KANBAN_FORUM_ID", "board": "my-project"}
```

This is only a binding; the board remains in Hermes. The panel reads counts of non-archived tasks from that board’s native database, without initializing or migrating it. It does not display task text, assignees, or custom status names. If the binding is missing, incorrect, or points at an unavailable board, the panel reports unavailable. It never falls back to the default or currently selected board. The mapping and data are read on each click.

## Opt in to task posts

To mirror individual task presence and status in the private forum, add `"sync_tasks": true` to `kanban-board.json`. Existing board bindings remain summary-only. Grant the **bot** effective **Manage Threads** through its guild role, not Administrator; do not change the forum's managed overwrites or tags. The bot must not use a Discord proxy for this feature. Task requests reuse the configured gateway bot token through the bootstrap's single-attempt transport, because the SDK can retry a forum creation after an ambiguous server response. The landing panels still use the native client and do not require Manage Threads.

When the gateway is ready, after reconnect, and about once a minute while online, the plugin reads the approved board's IDs and statuses from its canonical SQLite database in read-only mode. It creates one Components V2 post per active task. Only an opaque reference and a provisioned status tag are visible; the native ID, title, description, assignee, and activity never leave Hermes. A known status transition retags the existing post. Archiving a native task archives its existing post; the plugin does not publish already-archived tasks or delete posts. Locked posts are not edited. Discord's guild owner and users with Administrator can bypass channel privacy, so do not bind a board whose task presence and status are inappropriate for that audience.

Keep `kanban-tasks.json` with the provisioning and panel files in backups. It holds the stable reference salt and read-back-confirmed post mappings for this board and forum. An ambiguous create remains pending unless exactly one matching bot-authored post and starter can be verified, including among archived posts. Zero or multiple matches never trigger another create. If a post is missing or confirmation is pending, disable task sync and inspect the forum, audit log, and state with the guild owner; do not delete the state file or rebind a used forum to resolve it. Removing the opt-in stops updates; it does not remove posts already published. There is no automatic repair for manual edits to otherwise unchanged status tags.

The separate `kanban-task-threads` plugin informed the pending-create and stable-name design. Its webhook-first transport, event/reply publishing, title-based renderer, and state model do not enforce this provisioned bot/role/overwrite scope or the status-only Components V2 projection. This bridge uses the same Hermes native board but does not depend on that plugin. Do not run both publishers against the same forum.

## Offline verification

The default offline suite does not require Hermes or discord.py. For the native tests, use an existing Hermes interpreter with discord.py installed, the corresponding Hermes checkout, and an empty disposable home. From the plugin checkout:

```sh
scratch=$(mktemp -d "${TMPDIR:-/tmp}/dhm-test.XXXXXX")
mkdir "$scratch/home" "$scratch/profile"
env -i HOME="$scratch/home" HERMES_HOME="$scratch/profile" \
  HERMES_KANBAN_HOME="$scratch/boards" TMPDIR="$scratch" PATH=/usr/bin:/bin \
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/path/to/hermes-agent DHM_TEST_NATIVE=1 \
  /path/to/hermes-python -m unittest discover -s tests -v
```

The native tests drive real plugin registration and `DiscordAdapter.connect()` with a fake Discord client and an injected HTTP connector. They exercise Discord SDK payload serialization, real Hermes config and Kanban stores, and readback after task creates, status changes, permission drift, and ambiguous receipts. They do not connect to Discord.
