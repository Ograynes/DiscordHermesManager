# Native Discord runtime panels

Use a non-production Hermes profile and Discord test guild first. Run the [provisioning bootstrap](bootstrap.md) in that profile, assign its exact Hermes Manager role to authorized humans, and configure Hermes’s native Discord gateway for **the same bot/application** through Hermes’s normal local credential setup. This in-process plugin requires the native `register_platform_handler` and `spawn_task` APIs and discord.py 2.7.1 as shipped by the tested Hermes 0.23.4 checkout. No new slash commands, OAuth scopes, or credentials are needed. The native gateway has its own configuration and allowlists; the panel role does not grant or constrain regular Hermes chat or slash commands.

The handler registration is public; the data projections use Hermes CLI internals because the plugin context does not expose scoped config and board summaries. Re-run the native tests before upgrading Hermes. An incompatible data API makes the affected panel unavailable rather than selecting another store.

When the native gateway is ready, the plugin mounts one Components V2 message in `hermes-config` and one starter message in a `Hermes Kanban` post in the provisioned `kanban` forum. It checks the provisioned bot/application, current guild owner, exact role, channel identity, and private overwrites before publishing. It records each confirmed message in `<profile>/plugin-data/discord-hermes-manager/panels.json`. Restarts do not repost recorded panels; an uncertain publish is not retried by the plugin. If a panel is missing or publication is uncertain, inspect the Discord messages and audit log with the guild owner and preserve `panels.json`; there is no automatic replacement or rebind yet. Keep this file with the two provisioning files in backups. Restart the gateway after provisioning if it was already running.

Replies are private and require both the exact role and effective view permission at the canonical message. Administrator alone does not qualify. The dedicated project-thread controls described below are separate from these landing panels; generic agent actions from Discord are not mounted, and Hermes tasks can only be changed through the bounded status controls described below.

## Change models and fallbacks

Use **Configuration** in `hermes-config` to open a private editor. Its menus can set a main model, append an ordered fallback, remove a fallback, or move one up one position. A selection saves immediately. Reopen **Configuration** for each additional change, or if the editor expires (five minutes), the gateway restarts, or someone else changes the profile. Previously posted landing messages keep their original text, but their **Configuration** button opens the new editor.

This edits the same profile's native `config.yaml` as Desktop and reads back the effective settings before reporting success. It does not hot-swap existing sessions or check provider availability, credentials, or pricing. Choices are a small allowlisted subset of Hermes's shipped model catalog; the panel does not fetch a catalog, invoke providers, or accept a typed provider, model, URL, or credential. Only allowlisted route names are shown. Other routes are numbered and marked **Private route**. You can reorder or remove existing private fallback entries without seeing their values; you cannot create new custom routes here. On a fallback edit the legacy `fallback_model` list is folded into `fallback_providers`, retaining untouched route data and secret references.

Remote Config, symlinked config files, managed keys, custom primaries, and unsupported or over-limit fallback lists must be edited through the deployment's own tools. Discord writes serialize with one another and use Hermes's native in-process config locks and atomic writer. A save rejects a changed snapshot; Hermes's file backend does not provide an atomic compare-and-swap against independent Desktop/CLI processes. Avoid simultaneous edits from different applications. If a change cannot be confirmed, check Desktop before retrying.

## Manage projects

When the gateway is ready, the plugin also mounts a Components V2 **projects** message in `hermes-config`, next to Configuration. Holders of the provisioned role can privately list this profile's Hermes projects (names and slugs from the canonical per-profile `projects.db`, capped at 20 entries, always as private replies with mentions disabled) and register an existing workspace folder as a project through a single-use modal form.

