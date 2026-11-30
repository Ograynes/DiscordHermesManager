"""Build a disposable, disabled forum pilot from an existing Hermes profile."""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

from .cli import PLUGIN_NAME
from .discord import SetupError, snowflake
from .state import JOURNAL, SCOPE, SLOTS, provisioned_scope

BASE = "8fc0374447313e276f6b9a2764bfc750190c966a"
UPSTREAM = "https://github.com/NousResearch/hermes-agent.git"
PATCH = "hermes-discord-forum.patch"
MIGRATION_PATCH = "hermes-discord-forum-migration.patch"
SUBSCRIPTION_PATCH = "hermes-discord-forum-subscriptions.patch"
UPSTREAM_LICENSE = "LICENSE.hermes-agent"
CHECKSUMS = "SHA256SUMS"
REPO = Path(__file__).resolve().parents[1]
BUNDLED_COMPAT = REPO / "compat"
IDENTITIES = ("guild_id", "bot_id", "application_id", "guild_owner_id")
NATIVE_CONFIG_CHECK = """
import json
import sys
from plugins.platforms.discord.forum_bridge_ingress import Pilot

raw = json.load(sys.stdin)['discord']['forum_pilot']
candidate = Pilot.parse({**raw, 'enabled': True})
if (raw['enabled'] is not False or Pilot.parse(raw) is not None or
        candidate.desktop_outbound or candidate.queue_discord_starter or
        candidate.text_runtime_enabled or candidate.desktop_text_member_id is not None):
    raise SystemExit('Expected a disabled, passive-only pilot')
"""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SetupError(message)


def owned_path(path: Path, *, directory: bool = False) -> Path:
    require(path.is_absolute() and path.resolve(strict=True) == path,
            "Use absolute, canonical paths, with no symlinks.")
    require(path.is_dir() if directory else path.is_file(), "Unexpected input path type.")
    if hasattr(os, "geteuid"):
        st = path.stat()
        require(st.st_uid == os.geteuid() and not st.st_mode & 0o022,
                "Profile inputs must be owned by the caller and not group/world writable.")
    return path


def unique_object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), "Provisioning state contains duplicate keys.")
    return result


def read_object(path: Path) -> dict:
    data = json.loads(owned_path(path).read_bytes(), object_pairs_hook=unique_object)
    require(isinstance(data, dict), "Expected a JSON object.")
    return data


def scope_from_profile(profile: Path) -> dict:
    directory = owned_path(profile / "plugin-data" / PLUGIN_NAME, directory=True)
    scope, journal = (read_object(directory / name) for name in (SCOPE, JOURNAL))
    require(set(scope) == {"schema_version", *IDENTITIES, *(f"{slot}_id" for slot in SLOTS)} and
            type(scope["schema_version"]) is int and scope["schema_version"] == 1,
            "Expected a complete v1 provisioned scope.")
    require(set(journal) == {"schema_version", *IDENTITIES, "nonce", "ids", "pending"} and
            type(journal["schema_version"]) is int and isinstance(journal["ids"], dict) and
            set(journal["ids"]) == set(SLOTS) and journal["pending"] is None and
            isinstance(journal["nonce"], str) and re.fullmatch(r"[a-f0-9]{24}", journal["nonce"]) is not None and
            scope == provisioned_scope(journal), "Scope does not match the completed provisioning journal.")
    identities = {snowflake(scope[key]) for key in IDENTITIES}
    resources = {snowflake(scope[f"{key}_id"]) for key in SLOTS}
    require(len(resources) == len(SLOTS) and not resources & identities,
            "Provisioning state contains overlapping resource identities.")
    return scope


