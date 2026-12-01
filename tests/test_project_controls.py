"""Offline tests for the Discord projects panel: root policy, store adapter, controls.

The store-backed tests exercise the real canonical ``hermes_cli.projects_db`` when
the Hermes source is importable (the native suite puts it on PYTHONPATH); otherwise
they skip. Everything else runs in the default offline suite without Hermes.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

# Load the plugin as a package so the dhm_panels modules' parent-relative imports
# resolve without executing the plugin entry point or importing discord.py.
ROOT = Path(__file__).resolve().parents[1]
if "dhm_plugin" not in sys.modules:
    _pkg = types.ModuleType("dhm_plugin")
    _pkg.__path__ = [str(ROOT)]
    sys.modules["dhm_plugin"] = _pkg

components = importlib.import_module("dhm_plugin.dhm_panels.components")
project_store = importlib.import_module("dhm_plugin.dhm_panels.project_store")
project_controls = importlib.import_module("dhm_plugin.dhm_panels.project_controls")
SetupError = importlib.import_module("dhm_plugin.dhm_install.discord").SetupError

try:
    import hermes_cli.projects_db as canonical
    HAVE_HERMES = True
except ImportError:
    canonical = None
    HAVE_HERMES = False

ProjectRefused = project_store.ProjectRefused
LIST, CREATE, SUBMIT = project_controls.LIST, project_controls.CREATE, project_controls.SUBMIT
V2, EPHEMERAL = components.V2, components.EPHEMERAL

GUILD, CHANNEL, USER, APP, LANDING = "10", "20", 100, 99, 400


def text(response):
    return response["data"]["components"][0]["components"][0]["content"]


class FakeUI:
    class Modal:
        def __init__(self, *, title, custom_id, timeout=None):
            self.title, self.custom_id, self.timeout = title, custom_id, timeout
            self.items = []
            self.stopped = False

        def add_item(self, item):
            self.items.append(item)

        def stop(self):
            self.stopped = True

    class Label:
        def __init__(self, *, text, description=None, component=None):
            self.text, self.description, self.component = text, description, component

    class TextInput:
        def __init__(self, *, custom_id, min_length=None, max_length=None, required=None):
            self.custom_id, self.min_length, self.max_length, self.required = (
                custom_id, min_length, max_length, required)


class FakeSdk:
    class InteractionType:
        component = 3
        modal_submit = 5

    class HTTPException(Exception):
        pass

    class InteractionResponded(Exception):
        pass

    ui = FakeUI


class FakeRuntime:
    def __init__(self, home, directory, *, authorized=True, rollout=None):
        self.discord = FakeSdk
        self.home, self.directory = home, directory
        self.authorized, self.rollout = authorized, rollout
        self.replies = []

    def _prepare(self, interaction, **kwargs):
        return (NS(), {}, NS()) if self.authorized else None

    async def extra_write_gate(self, interaction):
        return self.authorized

    async def check_project_rollout(self, raw, interaction):
        if not isinstance(raw, dict) or raw.get("enabled") is not True:
            return "Data only: no Discord forum rollout is enabled on this gateway."
        return "If activated, the native provisioner can pick up eligible projects. No Discord forum was confirmed."

    async def reply_to_deferred(self, interaction, reply):
        self.replies.append(reply)


def fields(name, folder):
    return [{"type": 18, "component": {"type": 4, "custom_id": "name", "value": name}},
            {"type": 18, "component": {"type": 4, "custom_id": "folder", "value": folder}}]


def event(custom, *, modal=False, user=USER, app=APP, guild=GUILD, channel=CHANNEL, message=LANDING,
          components=None):
    response = NS(is_done=lambda: False, send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock())
    data = {"custom_id": custom, "components": components} if components is not None else {
        "custom_id": custom, "component_type": 2}
    return NS(type=FakeSdk.InteractionType.modal_submit if modal else FakeSdk.InteractionType.component,
              id=900, application_id=app, guild_id=guild, channel_id=channel, user=NS(id=user),
              message=NS(id=message), permissions=NS(view_channel=True), response=response, data=data)


class Fixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.home, self.directory, self.workspace = base / "profile", base / "plugin-data", base / "workspaces"
        for path in (self.home, self.directory, self.workspace):
            path.mkdir()
        self.runtime = FakeRuntime(self.home, self.directory)
        self.controls = project_controls.ProjectControls(self.runtime, None)

    def policy(self, root=None, guild=GUILD, channel=CHANNEL):
        payload = {"guild_id": guild, "channel_id": channel,
                   "root": str(self.workspace if root is None else root)}
        (self.directory / "project-root.json").write_text(json.dumps(payload), encoding="utf-8")


class RootPolicyTests(Fixture, unittest.TestCase):
    def test_valid_root_is_returned(self):
        self.policy()
        self.assertEqual(project_store.creation_root(self.home, self.directory, GUILD, CHANNEL), self.workspace)

    def test_missing_or_mismatched_policy(self):
        self.assertIsNone(project_store.creation_root(self.home, self.directory, GUILD, CHANNEL))
        self.policy(guild="11")
        self.assertIsNone(project_store.creation_root(self.home, self.directory, GUILD, CHANNEL))
        self.policy(channel="21")
        self.assertIsNone(project_store.creation_root(self.home, self.directory, GUILD, CHANNEL))

    def test_policy_must_be_an_exact_object(self):
        (self.directory / "project-root.json").write_text(json.dumps(["x"]), encoding="utf-8")
        with self.assertRaises(SetupError):
            project_store.creation_root(self.home, self.directory, GUILD, CHANNEL)
        self.policy()
        payload = json.loads((self.directory / "project-root.json").read_text(encoding="utf-8"))
        (self.directory / "project-root.json").write_text(json.dumps({**payload, "extra": 1}), encoding="utf-8")
        self.assertIsNone(project_store.creation_root(self.home, self.directory, GUILD, CHANNEL))

    def test_root_must_be_a_safe_canonical_directory(self):
        self.root_dir_file = self.home.parent / "file.txt"
        self.root_dir_file.write_text("x", encoding="utf-8")
        link = self.home.parent / "link"
        link.symlink_to(self.workspace)
        for bad in (self.home, self.home / "inside", self.home.parent, self.workspace / "missing",
                    self.root_dir_file, link):
            self.policy(root=bad)
            self.assertIsNone(project_store.creation_root(self.home, self.directory, GUILD, CHANNEL), bad)


class PanelPayloadTests(Fixture, unittest.TestCase):
    def test_projects_panel_payload(self):
        payload = json.loads(json.dumps(project_controls.projects_panel()))
        self.assertEqual(payload["flags"], V2)
        self.assertNotIn("content", payload)
        container, = payload["components"]
        self.assertEqual(container["type"], 17)
        self.assertEqual(container["components"][0]["type"], 10)
        row, = container["components"][1:]
        self.assertEqual(row["type"], 1)
        self.assertEqual([button["custom_id"] for button in row["components"]], [LIST, CREATE])
        for button in row["components"]:
            self.assertEqual(button["type"], 2)
            self.assertLessEqual(len(button["custom_id"]), 100)


class ControlsTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def test_controls_require_authorized_panel_binding(self):
        self.runtime.authorized = False
        for custom in (LIST, CREATE):
            with self.assertRaises(ProjectRefused):
                await self.controls.handle(event(custom), custom)
        with self.assertRaises(ProjectRefused):
            # A submit token replayed as a plain component is not a modal submit.
            await self.controls.handle(event(SUBMIT + "x"), SUBMIT + "x")

    @unittest.skipUnless(HAVE_HERMES, "requires the Hermes source on PYTHONPATH")
    async def test_list_returns_private_store_view(self):
        reply = await self.controls.handle(event(LIST), LIST)
        self.assertEqual(reply["type"], 4)
        self.assertEqual(reply["data"]["flags"], V2 | EPHEMERAL)
        self.assertEqual(reply["data"]["allowed_mentions"], {"parse": []})
        self.assertIn("No active projects", text(reply))

    async def test_create_without_configured_root_is_disabled(self):
        reply = await self.controls.handle(event(CREATE), CREATE)
        self.assertIn("disabled", text(reply))
        self.assertEqual(self.controls.forms, {})

    async def test_create_opens_bound_single_use_modal(self):
        self.policy()
        ev = event(CREATE)
        self.assertIsNone(await self.controls.handle(ev, CREATE))
        ev.response.send_modal.assert_awaited_once()
        modal = ev.response.send_modal.call_args.args[0]
        self.assertTrue(modal.custom_id.startswith(SUBMIT))
        self.assertEqual([item.component.custom_id for item in modal.items], ["name", "folder"])
        self.assertTrue(modal.stopped)
        self.assertEqual(list(self.controls.forms), [modal.custom_id])
        form = self.controls.forms[modal.custom_id]
        self.assertEqual((form.actor, form.application, form.guild, form.channel, form.landing, form.root),
                         (USER, APP, GUILD, CHANNEL, LANDING, self.workspace))

    async def test_submit_unknown_expired_or_mismatched_form_is_unavailable(self):
        self.policy()
        reply = await self.controls.handle(event(SUBMIT + "nope", modal=True, components=fields("A", "alpha")),
                                           SUBMIT + "nope")
        self.assertIn("unavailable", text(reply))
        ev = event(CREATE)
        await self.controls.handle(ev, CREATE)
        token = ev.response.send_modal.call_args.args[0].custom_id
        self.controls.forms[token] = dataclasses.replace(self.controls.forms[token], deadline=0)
        reply = await self.controls.handle(event(token, modal=True, components=fields("A", "alpha")), token)
        self.assertIn("unavailable", text(reply))
        ev = event(CREATE)
        await self.controls.handle(ev, CREATE)
        token = ev.response.send_modal.call_args.args[0].custom_id
        reply = await self.controls.handle(event(token, modal=True, user=999, components=fields("A", "alpha")), token)
        self.assertIn("unavailable", text(reply))
        ev = event(CREATE)
        await self.controls.handle(ev, CREATE)
        token = ev.response.send_modal.call_args.args[0].custom_id
        self.runtime.authorized = False
        reply = await self.controls.handle(event(token, modal=True, components=fields("A", "alpha")), token)
        self.assertIn("unavailable", text(reply))


@unittest.skipUnless(HAVE_HERMES, "requires the Hermes source on PYTHONPATH")
class StoreTests(Fixture, unittest.TestCase):
    def test_create_is_idempotent_and_verified(self):
        self.policy()
        (self.workspace / "alpha").mkdir()
        pid, created = project_store.create_project(
            self.home, self.directory, GUILD, CHANNEL, self.workspace, "Alpha Project", "alpha")
        self.assertTrue(created)
        self.assertRegex(pid, r"^p_[0-9a-f]{8}$")
        pid2, created2 = project_store.create_project(
            self.home, self.directory, GUILD, CHANNEL, self.workspace, "Alpha Project", "alpha")
        self.assertEqual((pid2, created2), (pid, False))
        with canonical.connect_closing(self.home / "projects.db") as conn:
            projects = canonical.list_projects(conn)
        self.assertEqual(len(projects), 1)
        project = projects[0]
        self.assertEqual((project.slug, project.name, project.primary_path),
                         ("alpha", "Alpha Project", str(self.workspace / "alpha")))
        self.assertEqual([(f.path, f.is_primary) for f in project.folders], [(str(self.workspace / "alpha"), True)])
        listing = project_store.project_list(self.home)
        self.assertIn("1 active", listing)
        self.assertIn("Alpha Project", listing)
        self.assertIn("alpha", listing)

    def test_create_rejects_unsafe_input_without_writing(self):
        self.policy()
        (self.workspace / "alpha").mkdir()
        for name, folder in (("", "alpha"), ("x" * 65, "alpha"), ("bad\x00name", "alpha"),
                             ("Name", ""), ("Name", "../escape"), ("Name", "a/b"), ("Name", "-alpha"),
                             ("Name", "."), ("Name", "ghost")):
            with self.assertRaises(ProjectRefused, msg=(name, folder)):
                project_store.create_project(
                    self.home, self.directory, GUILD, CHANNEL, self.workspace, name, folder)
        with canonical.connect_closing(self.home / "projects.db") as conn:
            self.assertEqual(canonical.list_projects(conn), [])

    def test_create_requires_stable_root_and_exclusive_folder(self):
        self.policy()
        (self.workspace / "alpha").mkdir()
        pid, _ = project_store.create_project(
            self.home, self.directory, GUILD, CHANNEL, self.workspace, "Alpha", "alpha")
        with self.assertRaises(ProjectRefused):  # same folder, different name
            project_store.create_project(self.home, self.directory, GUILD, CHANNEL, self.workspace, "Other", "alpha")
        with canonical.connect_closing(self.home / "projects.db") as conn:
            canonical.archive_project(conn, pid)
        with self.assertRaises(ProjectRefused):  # archived owner still blocks the folder
            project_store.create_project(self.home, self.directory, GUILD, CHANNEL, self.workspace, "Alpha", "alpha")
        other = self.home.parent / "other-root"
        (other / "beta").mkdir(parents=True)
        self.policy(root=other)
        with self.assertRaises(ProjectRefused):  # root policy changed under the form
            project_store.create_project(self.home, self.directory, GUILD, CHANNEL, self.workspace, "Beta", "beta")

    def test_list_handles_a_missing_store(self):
        self.assertIn("No active projects", project_store.project_list(self.home))

    def test_untrusted_name_characters_stay_inside_a_code_span(self):
        self.policy()
        (self.workspace / "alpha").mkdir()
        project_store.create_project(
            self.home, self.directory, GUILD, CHANNEL, self.workspace, "Evil `name` <@1> ## x", "alpha")
        listing = project_store.project_list(self.home)
        self.assertIn("`Evil 'name' <@1> ## x`", listing)


@unittest.skipUnless(HAVE_HERMES, "requires the Hermes source on PYTHONPATH")
class SubmitFlowTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def open_form(self):
        ev = event(CREATE)
        self.assertIsNone(await self.controls.handle(ev, CREATE))
        ev.response.send_modal.assert_awaited_once()
        return ev.response.send_modal.call_args.args[0].custom_id

    async def submit(self, token, name, folder, **kwargs):
        ev = event(token, modal=True, components=fields(name, folder), **kwargs)
        result = await self.controls.handle(ev, token)
        if result is not None:
            return text(result), ev
        ev.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return text(self.runtime.replies[-1]), ev

    async def test_full_create_flow_verifies_store_and_reports_data_only_rollout(self):
        self.policy()
        (self.workspace / "alpha").mkdir()
        body, _ = await self.submit(await self.open_form(), "Alpha Project", "alpha")
        self.assertIn("Created and verified", body)
        self.assertIn("Data only: no Discord forum rollout is enabled", body)
        pid = body.split("`")[1]
        self.assertRegex(pid, r"^p_[0-9a-f]{8}$")
        with canonical.connect_closing(self.home / "projects.db") as conn:
            self.assertEqual([p.id for p in canonical.list_projects(conn)], [pid])
        # Replaying the consumed modal token changes nothing.
        token = await self.open_form()
        body, _ = await self.submit(token, "Alpha Project", "alpha")
        replay = event(token, modal=True, components=fields("Alpha Project", "alpha"))
        reply = await self.controls.handle(replay, token)
        self.assertIn("unavailable", text(reply))
        # A fresh form for the same folder converges to the existing verified record.
        body, _ = await self.submit(await self.open_form(), "Alpha Project", "alpha")
        self.assertIn("Already registered and verified", body)
        self.assertIn(pid, body)
        with canonical.connect_closing(self.home / "projects.db") as conn:
            self.assertEqual(len(canonical.list_projects(conn)), 1)

    async def test_rollout_is_claimed_only_when_the_provisioner_is_configured(self):
        self.policy()
        (self.workspace / "alpha").mkdir()
        self.controls.rollout = {"enabled": True, "guild_id": 10, "category_id": 15}
        body, _ = await self.submit(await self.open_form(), "Alpha Project", "alpha")
        self.assertIn("Created and verified", body)
        self.assertIn("If activated, the native provisioner can pick up eligible projects", body)
        self.assertNotIn("Data only", body)

    async def test_bad_fields_are_refused_without_writing(self):
        self.policy()
        (self.workspace / "alpha").mkdir()
        for name, folder in (("Bad", "../escape"), ("Bad", "a/b"), ("bad\x00", "alpha"), ("Bad", "ghost")):
            body, _ = await self.submit(await self.open_form(), name, folder)
            self.assertNotIn("verified", body)
        with canonical.connect_closing(self.home / "projects.db") as conn:
            self.assertEqual(canonical.list_projects(conn), [])
