# Native Discord forum compatibility source

This MIT-licensed source patch is for [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)
at commit `8fc0374447313e276f6b9a2764bfc750190c966a`. Plugin and bridge
contributions are covered by the repository's [MIT license](../LICENSE).
The patch contains upstream source context; [LICENSE.hermes-agent](LICENSE.hermes-agent)
is the unchanged upstream MIT notice from that commit. Keep both notices with
redistributed copies of the patch.

| File | SHA-256 |
| --- | --- |
| `hermes-discord-forum.patch` | `746e296e2dbbc5a92d25fdba44874eadedd6f32baf46e7be396050d8533df08f` |
| `LICENSE.hermes-agent` | `821556e6336796450ab852d375117b48a4887e71d255794fd6318d99982a5ab6` |

The plugin uses stock Hermes for provisioning. The native bridge requires this
patch because plugin listeners and namespaced RPCs don't own the core Discord
ingress, durable session/admission journal, or Desktop chat submission and
transcript. The patch adds those integration points without a second chat store.
It contains no deployment units, credential values, or deployed profile data.

Use the [pilot staging wrapper](../docs/pilot.md) to fetch the pinned Hermes
revision, verify the exact artifacts and upstream notice, stage the patch and
install the plugin into a disposable profile. Do not apply it to a running
installation. The native bridge defaults to disabled; activation, history
backfill, live validation and deployment are outside the staging workflow.
See `plugins/platforms/discord/FORUM_BRIDGE_PILOT.md` in the patched tree for
its settings and constraints.

To review the source delta, run `git apply --stat compat/hermes-discord-forum.patch`
from the plugin checkout. Follow [the smoke test](../docs/pilot.md#verify-with-no-discord-credentials)
to check it against a newly fetched official upstream checkout and exercise a
real pinned plugin installation and disabled config preview with synthetic data.