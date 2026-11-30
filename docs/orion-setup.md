# Configure Orion (self-hosted Hermes server)

Run these on the Orion machine, in the `default` profile. Nothing here touches
another machine's profile; the bot token never leaves Orion.

## 1. Install the plugin from GitHub

```sh
hermes plugins install https://github.com/Ograynes/DiscordHermesManager --enable
hermes discord-hermes-manager --help
```

## 2. Provide the bot token privately

```sh
# In the profile's .env (never in config.yaml, never in Discord, never in git):
grep -q '^DHM_DISCORD_BOT_TOKEN=' ~/.hermes/profiles/default/.env \
  || echo 'DHM_DISCORD_BOT_TOKEN=<token>' >> ~/.hermes/profiles/default/.env
```

The bot application needs, in the target guild: View Channels, Send Messages,
Create Public Threads, Send Messages in Threads, Read Message History,
Attach Files, Manage Threads (for Kanban cards), and — only if you want the
installer to enable Community mode — Manage Server. The installer never elevates
itself and reports any missing permission instead of working around it.

## 3. Provision the Discord server (idempotent)

```sh
hermes discord-hermes-manager check --guild-id <ID_SERVEUR>
hermes discord-hermes-manager provision
```

This creates the private `Hermes` category, the `hermes-config` channel with the
Components V2 panels (Configuration, Projects, Kanban), the `kanban` forum, and a
zero-permission gate role. The role ID is stored in
`~/.hermes/profiles/default/plugin-data/discord-hermes-manager/provisioned.json`.
Assign that role in Discord to the people who may trigger Hermes and open
execution details (on Orion: the existing `OP` role members).

## 4. Wire the native gateway for the same bot

The plugin's panels mount through the native Discord gateway. In
`~/.hermes/profiles/default/config.yaml`, point the existing discord platform at
the same bot token (the gateway's own `DISCORD_BOT_TOKEN`, not the installer's
`DHM_DISCORD_BOT_TOKEN`) and keep the plugin enabled:

```yaml
discord:
  enabled: true
  # token via the profile .env as DISCORD_BOT_TOKEN
  extra:
    discord-hermes-manager: {}   # plugin config, if any
```

Then restart the gateway (`systemctl --user restart hermes-gateway`, or
`/restart` in a gateway session). The panels appear once in `hermes-config` and
one starter post in the `kanban` forum; restarts do not repost them.

## 5. Optional: staged pilot of the shared-session bridge

The bridge (Discord thread ↔ same Desktop session) needs the pinned compat
patches. To stage a **disabled** preview in a disposable profile without
touching the running gateway:

```sh
python3.14 -B -m dhm_install.pilot install \
  --profile ~/.hermes/profiles/default --stage /var/tmp/dhm-stage \
  --guild-id <ID_SERVEUR> --role-id <gate-role-id> \
  --forum-id <project-forum-id> --project-id p_xxxxxxxx \
  --plugin-ref "$(git -C /path/to/DiscordHermesManager rev-parse HEAD)"
```

Enable it only after a live synthetic smoke test on a test forum. See
[docs/pilot.md](pilot.md) and `compat/README.md`.

## 6. Models and fallbacks

Use Desktop (or `hermes config`) to set the profile's `model` and
`fallback_providers`; the Discord Configuration panel edits the same file and
verifies the effective readback. Changes apply to new turns without restart.
For subscription-backed providers (Vibe, Antigravity, Codex), configure the
provider auth in the profile as usual; the panel never exposes keys or custom
endpoints.

## 7. Kanban board mapping

Create `~/.hermes/profiles/default/plugin-data/discord-hermes-manager/kanban-board.json`:

```json
{"guild_id": "<ID_SERVEUR>", "forum_id": "<kanban-forum-id>", "board": "<board-slug>"}
```

Only the explicitly mapped board is mirrored; there is no fallback to the
default board.

## Rollback

- Panels: delete the two panel messages in Discord and remove
  `panels.json`; re-provision to recreate them.
- Provisioning: `hermes discord-hermes-manager provision` is idempotent;
  remove the category manually if you want a full teardown (the bot role has no
  permissions, so deletion is safe).
- Bridge pilot: the stage is disposable; deleting the stage directory and the
  `forum_pilot` config block restores the prior gateway.
