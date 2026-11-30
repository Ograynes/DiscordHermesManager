# Native Discord forum compatibility source

This MIT-licensed source delta is for [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)
at commit `8fc0374447313e276f6b9a2764bfc750190c966a`. Plugin and bridge
contributions are covered by the repository's [MIT license](../LICENSE).
The patches contain upstream source context; [LICENSE.hermes-agent](LICENSE.hermes-agent)
is the unchanged upstream MIT notice from that commit. Keep both notices with
redistributed copies.

The bundle is three ordered patches, applied in this order by `dhm_install/pilot.py`:

1. `hermes-discord-forum.patch` — the native Discord ↔ Desktop shared-session bridge.
2. `hermes-discord-forum-migration.patch` — audience-bound historical migration and scoped native thread controls on top of the bridge.
3. `hermes-discord-forum-subscriptions.patch` — stateless one-shot subscription CLI transports (`mistral-vibe-acp`, `antigravity-subscription-directsdk`) for the restricted text lane.

All three files, plus the upstream license, are pinned by [SHA256SUMS](SHA256SUMS).
Regenerate it from this directory with
`sha256sum hermes-discord-forum.patch hermes-discord-forum-migration.patch hermes-discord-forum-subscriptions.patch LICENSE.hermes-agent > SHA256SUMS`.

The plugin uses stock Hermes for provisioning. The native bridge requires these
patches because plugin listeners and namespaced RPCs don't own the core Discord
ingress, durable session/admission journal, or Desktop chat submission and
transcript. The patches add those integration points without a second chat store.
They contain no deployment units, credential values, or deployed profile data.

Use the [pilot staging wrapper](../docs/pilot.md) to fetch the pinned Hermes
revision, verify the exact artifacts and upstream notice, apply all three patches
and install the plugin into a disposable profile. Do not apply them to a running
installation. The native bridge defaults to disabled; activation, history
backfill, live validation and deployment are outside the staging workflow.
See `plugins/platforms/discord/FORUM_BRIDGE_PILOT.md` and
`plugins/platforms/discord/HISTORICAL_MIGRATION.md` in the patched tree for
settings and constraints.

## Subscription CLI transports in the restricted text lane

The restricted profile-model lane is not the normal Hermes agent runtime, but
it does support two subscription CLIs as **stateless one-shot** turns, using only
the binary and argv registered for the provider — never free-form config:

| Provider ID | One-shot mechanism | Tool containment |
| --- | --- | --- |
| `mistral-vibe-acp` | One ACP prompt via `ACPClient._run_prompt` in a throwaway cwd; the requested model is applied over ACP `session/set_model` | `ACPClient` auto-cancels every `session/request_permission`, and any tool-call markup in the reply fails the slot (`cli_tool_use`) instead of being executed |
| `antigravity-subscription-directsdk` | One headless `agy --model <model>` run with plain-text stdin in a throwaway HOME that symlinks the real `~/.gemini/antigravity-cli` OAuth token, deny-all `settings.json`, and an empty cwd | Any `step_type: "tool"` event fails the slot (`cli_tool_use`); stdout is parsed for `text_delta` only |

Both send only the verified shared transcript with a plain-text-only instruction,
never load conversation state, and never start a Hermes agent. A CLI failure
(unavailable, timeout, tool use) is an availability error: the chain advances to
the next configured model within the shared deadline. Every other
`external_process` provider remains refused, as do MoA, native Gemini/Vertex,
Bedrock, Azure Foundry, Actual Computer, Codex app-server and Claude Code OAuth.
No normal Hermes provider behavior is changed, and the bounded-objective lane
still requires its explicit static loopback primary.

To review the source delta, run `git apply --stat compat/hermes-discord-forum.patch`,
`git apply --stat compat/hermes-discord-forum-migration.patch` and
`git apply --stat compat/hermes-discord-forum-subscriptions.patch` from the plugin
checkout. Follow [the smoke test](../docs/pilot.md#verify-with-no-discord-credentials)
to check them against a newly fetched official upstream checkout and exercise a
real pinned plugin installation and disabled config preview with synthetic data.
