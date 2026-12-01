"""Discord controls for registering existing workspaces as Hermes projects."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import secrets
import time

from .components import PREFIX, message, notice
from .i18n import EN as EN_DEFAULT, normalize_locale, t
from .project_store import ProjectRefused, create_project, creation_root, project_list
from .routes import Surface

log = logging.getLogger(__name__)
PROJECT_PREFIX = f"{PREFIX}projects:"
LIST = PROJECT_PREFIX + "list"
CREATE = PROJECT_PREFIX + "create"
SUBMIT = PROJECT_PREFIX + "submit:"


def projects_panel(*, lang: str = EN_DEFAULT):
    lang = normalize_locale(lang)
    return message(f"{t(lang, 'panel.projects.title')}\n{t(lang, 'panel.projects.body')}",
                   {"type": 1, "components": [
                       {"type": 2, "style": 2, "label": label, "custom_id": custom, "disabled": False}
                       for label, custom in ((t(lang, "panel.projects.list"), LIST),
                                             (t(lang, "panel.projects.create"), CREATE))
                   ]})


@dataclass(frozen=True)
class Form:
    actor: int
    application: int
    guild: int
    channel: int
    landing: int
    root: Path
    deadline: float


def _fields(data):
    fields = {}
    labels = data.get("components")
    if not isinstance(labels, list) or len(labels) != 2:
        return None
    for label in labels:
        field = label.get("component") if isinstance(label, dict) and label.get("type") == 18 else None
        if not isinstance(field, dict) or field.get("type") != 4:
            return None
        key, val = field.get("custom_id"), field.get("value")
        if key not in ("name", "folder") or key in fields or not isinstance(val, str) or not 1 <= len(val) <= 64:
            return None
        fields[key] = val
    return fields["name"], fields["folder"]


class ProjectControls:
    def __init__(self, runtime, rollout):
        self.runtime, self.rollout = runtime, rollout
        self.forms: dict[str, Form] = {}

    async def handle(self, interaction, custom, *, lang: str = EN_DEFAULT):
        """Return a private reply, or None if the modal/write already acknowledged."""
        lang = normalize_locale(lang)
        rt, sdk = self.runtime, self.runtime.discord
        if interaction.type == sdk.InteractionType.modal_submit and custom.startswith(SUBMIT):
            return await self._submit(interaction, custom, lang=lang)
        if (interaction.type != sdk.InteractionType.component or custom not in (LIST, CREATE)
                or interaction.data.get("component_type") != 2
                or rt._prepare(interaction, surface=Surface.PROJECTS) is None):
            raise ProjectRefused(t(lang, "notice.denied"))
        if custom == LIST:
            return notice(await asyncio.wait_for(asyncio.to_thread(project_list, rt.home), timeout=1.5))
        root = await asyncio.wait_for(asyncio.to_thread(
            creation_root, rt.home, rt.directory, str(interaction.guild_id), str(interaction.channel_id),
        ), timeout=1.5)
        if root is None:
            return notice(t(lang, "project.no_root"))
        now = time.monotonic()
        self.forms = {key: form for key, form in self.forms.items() if form.deadline > now}
        if len(self.forms) >= 256:
            return notice(t(lang, "project.too_many_forms"))
        token = SUBMIT + secrets.token_urlsafe(18)
        modal = sdk.ui.Modal(title=t(lang, "project.modal.title"), custom_id=token, timeout=300)
        for key, label, help_text in (
            ("name", t(lang, "project.modal.name"), None),
            ("folder", t(lang, "project.modal.folder"), t(lang, "project.modal.folder_help")),
        ):
            modal.add_item(sdk.ui.Label(text=label, description=help_text, component=sdk.ui.TextInput(
                custom_id=key, min_length=1, max_length=64, required=True,
            )))
        self.forms[token] = Form(interaction.user.id, interaction.application_id, interaction.guild_id,
                                 interaction.channel_id, interaction.message.id, root, now + 300)
        try:
            await interaction.response.send_modal(modal)
        except (sdk.HTTPException, sdk.InteractionResponded):
            self.forms.pop(token, None)
            log.warning("DiscordHermesManager could not open the project form")
        finally:
            modal.stop()  # Bot-level on_interaction owns submit handling.
        return None

    async def _submit(self, interaction, custom, *, lang: str = EN_DEFAULT):
        lang = normalize_locale(lang)
        rt, sdk = self.runtime, self.runtime.discord
        form = self.forms.get(custom)
        fields = _fields(interaction.data)
        if (form is None or form.deadline <= time.monotonic() or fields is None
                or (interaction.user.id, interaction.application_id, interaction.guild_id, interaction.channel_id,
                    getattr(interaction.message, "id", None))
                != (form.actor, form.application, form.guild, form.channel, form.landing)
                or rt._prepare(interaction, surface=Surface.PROJECTS) is None):
            return notice(t(lang, "project.form_unavailable"))
        del self.forms[custom]
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except (sdk.HTTPException, sdk.InteractionResponded):
            log.warning("DiscordHermesManager could not acknowledge project creation")
            return None
        try:
            if rt._prepare(interaction, surface=Surface.PROJECTS) is None or not await rt.extra_write_gate(interaction):
                raise ProjectRefused(t(lang, "project.scope_changed"))
            # Do not timeout an acknowledged worker-thread mutation.
            project_id, created = await asyncio.to_thread(
                create_project, rt.home, rt.directory, str(form.guild), str(form.channel), form.root, *fields,
            )
            saved = t(lang, "project.saved_created" if created else "project.saved_existing")
            # Data vs rollout: the save is verified above; rollout is only ever
            # claimed when the native provisioner's destination checks out.
            rollout = await rt.check_project_rollout(self.rollout, interaction)
            text = t(lang, "project.saved", saved=saved, project_id=project_id, rollout=rollout)
        except ProjectRefused as exc:
            text = str(exc)
        except (Exception, SystemExit):
            text = t(lang, "project.save_failed")
        await rt.reply_to_deferred(interaction, notice(text))
        return None
