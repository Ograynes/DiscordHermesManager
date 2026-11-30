# v1.0.0 — DiscordHermesManager

First public release. Discord becomes the primary interface of a self-hosted
Hermes; the Hermes web UI remains as a fallback over the same state.

## Install

```sh
# On your own Hermes install (the bot token stays on your machine):
hermes plugins install https://github.com/Ograynes/DiscordHermesManager --enable
export DHM_DISCORD_BOT_TOKEN='your-bot-token'   # private, never commit it
hermes discord-hermes-manager check --guild-id <server-id>
hermes discord-hermes-manager provision        # idempotent, journal-backed
```

Provisioning verifies the guild, the bot's effective permissions and creates a
private `Hermes` category, a `hermes-config` channel with Components V2 panels
(Configuration, Projects, Kanban) and a private `kanban` forum. Re-running
repairs confirmable interrupted writes without duplicating anything. See
[docs/bootstrap.md](bootstrap.md) and [docs/runtime-panels.md](runtime-panels.md).

## What is in v1.0

- **Chats:** one forum thread per conversation, shared canonical Hermes session
  between Discord and Desktop/web; messages and attachments both ways; Discord
  edits/deletions reflected without re-triggering; Desktop deletion keeps the
  thread and renames it `[DELETED] <title>`.
- **Projects:** created from the Discord projects panel (canonical `projects.db`,
  operator-approved root policy); a forum per project is provisioned under the
  private `Hermes` category when the native provisioner is enabled.
- **Models:** primary model and ordered fallbacks are the profile's native
  settings, editable from Discord; no hardcoded model list; changes apply without
  restart.
- **Kanban:** one forum post per task with status tags and an automatically
  updated card, reconciled from the native Hermes board.
- **Modes:** per-thread Chat / Plan / Objectif, persisted across restarts.
  Plan never dispatches tools; Objectif tracks criteria with Start/Pause/Resume/Stop.
- **Visibility:** public redacted summary in the thread; execution details
  (commands, results, errors, sub-agents, model used, fallback) reserved to the
  provisioned role via a Details control. Secrets and private reasoning are never
  exposed.
- **History migration:** preview of destination, audience and content with an
  explicit fingerprint approval before any old conversation is published;
  audience revalidated before dispatch; no duplicates after interruption.
- **Access:** the installer-provisioned role gates agent replies, tools, settings
  edits and execution details. Server admin keeps full control of Discord
  permissions.

## Compatibility bundle

The shared-session bridge requires the pinned source patches in
[compat/](compat/README.md) applied to Hermes commit
`8fc0374447313e276f6b9a2764bfc750190c966a`; `dhm_install/pilot.py` stages a
disabled pilot from them in a disposable profile. Provisioning and panels work on
stock Hermes.

## Verification

- `python -m unittest discover -s tests -v` (offline suite; native tests need
  `DHM_TEST_NATIVE=1` against a patched Hermes checkout).
- `python3.14 -B tests/smoke_pilot.py` (clean-clone end-to-end staging).
- CI verifies `compat/SHA256SUMS` and that both patches apply to the pinned
  upstream base.

Not included: hosted/central operation, billing, and multi-guild management.
The bridge pilot remains off by default until explicitly enabled per profile.
