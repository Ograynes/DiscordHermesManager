"""Defensive tests for the isolated execution lane.

Non-native tests cover refusals, environment scrubbing and worker input
validation. With DHM_TEST_NATIVE=1 the pinned Hermes runtime runs the real
AIAgent engine in a subprocess against a loopback model server.
"""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dhm_install.discord import SetupError
from dhm_install.exec_engine import RUNNER, SubprocessExecutionEngine, check_workspace, child_env, load


class WorkspaceAndEnvTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.root = Path(root)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)

    def test_workspace_must_be_private_dedicated_and_real(self):
        good = self.root / "ws"
        good.mkdir(mode=0o700)
        self.assertEqual(check_workspace(good, self.home), good)
        with self.assertRaises(SetupError):
            check_workspace(self.home, self.home)
        inside = self.home / "ws"
        inside.mkdir(mode=0o700)
        with self.assertRaises(SetupError):
            check_workspace(inside, self.home)
        outside = self.root / ".." / self.root.name / "ws2"
        outside.mkdir(mode=0o700)
        with self.assertRaises(SetupError):
            check_workspace(outside, self.home)  # parent of home is rejected
        open_ws = self.root / "open"
        open_ws.mkdir(mode=0o777)
        with self.assertRaises(SetupError):
            check_workspace(open_ws, self.home)
        with self.assertRaises(SetupError):
            check_workspace(self.root / "missing", self.home)

    def test_child_env_is_whitelist_only_and_never_carries_the_bot_token(self):
        ws = self.root / "ws"
        ws.mkdir(mode=0o700)
        runtime = self.root / "runtime"
        runtime.mkdir()
        with patch.dict(os.environ, {"DHM_DISCORD_BOT_TOKEN": "must-not-leak",
                                     "AWS_SECRET_ACCESS_KEY": "must-not-leak",
                                     "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}):
            env = child_env(self.home, ws, runtime)
        self.assertNotIn("DHM_DISCORD_BOT_TOKEN", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertEqual(env["HERMES_HOME"], str(self.home))
        self.assertEqual(env["HOME"], str(self.home))
        self.assertEqual(env["PYTHONPATH"], str(runtime))
        self.assertTrue(env["TMPDIR"].startswith(str(ws)))
        self.assertLessEqual(set(env), {"PATH", "LANG", "LC_ALL", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                                        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "HOME", "HERMES_HOME",
                                        "TMPDIR", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE",
                                        "HERMES_DISABLE_LAZY_INSTALLS"})

    def test_load_refuses_without_explicit_private_profile_or_runtime(self):
        ws = self.root / "ws"
        ws.mkdir(mode=0o700)
        # Without the explicitly selected private profile, refuse even when the
        # pinned runtime happens to be importable.
        with patch.dict(os.environ, {"HERMES_HOME": str(self.root)}):
            with self.assertRaises(SetupError):
                load(self.home, ws)
        # Without the pinned runtime, refuse even with an explicit private home;
        # patch find_spec so this holds in native CI and offline runs alike.
        with patch.dict(os.environ, {"HERMES_HOME": str(self.home)}):
            with patch("dhm_install.exec_engine.find_spec", return_value=None):
                with self.assertRaises(SetupError):
                    load(self.home, ws)


class RunnerValidationTests(unittest.TestCase):
    def run_worker(self, spec_text: str):
        return subprocess.run([sys.executable, "-B", "-c", RUNNER], input=spec_text,
                              capture_output=True, text=True, timeout=30)

    def test_worker_rejects_malformed_input_before_importing_the_engine(self):
        for spec, error in (("not json", "invalid_stdin"),
                            (json.dumps({"prompt": "hi", "extra": 1}), "invalid_spec"),
                            (json.dumps({"prompt": "  "}), "invalid_prompt"),
                            (json.dumps({"prompt": "x" * 4001}), "invalid_prompt"),
                            (json.dumps({"prompt": "hi", "max_iterations": 0}), "invalid_bounds"),
                            (json.dumps({"prompt": "hi", "toolsets": ["ok", 5]}), "invalid_bounds")):
            proc = self.run_worker(spec)
            self.assertEqual(proc.returncode, 2, spec)
            self.assertEqual(json.loads(proc.stdout.strip().splitlines()[-1]),
                             {"ok": False, "error": error}, spec)


class EngineBoundsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.root = Path(root)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.ws = self.root / "ws"
        self.ws.mkdir(mode=0o700)

    async def test_oversized_prompt_is_refused_before_any_spawn(self):
        engine = SubprocessExecutionEngine(self.home, self.ws, runtime=self.root,
                                           max_iterations=4, run_budget_seconds=30, timeout_s=30)
        with self.assertRaises(SetupError):
            await engine.run("x" * 4001, before_attempt=self._noop)
        self.assertIsNone(engine.last_env)

    async def test_invalid_constructor_bounds_refused(self):
        with self.assertRaises(SetupError):
            SubprocessExecutionEngine(self.home, self.ws, runtime=self.root, max_iterations=0)
        with self.assertRaises(SetupError):
            SubprocessExecutionEngine(self.home, self.ws, runtime=self.root, timeout_s=0)

    @staticmethod
    async def _noop():
        return None


@unittest.skipUnless(os.environ.get("DHM_TEST_NATIVE") == "1", "requires pinned Hermes runtime")
class NativeExecEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_engine_subprocess_runs_one_bounded_tool_free_turn(self):
        from aiohttp import web
        from dhm_install.exec_engine import runtime_root

        calls = []

        async def complete(request):
            body = await request.json()
            calls.append((request.path, body))
            if not request.path.endswith("/chat/completions"):
                return web.json_response({})
            chunks = [{"choices": [{"delta": {"role": "assistant", "content": "Réponse "}, "finish_reason": None}]},
                      {"choices": [{"delta": {"content": "moteur isolé"}, "finish_reason": None}]},
                      {"choices": [{"delta": {}, "finish_reason": "stop"}]}]
            payload = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            return web.Response(text=payload, content_type="text/event-stream")

        app = web.Application()
        app.router.add_post("/{endpoint:.*}", complete)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]

        root = Path(self.enterContext(TemporaryDirectory()))
        home = root / "profile"
        home.mkdir(mode=0o700)
        (home / "config.yaml").write_text(json.dumps({
            "model": {"provider": "custom", "default": "fixture", "base_url": f"http://127.0.0.1:{port}/v1"}}))
        workspace = root / "ws"
        workspace.mkdir(mode=0o700)

        engine = SubprocessExecutionEngine(home, workspace, runtime=runtime_root(),
                                           max_iterations=4, run_budget_seconds=60, timeout_s=180, toolsets=[])
        attempts = []

        async def guard():
            attempts.append(True)

        with patch.dict(os.environ, {"DHM_DISCORD_BOT_TOKEN": "must-not-reach-the-worker"}):
            answer = await engine.run("bonjour", before_attempt=guard)
        self.assertEqual(answer, "Réponse moteur isolé")
        self.assertTrue(attempts)
        self.assertIsNotNone(engine.last_env)
        self.assertNotIn("DHM_DISCORD_BOT_TOKEN", engine.last_env)
        chat = [body for path, body in calls if path.endswith("/chat/completions")]
        self.assertEqual(len(chat), 1)
        self.assertEqual(chat[0]["messages"][-1], {"role": "user", "content": "bonjour"})
        self.assertFalse(chat[0].get("tools"))
        self.assertEqual(chat[0].get("model"), "fixture")
