# Validate a public release

Run this checklist on one full Git commit. Record the commit, the result, and whether each check used a fixture or a real service. Keep tokens, Discord IDs, chat content, and private logs out of release notes and GitHub issues.

## Verify installation without accounts

1. Clone the public repository over HTTPS in a fresh directory. Check out the exact candidate commit.
2. In `compat`, run `sha256sum -c SHA256SUMS`. Confirm CI passed on the candidate commit, not on an earlier push.
3. Run `python3 -B -m unittest discover -s tests -v`. Also run the native suite with `DHM_TEST_NATIVE=1`, the patched Hermes source on `PYTHONPATH`, and a disposable Hermes home.
4. From the clean clone, run `python3.14 -B tests/smoke_pilot.py`. Confirm that all three patches were applied, that the installed plugin matches the candidate commit, and that the pilot remains disabled.

## Verify the bootstrap and panels on Discord

Use a new Hermes profile and a separate Discord Community test server. Use only a dedicated bot and synthetic content. Follow the [bootstrap guide](bootstrap.md) and [runtime panel guide](runtime-panels.md).

1. Run `check`, then `provision`, then `check` again. Confirm the new resources are readable and that `would_create` is empty. Run `provision` again and check that no objects were duplicated.
2. Start the native gateway. Confirm that Configuration, Projects, Plugins & Skills, and the Kanban landing post appear once and still work after a restart. Confirm a member without the exact Hermes Manager role cannot use their controls.
3. On a disposable board, enable Kanban sync. Create one synthetic task and confirm it produces one forum post. Enable task management, perform one supported status change from Discord, and verify both the native task status and the forum tag. Repeat the interaction and verify no duplicate effect.

## Verify any pilot features advertised as supported

Keep these features experimental until the corresponding live checks pass. Use the [pinned pilot](pilot.md), not a production profile.

1. Round-trip a synthetic turn between Discord and Desktop. Check that both surfaces use the same session and that a restart does not duplicate messages. Test attachments, edits, and deletions separately before claiming those behaviors.
2. Exercise each advertised provider against its real service. Verify the selected route, an ordered fallback after a controlled failure, and that the one-shot subscription routes do not execute external tools. A simulated response or a reply from an unspecified fallback does not pass this check.
3. If the release advertises historical migration, preview and approve a synthetic history, then interrupt and resume delivery. Verify unchanged audience and no duplicates. Do not use real conversations.
4. If the release advertises Plan or Objectif, exercise the advertised modes in a test thread. Verify that Plan does not execute work and that Objectif only accepts the bounded operations described in the runtime guide.

## Publish the verified scope

Write release notes that distinguish bootstrap and panels from pilot features. Do not use a tag to imply an unchecked feature is stable. Tag only the exact candidate verified above, then read the tag and release back from GitHub. Do not move an existing release tag.
