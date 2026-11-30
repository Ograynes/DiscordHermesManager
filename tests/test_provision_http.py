"""Offline contract tests: real HTTP requests against a loopback Discord v10 fixture."""

from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Callable
import unittest

from dhm_install.discord import DiscordAPI, SetupError
from dhm_install.provision import ADMINISTRATOR, REQUIRED, KANBAN_TAGS, setup
from dhm_install.state import JOURNAL, SCOPE, locked

TOKEN = "fake-token-this-is-not-a-credential"
GUILD, BOT, OWNER = "123456789012345678", "123456789012345679", "123456789012345680"
BASE = f"/guilds/{GUILD}"


class Fixture:
    def __init__(self):
        self.app = {"id": BOT, "owner": {"id": OWNER}, "bot": {"id": BOT},
                    "integration_types_config": {"0": {"oauth2_install_params": {"scopes": ["bot"]}}}}
        self.guild = {"id": GUILD, "owner_id": OWNER, "features": ["COMMUNITY"]}
        self.member = {"user": {"id": BOT}, "roles": ["401"], "pending": False}
        self.roles = {GUILD: {"id": GUILD, "permissions": "0"},
                      "401": {"id": "401", "managed": True, "tags": {"bot_id": BOT}, "permissions": str(REQUIRED)}}
        self.channels = {}
        self.calls = []
        self.next_id = 500
        self.interrupt: tuple[str, str] | None = None
        self.status = {}
        self.on_create: Callable[[str], None] = lambda resource: None
        self.port = None

    @property
    def posts(self):
        return [(path, payload) for method, path, payload in self.calls if method == "POST"]

    def response(self, method, path, payload):
        self.calls.append((method, path, payload))
        if (method, path) in self.status:
            return self.status[(method, path)], {"message": TOKEN}
        if method == "GET":
            routes = {"/users/@me": {"id": BOT, "bot": True}, "/applications/@me": self.app,
                      BASE: self.guild, f"{BASE}/members/{BOT}": self.member,
                      f"{BASE}/roles": list(self.roles.values()), f"{BASE}/channels": list(self.channels.values())}
            routes.update({f"/channels/{k}": v for k, v in self.channels.items()})
            return (200, routes[path]) if path in routes else (404, {})
        if method != "POST" or path not in (f"{BASE}/roles", f"{BASE}/channels"):
            return 405, {}
        identifier = str(self.next_id)
        self.next_id += 1
        kind = "role" if path.endswith("/roles") else payload["name"]
        if self.interrupt == (kind, "before"):
            self.interrupt = None
            return None
        if kind == "role":
            self.roles[identifier] = {"id": identifier, "managed": False, "position": 1, **payload}
        else:
            self.channels[identifier] = {"id": identifier, "guild_id": GUILD, "parent_id": None, **payload}
            if "available_tags" in payload:
                self.channels[identifier]["available_tags"] = [
                    {"id": str(i + 1000), "emoji_id": None, "emoji_name": None, **tag}
                    for i, tag in enumerate(payload["available_tags"])
                ]
        self.on_create(kind)
        if self.interrupt == (kind, "after"):
            self.interrupt = None
            return None
        return 201, {"id": identifier}

    def connection(self, host, port, *, timeout):
        assert (host, port) == ("discord.com", 443)
        return HTTPConnection("127.0.0.1", self.port, timeout=timeout)

    @contextmanager
    def server(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def handle_request(self):
                if (not self.path.startswith("/api/v10/")
                        or self.headers.get("Authorization") != f"Bot {TOKEN}"):
                    self.send_error(401)
                    return
                method = self.command
                payload = None
                if method == "POST":
                    if (self.headers.get("Content-Type") != "application/json"
                            or self.headers.get("X-Audit-Log-Reason") != "DiscordHermesManager%20bootstrap"):
                        self.send_error(400)
                        return
                    payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                result = fixture.response(method, self.path.removeprefix("/api/v10"), payload)
                if result is not None:
                    status, body = result
                    encoded = json.dumps(body).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)

            do_GET = do_POST = do_PATCH = do_DELETE = handle_request

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            self.port = server.server_port
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()
            try:
                yield DiscordAPI(TOKEN, connection=self.connection)
            finally:
                server.shutdown()
                worker.join()


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.fixture = Fixture()
        self.api = self.enterContext(self.fixture.server())

    def setup_discord(self, **kw):
        return setup(self.api, self.directory, GUILD, **kw)

    def test_check_first_provision_then_exact_noop(self):
        plan = self.setup_discord(check=True)
        self.assertEqual(plan["would_create"], ["admin_role", "category", "config_channel", "kanban_forum"])
        self.assertFalse(self.fixture.posts)
        self.assertFalse((self.directory / JOURNAL).exists())
        result = self.setup_discord()
        self.assertEqual(result, {"schema_version": 1, "guild_id": GUILD, "guild_owner_id": OWNER,
                                 "bot_id": BOT, "application_id": BOT, "admin_role_id": "500",
                                 "category_id": "501", "config_channel_id": "502", "kanban_forum_id": "503"})
        posts = self.fixture.posts
        self.assertEqual([path for path, _ in posts], [f"{BASE}/roles"] + [f"{BASE}/channels"] * 3)
        self.assertEqual({k: v for k, v in posts[0][1].items() if k != "name"},
                         {"permissions": "0", "hoist": False, "mentionable": False})
        self.assertEqual([post["type"] for _, post in posts[1:]], [4, 0, 15])
        # Independent numeric expectations, not the provisioner's constants.
        expected_access = str((1 << 10) | (1 << 11) | (1 << 16) | (1 << 38))
        for _, post in posts[1:]:
            self.assertEqual(post["permission_overwrites"], [
                {"id": GUILD, "type": 0, "allow": "0", "deny": "1024"},
                {"id": "500", "type": 0, "allow": expected_access, "deny": "0"},
                {"id": BOT, "type": 1, "allow": expected_access, "deny": "0"},
            ])
        self.assertEqual(posts[2][1]["parent_id"], "501")
        self.assertEqual(posts[3][1]["parent_id"], "501")
        self.assertEqual([t["name"] for t in posts[3][1]["available_tags"]], list(KANBAN_TAGS))
        self.assertEqual(json.loads((self.directory / SCOPE).read_text()), result)
        self.assertNotIn(TOKEN, (self.directory / JOURNAL).read_text())
        self.assertEqual(self.setup_discord(), result)
        self.assertEqual(self.setup_discord(check=True)["would_create"], [])
        self.assertEqual(self.fixture.posts, posts)
        self.assertFalse({"PATCH", "DELETE", "PUT"} & {method for method, *_ in self.fixture.calls})

    def test_every_lost_create_response_recovers_by_readback_without_duplicate(self):
        for current in ("role", "Hermes", "hermes-config", "kanban"):
            with self.subTest(current=current), TemporaryDirectory() as tmp:
                fixture = Fixture()
                fixture.interrupt = (current, "after")
                with fixture.server() as api:
                    with self.assertRaisesRegex(SetupError, "unconfirmed response"):
                        setup(api, Path(tmp), GUILD)
                    self.assertFalse((Path(tmp) / SCOPE).exists())
                    result = setup(api, Path(tmp), GUILD)
                    self.assertEqual(result["kanban_forum_id"], "503")
                    self.assertEqual(len(fixture.posts), 4)

    def test_unknown_delivery_without_match_is_not_replayed(self):
        self.fixture.interrupt = ("role", "before")
        with self.assertRaisesRegex(SetupError, "unconfirmed response"):
            self.setup_discord()
        with self.assertRaisesRegex(SetupError, "0 possible matches"):
            self.setup_discord()
        self.assertEqual(len(self.fixture.posts), 1)
        self.assertFalse((self.directory / SCOPE).exists())

    def test_definitive_rejection_is_safe_to_retry_and_does_not_leak_discord_body(self):
        self.fixture.status[("POST", f"{BASE}/channels")] = 429
        with self.assertRaisesRegex(SetupError, "rate limited") as raised:
            self.setup_discord()
        self.assertNotIn(TOKEN, str(raised.exception))
        self.assertIsNone(json.loads((self.directory / JOURNAL).read_text())["pending"])
        self.fixture.status.clear()
        self.assertEqual(self.setup_discord()["admin_role_id"], "500")
        self.assertEqual(len(self.fixture.posts), 5)

    def test_refuses_missing_community_or_wrong_owner_before_writes(self):
        self.fixture.guild["features"] = []
        with self.assertRaisesRegex(SetupError, "Community"):
            self.setup_discord()
        self.fixture.guild["owner_id"] = "222"
        with self.assertRaisesRegex(SetupError, "guild owner"):
            self.setup_discord()
        self.assertFalse(self.fixture.posts)

    def test_team_owner_can_own_the_application(self):
        self.fixture.app.update(owner=None, team={"owner_user_id": OWNER})
        self.assertEqual(self.setup_discord(check=True)["guild_id"], GUILD)

    def test_refuses_wrong_scope_and_absent_bot_role(self):
        self.fixture.app["integration_types_config"]["1"] = self.fixture.app["integration_types_config"].pop("0")
        with self.assertRaisesRegex(SetupError, "Guild Install"):
            self.setup_discord()
        self.fixture.app["integration_types_config"] = {"0": {"oauth2_install_params": {"scopes": ["applications.commands"]}}}
        with self.assertRaisesRegex(SetupError, "bot scope"):
            self.setup_discord()
        del self.fixture.app["integration_types_config"]
        self.fixture.member["roles"] = []
        with self.assertRaisesRegex(SetupError, "bot scope"):
            self.setup_discord()
        self.assertFalse(self.fixture.posts)

    def test_administrator_allowed_but_missing_permission_refused(self):
        self.fixture.roles["401"]["permissions"] = str(ADMINISTRATOR)
        self.assertEqual(self.setup_discord(check=True)["guild_id"], GUILD)
        self.assertFalse(self.fixture.posts)
        self.fixture.roles["401"]["permissions"] = "0"
        with self.assertRaisesRegex(SetupError, "Manage Channels.*Manage Roles"):
            self.setup_discord()
        self.assertFalse(self.fixture.posts)

    def test_refuses_unowned_name_collision_before_any_mutation(self):
        self.fixture.channels["300"] = {"id": "300", "name": "hermes", "type": 4}
        with self.assertRaisesRegex(SetupError, "conflicts with the required category"):
            self.setup_discord()
        self.assertFalse(self.fixture.posts)

    def test_refuses_audience_drift_and_missing_recorded_objects(self):
        result = self.setup_discord()
        self.fixture.channels[result["config_channel_id"]]["permission_overwrites"].append(
            {"id": "333", "type": 0, "allow": "1024", "deny": "0"})
        with self.assertRaisesRegex(SetupError, "private audience has drifted"):
            self.setup_discord()
        del self.fixture.channels[result["config_channel_id"]]
        with self.assertRaisesRegex(SetupError, "resource missing or hidden"):
            self.setup_discord()
        self.assertEqual(len(self.fixture.posts), 4)

    def test_final_verification_precedes_publication(self):
        def drift(kind):
            if kind == "kanban":
                self.fixture.roles["500"]["permissions"] = "8"
        self.fixture.on_create = drift
        with self.assertRaisesRegex(SetupError, "zero-permission role"):
            self.setup_discord()
        self.assertFalse((self.directory / SCOPE).exists())

    def test_lock_is_held_until_setup_finishes(self):
        with locked(self.directory), self.assertRaisesRegex(SetupError, "setup lock"):
            self.setup_discord()
        self.assertFalse(self.fixture.calls)
        self.assertEqual(self.setup_discord(check=True)["guild_id"], GUILD)

    def test_redirect_is_not_followed(self):
        self.fixture.status[("GET", "/users/@me")] = 302
        with self.assertRaisesRegex(SetupError, "HTTP 302"):
            self.setup_discord()
        self.assertEqual(len(self.fixture.calls), 1)


if __name__ == "__main__":
    unittest.main()
