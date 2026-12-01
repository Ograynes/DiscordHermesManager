"""Isolated tool-enabled execution lane on the pinned Hermes engine.

The separation between the two lanes is enforced by the engine, not by the UI
or the prompt: the reply-only lane only ever calls
``plugins.platforms.discord.forum_bridge_profile_model.complete`` (plain HTTP
chat completions; that path has no tool schema at all), while this lane runs
``run_agent.AIAgent`` inside a dedicated OS process. The worker process gets a
scrubbed environment built from a whitelist (the Discord bot token is never
inherited), its own service ``HERMES_HOME``, a private workspace as its cwd, a
fresh session id per approved message and a hard iteration/time budget. The
bot process never imports ``run_agent``; the worker never sees the bot token,
the state directory or the operator's personal profile.
"""

from __future__ import annotations

import asyncio
from importlib.util import find_spec
import json
import os
from pathlib import Path
import signal
import sys
from typing import Protocol
from uuid import uuid4

from .discord import SetupError
from .native_reply import Guard, require_private_home

MAX_PROMPT_CHARS = 4000
DEFAULT_MAX_ITERATIONS = 25
DEFAULT_RUN_BUDGET_SECONDS = 300
DEFAULT_TIMEOUT_SECONDS = 420
# Environment keys that are safe to forward to the worker. Credentials are
# deliberately absent: they live only in the service profile's own config.
PASSTHROUGH_ENV = ("PATH", "LANG", "LC_ALL", "TERM", "HTTP_PROXY", "HTTPS_PROXY",
                   "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE")


class ExecutionEngine(Protocol):
    async def run(self, content: str, *, before_attempt: Guard) -> str: ...

    async def abort(self) -> None: ...


# The worker runs the real Hermes engine (run_agent.AIAgent) as a one-shot turn.
# Input validation happens before the heavy import so a malformed request fails
# fast. Exactly one JSON line is printed on stdout.
RUNNER = r'''
import json, sys
from uuid import uuid4

def _fail(reason):
    print(json.dumps({"ok": False, "error": reason}))
    sys.exit(2)

try:
    spec = json.loads(sys.stdin.read())
except Exception:
    _fail("invalid_stdin")
if (not isinstance(spec, dict) or set(spec) - {"prompt", "session_id", "max_iterations",
        "run_budget_seconds", "toolsets", "cwd"}):
    _fail("invalid_spec")
prompt = spec.get("prompt")
if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
    _fail("invalid_prompt")
session_id = spec.get("session_id") or f"dhm-exec-{uuid4().hex}"
if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
    _fail("invalid_session_id")
max_iterations = spec.get("max_iterations", 25)
run_budget_seconds = spec.get("run_budget_seconds", 300)
toolsets = spec.get("toolsets")
cwd = spec.get("cwd")
if (not isinstance(max_iterations, int) or not 1 <= max_iterations <= 100
        or not isinstance(run_budget_seconds, (int, float)) or not 1 <= run_budget_seconds <= 3600
        or (toolsets is not None and (not isinstance(toolsets, list)
            or any(not isinstance(name, str) or not name.strip() or len(name) > 64 for name in toolsets)))
        or (cwd is not None and (not isinstance(cwd, str) or not cwd))):
    _fail("invalid_bounds")

from run_agent import AIAgent

def _profile_route():
    """Resolve the service profile's configured default route, the way the Hermes
    CLI/gateway do before constructing AIAgent: without this the worker sends an
    empty model to a real provider and the request fails with HTTP 400."""
    from hermes_cli.config import load_config, split_model_config_default
    cfg = load_config()
    model_cfg = cfg.get("model") if isinstance(cfg, dict) else {}
    model_cfg = model_cfg if isinstance(model_cfg, dict) else {}
    model, nested_provider = split_model_config_default(model_cfg.get("default") or model_cfg.get("model") or "")
    provider = str(model_cfg.get("provider") or nested_provider or "").strip()
    base_url = model_cfg.get("base_url")
    if model and provider:
        try:
            from hermes_cli.model_switch import resolve_startup_model_route
            route = resolve_startup_model_route(
                model, explicit_provider="", current_provider=provider,
                user_providers=cfg.get("providers") if isinstance(cfg, dict) else None,
                custom_providers=cfg.get("custom_providers") if isinstance(cfg, dict) else None,
            )
            if route is not None:
                return (route.model or model), (route.provider or provider), (route.base_url or base_url)
        except Exception:
            pass
        return model, provider, base_url
    return model or None, provider or None, base_url

_route_model, _route_provider, _route_base_url = _profile_route()

agent = AIAgent(
    model=_route_model or "",
    provider=_route_provider,
    base_url=_route_base_url if _route_provider == "custom" else None,
    platform="dhm-exec",
    session_id=session_id,
    max_iterations=max_iterations,
    run_budget_seconds=run_budget_seconds,
    enabled_toolsets=toolsets,
    skip_context_files=True,
    skip_memory=True,
    quiet_mode=True,
    save_trajectories=False,
    verbose_logging=False,
    cwd=cwd,
)
try:
    result = agent.run_conversation(prompt)
finally:
    try:
        agent.close()
    except Exception:
        pass
final = result.get("final_response") if isinstance(result, dict) else None
if not isinstance(final, str) or not final.strip():
    print(json.dumps({"ok": False, "error": "empty_final_response", "completed": bool(result.get("completed"))}))
else:
    print(json.dumps({"ok": True, "text": final, "completed": bool(result.get("completed"))}))
'''


