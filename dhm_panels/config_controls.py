"""Private, single-use Discord components for editing profile model settings."""

from dataclasses import dataclass
import re
import secrets
import time

from .components import PREFIX, config_view, message
from .i18n import EN as EN_DEFAULT, normalize_locale, t
from .model_settings import MAX_FALLBACKS, Choice, SettingsView, route_label


_EDIT = re.compile(rf"{re.escape(PREFIX)}cfg:(main|add|remove|up):([0-9a-f]{{32}})\Z")
_OPTION = re.compile(r"(?:[0-9]|[12][0-9])\Z")
EDITOR_PREFIX = f"{PREFIX}cfg:"
OPEN_CONFIG = f"{PREFIX}config:0"


@dataclass(frozen=True)
class Editor:
    user_id: int
    interaction_id: int
    landing_id: int
    expires: float
    revision: tuple
    options: dict[str, dict[str, Choice]]


class ConfigControls:
    def __init__(self):
        self._editors: dict[str, Editor] = {}

    def open(self, interaction, view: SettingsView, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        token = secrets.token_hex(16)
        now = time.monotonic()
        self._editors = {key: editor for key, editor in self._editors.items() if editor.expires > now}
        # Keep bounded even if operators repeatedly open without editing.
        if len(self._editors) >= 256:
            self._editors.pop(next(iter(self._editors)))
        rows = []
        available = {}

        def menu(operation, placeholder, items):
            choices = [{"label": label, "value": str(index), "default": False}
                       for index, (label, _) in enumerate(items)]
            if not choices:
                return
            rows.append({"type": 1, "components": [{"type": 3, "custom_id": f"{EDITOR_PREFIX}{operation}:{token}",
                         "placeholder": placeholder, "min_values": 1, "max_values": 1, "options": choices}]})
            available[operation] = {str(index): value for index, (_, value) in enumerate(items)}

        stock = [(route_label(route), route) for route in view.models]
        if view.primary_editable:
            menu("main", t(lang, "cfg.set_main"), stock)
        if view.fallbacks_editable:
            if view.summary.fallback_count < MAX_FALLBACKS:
                menu("add", t(lang, "cfg.append_fallback"), stock)
            positions = [(f"{index + 1}. {label}", index) for index, label in enumerate(view.fallback_labels)]
            menu("remove", t(lang, "cfg.remove_fallback"), positions)
            menu("up", t(lang, "cfg.move_up"), positions[1:])
        text = config_view(view.summary, lang=lang)
        if view.main_label:
            text += "\n" + t(lang, "cfg.current_main", label=view.main_label)
        if view.fallback_labels:
            text += "\n" + "\n".join(f"{idx + 1}. {label}" for idx, label in enumerate(view.fallback_labels))
        if not view.primary_editable:
            text += "\n" + t(lang, "cfg.main_locked")
        if not view.fallbacks_editable:
            text += "\n" + t(lang, "cfg.fallbacks_locked")
        if available:
            text += "\n" + t(lang, "cfg.hint")
            self._editors[token] = Editor(interaction.user.id, interaction.id, interaction.message.id,
                                          now + 300, view.revision, available)
        return {"type": 4, "data": message(text, *rows, private=True)}

    def check(self, interaction):
        data, msg = interaction.data, interaction.message
        match = _EDIT.fullmatch(data["custom_id"])
        if not match or data.get("component_type") != 3 or msg is None or not msg.flags.ephemeral:
            return None
        operation, token = match.groups()
        editor = self._editors.get(token)
        metadata = getattr(msg, "interaction_metadata", None)
        if (editor is None or editor.expires <= time.monotonic() or editor.user_id != interaction.user.id
                or metadata is None or metadata.id != editor.interaction_id):
            return None
        values = data.get("values")
        if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str) or not _OPTION.fullmatch(values[0]):
            return None
        option = editor.options.get(operation, {}).get(values[0])
        return None if option is None else (token, editor, operation, option)

    def claim(self, token):
        # Called on the gateway loop, after a fresh check of the exact role/scope.
        return self._editors.pop(token, None) is not None
