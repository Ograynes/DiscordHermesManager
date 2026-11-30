"""Offline editor for the active profile's native, file-backed model settings."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import sqlite3

from .components import ConfigSummary


# Deliberately a small subset of the shipped catalog. Never use a live catalog,
# custom labels, user-entered model names, endpoints or credentials as choices.
_CANDIDATES = (
    ("openrouter", "openai/gpt-5.4-mini"),
    ("openrouter", "anthropic/claude-haiku-4.5"),
    ("openai-api", "gpt-5.4-mini"),
    ("openai-api", "gpt-4o-mini"),
    ("anthropic", "claude-haiku-4-5-20251001"),
    ("gemini", "gemini-3.1-flash-lite-preview"),
)
_STOCK_BASES = {
    "openrouter": "https://openrouter.ai/api/v1",
    "openai-api": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
}
MAX_FALLBACKS = 25  # Discord's string-select option limit.
_FALLBACKS = ("fallback_providers", "fallback_model")
Choice = int | tuple[str, str]


class EditRefused(Exception):
    """Only fixed, non-sensitive UI text is allowed in this exception."""


@dataclass(frozen=True)
class SettingsView:
    revision: tuple
    summary: ConfigSummary
    models: tuple[tuple[str, str], ...]
    main_label: str | None
    primary_editable: bool
    fallbacks_editable: bool
    fallback_labels: tuple[str, ...]


def _model_block(config):
    model = config.get("model")
    return model if isinstance(model, dict) else {"default": model}


def _managed_fields(managed, *keys):
    return any(key.split(".", 1)[0] in keys for key in managed)


def _shared_nodes(raw, *keys):
    # The native round-trip writer edits aliased mappings and lists in place.
    # Don't let a write to one of these keys silently modify another setting.
    def collect(value, seen, repeated):
        if not isinstance(value, (dict, list)):
            return
        node = id(value)
        if node in seen:
            repeated.add(node)
            return
        seen.add(node)
        for child in value.values() if isinstance(value, dict) else value:
            collect(child, seen, repeated)

    affected, duplicates = set(), set()
    for key in keys:
        collect(raw.get(key), affected, duplicates)
    if duplicates:
        return True
    outside: set[int] = set()
    for key, value in raw.items():
        if key not in keys:
            collect(value, outside, set())
    return bool(affected & outside)


def _primary_editable(raw, effective, managed):
    from hermes_cli.route_identity import ENDPOINT_CREDENTIAL_KEYS, ENDPOINT_KEY_POINTER_KEYS

    if _managed_fields(managed, "model", "provider", "base_url", "api_base", "context_length"):
        return False
    if any(raw.get(k) for k in ("provider", "base_url", "api_base", "context_length")):
        return False  # Don't reactivate a legacy route or pin by dropping its modern counterpart.
    if _shared_nodes(raw, "model"):
        return False
    block = _model_block(effective)
    if any(block.get(k) or _model_block(raw).get(k) for k in (*ENDPOINT_CREDENTIAL_KEYS, *ENDPOINT_KEY_POINTER_KEYS)):
        return False
    provider = block.get("provider")
    if provider and provider not in ("auto", "gemini", *_STOCK_BASES):
        return False  # Custom/unknown primaries stay under Desktop/CLI control.
    base = block.get("base_url")
    return not base or (isinstance(base, str) and isinstance(provider, str)
                        and base.rstrip("/") == _STOCK_BASES.get(provider))


def _catalog(config):
    from hermes_cli.models_catalog_static import OPENROUTER_MODELS, _PROVIDER_MODELS
    from hermes_cli.providers import resolve_custom_provider, resolve_user_provider
    from hermes_cli.config import get_compatible_custom_providers

    declared = config.get("providers")
    declared = declared if isinstance(declared, dict) else {}
    custom = get_compatible_custom_providers(config)
    openrouter = {model for model, _ in OPENROUTER_MODELS}
    return tuple((provider, model) for provider, model in _CANDIDATES
                 if model in (openrouter if provider == "openrouter" else _PROVIDER_MODELS.get(provider, ()))
                 and resolve_user_provider(provider, declared) is None
                 and resolve_custom_provider(provider, custom) is None)


def _entries(value):
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list) and all(isinstance(entry, dict) for entry in value):
        return value
    raise EditRefused("This fallback list needs to be edited in Desktop or the CLI.")


def _fallback_groups(raw, effective):
    """Keep each raw row (including templates, options and legacy duplicates) by effective slot."""
    from hermes_cli.fallback_config import _entry_identity, get_fallback_chain

    groups = {}
    for key in _FALLBACKS:
        for source, resolved in zip(_entries(raw.get(key)), _entries(effective.get(key)), strict=True):
            route = get_fallback_chain({"fallback_providers": [resolved]})
            if not route or not all(isinstance(source.get(k), str) for k in ("provider", "model")):
                raise EditRefused("This fallback list needs to be edited in Desktop or the CLI.")
            identity = _entry_identity(route[0])
            groups.setdefault(identity, []).append(source)
    return groups


class ModelSettings:
    def __init__(self, home: Path, directory: Path):
        self.home, self.directory = home, directory

    @contextmanager
    def _scope(self):
        from agent.secret_scope import reset_secret_scope, set_secret_scope
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from hermes_cli.config_backend import get_config_backend
        from tui_gateway.launch_profile_policy import owner_secret_scope

        token = set_hermes_home_override(self.home)
        try:
            if get_config_backend().name != "file":
                raise EditRefused("This configuration panel requires a local Hermes profile.")
            # Use native profile env/cached sources, without hydrating external ones.
            secret_token = set_secret_scope(owner_secret_scope(self.home), profile_home=str(self.home))
            try:
                yield
            finally:
                reset_secret_scope(secret_token)
        finally:
            reset_hermes_home_override(token)

    @staticmethod
    def _version(path):
        from hermes_cli.config_backend import config_cache_version

        try:
            return config_cache_version(path)
        except FileNotFoundError:
            return None

    def _read(self):
        from hermes_cli.config import get_config_path
        from hermes_cli.config_backend import read_config_doc
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_cli.managed_scope import load_managed_config

        path = get_config_path()
        if path != self.home / "config.yaml" or path.is_symlink():
            raise EditRefused("This configuration panel requires a local Hermes profile.")
        version = self._version(path)
        raw = {} if version is None else read_config_doc(path)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise EditRefused("The profile configuration could not be read.")
        managed = load_managed_config(strict=True)
        effective = load_user_config_effective(path, fail_closed=True)
        if self._version(path) != version:
            raise EditRefused("Settings changed. Open Configuration again before editing.")
        # Includes env/managed changes that could change the meaning of a numbered slot.
        # Never sent to Discord and never used as a component ID.
        revision = (version, sha256(repr((effective, managed)).encode()).digest())
        return path, revision, raw, effective, managed

    @staticmethod
    def _view(revision, raw, effective, managed):
        from hermes_cli.config import is_managed, split_model_config_default
        from hermes_cli.fallback_config import get_fallback_chain

        routes = _catalog(effective)
        model = _model_block(effective)
        candidate, _ = split_model_config_default(model.get("default") or model.get("model"))
        chain = get_fallback_chain(effective)
        fallback_ok = (not is_managed() and not _managed_fields(managed, *_FALLBACKS)
                       and len(chain) <= MAX_FALLBACKS and not _shared_nodes(raw, *_FALLBACKS))
        if fallback_ok:
            try:
                _fallback_groups(raw, effective)
            except (EditRefused, ValueError):
                fallback_ok = False
        safe_names = {(p, m): route_label((p, m)) for p, m in routes}
        labels = tuple(safe_names.get((row["provider"], row["model"]), "Private route")
                       if set(row) == {"provider", "model"} else "Private route" for row in chain[:MAX_FALLBACKS])
        primary_ok = not is_managed() and _primary_editable(raw, effective, managed)
        main_label = None if not candidate else (
            safe_names.get((str(model.get("provider") or ""), candidate), "Private route")
            if primary_ok else "Private route")
        return SettingsView(revision, ConfigSummary(bool(candidate), len(chain)), routes, main_label,
                            primary_ok, fallback_ok, labels)

    def read(self):
        with self._scope():
            return self._view(*self._read()[1:])

    def apply(self, revision, operation: str, option: Choice):
        from hermes_cli.config import _CONFIG_LOCK, _expand_env_vars, atomic_config_replace
        from hermes_cli.config_backend import CONFIG_MUTATION_LOCK
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_cli.fallback_config import _entry_identity, get_fallback_chain
        from hermes_cli.model_switch import ModelSwitchResult, apply_model_selection

        # Serialize Discord workers across processes, and share both native
        # process locks with Desktop/settings and other native model writers.
        with self._scope(), closing(sqlite3.connect(self.directory / ".config.lock.db", timeout=0)) as db:
            try:
                db.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise EditRefused("Another settings edit is in progress. Open Configuration again.") from None
                raise
            with CONFIG_MUTATION_LOCK, _CONFIG_LOCK:
                path, current, raw, effective, managed = self._read()
                if current != revision:
                    raise EditRefused("Settings changed. Open Configuration again before editing.")
                view = self._view(current, raw, effective, managed)
                chain = get_fallback_chain(effective)
                if operation == "main" and view.primary_editable and option in view.models:
                    assert isinstance(option, tuple)
                    provider, model = option
                    raw_block = _model_block(raw)
                    updated = apply_model_selection(raw_block, ModelSwitchResult(
                        success=True, target_provider=provider, new_model=model))
                    for key in ("model", "name", "api_base"):
                        updated.pop(key, None)
                    raw["model"] = updated
                    expected_model = _expand_env_vars(updated)
                elif operation != "main" and view.fallbacks_editable:
                    expected_model = None
                    groups = _fallback_groups(raw, effective)
                    order = list(groups)
                    if operation == "add" and len(order) < MAX_FALLBACKS and option in view.models:
                        assert isinstance(option, tuple)
                        provider, model = option
                        entry = {"provider": provider, "model": model}
                        slot = _entry_identity(entry)
                        if slot in groups:
                            raise EditRefused("That route is already in the fallback list.")
                        groups[slot] = [entry]
                        order.append(slot)
                        chain.append(entry)
                    elif operation == "remove" and isinstance(option, int) and 0 <= option < len(order):
                        order.pop(option)
                        chain.pop(option)
                    elif operation == "up" and isinstance(option, int) and 0 < option < len(order):
                        order[option - 1], order[option] = order[option], order[option - 1]
                        chain[option - 1], chain[option] = chain[option], chain[option - 1]
                    else:
                        raise EditRefused("That configuration choice is not available.")
                    raw["fallback_providers"] = [row for slot in order for row in groups[slot]]
                    raw.pop("fallback_model", None)
                else:
                    raise EditRefused("That configuration choice is not available.")

                if self._version(path) != current[0]:
                    raise EditRefused("Settings changed. Open Configuration again before editing.")
                atomic_config_replace(path, raw)
                saved = load_user_config_effective(path, fail_closed=True)
                block = _model_block(saved)
                if ((expected_model is not None and block != expected_model)
                        or chain != get_fallback_chain(saved)):
                    raise EditRefused("The effective change could not be verified. Check Desktop before retrying.")


def route_label(route):
    provider, model = route
    return f"{provider} · {model}"
