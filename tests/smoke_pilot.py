"""Opt-in clean-clone smoke test using the bundled patches and Hermes PM."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dhm_install.discord import DiscordAPI
from dhm_install.pilot import BASE, PATCH, MIGRATION_PATCH, SUBSCRIPTION_PATCH, UPSTREAM, UPSTREAM_LICENSE, CHECKSUMS, checked_env, pinned_digests
from dhm_install.provision import setup
from test_provision_http import Fixture, GUILD, TOKEN

PROJECT = "p_0123abcd"
FORUM = "600"


def run(*args, cwd=REPO, capture=False, check=True, env=None):
    return subprocess.run(args, cwd=cwd, text=True, capture_output=capture, check=check, env=env)


def inventory(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest() for p in root.rglob("*") if p.is_file()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, help="Exercise an explicit byte-identical bundle override")
    parser.add_argument("--upstream-mirror", type=Path)
    args = parser.parse_args()
    digests = pinned_digests(REPO / "compat")
    with TemporaryDirectory(prefix="dhm-pilot-smoke-") as name:
        root = Path(name).resolve()
        clone, profile, workspace, stage = (root / p for p in ("plugin", "source-profile", "workspace", "stage"))
        run("git", "clone", "--no-local", REPO.as_uri(), clone)
        ref = run("git", "rev-parse", "HEAD", cwd=clone, capture=True).stdout.strip()
        workspace.mkdir()
        store = profile / "plugin-data" / "discord-hermes-manager"
        store.mkdir(parents=True)
        fixture = Fixture()
        with fixture.server():
            scope = setup(DiscordAPI(TOKEN, connection=fixture.connection), store, GUILD, check=False)
        assert len(fixture.posts) == 4
        with sqlite3.connect(profile / "projects.db") as db:
            db.executescript("CREATE TABLE projects(id TEXT PRIMARY KEY, primary_path TEXT, archived INTEGER);"
                             "CREATE TABLE project_folders(project_id TEXT, path TEXT, is_primary INTEGER);")
            db.execute("INSERT INTO projects VALUES (?, ?, 0)", (PROJECT, str(workspace)))
            db.execute("INSERT INTO project_folders VALUES (?, ?, 1)", (PROJECT, str(workspace)))
        db.close()
        (profile / ".env").write_text(f"DHM_DISCORD_BOT_TOKEN={TOKEN}\n")
        (profile / "config.yaml").write_text("unrelated: do-not-copy\n")
        original = inventory(profile)
        flags = {"--profile": profile, "--stage": stage, "--guild-id": GUILD, "--role-id": scope["admin_role_id"],
                 "--forum-id": FORUM, "--project-id": PROJECT}

        def cli(verb, *extra, capture=False, check=True, overrides=None):
            argv = [token for key, val in {**flags, **(overrides or {})}.items() for token in (key, val)]
            return run(sys.executable, "-B", "-m", "dhm_install.pilot", verb, *argv, *extra,
                       cwd=clone, capture=capture, check=check)

        mirror = ("--upstream-mirror", args.upstream_mirror) if args.upstream_mirror else ()
        bundle = ("--bundle", args.bundle) if args.bundle else ()
        pin = ("--plugin-ref", ref)
        install_args = (*pin, *bundle, *mirror)
        for override, msg in (({"--role-id": GUILD}, "explicit guild and role"),
                              ({"--forum-id": scope["kanban_forum_id"]}, "separate project forum"),
                              ({"--project-id": "pilot-project"}, "immutable Hermes project ID"),
                              ({"--stage": profile / "stage"}, "must be separate")):
            result = cli("install", *install_args, overrides=override, capture=True, check=False)
            assert result.returncode == 1 and msg in result.stderr, result.stderr
            assert not stage.exists()

        def refused(*extra, message):
            result = cli("install", *extra, capture=True, check=False)
            assert result.returncode == 1 and message in result.stderr and not stage.exists(), result.stderr

        refused("--plugin-ref", ref[:7], message="exact plugin commit SHA")
        refused("--plugin-ref", "0" * 40, message="exact requested commit")
        extra = clone / "unexpected.txt"
        extra.write_text("dirty clone")
        refused(*pin, message="clean plugin clone")
        extra.unlink()

        bad_bundle = root / "bad-bundle"
        bad_bundle.mkdir()
        bundle_override = (*pin, "--bundle", bad_bundle)
        refused(*bundle_override, message="Compatibility inputs are missing")
        shutil.copyfile(clone / "compat" / PATCH, bad_bundle / PATCH)
        refused(*bundle_override, message="Compatibility inputs are missing")
        shutil.copytree(clone / "compat", bad_bundle, dirs_exist_ok=True)
        (bad_bundle / MIGRATION_PATCH).unlink()
        refused(*bundle_override, message="Compatibility inputs are missing")
        shutil.copyfile(clone / "compat" / MIGRATION_PATCH, bad_bundle / MIGRATION_PATCH)
        (bad_bundle / UPSTREAM_LICENSE).write_text("not the upstream license")
        refused(*bundle_override, message="LICENSE.hermes-agent checksum does not match the pin")
        shutil.copyfile(clone / "compat" / UPSTREAM_LICENSE, bad_bundle / UPSTREAM_LICENSE)
        (bad_bundle / PATCH).write_text("not the pinned patch")
        refused(*bundle_override, message="hermes-discord-forum.patch checksum does not match the pin")
        shutil.copyfile(clone / "compat" / PATCH, bad_bundle / PATCH)
        (bad_bundle / MIGRATION_PATCH).write_text("not the pinned migration patch")
        refused(*bundle_override, message="hermes-discord-forum-migration.patch checksum does not match the pin")
        shutil.copyfile(clone / "compat" / MIGRATION_PATCH, bad_bundle / MIGRATION_PATCH)
        (bad_bundle / SUBSCRIPTION_PATCH).write_text("not the pinned subscriptions patch")
        refused(*bundle_override, message="hermes-discord-forum-subscriptions.patch checksum does not match the pin")
        sums = bad_bundle / CHECKSUMS
        replacement = hashlib.sha256((bad_bundle / SUBSCRIPTION_PATCH).read_bytes()).hexdigest()
        sums.write_text(sums.read_text().replace(digests[SUBSCRIPTION_PATCH], replacement))
        refused(*bundle_override, message="checksum manifest differs from the bundled pins")
        shutil.copyfile(clone / "compat" / SUBSCRIPTION_PATCH, bad_bundle / SUBSCRIPTION_PATCH)
        shutil.copyfile(clone / "compat" / CHECKSUMS, sums)
        refused(*pin, "--bundle", "compat", message="canonical paths")
        refused(*pin, "--upstream-mirror", "mirror", message="canonical paths")

        wrong_mirror = root / "wrong-mirror"
        run("git", "init", "-q", "--bare", wrong_mirror)
        result = cli("install", *pin, "--upstream-mirror", wrong_mirror, capture=True, check=False)
        assert result.returncode == 1 and f"Could not fetch pinned upstream commit {BASE}" in result.stderr, result.stderr
        assert not (stage / "venv").exists() and not (stage / "install-receipt.json").exists()
        shutil.rmtree(stage)

        cli("install", *install_args)
        source = stage / "hermes-agent"
        assert run("git", "rev-parse", "HEAD", cwd=source, capture=True).stdout.strip() == BASE
        # Independently apply all pinned patches to a fresh BASE checkout and
        # compare tree hashes: the staged source must be exactly the pinned bridge.
        verify = root / "verify"
        verify.mkdir()
        env = checked_env(stage)
        run("git", "init", "-q", cwd=verify, env=env)
        upstream = args.upstream_mirror.as_uri() if args.upstream_mirror else UPSTREAM
        run("git", "fetch", "--no-tags", "--depth=1", upstream, BASE, cwd=verify, env=env)
        run("git", "checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=verify, env=env)
        for name in (PATCH, MIGRATION_PATCH, SUBSCRIPTION_PATCH):
            run("git", "apply", "--index", "--whitespace=error", str(clone / "compat" / name), cwd=verify, env=env)
        staged_tree = run("git", "write-tree", cwd=source, capture=True).stdout.strip()
        verify_tree = run("git", "write-tree", cwd=verify, capture=True).stdout.strip()
        assert staged_tree == verify_tree, (staged_tree, verify_tree)
        assert (source / "LICENSE").read_bytes() == (clone / "compat" / UPSTREAM_LICENSE).read_bytes()
        installed = stage / "home/.hermes/profiles/pilot"
        installed_plugin = installed / "plugins/discord-hermes-manager"
        assert (installed_plugin / "plugin.yaml").is_file()
        for name in (PATCH, MIGRATION_PATCH, SUBSCRIPTION_PATCH, UPSTREAM_LICENSE, CHECKSUMS):
            assert (installed_plugin / "compat" / name).read_bytes() == (clone / "compat" / name).read_bytes()
        record = json.loads((installed / "plugins/.install-metadata.json").read_text())["discord-hermes-manager"]
        assert record["pinned"] is True and record["revision"] == ref
        hermes = (stage / "venv/bin/python", "-m", "hermes_cli.main")
        env = checked_env(stage)
        subprocess.run((*hermes, "plugins", "validate", installed_plugin), cwd=source, env=env, check=True)
        no_token = subprocess.run((*hermes, "discord-hermes-manager", "check", "--guild-id", GUILD),
                                  cwd=source, env=env, capture_output=True, text=True)
        assert no_token.returncode == 1 and "Set DHM_DISCORD_BOT_TOKEN privately" in no_token.stderr
        cfg = (installed / "config.yaml").read_text()
        assert "discord-hermes-manager" in cfg and "forum_pilot:" not in cfg and "unrelated:" not in cfg
        assert not (installed / "projects.db").exists()
        dotenv = installed / ".env"
        assert not dotenv.exists() or TOKEN not in dotenv.read_text()
        receipt = json.loads((stage / "install-receipt.json").read_text())
        assert (receipt["plugin_commit"] == ref and receipt["hermes_base"] == BASE
                and receipt["patch_sha256"] == digests[PATCH]
                and receipt["migration_patch_sha256"] == digests[MIGRATION_PATCH]
                and receipt["subscription_patch_sha256"] == digests[SUBSCRIPTION_PATCH])
        result = cli("config", "--dry-run", capture=True)
        preview = stage / "pilot-config.json"
        assert result.stdout == preview.read_text()
        assert json.loads(result.stdout) == {"discord": {"forum_pilot": {
            "enabled": False, "desktop_outbound": False, "queue_discord_starter": False,
            "use_profile_text_models": False, "guild_id": GUILD, "category_id": scope["category_id"],
            "role_id": scope["admin_role_id"], "forum_id": FORUM, "project_id": PROJECT, "primary": str(workspace),
        }}}
        assert (installed / "config.yaml").read_text() == cfg
        existing = cli("install", *install_args, capture=True, check=False)
        assert existing.returncode == 1 and "stage already exists" in existing.stderr
        drifted = cli("config", "--dry-run", overrides={"--forum-id": "601"}, capture=True, check=False)
        assert drifted.returncode == 1 and "profile mapping differs" in drifted.stderr and not drifted.stdout
        assert inventory(profile) == original
        assert len(fixture.posts) == 4
        print("PASS: clean native CLI install, exact pinned bridge+migration+subscriptions, disabled dry run, fail-closed preflight, unchanged source profile")


if __name__ == "__main__":
    main()