Creation is deliberately narrow. An operator first writes `<profile>/plugin-data/discord-hermes-manager/project-root.json` with the exact provisioned guild and config-channel IDs and one approved absolute `root` directory (canonical path, no symlinks, disjoint from the Hermes home and the user's home directory). The form only accepts a direct subfolder key of that root, so Discord input can never become an arbitrary filesystem path. The write goes through the canonical `hermes_cli.projects_db` under the profile provisioning lock, is idempotent (the same name/folder converges to the existing verified record instead of duplicating it), and is confirmed only after a read-only readback of the saved row. Replayed, expired, forged, or wrong-actor modal tokens are refused privately, and the exact role, scope, and panel message are rechecked at mutation time.

If the native `discord.project_forums` provisioner is enabled for the same provisioned guild/category and its category still verifies as the approved private one, the private reply says the provisioner can pick the new project up. Otherwise the reply states explicitly that the record is **data only** and no Discord forum rollout is claimed. The panel never creates, edits, or deletes Discord channels itself; forum rollout remains the native provisioner's job.

## Inspect plugins and manage approved skills

The **Plugins & Skills** message in `hermes-config` opens private, role-gated inventories from the same Hermes profile. Each view displays up to 20 entries, showing only safe names and statuses. It does not send file paths, manifest descriptions, skill contents, errors from Hermes, or secrets to Discord. It does not browse catalogs, install, update, remove, or load extensions. Project-scoped plugins and skills, external skills, and plugin-registered skills are outside this view; path-qualified skill names are not displayed.

**Plugins** is read-only. It shows Hermes's installed/bundled plugin discovery and config selection, not proof a plugin is running. Plugins managed separately by Hermes (for example, platform adapters and providers) have no toggle. The native plugin admission path can resolve dependencies and publish a new Python environment; the Desktop toggle can also activate plugin code immediately. Use Hermes locally for those operations rather than bypassing admission or starting it from Discord.

**Skills** shows Discord availability. To opt in to toggling an already installed profile-local skill, review it and its support files, then create `<profile>/plugin-data/discord-hermes-manager/discord-skill-toggles.json` with the exact guild and config-channel IDs from `provisioned.json`. Add up to 25 native skill names, each with the lowercase SHA-256 of the installed `SKILL.md`:

```json
{"guild_id":"YOUR_GUILD_ID","channel_id":"YOUR_CONFIG_CHANNEL_ID","skills":{"my-reviewed-skill":"SHA256_OF_INSTALLED_SKILL_MD"}}
```

Keep this file writable only by trusted local operators. The digest pins `SKILL.md`, not supporting files; keep the whole reviewed installation under trusted local control. An invalid or missing policy, a changed or removed skill, ambiguous or symlinked installs, essential or globally disabled skills, and managed or unsupported config do not offer toggles. Reopen **Skills** after editing the allowlist or for each new change. A selection saves immediately and the private picker is single-use and expires in five minutes. It is bound to the opening interaction and actor; the gateway fetches current Discord membership and channel overwrites again before writing.

Only `skills.platform_disabled.discord` changes, through the native atomic config writer. Success means native raw and effective readback confirmed the selected skill's availability setting; it does not mean an existing session reloaded skills, a skill was executed, or any files were installed. As with model edits, the local file backend has no cross-process compare-and-swap against independent Hermes applications; avoid simultaneous local edits and verify locally if confirmation is uncertain.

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

## Change task status from a post

Add `"manage_tasks": true` to the same `kanban-board.json` to mount a **Manage status** button on each synced task post (the next sync installs the button on posts created before the opt-in). The button answers only with a private, ephemeral confirmation; confirming applies exactly one canonical native transition on the approved board — `ready` → `blocked` (as `needs_input`), or `blocked` → its resumable phase (`ready`/`todo`/`review`) — through Hermes's own `kanban_db` transaction on the existing database. No other status, field, file, role, or board can be changed from Discord, and a task with a live worker claim is refused.

Every click re-verifies the provisioned application/guild, the exact gate role (fetched fresh from the guild again before mutating, not just read from the interaction), the managed forum overwrites and tags, and that the post is still the read-back-confirmed binding for the same board file. A fresh snapshot of the native row must still match the confirmed post status before writing; a stale or lost confirmation is refused, never retried. The mutation runs only after the interaction id is durably reserved in `<profile>/plugin-data/discord-hermes-manager/kanban-interactions.db`, so a redelivered interaction can never apply twice, and success is reported only after a fresh read-only readback of the committed status and its transition event. The forum tag still syncs one-way afterwards. Keep `kanban-interactions.db` with the other state files in backups. Removing `"manage_tasks"` disables the button but leaves posts and native tasks untouched.

The separate `kanban-task-threads` plugin informed the pending-create and stable-name design. Its webhook-first transport, event/reply publishing, title-based renderer, and state model do not enforce this provisioned bot/role/overwrite scope or the status-only Components V2 projection. This bridge uses the same Hermes native board but does not depend on that plugin. Do not run both publishers against the same forum.

## Project thread controls

With the patched gateway and the restricted-text forum pilot enabled, the first eligible live turn in an active, bound project thread mounts a Chat/Plan panel. The gateway does not scan historical, passive, unbound, archived, or locked threads to publish panels. Only the exact provisioned role can interact with a read-back-confirmed panel. Details shows redacted admission outcomes and, for the owner of a completed Objectif, the saved draft or document evidence while the corresponding grant is active.

Chat and Plan both use the same tool-free text dispatcher. Each new Discord or Desktop turn takes a mode snapshot before publication or inference. Plan asks the model for a proposal only; no agent, tools, or project writes are available in either mode. The canonical transcript records the original user text and the reply, not the added planning instruction. Inputs that cannot fit the restricted text limit with the Plan instruction are refused. Ordinary Discord or Desktop messages cannot run Objectif or fall back to Chat while Objectif is selected.

### Opt in to bounded Objectif

Set `discord.forum_pilot.bounded_objectives: true` in the same profile as the approved restricted-text forum pilot, with `queue_discord_starter: true` and a configured text route. The flag defaults to false and enables plan drafts in that pilot's bound project threads. Document operations require a separate local grant. The flag does not enable agent capabilities. Restart the gateway to load the flag; use **Refresh** on an already-mounted panel to reveal the mode.

Choose **Objectif** → **Start** and enter one of the following goal/criterion pairs. Do not enter secrets.

| Goal example | Exactly one criterion | What **Complete** means |
| --- | --- | --- |
| `Plan: Review the release notes` | `plan.recorded` | A draft of one to five validated text steps was stored. No step ran. |
| `Read: release-notes` | `document.read` | The gateway read the staged document and independently reopened it to confirm the same byte count and approved SHA-256. |
| `Verify: release-notes` | `document.sha256` | A fresh read matched the operator's expected SHA-256. No earlier Read or cached evidence is needed. |

Only plan drafting uses inference. It sends the brief and a fixed format instruction to the numeric loopback sidecar (`starter_text_model_port`). If the pilot uses `use_profile_text_models`, drafting instead requires a static custom primary with an explicit numeric loopback `base_url`, Chat Completions, and no route credentials. It bypasses provider credential resolution and does not use network providers or fallbacks. Chat and Plan keep their existing model routing.

#### Grant a document operation locally

1. In the same profile, create `plugin-data/discord-hermes-manager/objectif-docs/<guild-id>/<project-forum-id>/<thread-id>/`. Use the exact bound thread IDs, not the Kanban forum. The plugin directory, the document directories, and both files must be owned by the gateway OS user or root and must not be group- or world-writable.
2. Copy a reviewed, non-secret UTF-8 Markdown snapshot into that directory as `<document-id>.md`. IDs start with a lowercase ASCII letter and contain at most 48 lowercase ASCII letters, digits or hyphens. The file must be nonempty and at most 64 KiB. Use regular files with one link; symlinks are rejected at every level. Do not stage credentials, transcripts or other private records. These operations do not read the live checkout.
3. Beside the document, create `<document-id>.json` (at most 2 KiB) with the **Discord user ID** of the run owner, the independently computed lowercase SHA-256 of the exact approved bytes, and only the operations you want to grant. Example shape (replace the placeholders):

   ```json
   {"owner_id":"<discord-user-id>","sha256":"<64-lowercase-hex-digits>","operations":["document.read","document.sha256"]}
   ```

The exact provisioned role, current canonical thread/session binding and control revision are still required. Removing the grant or the requested operation denies future reads and hides prior document evidence in **Details**; it does not erase the private ledger. Replacing the SHA-256 requires a new run. The private `thread-panels.db` records only the document ID, operation and verification metadata, not document bytes or a host path. Only the owner can see the digest and byte count privately through current **Details** controls. The shared panel shows phase, counts and fixed blocker messages. Document operations never call a model, change project files, publish contents, or append a conversation turn. A recorded result proves the bytes observed at that attempt, not that the current staging file is unchanged.

Only the owner, with the exact role and current access, can **Pause**, **Resume**, or **Stop**. Pause and Stop prevent an in-flight result from being recorded; a read or request already underway may finish. Resume is a new explicit attempt. There is at most one model request per plan attempt and three attempts per run. Refresh never executes work. A replacement worker does not retry a running reservation: the next authorized check marks it **Blocked**, while a persisted paused run still requires an explicit Resume. Unsupported goals or criteria, unsafe files, digest mismatches, or loss of authorization block the run without claiming completion. No operation can execute a plan, call tools, read history, use a terminal, or write a project report.

## Execution panel and languages

The **Execution** message in `hermes-config` opens a private, read-only projection of the stand-alone bot's real approvals ledger (`prompt-approvals.sqlite` under `--state-dir`): counts per closed workflow state (`pending`, `reply only`, `execution`, `rejected`, `claimed_reply`, `claimed_execution`, `purged`) for the provisioned server. No message IDs, text, digests or author IDs are shown; a missing or unreadable ledger reports unavailable instead of fabricating a projection. On gateways without a review queue the panel reports that no data source is connected.

All panel buttons, options, errors and guides are served in French and English from the `dhm_panels/i18n.py` catalog, which also exposes the `deploy.*` and `review.*` label keys for the other workstreams. Private interactions answer in the Discord locale of the interaction; replies to messages use the message's language unless explicitly asked otherwise. Localized strings never change persisted keys, permissions or routing. After a restart, each recorded panel binding in `panels.json` is reconciled with its real Discord message before anything is republished: an intact panel is never reposted, a missing or diverged one is dropped and republished once.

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

The native tests drive real plugin registration and `DiscordAdapter.connect()` with a fake Discord client and an injected HTTP connector. They exercise Discord SDK payload serialization, real Hermes config and Kanban stores in a disposable profile, and readback after task creates, status changes, permission drift, and ambiguous receipts. The extension tests block outbound sockets and cover redacted inventory, Discord-only skill writes, role revocation, forged/replayed controls, stale approval/config, concurrent clicks, and failed readback. The thread regressions use the production mount hook, native Discord and Desktop turn paths, canonical SQLite, and loopback-only mock models. Objectif tests also exercise staged files through the native modal dispatcher, including content changes between opens, filesystem aliases, revocation, Stop, replay and cold evidence readback. They do not connect to Discord or a real provider.
