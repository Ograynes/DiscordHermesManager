# Install the provisioning bootstrap

The bootstrap command installs the Discord server layout only. It does not start a bot gateway, post panels, import chats, assign roles, activate the native Hermes Discord adapter, or enable agent actions by itself. A separately configured gateway can mount the [runtime panels](runtime-panels.md).

## Prerequisites

- Hermes Agent 0.23.4 or later with its native plugin installer and Python 3.11 or later. The bootstrap has no extra Python packages. Hermes must allow trusted in-process plugin CLI commands; `plugins.isolation: host` cannot register a Hermes CLI command.
- A Discord server with **Community** already enabled. Use a dedicated bot application and one provisioning host/profile per guild. The guild owner must own the Discord application (or the application's developer team). Team membership or Discord Administrator alone does not satisfy this ownership rule.
- In the Discord Developer Portal enable **Guild Install**, use the **bot** scope, and install the bot into the target guild. Give it **Manage Channels**, **Manage Roles**, **View Channel**, **Send Messages**, **Read Message History**, and **Send Messages in Threads**. Administrator is also accepted if the owner prefers simplicity, but the granular set above is recommended to limit blast radius. No privileged gateway intents, webhook permissions, or `applications.commands` scope are needed for this bootstrap. If you later use an interaction/bridge feature, follow its separate prerequisites.
- Obtain the exact server ID via Discord Developer Mode. Provide the raw bot token in the operator process environment as `DHM_DISCORD_BOT_TOKEN`, not on the command line, in `config.yaml`, in logs, or in Git. The setup does not save it. Use a trusted secret injector or a private terminal. For example, with Bash:

  ```bash
  read -rsp 'Discord bot token: ' DHM_DISCORD_BOT_TOKEN; printf '\n'
  export DHM_DISCORD_BOT_TOKEN
  ```

## Run in the intended Hermes profile

```bash
hermes plugins install Ograynes/DiscordHermesManager --enable
hermes discord-hermes-manager check --guild-id YOUR_SERVER_ID
hermes discord-hermes-manager provision --guild-id YOUR_SERVER_ID
unset DHM_DISCORD_BOT_TOKEN
```

For a named Hermes profile, put `-p PROFILE` immediately after `hermes` on each command. To pin a verified release commit, add `--ref COMMIT_SHA` to `plugins install`. `check` does not mutate Discord. Do not run setup while another profile, operator, automation or host is provisioning the same guild. Changes to Discord roles or channel permission overwrites should not run concurrently with setup.

`provision` creates one role named `Hermes Manager <installation identity>` with **no server permissions**, category `Hermes`, text channel `hermes-config`, and forum `kanban` with the eight standard Hermes Kanban status tags. Assign the printed role ID **manually** only to the humans authorized to operate Hermes. The exact Discord overwrites deny `@everyone` visibility and allow only that role and the bot account. Discord's guild owner and accounts with Administrator bypass channel overwrites; Discord ACLs are not a substitute for checking that a user holds the exact Hermes admin role at runtime. No one is granted a role by the bootstrap.

## Rerun, inspect, and recover

- Use the same Hermes profile, bot, and guild. Setup records exact IDs, reads the resources back, and an unchanged rerun makes no Discord writes. The command can finish a partial setup; a create whose response was lost is reconciled only if one matching object can be proved. It never blindly repeats an uncertain write.
- **Do not delete** the setup journal to force a retry. If Discord cannot identify a pending create, a conflicting resource exists, a recorded resource is missing, or an audience/marker/tag has drifted, setup stops without changing the existing object. Inspect the Discord audit log and resource permissions with the owner; restore the known scope or resolve the conflict before a new run. There is no automatic rebind or replacement of a deleted identity.
- Back up `<profile>/plugin-data/discord-hermes-manager/provisioning.json` and `provisioned.json` together. The first tracks partial creation; the second is generated only after all four objects have been verified. It contains versioned guild, bot, application, guild owner, role, category, text-channel and forum IDs as decimal strings, not credentials. Consumers must still recheck current Discord identity, channel permissions, and membership before authorizing actions.

Offline verification: `python -m unittest discover -s tests -v`.