def project_primary(profile: Path, project_id: str) -> Path:
    require(re.fullmatch(r"p_[0-9a-f]{8}", project_id) is not None,
            "Use an exact immutable Hermes project ID, not a slug or name.")
    db = owned_path(profile / "projects.db")
    wal = db.with_name("projects.db-wal")
    require(not wal.is_symlink() and (not wal.exists() or wal.stat().st_size == 0),
            "Projects DB has an active WAL; stop writers and use a checkpointed profile.")
    # The profile must be quiescent. Immutable mode prevents even SQLite sidecar writes.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        row = conn.execute("SELECT primary_path FROM projects WHERE id = ? AND archived = 0", (project_id,)).fetchone()
        if row is None or not isinstance(row[0], str):
            raise SetupError("No active project with that ID and a primary folder.")
        primary = Path(row[0])
        require(primary.is_absolute() and primary.is_dir() and str(primary.resolve()) == row[0],
                "Project primary must be an existing canonical absolute directory.")
        owners = conn.execute("SELECT f.project_id, f.is_primary FROM project_folders f JOIN projects p "
                              "ON p.id = f.project_id WHERE f.path = ? AND p.archived = 0", (row[0],)).fetchall()
        require(owners == [(project_id, 1)], "The selected project must exclusively own its exact primary folder.")
    return primary


def pilot_config(args: argparse.Namespace) -> tuple[dict, str]:
    profile = owned_path(args.profile, directory=True)
    scope = scope_from_profile(profile)
    require(snowflake(args.guild_id) == scope["guild_id"] and snowflake(args.role_id) == scope["admin_role_id"],
            "The explicit guild and role must match this profile's provisioned scope.")
    forum_id = snowflake(args.forum_id)
    require(forum_id not in (value for key, value in scope.items() if key.endswith("_id")),
            "Use a separate project forum; the provisioned Kanban forum is not a pilot destination.")
    primary = project_primary(profile, args.project_id)
    for source in (profile, primary, REPO):
        require(not args.stage.is_relative_to(source) and not source.is_relative_to(args.stage),
                "The stage must be separate from the source profile, project workspace and plugin checkout.")
    config = {"discord": {"forum_pilot": {
        "enabled": False, "guild_id": scope["guild_id"], "category_id": scope["category_id"],
        "forum_id": forum_id, "role_id": scope["admin_role_id"], "project_id": args.project_id,
        "primary": str(primary), "desktop_outbound": False, "queue_discord_starter": False,
        "use_profile_text_models": False,
    }}}
    return config, hashlib.sha256(serialized(scope).encode()).hexdigest()


def serialized(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def checked_env(stage: Path) -> dict[str, str]:
    # Do not inherit profile selectors, credentials, git config, PM state or Python imports.
    # Windows is not supported by this wrapper; PM and Git run in an isolated POSIX HOME.
    return {"PATH": os.environ["PATH"], "HOME": str(stage / "home"),
            "HERMES_HOME": str(stage / "home" / ".hermes" / "profiles" / "pilot"),
            "TMPDIR": str(stage / "tmp"), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "PYTHONDONTWRITEBYTECODE": "1", "HERMES_DISABLE_LAZY_INSTALLS": "1"}


def command(*args, cwd: Path, env: dict, data: str | None = None, capture: bool = False) -> str:
    result = subprocess.run(args, cwd=cwd, env=env, encoding="utf-8", input=data,
                            stdin=subprocess.DEVNULL if data is None else None,
                            stdout=subprocess.PIPE if capture else None, check=True)
    return result.stdout.strip() if capture else ""


def pinned_digests(directory: Path) -> dict[str, str]:
    sums = owned_path(directory / CHECKSUMS).read_text(encoding="utf-8")
    digests: dict[str, str] = {}
    for line in sums.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        digest, name = line.split(None, 1)
        name = name.strip().lstrip("*")
        require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None and name, "Malformed SHA256SUMS entry.")
        require(name not in digests, "Duplicate SHA256SUMS entry.")
        digests[name] = digest
    require({PATCH, MIGRATION_PATCH, SUBSCRIPTION_PATCH, UPSTREAM_LICENSE} <= set(digests),
            "SHA256SUMS must pin all three patches and the upstream license.")
    return digests