def runtime_root() -> Path:
    """Directory of the pinned Hermes runtime already importable by the bot."""
    spec = find_spec("run_agent")
    if spec is None or not spec.origin:
        raise SetupError("The pinned Hermes execution runtime is not installed")
    return Path(spec.origin).resolve().parent


def check_workspace(workspace: Path, home: Path) -> Path:
    """A dedicated private workspace: never the profile home, never its parent."""
    if (os.name != "posix" or not workspace.is_absolute() or workspace.resolve() != workspace
            or workspace.is_symlink() or not workspace.is_dir()
            or workspace.stat().st_uid != os.getuid() or workspace.stat().st_mode & 0o077
            or workspace == home or workspace in home.parents or home in workspace.parents):
        raise SetupError("Execution requires a dedicated private workspace directory owned by the service account")
    return workspace


def child_env(home: Path, workspace: Path, runtime: Path) -> dict[str, str]:
    """Whitelist-only environment: no bot token, no inherited credentials."""
    tmp = workspace / ".dhm-exec-tmp"
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {key: os.environ[key] for key in PASSTHROUGH_ENV if os.environ.get(key)}
    env.update({
        "HOME": str(home),
        "HERMES_HOME": str(home),
        "TMPDIR": str(tmp),
        "TERM": "dumb",
        "PYTHONPATH": str(runtime),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
    })
    if "DHM_DISCORD_BOT_TOKEN" in env:
        raise SetupError("The Discord bot token must never reach the execution worker")
    return env


class SubprocessExecutionEngine:
    """One AIAgent worker process per approved message, in its own session."""

    def __init__(self, home: Path, workspace: Path, *, runtime: Path | None = None,
                 max_iterations: int = DEFAULT_MAX_ITERATIONS,
                 run_budget_seconds: int = DEFAULT_RUN_BUDGET_SECONDS,
                 timeout_s: int = DEFAULT_TIMEOUT_SECONDS, toolsets: list[str] | None = None):
        self.home = home
        self.workspace = workspace
        self.runtime = runtime if runtime is not None else runtime_root()
        if not 1 <= max_iterations <= 100 or not 1 <= run_budget_seconds <= 3600 or not 1 <= timeout_s <= 7200:
            raise SetupError("Invalid execution bounds")
        self.max_iterations = max_iterations
        self.run_budget_seconds = run_budget_seconds
        self.timeout_s = timeout_s
        self.toolsets = toolsets
        self.last_env: dict[str, str] | None = None
        self._proc: asyncio.subprocess.Process | None = None

    def _kill(self, proc) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()

    async def abort(self) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            self._kill(proc)

    async def run(self, content: str, *, before_attempt: Guard) -> str:
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_PROMPT_CHARS:
            raise SetupError("Approved text does not fit one execution turn")
        await before_attempt()
        env = child_env(self.home, self.workspace, self.runtime)
        self.last_env = env
        spec = {"prompt": content, "session_id": f"dhm-exec-{uuid4().hex}",
                "max_iterations": self.max_iterations, "run_budget_seconds": self.run_budget_seconds,
                "toolsets": self.toolsets, "cwd": str(self.workspace)}
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-u", "-c", RUNNER,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=env, cwd=self.workspace, start_new_session=True)
        self._proc = proc
        try:
            try:
                out, _err = await asyncio.wait_for(proc.communicate(json.dumps(spec).encode("utf-8")),
                                                   timeout=self.timeout_s)
            except asyncio.TimeoutError:
                self._kill(proc)
                await proc.wait()
                raise SetupError("Execution worker exceeded its time budget") from None
        except asyncio.CancelledError:
            # Revocation or drift: stop the worker, never let it finish unseen.
            self._kill(proc)
            await proc.wait()
            raise
        finally:
            self._proc = None
        line = out.decode("utf-8", "replace").strip().splitlines()[-1] if out.strip() else ""
        try:
            payload = json.loads(line)
        except ValueError:
            raise SetupError("Execution worker returned an unreadable result") from None
        if not payload.get("ok") or not isinstance(payload.get("text"), str) or not payload["text"].strip():
            raise SetupError(f"Execution worker failed: {payload.get('error', 'unknown')}")
        return payload["text"]


def load(home: Path, workspace: Path, *, max_iterations: int = DEFAULT_MAX_ITERATIONS,
         run_budget_seconds: int = DEFAULT_RUN_BUDGET_SECONDS,
         timeout_s: int = DEFAULT_TIMEOUT_SECONDS) -> ExecutionEngine:
    """Enable the execution lane only for an explicit private service profile."""
    require_private_home(home)
    check_workspace(workspace, home)
    toolsets = os.environ.get("DHM_EXEC_TOOLSETS", "").strip()
    toolsets_list = [name.strip() for name in toolsets.split(",") if name.strip()] or None
    return SubprocessExecutionEngine(home, workspace, max_iterations=max_iterations,
                                     run_budget_seconds=run_budget_seconds, timeout_s=timeout_s,
                                     toolsets=toolsets_list)
