"""Opt-in clean-clone smoke test; needs a local private bundle and Hermes PM prerequisites."""

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dhm_install.discord import DiscordAPI
from dhm_install.provision import setup
from test_provision_http import Fixture, GUILD, TOKEN

PROJECT = "p_0123abcd"
FORUM = "600"


def run(*args, cwd=REPO, capture=False, check=True):
    return subprocess.run(args, cwd=cwd, text=True, capture_output=capture, check=check)


def inventory(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest() for p in root.rglob("*") if p.is_file()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--upstream-mirror", type=Path)
    args = parser.parse_args()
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

        mirror = ("--upstream-mirror", args.upstream_mirror.resolve()) if args.upstream_mirror else ()
        install_args = ("--bundle", args.bundle.resolve(), "--plugin-ref", ref, *mirror)
        for override, msg in (({"--role-id": GUILD}, "explicit guild and role"),
                              ({"--forum-id": scope["kanban_forum_id"]}, "separate project forum"),
                              ({"--project-id": "pilot-project"}, "immutable Hermes project ID"),
                              ({"--stage": profile / "stage"}, "must be separate")):
            result = cli("install", *install_args, overrides=override, capture=True, check=False)
            assert result.returncode == 1 and msg in result.stderr, result.stderr
            assert not stage.exists()
        bad_bundle = root / "bad-bundle"
        bad_bundle.mkdir()
        (bad_bundle / "hermes-discord-forum.patch").write_text("not the pinned patch")
        result = cli("install", "--bundle", bad_bundle, "--plugin-ref", ref, capture=True, check=False)
        assert result.returncode == 1 and "checksum" in result.stderr and not stage.exists(), result.stderr

        cli("install", *install_args)
        assert run("git", "rev-parse", "HEAD", cwd=stage / "hermes-agent", capture=True).stdout.strip() == (
            "8fc0374447313e276f6b9a2764bfc750190c966a")
        assert (stage / "hermes-agent/plugins/platforms/discord/forum_bridge_ingress.py").is_file()
        installed = stage / "home/.hermes/profiles/pilot"
        assert (installed / "plugins/discord-hermes-manager/plugin.yaml").is_file()
        cfg = (installed / "config.yaml").read_text()
        assert "discord-hermes-manager" in cfg and "forum_pilot:" not in cfg and "unrelated:" not in cfg
        assert not (installed / "projects.db").exists()
        env = installed / ".env"
        assert not env.exists() or TOKEN not in env.read_text()
        receipt = json.loads((stage / "install-receipt.json").read_text())
        assert receipt["plugin_commit"] == ref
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
        print("PASS: clean native CLI install, exact pinned bridge, disabled dry run, fail-closed preflight, unchanged source profile")


if __name__ == "__main__":
    main()