def compatibility_inputs(bundle: Path | None) -> tuple[bytes, bytes, bytes, bytes, dict[str, str]]:
    # An explicit override must contain the same reviewed bytes; never fall back.
    try:
        directory = owned_path(bundle if bundle is not None else BUNDLED_COMPAT, directory=True)
        digests = pinned_digests(BUNDLED_COMPAT)
        if bundle is not None:
            require(pinned_digests(directory) == digests,
                    "Compatibility checksum manifest differs from the bundled pins.")
        blobs: dict[str, bytes] = {}
        for name in (PATCH, MIGRATION_PATCH, SUBSCRIPTION_PATCH, UPSTREAM_LICENSE):
            data = owned_path(directory / name).read_bytes()
            require(hashlib.sha256(data).hexdigest() == digests[name], f"{name} checksum does not match the pin.")
            blobs[name] = data
    except FileNotFoundError:
        raise SetupError("Compatibility inputs are missing; expected the pinned patches and upstream license.") from None
    return blobs[PATCH], blobs[MIGRATION_PATCH], blobs[SUBSCRIPTION_PATCH], blobs[UPSTREAM_LICENSE], digests


def checkout_upstream(stage: Path, url: str, patch: bytes, migration: bytes, subscription: bytes, license_bytes: bytes, env: dict) -> Path:
    source = stage / "hermes-agent"
    source.mkdir()

    def git(*args, capture=False, data=None):
        return command("git", *args, cwd=source, env=env, capture=capture, data=data)

    git("init", "-q")
    try:
        git("fetch", "--no-tags", "--depth=1", url, BASE)
    except subprocess.CalledProcessError:
        raise SetupError(f"Could not fetch pinned upstream commit {BASE} from the selected source.") from None
    git("checkout", "--quiet", "--detach", "FETCH_HEAD")
    require(git("rev-parse", "HEAD", capture=True) == BASE and
            not git("status", "--porcelain", "--untracked-files=all", capture=True),
            "Expected the pinned, clean Hermes base checkout.")
    require((source / "LICENSE").read_bytes() == license_bytes, "The pinned checkout's upstream license differs.")
    options = ("--index", "--whitespace=error", "-")
    # Ordered deltas: bridge, then migration, then subscriptions; all pinned by SHA256SUMS.
    for blob in (patch, migration, subscription):
        git("apply", "--check", *options, data=blob.decode("utf-8"))
        git("apply", *options, data=blob.decode("utf-8"))
    git("diff", "--cached", "--check")
    return source


def install(args: argparse.Namespace, config: dict, scope_digest: str) -> None:
    require(sys.version_info[:2] == (3, 14), "The pinned Hermes lock requires Python 3.14 for install.")
    require(re.fullmatch(r"[0-9a-f]{40}", args.plugin_ref) is not None, "Use an exact plugin commit SHA.")
    stage = args.stage
    env = checked_env(stage)
    # Git's isolated environment points at directories that do not exist yet; the
    # read-only clone checks need neither a HOME nor a temporary directory.
    actual_ref = command("git", "rev-parse", "HEAD", cwd=REPO, env=env, capture=True)
    status = command("git", "status", "--porcelain", "--untracked-files=all", cwd=REPO, env=env, capture=True)
    require(actual_ref == args.plugin_ref and not status, "Run from a clean plugin clone at the exact requested commit.")
    patch, migration, subscription, license_bytes, digests = compatibility_inputs(args.bundle)
    url = owned_path(args.upstream_mirror, directory=True).as_uri() if args.upstream_mirror is not None else UPSTREAM
    try:
        stage.mkdir(mode=0o700)  # Exclusive: no resume, overlay, or replacement of an existing profile.
    except FileExistsError:
        raise SetupError("The stage already exists; choose a new disposable path.") from None
    for path in (stage / "home", stage / "tmp"):
        path.mkdir(mode=0o700)
    profile = Path(env["HERMES_HOME"])
    profile.mkdir(parents=True, mode=0o700)
    source = checkout_upstream(stage, url, patch, migration, subscription, license_bytes, env)
    bootstrap_python = getattr(sys, "_base_executable", sys.executable)
    venv = stage / "venv"
    command(bootstrap_python, "-m", "pm.build_env", "--source", source, "--out", venv,
            "--python", bootstrap_python, "--extra", "discord", cwd=source, env=env)
    python = venv / "bin" / "python"
    command(python, "-c", NATIVE_CONFIG_CHECK, cwd=source, env=env, data=serialized(config))
    cli = (python, "-m", "hermes_cli.main")
    command(*cli, "plugins", "install", REPO.as_uri(), "--ref", args.plugin_ref, "--enable", cwd=source, env=env)
    command(*cli, PLUGIN_NAME, "--help", cwd=source, env=env)
    (stage / "pilot-config.json").write_text(serialized(config), encoding="utf-8")
    (stage / "install-receipt.json").write_text(serialized({
        "hermes_base": BASE, "patch_sha256": digests[PATCH], "migration_patch_sha256": digests[MIGRATION_PATCH],
        "subscription_patch_sha256": digests[SUBSCRIPTION_PATCH],
        "plugin_commit": actual_ref,
        "profile": str(args.profile), "config_sha256": hashlib.sha256(serialized(config).encode()).hexdigest(),
        "scope_sha256": scope_digest,
    }), encoding="utf-8")


