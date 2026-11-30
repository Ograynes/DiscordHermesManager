"""Local Hermes inventory and the Discord-only skill availability write boundary."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import stat

from ..dhm_install.discord import SetupError
from ..dhm_install.state import read
from .profile_config import EditRefused, ProfileConfig, _managed_fields, _shared_nodes

ALLOWLIST = "discord-skill-toggles.json"
MAX_CHOICES = 25
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_STALE = "The profile or approved skill changed. Reopen Skills before editing."
_UNVERIFIED = "The skill change could not be verified. Check Hermes locally before retrying."


@dataclass(frozen=True)
class SkillChoice:
    name: str
    digest: str
    enabled: bool


@dataclass(frozen=True)
class Inventory:
    entries: tuple[tuple[str, str], ...]
    total: int
    revision: tuple = ()
    choices: tuple[SkillChoice, ...] = ()


def _plugin_inventory(config):
    from hermes_cli.plugins_discovery import (collect_directory_manifests, discover_entrypoint_manifests,
                                               gate_manifest, resolve_manifest_winners)

    winners = resolve_manifest_winners(collect_directory_manifests())
    for manifest in discover_entrypoint_manifests():
        winners.setdefault(manifest.name, manifest)
    plugins = config.get("plugins", {})

    def names(key):
        values = plugins.get(key) if isinstance(plugins, dict) else None
        return {value for value in values if isinstance(value, str)} if isinstance(values, list) else set()

    enabled, disabled = names("enabled"), names("disabled")
    entries = []
    for manifest in winners.values():
        if manifest.source == "project" or not _NAME.fullmatch(manifest.name):
            continue
        if manifest.kind in {"backend", "platform", "exclusive", "model-provider"}:
            status = "managed separately"
        else:
            gate = gate_manifest(manifest, disabled, enabled)
            status = "selected" if gate.action == "load" else "not selected"
        entries.append((manifest.name, status))
    return Inventory(tuple(sorted(entries)), sum(m.source != "project" for m in winners.values()))


def _discord_list(config):
    """Strict native field shape. Do not replace aliases, scalars or environment templates."""
    skills = config.get("skills", {})
    platform = skills.get("platform_disabled", {}) if isinstance(skills, dict) else None
    values = platform.get("discord", []) if isinstance(platform, dict) else None
    if not isinstance(values, list) or not all(type(v) is str and v == v.strip() for v in values):
        return None
    return values


def _global_list_valid(config):
    skills = config.get("skills", {})
    values = skills.get("disabled", []) if isinstance(skills, dict) else None
    return isinstance(values, list) and all(type(v) is str and v == v.strip() for v in values)


def _digest_local_skill(home, entry):
    path = Path(entry["path"])
    try:
        root = home / "skills"
        relative = path.relative_to(root)
        # Do not approve a symlink, out-of-profile file, or an unbounded read.
        for part in (root, *(root.joinpath(*relative.parts[:i]) for i in range(1, len(relative.parts) + 1))):
            if part.is_symlink():
                return None
        meta = path.stat()
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > 256 * 1024:
            return None
        with path.open("rb") as handle:
            data = handle.read(256 * 1024 + 1)
        return sha256(data).hexdigest() if len(data) == meta.st_size else None
    except (OSError, ValueError):
        return None


class ExtensionInventory(ProfileConfig):
    def _approved(self, scope):
        path = self.directory / ALLOWLIST
        if path.is_symlink():
            return {}
        try:
            data = read(path)
        except (OSError, SetupError):
            return {}
        if not data or set(data) != {"guild_id", "channel_id", "skills"}:
            return {}
        if (data["guild_id"], data["channel_id"]) != scope:
            return {}
        approved = data["skills"]
        if (not isinstance(approved, dict) or len(approved) > MAX_CHOICES or any(
                not _NAME.fullmatch(name) or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                for name, digest in approved.items())):
            return {}
        return approved

    def _skills(self, snapshot, scope):
        from agent.runtime_cwd import reset_session_cwd, set_session_cwd
        from agent.skill_utils import ESSENTIAL_SKILLS, TIER_LOCAL, get_disabled_skill_names, is_disabled_entry
        from hermes_cli.config import is_managed
        from hermes_cli.skills_config import get_disabled_skills
        from tools.skills_tool import _skill_catalog, clear_skills_cache

        _, revision, raw, effective, managed = snapshot
        # No session workspace is entrusted to this landing panel. Use native catalog
        # resolution and only disclose profile-local rows; no path-qualified names.
        token = set_session_cwd(str(self.home))
        try:
            clear_skills_cache()  # in-place frontmatter changes otherwise sit behind the native TTL
            local = [row for row in _skill_catalog(skip_disabled=True)
                     if row["tier"] == TIER_LOCAL and row.get("load_name")]
        finally:
            reset_session_cwd(token)
        global_disabled = get_disabled_skills(effective) | get_disabled_skills(raw)
        discord_disabled = get_disabled_skills(effective, "discord") | get_disabled_skill_names("discord")
        raw_list = _discord_list(raw)
        can_edit = (not is_managed() and not _managed_fields(managed, "skills") and not _shared_nodes(raw, "skills")
                    and _global_list_valid(raw) and _global_list_valid(effective)
                    and raw_list is not None and raw_list == _discord_list(effective))
        approved = self._approved(scope) if can_edit else {}
        entries, choices = [], []
        for row in local:
            name = row["load_name"]
            if not _NAME.fullmatch(name):
                continue
            enabled = not is_disabled_entry(row, discord_disabled)
            entries.append((name, "available" if enabled else "disabled"))
            if (name in approved and row["status"] == "unique" and name not in ESSENTIAL_SKILLS
                    and not is_disabled_entry(row, global_disabled)
                    and approved[name] == _digest_local_skill(self.home, row)):
                choices.append(SkillChoice(name, approved[name], enabled))
        return Inventory(tuple(sorted(entries)), len(local), revision, tuple(sorted(choices, key=lambda c: c.name)))

    def inventory(self, kind, scope):
        with self._scope():
            snapshot = self._read()
            return _plugin_inventory(snapshot[3]) if kind == "plugins" else self._skills(snapshot, scope)

    def apply(self, revision, scope, choice):
        from agent.skill_utils import get_disabled_skill_names
        from hermes_cli.config import atomic_config_replace
        from hermes_cli.skills_config import get_disabled_skills

        with self._write_scope():
            snapshot = self._read()
            path, current, raw, _, _ = snapshot
            raw_list = _discord_list(raw)
            if raw_list is None or revision != current or choice not in self._skills(snapshot, scope).choices:
                raise EditRefused(_STALE)
            # Flip only availability on Discord; preserve ordering, unrelated entries,
            # environment references and the global / other-platform policy unchanged.
            values = [value for value in raw_list if value != choice.name]
            if choice.enabled:
                values.append(choice.name)
            raw.setdefault("skills", {}).setdefault("platform_disabled", {})["discord"] = values
            if self._version(path) != current[0] or path.is_symlink():
                raise EditRefused(_STALE)
            atomic_config_replace(path, raw)
            saved = self._read()
            if (_discord_list(saved[2]) != values or _discord_list(saved[3]) != values
                    or (choice.name in get_disabled_skill_names("discord")) != choice.enabled
                    or (choice.name in get_disabled_skills(saved[3], "discord")) != choice.enabled
                    or SkillChoice(choice.name, choice.digest, not choice.enabled) not in self._skills(saved, scope).choices):
                raise EditRefused(_UNVERIFIED)
