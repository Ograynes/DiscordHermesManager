# Native Discord forum compatibility source

This MIT-licensed source delta is for [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)
at commit `8fc0374447313e276f6b9a2764bfc750190c966a`. Plugin and bridge
contributions are covered by the repository's [MIT license](../LICENSE).
The patches contain upstream source context; [LICENSE.hermes-agent](LICENSE.hermes-agent)
is the unchanged upstream MIT notice from that commit. Keep both notices with
redistributed copies.

The bundle is two ordered patches, applied in this order by `dhm_install/pilot.py`:

1. `hermes-discord-forum.patch` — the native Discord ↔ Desktop shared-session bridge.
2. `hermes-discord-forum-migration.patch` — audience-bound historical migration, scoped native thread controls and restricted subscription transport diagnostics on top of the bridge.

Both files, plus the upstream license, are pinned by [SHA256SUMS](SHA256SUMS).
Regenerate it from this directory with
`sha256sum hermes-discord-forum.patch hermes-discord-forum-migration.patch LICENSE.hermes-agent > SHA256SUMS`.

The plugin uses stock Hermes for provisioning. The native bridge requires these
patches because plugin listeners and namespaced RPCs don't own the core Discord
ingress, durable session/admission journal, or Desktop chat submission and
transcript. The patches add those integration points without a second chat store.
They contain no deployment units, credential values, or deployed profile data.

Use the [pilot staging wrapper](../docs/pilot.md) to fetch the pinned Hermes
revision, verify the exact artifacts and upstream notice, apply both patches and
install the plugin into a disposable profile. Do not apply them to a running
installation. The native bridge defaults to disabled; activation, history
backfill, live validation and deployment are outside the staging workflow.
See `plugins/platforms/discord/FORUM_BRIDGE_PILOT.md` and
`plugins/platforms/discord/HISTORICAL_MIGRATION.md` in the patched tree for
settings and constraints.

## Restricted text transport capability

The restricted profile-model lane is not the normal Hermes agent runtime.
Installing a CLI or registering an `external_process` provider does not make
it safe for an authorized shared turn. The native module's
`subscription_transport_blocker(provider)` reports these exact provider IDs
without loading a profile, launching a CLI, or probing authentication:

| Provider ID | Fixed refusal when the route is reached | Installed entrypoint and blocker |
| --- | --- | --- |
| `mistral-vibe-acp` | `unsupported_vibe_acp_subscription` | The local provider manifest registers `acp://mistral-vibe` and `vibe-acp`, not the separate `mistral-vibe` API plugin. Mistral Vibe 3.1.5's `vibe.acp.agent.VibeAcpAgent.new_session` path disables only `ask_user_question` for a noninteractive client; an empty `mcpServers` list is not a ban on native tools. The subscription OIDC path uses the CLI's OS keyring slot, not a Hermes-profile-selected grant. The Vibe home/config boundary is not proof of account identity. |
| `antigravity-subscription-directsdk` | `unsupported_antigravity_subscription` | Plugin 1.0.35 registers `agy://local` and wraps the official `agy` CLI; the provider name does not denote a public inference API. Its `custom_agent.py` still exposes native `read_file` (and notes `manage_task` injected by agy), with a path back to the default agent. `client.py`/`process.py` use the CLI's ambient account (including token sync/OS keyring) and can resume a conversation. An isolated working directory or text-only stdout does not prove tools, prior context, and ambient auth are disabled. |

The refusal is terminal rather than a route-availability error: after any
earlier configured routes fail, the bridge sends no text to the blocked
provider and does not skip it to try later entries. Successful earlier routes
are unaffected. The capability report returning `None` is not an approval for
unlisted providers. No normal Hermes provider behavior is changed.

Use these subscriptions in their supported first-party client flows where
appropriate, outside this shared lane. For shared text, an operator can
explicitly choose a separately provisioned, supported stateless HTTP route
(or the fixed numeric-loopback Chat Completions bridge). A provider-issued
API key is separate from the CLI subscription; never put a CLI login token
behind a custom endpoint or substitute another account automatically. The
bounded-objective lane still requires its existing explicit static loopback
primary and never enters the profile fallback ladder.

To review the source delta, run `git apply --stat compat/hermes-discord-forum.patch`
and `git apply --stat compat/hermes-discord-forum-migration.patch` from the plugin
checkout. Follow [the smoke test](../docs/pilot.md#verify-with-no-discord-credentials)
to check them against a newly fetched official upstream checkout and exercise a
real pinned plugin installation and disabled config preview with synthetic data.