def dry_run(args: argparse.Namespace, config: dict, scope_digest: str) -> None:
    stage = owned_path(args.stage, directory=True)
    receipt = read_object(stage / "install-receipt.json")
    preview = owned_path(stage / "pilot-config.json").read_bytes()
    sums = pinned_digests(BUNDLED_COMPAT)
    require(receipt.get("hermes_base") == BASE and receipt.get("patch_sha256") == sums[PATCH]
            and receipt.get("migration_patch_sha256") == sums[MIGRATION_PATCH]
            and receipt.get("subscription_patch_sha256") == sums[SUBSCRIPTION_PATCH]
            and receipt.get("profile") == str(args.profile) and receipt.get("scope_sha256") == scope_digest and
            preview == serialized(config).encode() and
            receipt.get("config_sha256") == hashlib.sha256(preview).hexdigest(),
            "The stage receipt, preview or profile mapping differs; build a new disposable stage.")
    print(serialized(config), end="")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    verbs = parser.add_subparsers(dest="verb", required=True)
    for verb in ("install", "config"):
        cmd = verbs.add_parser(verb)
        cmd.add_argument("--profile", type=Path, required=True, help="Existing, idle source Hermes profile directory")
        cmd.add_argument("--stage", type=Path, required=True, help="Separate absolute disposable build directory")
        cmd.add_argument("--guild-id", required=True)
        cmd.add_argument("--role-id", required=True, help="Exact provisioned Hermes Manager role ID")
        cmd.add_argument("--forum-id", required=True, help="Operator-selected project forum ID (not Kanban)")
        cmd.add_argument("--project-id", required=True, help="Exact active Hermes project ID in the source profile")
        if verb == "install":
            cmd.add_argument("--bundle", type=Path, help="Directory containing byte-identical pinned patch files and upstream license (default: checkout's compat/)")
            cmd.add_argument("--plugin-ref", required=True, help="Commit of this clean plugin clone")
            cmd.add_argument("--upstream-mirror", type=Path, help="Trusted local Git mirror of the pinned upstream base")
        else:
            cmd.add_argument("--dry-run", action="store_true", required=True, help="Validate and preview only")
    args = parser.parse_args()
    try:
        require(os.name == "posix", "This wrapper requires POSIX.")
        require(args.stage.is_absolute() and args.stage.resolve() == args.stage,
                "Use a canonical absolute stage path with no symlinks.")
        config, scope_digest = pilot_config(args)
        if args.verb == "install":
            install(args, config, scope_digest)
            print(f"Staged disabled pilot preview: {args.stage / 'pilot-config.json'}")
        else:
            dry_run(args, config, scope_digest)
    except (SetupError, OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        msg = str(exc) if isinstance(exc, SetupError) else type(exc).__name__
        print(f"DiscordHermesManager pilot: {msg}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
