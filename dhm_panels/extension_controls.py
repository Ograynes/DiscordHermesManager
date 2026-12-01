"""Private Components V2 controls for the Plugins & Skills landing message."""

import asyncio
from dataclasses import dataclass
import re
import secrets
import time

from .components import PREFIX, Row, message, notice
from .extension_inventory import SkillChoice
from .i18n import EN as EN_DEFAULT, normalize_locale, t
from .profile_config import EditRefused
from .routes import Surface

EXTENSION_PREFIX = f"{PREFIX}extensions:"
_OPEN = {f"{EXTENSION_PREFIX}{kind}": kind for kind in ("plugins", "skills")}
_PICK = re.compile(rf"{re.escape(EXTENSION_PREFIX)}skill:([0-9a-f]{{32}})")
_PAGE_SIZE = 20


def extensions_panel(*, lang: str = EN_DEFAULT):
    lang = normalize_locale(lang)
    return message(f"{t(lang, 'panel.extensions.title')}\n{t(lang, 'panel.extensions.body')}",
                   {"type": 1, "components": [
                       {"type": 2, "style": 2, "label": t(lang, f"panel.extensions.{kind}"), "custom_id": custom,
                        "disabled": False}
                       for custom, kind in _OPEN.items()]})


@dataclass(frozen=True)
class Editor:
    actor: int
    origin: int
    landing: int
    scope: tuple[str, str]
    expires: float
    revision: tuple
    choices: dict[str, SkillChoice]


class ExtensionControls:
    def __init__(self, runtime, inventory):
        self.runtime, self.inventory = runtime, inventory
        self.editors: dict[str, Editor] = {}

    def _authorized(self, interaction, landing=None):
        rt = self.runtime
        return (not rt.bot.is_closed()
                and rt._prepare(interaction, landing, surface=Surface.EXTENSIONS) is not None)

    async def handle(self, interaction, custom, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        if interaction.data.get("component_type") == 2 and custom in _OPEN:
            if self._authorized(interaction) and not interaction.message.flags.ephemeral:
                return await self._open(interaction, _OPEN[custom], lang=lang)
        elif interaction.data.get("component_type") == 3 and (match := _PICK.fullmatch(custom)):
            if await self._toggle(interaction, match[1], lang=lang):
                return None
        return notice(t(lang, "notice.denied"))

    async def _open(self, interaction, kind, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        scope = (str(interaction.guild_id), str(interaction.channel_id))
        try:
            inventory = await asyncio.wait_for(asyncio.to_thread(self.inventory.inventory, kind, scope), timeout=1.5)
        except (Exception, SystemExit):
            return notice(t(lang, "ext.inventory_unreadable"))
        if not self._authorized(interaction):
            return notice(t(lang, "notice.denied"))
        shown = inventory.entries[:_PAGE_SIZE]
        text = t(lang, f"ext.{kind}.title") + "\n" + t(lang, "ext.showing", shown=len(shown), total=inventory.total)
        if shown:
            text += "\n" + "\n".join(f"• `{name}` — {status}" for name, status in shown)
        if kind == "plugins":
            return notice(text + "\n" + t(lang, "ext.plugins_footer"))
        if not inventory.choices:
            return notice(text + "\n" + t(lang, "ext.no_toggles"))

        token, now = secrets.token_hex(16), time.monotonic()
        self.editors = {key: editor for key, editor in self.editors.items() if editor.expires > now}
        if len(self.editors) >= 256:
            self.editors.pop(next(iter(self.editors)))
        choices = {str(i): choice for i, choice in enumerate(inventory.choices)}
        self.editors[token] = Editor(interaction.user.id, interaction.id, interaction.message.id,
                                     scope, now + 300, inventory.revision, choices)
        row: Row = {"type": 1, "components": [{
            "type": 3, "custom_id": f"{EXTENSION_PREFIX}skill:{token}",
            "placeholder": t(lang, "ext.placeholder"), "min_values": 1, "max_values": 1,
            "options": [{"label": t(lang, "ext.disable" if choice.enabled else "ext.enable", name=choice.name),
                         "value": value, "default": False} for value, choice in choices.items()],
        }]}
        text += "\n" + t(lang, "ext.hint")
        return {"type": 4, "data": message(text, row, private=True)}

    def _selection(self, interaction, token):
        editor = self.editors.get(token)
        msg = interaction.message
        metadata = getattr(msg, "interaction_metadata", None)
        values = interaction.data.get("values")
        if (editor is None or editor.expires <= time.monotonic() or editor.actor != interaction.user.id
                or editor.scope != (str(interaction.guild_id), str(interaction.channel_id))
                or msg is None or not msg.flags.ephemeral or getattr(metadata, "id", None) != editor.origin
                or not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str)):
            return None
        choice = editor.choices.get(values[0])
        return (editor, choice) if choice is not None else None

    async def _toggle(self, interaction, token, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        selection = self._selection(interaction, token)
        if selection is None:
            return False
        editor, choice = selection
        if not self._authorized(interaction, editor.landing) or self.editors.pop(token, None) is None:
            return False
        rt = self.runtime
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except (rt.discord.HTTPException, rt.discord.InteractionResponded):
            return True

        try:
            if not self._authorized(interaction, editor.landing) or not await rt.extension_write_access(interaction):
                raise EditRefused(t(lang, "notice.denied"))
            if not self._authorized(interaction, editor.landing):
                raise EditRefused(t(lang, "notice.denied"))
            # Never time out an acknowledged worker: it could still write after a failure reply.
            await asyncio.to_thread(self.inventory.apply, editor.revision, editor.scope, choice)
            result = t(lang, "ext.saved")
        except EditRefused as exc:
            result = str(exc)
        except (Exception, SystemExit):
            result = t(lang, "ext.failed")
        await rt.reply_to_deferred(interaction, notice(result))
        return True
