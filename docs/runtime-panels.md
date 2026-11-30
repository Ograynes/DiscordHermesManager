# Native Discord runtime panels

Use a non-production Hermes profile and Discord test guild first. Run the [provisioning bootstrap](bootstrap.md) in that profile, assign its exact Hermes Manager role to authorized humans, and configure Hermes’s native Discord gateway for **the same bot/application** through Hermes’s normal local credential setup. This in-process plugin requires the native `register_platform_handler` API and discord.py 2.7.1 as shipped by the tested Hermes 0.23.4 checkout. No new slash commands, OAuth scopes, or token handling are added by the panels. The native gateway has its own configuration and allowlists; the panel role does not grant or constrain regular Hermes chat or slash commands.

The handler registration is public; the data projections use Hermes CLI internals because the plugin context does not expose scoped config and board summaries. Re-run the native tests before upgrading Hermes. An incompatible data API makes the affected panel unavailable rather than selecting another store.

When the native gateway is ready, the plugin mounts one Components V2 message in `hermes-config` and one starter message in a `Hermes Kanban` post in the provisioned `kanban` forum. It checks the provisioned bot/application, current guild owner, exact role, channel identity, and private overwrites before publishing. It records each confirmed message in `<profile>/plugin-data/discord-hermes-manager/panels.json`. Restarts do not repost recorded panels; an uncertain publish is not retried by the plugin. If a panel is missing or publication is uncertain, inspect the Discord messages and audit log with the guild owner and preserve `panels.json`; there is no automatic replacement or rebind yet. Keep this file with the two provisioning files in backups. Restart the gateway after provisioning if it was already running.

Replies are private and require both the exact role and effective view permission at the canonical message. Administrator alone does not qualify. Configuration returns only whether a main model is configured and how many effective fallback entries are configured. It does not reveal model strings, endpoints, API keys, or raw settings. Editing remains local. Project/session modes, execution details, agent actions, and task mutations/sync are not mounted.

## Map a Kanban board

Create or select an existing **named**, non-archived Hermes board you intend to share with holders of the provisioned role. In the same plugin-data directory, create `kanban-board.json` with the exact guild and forum IDs from `provisioned.json`, and the native Hermes board slug:

```json
{"guild_id": "YOUR_GUILD_ID", "forum_id": "YOUR_KANBAN_FORUM_ID", "board": "my-project"}
```

This is only a binding; the board remains in Hermes. The panel reads counts of non-archived tasks from that board’s native database, without initializing or migrating it. It does not display task text, assignees, or custom status names. If the binding is missing, incorrect, or points at an unavailable board, the panel reports unavailable. It never falls back to the default or currently selected board. The mapping and data are read on each click.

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

The native tests drive real plugin registration and `DiscordAdapter.connect()` with a fake Discord client, exercise Discord SDK payload serialization, and use real Hermes config and Kanban stores in the disposable home. They do not connect to Discord.
