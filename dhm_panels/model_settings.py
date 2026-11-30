"""Offline editor for the active profile's native, file-backed model settings."""

from __future__ import annotations

from dataclasses import dataclass

from .components import ConfigSummary
from .profile_config import EditRefused, ProfileConfig, _managed_fields, _shared_nodes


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


class ModelSettings(ProfileConfig):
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
        from hermes_cli.config import _expand_env_vars, atomic_config_replace
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_cli.fallback_config import _entry_identity, get_fallback_chain
        from hermes_cli.model_switch import ModelSwitchResult, apply_model_selection

        with self._write_scope():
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
