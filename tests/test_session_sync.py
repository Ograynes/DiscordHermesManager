"""Canonical Discord/Desktop sessions: registry, projection, attachments, import.

Pure-stdlib tests: the Discord API and the CDN download are faked, no SDK and
no network. Covers both directions, attachments, audience changes, edits and
deletes, restart reconciliation and resumable history import.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from dhm_install.discord import CallError, DiscordAPI, SetupError
from dhm_install.session_desktop import DesktopEvents, DesktopProjection
from dhm_install.session_discord import DiscordEvents, DiscordProjection, download
from dhm_install.session_sync import (Attachment, Audience, Scope, SessionSync, SyncRefused, Turn)


def make_scope(**over):
    base = dict(profile="prof-1", project="proj-1", desktop_id="desk-1", guild_id="100", parent_id="200",
                thread_id="300", bot_id="400", application_id="500", policy_revision="rev-1")
    base.update(over)
    return Scope(**base)


def make_audience(discord=("100", "400", "600"), desktop=("100", "400", "600"), revision="rev-a"):
    return Audience(tuple(discord), tuple(desktop), revision)


class MutableObserve:
    """Audience reader whose answer can change, or fire a side effect on a given call."""

    def __init__(self, audience):
        self.audience = audience
        self.armed = None
        self.fire_on = 0
        self.calls = 0

    def __call__(self, scope):
        self.calls += 1
        if self.armed is not None and self.calls >= self.fire_on:
            fn, self.armed = self.armed, None
            fn()
        return self.audience


class FakeSink:
    def __init__(self, surface, result="901"):
        self.surface = surface
        self.result = result
        self.applied = []

    def apply(self, intent, turn):
        self.applied.append((intent, turn))

    def readback(self, intent):
        return self.result(intent) if callable(self.result) else self.result


class SessionSyncTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.dir = self.root / "state"
        self.observe = MutableObserve(make_audience())
        self.sync = SessionSync(self.dir, self.observe)
        self.scope = make_scope()
        self.audience = make_audience()
        self.binding = self.sync.bind(self.scope, confirmed=self.audience)

    def rows(self, sql, args=()):
        with closing(sqlite3.connect(self.sync.path)) as db:
            return db.execute(sql, args).fetchall()

    def test_bind_resolve_both_directions_idempotent_and_private(self):
        self.assertEqual(self.sync.resolve_discord("100", "200", "300"), self.binding)
        self.assertEqual(self.sync.resolve_discord_event("100", "300"), self.binding)
        self.assertEqual(self.sync.resolve_desktop("prof-1", "desk-1"), self.binding)
        self.assertIsNone(self.sync.resolve_discord("100", "200", "999"))
        self.assertIsNone(self.sync.resolve_desktop("prof-2", "desk-1"))
        with self.assertRaises(SetupError):
            self.sync.resolve_discord_event("100", "abc")
        again = self.sync.bind(self.scope, confirmed=self.audience)
        self.assertEqual(again.session_id, self.binding.session_id)
        with self.assertRaises(SyncRefused):
            self.sync.bind(make_scope(thread_id="301"), confirmed=self.audience)
        with self.assertRaises(SyncRefused):
            self.sync.bind(make_scope(profile="prof-2", desktop_id="desk-9"), confirmed=self.audience)
        with self.assertRaises(SyncRefused):
            make_scope(parent_id="300")
        # Restart on the same directory resolves the same canonical session.
        self.sync = SessionSync(self.dir, self.observe)
        self.assertEqual(self.sync.resolve_discord("100", "200", "300"), self.binding)
        mode = self.dir.lstat().st_mode
        self.assertEqual(mode & 0o777, 0o700)
        self.assertEqual(self.sync.path.lstat().st_mode & 0o777, 0o600)
        other = self.root / "loose"
        other.mkdir(mode=0o755)
        with self.assertRaises(SyncRefused):
            SessionSync(other, self.observe)

    def test_ingest_edit_delete_and_dedupe(self):
        turn = Turn("discord", "301", "600", 1, "hello")
        self.assertTrue(self.sync.ingest(self.binding, turn))
        self.assertFalse(self.sync.ingest(self.binding, turn))  # redelivery
        self.assertFalse(self.sync.ingest(self.binding, Turn("discord", "301", "600", 0, "stale")))
        with self.assertRaises(SyncRefused):
            self.sync.ingest(self.binding, Turn("discord", "301", "600", 1, "conflict"))
        with self.assertRaises(SyncRefused):
            self.sync.ingest(self.binding, Turn("discord", "301", "601", 2, "other author"))
        self.assertTrue(self.sync.ingest(self.binding, Turn("discord", "301", "600", 2, "hello v2")))
        seen = self.sync.transcript(self.binding, "discord", reader="600")
        self.assertEqual([(t.native_id, t.version, t.text) for t in seen], [("301", 2, "hello v2")])
        # A deletion is final regardless of event ordering.
        self.assertTrue(self.sync.ingest(self.binding, Turn("discord", "301", "-", 0, None)))
        self.assertFalse(self.sync.ingest(self.binding, Turn("discord", "301", "600", 9, "back")))
        seen = self.sync.transcript(self.binding, "discord", reader="600")
        self.assertIsNone(seen[0].text)
        # The deleted body is scrubbed from the database file (secure_delete).
        self.assertNotIn(b"hello v2", self.sync.path.read_bytes())

    def test_attachments_kept_until_delete_with_quota(self):
        turn = Turn("discord", "320", "600", 1, "with file", (Attachment("f1", "a.txt", b"hello"),))
        self.assertTrue(self.sync.ingest(self.binding, turn))
        seen = self.sync.transcript(self.binding, "discord", reader="600")[0]
        self.assertEqual([(f.id, f.filename, f.body) for f in seen.files], [("f1", "a.txt", b"hello")])
        self.assertTrue(self.sync.ingest(self.binding, Turn("discord", "320", "600", 2, "replaced",
                                                            (Attachment("f2", "b.txt", b"bye"),))))
        seen = self.sync.transcript(self.binding, "discord", reader="600")[0]
        self.assertEqual([f.id for f in seen.files], ["f2"])
        self.assertTrue(self.sync.ingest(self.binding, Turn("discord", "320", "-", 0, None)))
        seen = self.sync.transcript(self.binding, "discord", reader="600")[0]
        self.assertEqual(seen.files, ())
        with patch("dhm_install.session_sync.MAX_FILE", 4):
            with self.assertRaises(SyncRefused):
                Attachment("f3", "c.txt", b"too big")
        with patch("dhm_install.session_sync.MAX_STORE", 4):
            with self.assertRaises(SyncRefused):
                self.sync.ingest(self.binding, Turn("discord", "321", "600", 1, "x",
                                                    (Attachment("f4", "d.txt", b"12345"),)))

    def test_transcript_visibility_reader_and_window(self):
        self.sync.ingest(self.binding, Turn("discord", "301", "600", 1, "d1"))
        self.sync.ingest(self.binding, Turn("desktop", "t1", "600", 1, "t1"))
        # Own-surface rows are visible; cross-surface only after a confirmed projection.
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "discord", reader="600")], ["d1"])
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "desktop", reader="100")], ["t1"])
        self.assertEqual(self.sync.confirm_desktop(self.binding), 1)
        seen = self.sync.transcript(self.binding, "desktop", reader="100")
        self.assertEqual([t.text for t in seen], ["d1", "t1"])
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "desktop", reader="100", origin="discord")], ["d1"])
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "desktop", reader="100", origin="desktop")], ["t1"])
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "desktop", reader="100", limit=1)], ["t1"])
        with self.assertRaises(SyncRefused):
            self.sync.transcript(self.binding, "desktop", reader="700")
        with self.assertRaises(SyncRefused):
            self.sync.transcript(self.binding, "discord", reader="999")  # not a Discord reader
        with self.assertRaises(SyncRefused):
            self.sync.transcript(self.binding, "discord", reader="600", limit=0)
        # A Desktop-origin turn reaches the Discord surface only once projected.
        sink = FakeSink("discord", result="901")
        self.assertEqual(self.sync.project_next(self.binding, sink), "confirmed")
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "discord", reader="600")], ["d1", "t1"])

    def test_audience_change_blocks_reads_and_ingest_but_not_tombstones(self):
        self.sync.ingest(self.binding, Turn("discord", "301", "600", 1, "secret body"))
        self.observe.audience = make_audience(revision="rev-b")
        with self.assertRaises(SyncRefused):
            self.sync.transcript(self.binding, "discord", reader="600")
        with self.assertRaises(SyncRefused):
            self.sync.ingest(self.binding, Turn("discord", "302", "600", 1, "new"))
        # Revocation must still evict local content.
        self.assertTrue(self.sync.ingest(self.binding, Turn("discord", "301", "-", 0, None)))
        self.assertIsNone(self.rows("SELECT text FROM turns WHERE native='301'")[0][0])

    def test_confirm_desktop_respects_reader_subset(self):
        wide = make_audience(discord=("100", "400"), desktop=("100", "400", "700"))
        observe = MutableObserve(wide)
        sync = SessionSync(self.root / "state2", observe)
        binding = sync.bind(make_scope(desktop_id="desk-2", thread_id="301"), confirmed=wide)
        sync.ingest(binding, Turn("discord", "330", "100", 1, "text"))
        self.assertEqual(sync.confirm_desktop(binding), 0)  # would widen the Desktop audience
        sync.ingest(binding, Turn("discord", "331", "-", 0, None))
        self.assertEqual(sync.confirm_desktop(binding), 1)  # tombstones always propagate

    def test_preview_and_resumable_import_without_duplicates_or_execution(self):
        history = tuple(Turn("discord", mid, "600", 1, f"msg {n}") for n, mid in enumerate(("310", "311", "312")))
        preview = self.sync.preview(self.binding, "discord", history)
        self.assertEqual((preview.origin, preview.destination), ("discord", "desktop"))
        self.assertEqual(preview.audience, self.audience)
        self.assertEqual(len(preview.turns), 3)
        read = lambda scope, origin: history
        self.assertEqual(self.sync.import_next(self.binding, "discord", read, confirmed=preview.fingerprint), (1, 3))
        # Simulate an interruption: a brand-new registry over the same state resumes.
        self.sync = SessionSync(self.dir, self.observe)
        self.assertEqual(self.sync.import_next(self.binding, "discord", read, confirmed=preview.fingerprint), (2, 3))
        self.assertEqual(self.sync.import_next(self.binding, "discord", read, confirmed=preview.fingerprint), (3, 3))
        self.assertEqual(self.sync.import_next(self.binding, "discord", read, confirmed=preview.fingerprint), (3, 3))
        self.assertEqual(self.rows("SELECT count(*) FROM turns WHERE native IN ('310','311','312')")[0][0], 3)
        # An import only creates transcript rows, never an execution request.
        self.assertEqual(self.rows("SELECT count(*) FROM delivery WHERE operation IS NOT NULL OR ref IS NOT NULL")[0][0], 0)
        self.assertEqual(self.sync.confirm_desktop(self.binding), 3)
        # A drift invalidates the confirmed preview.
        changed = history[:2] + (Turn("discord", "312", "600", 1, "changed"),)
        with self.assertRaises(SyncRefused):
            self.sync.import_next(self.binding, "discord", lambda s, o: changed, confirmed=preview.fingerprint)
        with self.assertRaises(SyncRefused):
            self.sync.preview(self.binding, "discord", history[:2] + (Turn("discord", "312", "-", 0, None),))
        with self.assertRaises(SyncRefused):
            self.sync.preview(self.binding, "discord", (Turn("desktop", "t9", "600", 1, "x"),))
        with self.assertRaises(SyncRefused):
            self.sync.preview(self.binding, "discord", (history[0], history[0]))

    def test_projection_lifecycle_confirmed_uncertain_restart_superseded(self):
        self.sync.ingest(self.binding, Turn("desktop", "t1", "600", 1, "v1"))
        sink = FakeSink("discord", result="901")
        self.assertEqual(self.sync.project_next(self.binding, sink), "confirmed")
        self.assertEqual(len(sink.applied), 1)
        intent, turn = sink.applied[0]
        self.assertEqual((intent.destination, intent.origin, turn.text), ("discord", "desktop", "v1"))
        self.assertEqual(self.rows("SELECT ref, delivered FROM delivery")[0][0], "901")
        self.assertEqual(self.sync.project_next(self.binding, sink), "idle")
        # A sink receipt is never accepted as a native origin ID.
        self.assertFalse(self.sync.ingest(self.binding, Turn("discord", "901", "600", 1, "forged")))
        # Uncertain outcome: the reservation persists, a retry reconciles by readback only.
        self.sync.ingest(self.binding, Turn("desktop", "t2", "600", 1, "v2"))
        sink2 = FakeSink("discord", result=None)
        self.assertEqual(self.sync.project_next(self.binding, sink2), "uncertain")
        self.assertEqual(len(sink2.applied), 1)
        operation = self.rows("SELECT operation FROM delivery WHERE operation IS NOT NULL")[0][0]
        restarted = SessionSync(self.dir, self.observe)
        sink3 = FakeSink("discord", result=lambda intent: "902" if intent.operation_id == operation else None)
        self.assertEqual(restarted.project_next(self.binding, sink3), "confirmed")
        self.assertEqual(sink3.applied, [])  # never resent after restart
        # Drift between reservation and apply supersedes the stale attempt without applying it.
        self.sync.ingest(self.binding, Turn("desktop", "t3", "600", 1, "v1"))
        # The edit lands in the window between reservation and the drift re-check.
        self.observe.fire_on = self.observe.calls + 2
        self.observe.armed = lambda: self.sync.ingest(self.binding, Turn("desktop", "t3", "600", 2, "v2"))
        sink4 = FakeSink("discord", result="903")
        self.assertEqual(self.sync.project_next(self.binding, sink4), "superseded")
        self.assertEqual(sink4.applied, [])
        self.assertEqual(self.sync.project_next(self.binding, sink4), "confirmed")
        self.assertEqual(sink4.applied[0][0].version, 2)

    def test_projection_delete_widening_and_collision(self):
        self.sync.ingest(self.binding, Turn("desktop", "t1", "600", 1, "doomed"))
        sink = FakeSink("discord", result="901")
        self.assertEqual(self.sync.project_next(self.binding, sink), "confirmed")
        events = DesktopEvents(self.sync)
        self.assertTrue(events.delete("prof-1", "desk-1", "t1"))
        self.assertEqual(self.sync.project_next(self.binding, sink), "confirmed")
        intent, turn = sink.applied[-1]
        self.assertTrue(intent.deleted and intent.previous_ref == "901" and turn.text is None)
        # A destination that would widen the audience is refused.
        wide = make_audience(discord=("100", "400", "700"), desktop=("100", "400"))
        observe = MutableObserve(wide)
        sync = SessionSync(self.root / "state3", observe)
        binding = sync.bind(make_scope(desktop_id="desk-3", thread_id="302"), confirmed=wide)
        sync.ingest(binding, Turn("desktop", "t9", "100", 1, "x"))
        with self.assertRaises(SyncRefused):
            sync.project_next(binding, FakeSink("discord", result="950"))
        # Two different turns claiming one receipt collide.
        sync2 = SessionSync(self.root / "state4", MutableObserve(self.audience))
        b2 = sync2.bind(make_scope(desktop_id="desk-4", thread_id="303"), confirmed=self.audience)
        sync2.ingest(b2, Turn("desktop", "a1", "600", 1, "one"))
        sync2.ingest(b2, Turn("desktop", "a2", "600", 1, "two"))
        fixed = FakeSink("discord", result="999")
        self.assertEqual(sync2.project_next(b2, fixed), "confirmed")
        with self.assertRaises(SyncRefused):
            sync2.project_next(b2, fixed)


class FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}

    def read(self, n=-1):
        return self.body if n is None or n < 0 else self.body[:n]

    def getheader(self, key, default=None):
        return self.headers.get(key, default)


class FakeConn:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body, headers))

    def getresponse(self):
        return self.response

    def close(self):
        pass


class DiscordApiTests(unittest.TestCase):
    def api(self, response):
        conn = FakeConn(response)
        return DiscordAPI("a" * 30, connection=lambda host, port, timeout: conn), conn

    def test_session_request_delete_204_and_audit_header(self):
        api, conn = self.api(FakeResponse(204))
        self.assertIsNone(api.session_request("DELETE", "/channels/300/messages/901", None, "application/json"))
        method, path, body, headers = conn.requests[0]
        self.assertNotIn("X-Audit-Log-Reason", headers)
        api2, conn2 = self.api(FakeResponse(201, b"{}"))
        api2.request("POST", "/guilds/100", {"name": "x"})
        self.assertEqual(conn2.requests[0][3]["X-Audit-Log-Reason"], "DiscordHermesManager%20bootstrap")
        api3, conn3 = self.api(FakeResponse(200, b"{}"))
        api3.request("GET", "/guilds/100")
        self.assertNotIn("X-Audit-Log-Reason", conn3.requests[0][3])

    def test_session_request_get_404_exposes_error_code(self):
        api, _ = self.api(FakeResponse(404, b'{"code": 10008, "message": "Unknown Message"}'))
        with self.assertRaises(CallError) as ctx:
            api.session_request("GET", "/channels/300/messages/901", None, "application/json")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (404, 10008))


def parse_wire(body, content_type):
    if content_type == "application/json":
        return json.loads(body), []
    boundary = content_type.split("boundary=")[1].encode()
    parts = body.split(b"--" + boundary)
    payload = json.loads(parts[1].split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0])
    files = []
    for part in parts[2:]:
        if part in (b"--\r\n", b"--", b""):
            continue
        files.append(part.split(b"\r\n\r\n", 1)[1][:-2])
    return payload, files


class FakeDiscordAPI:
    """Loopback Discord REST fake: stores bot messages, serves reads, records calls."""

    def __init__(self, thread="300", guild="100", bot="400"):
        self.thread, self.guild, self.bot = thread, guild, bot
        self.messages = {}
        self.bodies = {}
        self.calls = []
        self._next = 900

    def _stored(self, mid, payload, files):
        attachments = []
        for n, data in enumerate(files):
            name = payload["attachments"][n]["filename"]
            aid = f"att{n}"
            self.bodies[aid] = data
            attachments.append({"id": aid, "size": len(data), "filename": name,
                                "url": f"https://cdn.discordapp.com/attachments/{self.thread}/{mid}/{name}"})
        return {"id": mid, "channel_id": self.thread, "guild_id": self.guild,
                "author": {"id": self.bot, "bot": True}, "webhook_id": None, "type": 0,
                "content": payload.get("content", ""), "attachments": attachments,
                "edited_timestamp": None, "message_reference": None}

    def request(self, method, path, payload=None):
        self.calls.append((method, path))
        assert method == "GET"
        if "?limit=" in path:
            return [json.loads(json.dumps(m)) for m in self.messages.values()]
        mid = path.rsplit("/", 1)[1]
        if mid not in self.messages:
            raise CallError("GET", path, 404, code=10008)
        return json.loads(json.dumps(self.messages[mid]))

    def session_request(self, method, path, body, content_type):
        self.calls.append((method, path, content_type))
        if method == "POST":
            payload, files = parse_wire(body, content_type)
            mid = str(self._next)
            self._next += 1
            self.messages[mid] = self._stored(mid, payload, files)
            return {"id": mid}
        mid = path.rsplit("/", 1)[1]
        if method == "PATCH":
            payload, files = parse_wire(body, content_type)
            self.messages[mid] = self._stored(mid, payload, files)
            self.messages[mid]["id"] = mid
            return {"id": mid}
        if method == "DELETE":
            self.messages.pop(mid, None)
            return None
        if method == "GET":
            if "?limit=" in path:
                return [json.loads(json.dumps(m)) for m in self.messages.values()]
            if mid not in self.messages:
                raise CallError("GET", path, 404, code=10008)
            return json.loads(json.dumps(self.messages[mid]))
        raise AssertionError(method)

    def fetch_file(self, raw, thread):
        return self.bodies[raw["id"]]


def raw_message(mid, content, *, author="600", attachments=(), edited=None, thread="300", guild="100", type_=0):
    return {"id": str(mid), "channel_id": thread, "guild_id": guild,
            "author": {"id": author, "bot": author == "400"}, "webhook_id": None, "type": type_,
            "content": content, "attachments": list(attachments), "edited_timestamp": edited,
            "message_reference": None}


class DiscordEventsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.observe = MutableObserve(make_audience())
        self.sync = SessionSync(self.root / "state", self.observe)
        self.binding = self.sync.bind(make_scope(), confirmed=self.observe.audience)
        self.api = FakeDiscordAPI()
        self.events = DiscordEvents(self.sync, self.api, fetch_file=self.api.fetch_file)

    async def test_create_edit_delete_and_replay_guard(self):
        self.api.messages["310"] = raw_message(310, "hello discord")
        message = NS(guild=NS(id=100), channel=NS(id=300, parent_id=200), id=310,
                     author=NS(bot=False, id=600), webhook_id=None)
        self.assertTrue(await self.events.created(message))
        seen = self.sync.transcript(self.binding, "discord", reader="600")
        self.assertEqual([(t.native_id, t.text, t.version) for t in seen], [("310", "hello discord", 0)])
        # Discord -> Desktop display projection is confirmed locally.
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "desktop", reader="100")],
                         ["hello discord"])
        # Bots and webhooks never ingest.
        bot = NS(guild=NS(id=100), channel=NS(id=300, parent_id=200), id=311,
                 author=NS(bot=True, id=700), webhook_id=None)
        self.api.messages["311"] = raw_message(311, "bot text", author="400")
        self.assertFalse(await self.events.created(bot))
        # Edit with a fresh timestamp updates the same canonical turn.
        self.api.messages["310"]["content"] = "hello v2"
        self.api.messages["310"]["edited_timestamp"] = "2026-12-01T10:00:00+00:00"
        payload = NS(guild_id=100, channel_id=300, message_id=310,
                     data={"edited_timestamp": "2026-12-01T10:00:00+00:00", "content": "hello v2"})
        self.assertTrue(await self.events.edited(payload))
        seen = self.sync.transcript(self.binding, "discord", reader="600")
        self.assertEqual((seen[0].text, seen[0].version > 0), ("hello v2", True))
        # Embed-only updates are inert.
        inert = NS(guild_id=100, channel_id=300, message_id=310, data={"embeds": []})
        self.assertFalse(await self.events.edited(inert))
        # Delete tombstones; a replayed create cannot resurrect it.
        self.assertEqual(await self.events.deleted(100, 300, [310]), 1)
        self.assertIsNone(self.sync.transcript(self.binding, "discord", reader="600")[0].text)
        self.assertFalse(await self.events.created(message))
        # Unknown deletes still protect against later create replay.
        self.assertEqual(await self.events.deleted(100, 300, [999]), 1)
        self.api.messages["999"] = raw_message(999, "late create")
        late = NS(guild=NS(id=100), channel=NS(id=300, parent_id=200), id=999,
                  author=NS(bot=False, id=600), webhook_id=None)
        self.assertFalse(await self.events.created(late))

    async def test_attachments_are_streamed_from_the_exact_cdn_url(self):
        raw = raw_message(320, "file turn", attachments=[
            {"id": "55", "size": 5, "filename": "a.txt",
             "url": "https://cdn.discordapp.com/attachments/300/320/a.txt"}])
        self.api.messages["320"] = raw
        self.api.bodies["55"] = b"hello"
        message = NS(guild=NS(id=100), channel=NS(id=300, parent_id=200), id=320,
                     author=NS(bot=False, id=600), webhook_id=None)
        self.assertTrue(await self.events.created(message))
        seen = self.sync.transcript(self.binding, "discord", reader="600")[0]
        self.assertEqual([(f.id, f.filename, f.body) for f in seen.files], [("55", "a.txt", b"hello")])

    def test_history_selection_for_import_preview(self):
        self.api.messages["310"] = raw_message(310, "one")
        self.api.messages["311"] = raw_message(311, "two")
        turns = self.events.history(self.binding, ("310", "311"))
        self.assertEqual([t.text for t in turns], ["one", "two"])
        with self.assertRaises(SyncRefused):
            self.events.history(self.binding, ("310", "310"))
        with self.assertRaises(SyncRefused):
            self.events.history(self.binding, ())


class DownloadTests(unittest.TestCase):
    def conn(self, body, status=200):
        return FakeConn(FakeResponse(status, body))

    def test_download_accepts_only_the_exact_cdn_attachment(self):
        raw = {"id": "55", "size": 5, "url": "https://cdn.discordapp.com/attachments/300/55/a.txt?x=1"}
        self.assertEqual(download(raw, "300", connect=lambda h, p, timeout: self.conn(b"hello")), b"hello")
        for bad in ("http://cdn.discordapp.com/attachments/300/55/a.txt",
                    "https://evil.example/attachments/300/55/a.txt",
                    "https://cdn.discordapp.com/attachments/999/55/a.txt",
                    "https://cdn.discordapp.com/attachments/300/55/../a.txt",
                    "https://cdn.discordapp.com/other/300/55/a.txt"):
            with self.assertRaises(SyncRefused):
                download({"id": "55", "size": 5, "url": bad}, "300",
                         connect=lambda h, p, timeout: self.conn(b"hello"))
        with self.assertRaises(SyncRefused):  # length changed
            download(raw, "300", connect=lambda h, p, timeout: self.conn(b"hell"))
        with self.assertRaises(SyncRefused):  # not 200
            download(raw, "300", connect=lambda h, p, timeout: self.conn(b"hello", status=302))
        with self.assertRaises(SyncRefused):  # oversize declared
            download({"id": "55", "size": 2 * 1024 * 1024, "url": raw["url"]}, "300",
                     connect=lambda h, p, timeout: self.conn(b"hello"))


class DiscordProjectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.observe = MutableObserve(make_audience())
        self.sync = SessionSync(self.root / "state", self.observe)
        self.binding = self.sync.bind(make_scope(), confirmed=self.observe.audience)
        self.api = FakeDiscordAPI()
        self.proj = DiscordProjection(self.api, fetch_file=self.api.fetch_file)
        self.desktop = DesktopEvents(self.sync)

    def test_desktop_to_discord_round_trip_edit_and_delete(self):
        self.assertTrue(self.desktop.submit("prof-1", "desk-1", native_id="t1", author="600", version=1,
                                            text="from desktop", files=(Attachment("f9", "note.txt", b"data"),)))
        self.assertEqual(self.sync.project_next(self.binding, self.proj), "confirmed")
        posts = [c for c in self.api.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)
        ref = self.rows("SELECT ref FROM delivery WHERE ref IS NOT NULL")[0][0]
        self.assertIn(ref, self.api.messages)
        # The Desktop-origin turn is now visible on the Discord surface.
        seen = self.sync.transcript(self.binding, "discord", reader="600")
        self.assertIn("from desktop", [t.text for t in seen])
        # Edit: PATCH the exact previous projection, same receipt.
        self.desktop.submit("prof-1", "desk-1", native_id="t1", author="600", version=2, text="edited")
        self.assertEqual(self.sync.project_next(self.binding, self.proj), "confirmed")
        self.assertEqual([c[0] for c in self.api.calls if c[0] == "PATCH"], ["PATCH"])
        self.assertEqual(self.rows("SELECT ref FROM delivery WHERE ref IS NOT NULL")[0][0], ref)
        self.assertIn("edited", self.api.messages[ref]["content"])
        # Delete: DELETE the exact reference; readback proves absence by code 10008.
        self.desktop.delete("prof-1", "desk-1", "t1")
        self.assertEqual(self.sync.project_next(self.binding, self.proj), "confirmed")
        self.assertEqual([c[0] for c in self.api.calls if c[0] == "DELETE"], ["DELETE"])
        self.assertNotIn(ref, self.api.messages)
        self.assertIsNone(self.sync.transcript(self.binding, "discord", reader="600")[-1].text)

    def test_uncertain_write_is_never_resent(self):
        self.desktop.submit("prof-1", "desk-1", native_id="t2", author="600", version=1, text="maybe")
        real_post = self.api.session_request

        def flaky(method, path, body, content_type):
            result = real_post(method, path, body, content_type)
            if method == "POST":
                self.api.messages.clear()  # the receipt is lost
            return result

        self.api.session_request = flaky
        self.assertEqual(self.sync.project_next(self.binding, self.proj), "uncertain")
        self.assertIsNotNone(self.rows("SELECT operation FROM delivery WHERE operation IS NOT NULL")[0][0])
        posts = [c for c in self.api.calls if c[0] == "POST"]
        self.assertEqual(self.sync.project_next(self.binding, self.proj), "uncertain")
        self.assertEqual([c for c in self.api.calls if c[0] == "POST"], posts)  # no blind resend

    def test_discord_to_desktop_local_sink(self):
        self.sync.ingest(self.binding, Turn("discord", "301", "600", 1, "to desktop"))
        self.assertEqual(self.sync.project_next(self.binding, DesktopProjection()), "confirmed")
        ref = self.rows("SELECT ref FROM delivery WHERE ref IS NOT NULL")[0][0]
        self.assertTrue(ref.startswith("local:"))
        self.assertEqual([t.text for t in self.sync.transcript(self.binding, "desktop", reader="100")],
                         ["to desktop"])

    def rows(self, sql, args=()):
        with closing(sqlite3.connect(self.sync.path)) as db:
            return db.execute(sql, args).fetchall()


if __name__ == "__main__":
    unittest.main()
