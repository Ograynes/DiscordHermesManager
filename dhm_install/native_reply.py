"""Optional provider-only inference from the pinned Hermes runtime."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from importlib import import_module
import os
from pathlib import Path
from typing import Protocol

from .discord import SetupError

Guard = Callable[[], Awaitable[None]]


class ReplyEngine(Protocol):
    async def __call__(self, content: str, *, before_attempt: Guard) -> str: ...


def require_private_home(home: Path) -> None:
    """Use only the explicitly selected, owner-private native profile."""
    configured = os.environ.get("HERMES_HOME")
    if (os.name != "posix" or os.getuid() == 0 or os.geteuid() != os.getuid()
            or not home.is_absolute() or home.resolve() != home or not configured
            or Path(configured) != home or not home.is_dir()
            or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077):
        raise SetupError("Native features require an explicit private HERMES_HOME under a non-root service account")


def load(home: Path) -> ReplyEngine:
    require_private_home(home)
    return native_loopback(home)


def native_loopback(home: Path) -> ReplyEngine:
    # The module is shipped by the existing pinned compatibility bundle. This
    # imports the provider transport, never constructs or connects an adapter.
    try:
        transport = import_module("plugins.platforms.discord.forum_bridge_profile_model")
    except ImportError:
        raise SetupError("The pinned native reply runtime is not installed") from None

    async def reply(content: str, *, before_attempt: Guard) -> str:
        try:
            return await transport.complete(home, [{"role": "user", "content": content}],
                                  before_attempt=before_attempt, local_primary_only=True)
        except (transport.ProfileModelError, OSError):
            raise SetupError("Native text inference failed") from None

    return reply