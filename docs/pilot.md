# Stage a disabled Discord forum pilot

The provisioning bootstrap works on stock Hermes. The [MIT-licensed compatibility patch](../compat/README.md) in this repository is required only for the **native shared-session bridge**, not for provisioning or a stock plugin install. The wrapper stages the pinned bridge alongside a real Hermes CLI plugin install and a disabled preview. It does not deploy a bridge or configure a gateway.

## Inputs

- A clean clone of this plugin at a reviewed full Git commit. Run commands with `python3.14 -B` from that clone (no bytecode should dirty the clone).
- POSIX, Git, Python 3.14 (required by the pinned lock), and the pinned Hermes PM build prerequisites. By default the wrapper anonymously fetches the exact Hermes base from official upstream, verifies the bundled patch digest and upstream MIT notice, stages the patch in a clean checkout, then builds a fresh Hermes PM environment with the locked Discord extra. It can download source and dependencies; it does not need Discord or provider access.
- Optional: `--bundle` accepts a canonical absolute caller-owned directory containing byte-identical copies of the three pinned patches (`hermes-discord-forum.patch`, `hermes-discord-forum-migration.patch`, `hermes-discord-forum-subscriptions.patch`) and `LICENSE.hermes-agent`. `--upstream-mirror` accepts a trusted canonical absolute local Git repository containing the exact upstream commit. Neither relaxes the pins, and an invalid override is rejected rather than falling back. No scripts from a bundle override are executed.
- An **idle, caller-owned** Hermes profile, with matching `provisioning.json` and `provisioned.json` from a completed bootstrap and a checkpointed `projects.db` with the selected active project. Use the absolute canonical path to that exact profile, not the parent Hermes home, unless the home is itself the profile. The wrapper never writes there. Do not run this while another process is changing project or provisioning state.
- The exact provisioned guild and Hermes Manager role, the immutable Hermes project ID, and a separate, explicitly selected project forum ID. The provisioned `kanban` forum is never accepted as a project forum. This step does not create a project or forum. Guild membership, forum type and parent, effective permissions and audience must still be verified separately before any live pilot.

## Run

Use Bash for this example. Replace all values with local paths and IDs. `STAGE` must not exist, must have an existing parent, and must be outside the checkout, source profile and project workspace.

```bash
ref=$(git rev-parse HEAD)
pilot=(--profile "$PROFILE" --stage "$STAGE" --guild-id "$GUILD_ID"
       --role-id "$ROLE_ID" --forum-id "$FORUM_ID" --project-id "$PROJECT_ID")
python3.14 -B -m dhm_install.pilot install "${pilot[@]}" --plugin-ref "$ref"
python3.14 -B -m dhm_install.pilot config --dry-run "${pilot[@]}"
```

Successful staging leaves `hermes-agent/`, `venv/`, an isolated `home/.hermes/profiles/pilot/` containing the installed CLI plugin, `pilot-config.json`, and `install-receipt.json`. The receipt binds the base, patch, plugin commit and the profile-local scope/config digests. The dry run rechecks the source mapping and the saved preview and writes only to stdout. Treat the stage as local data: it includes the patch applied to source and contains paths and Discord IDs. Do not publish it. On failure, inspect the reported step, then discard the disposable stage and retry to a new path. Do not move the stage after its environment has been built.

The preview is **not** merged into the staged profile's `config.yaml`; it is parsed against the patched Hermes implementation without starting it. The profile contains no copied projects, sessions, credentials, provider routing, Desktop app or services. The preview sets `enabled`, `desktop_outbound`, `queue_discord_starter`, and `use_profile_text_models` to `false`; it omits model ports, Desktop member overrides and automatic project-forum provisioning. Starting or enabling a native gateway, project enrollment in its serving profile, Discord read-back and a live passive/inference pilot are separate work. Do not import this into a production profile.

## Verify with no Discord credentials

Run `python3 -B -m unittest discover -s tests -v` for offline tests. To exercise the clean-clone build with the real Hermes CLI and a loopback-provisioned scope, run from a committed clean clone:

```bash
python3.14 -B tests/smoke_pilot.py
# Optionally pass --upstream-mirror "$LOCAL_HERMES_MIRROR".
```
