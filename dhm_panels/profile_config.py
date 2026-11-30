"""Strict profile config snapshots and shared native-write locks for Discord panels."""

from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
import sqlite3


class EditRefused(Exception):
    """Only fixed, non-sensitive UI text is allowed in this exception."""


def _managed_fields(managed, *keys):
    return any(key.split(".", 1)[0] in keys for key in managed)


def _shared_nodes(raw, *keys):
    # The native round-trip writer edits aliased mappings and lists in place.
    # Don't let a write to one of these keys silently modify another setting.
    def collect(value, seen, repeated):
        if not isinstance(value, (dict, list)):
            return
        node = id(value)
        if node in seen:
            repeated.add(node)
            return
        seen.add(node)
        for child in value.values() if isinstance(value, dict) else value:
            collect(child, seen, repeated)

    affected, duplicates = set(), set()
    for key in keys:
        collect(raw.get(key), affected, duplicates)
    if duplicates:
        return True
    outside: set[int] = set()
    for key, value in raw.items():
        if key not in keys:
            collect(value, outside, set())
    return bool(affected & outside)


class ProfileConfig:
    def __init__(self, home: Path, directory: Path):
        self.home, self.directory = home, directory

    @contextmanager
    def _scope(self):
        from agent.secret_scope import reset_secret_scope, set_secret_scope
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from hermes_cli.config_backend import get_config_backend
        from tui_gateway.launch_profile_policy import owner_secret_scope

        token = set_hermes_home_override(self.home)
        try:
            if get_config_backend().name != "file":
                raise EditRefused("This configuration panel requires a local Hermes profile.")
            # Use native profile env/cached sources, without hydrating external ones.
            secret_token = set_secret_scope(owner_secret_scope(self.home), profile_home=str(self.home))
            try:
                yield
            finally:
                reset_secret_scope(secret_token)
        finally:
            reset_hermes_home_override(token)

    @contextmanager
    def _write_scope(self):
        from hermes_cli.config import _CONFIG_LOCK
        from hermes_cli.config_backend import CONFIG_MUTATION_LOCK

        # Shared by all Discord config writers and native in-process config writers.
        with self._scope(), closing(sqlite3.connect(self.directory / ".config.lock.db", timeout=0)) as db:
            try:
                db.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise EditRefused("Another profile settings edit is in progress. Reopen the panel.") from None
                raise
            with CONFIG_MUTATION_LOCK, _CONFIG_LOCK:
                yield

    @staticmethod
    def _version(path):
        from hermes_cli.config_backend import config_cache_version

        try:
            return config_cache_version(path)
        except FileNotFoundError:
            return None

    def _read(self):
        from hermes_cli.config import get_config_path
        from hermes_cli.config_backend import read_config_doc
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_cli.managed_scope import load_managed_config

        path = get_config_path()
        if path != self.home / "config.yaml" or path.is_symlink():
            raise EditRefused("This configuration panel requires a local Hermes profile.")
        version = self._version(path)
        raw = {} if version is None else read_config_doc(path)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise EditRefused("The profile configuration could not be read.")
        managed = load_managed_config(strict=True)
        effective = load_user_config_effective(path, fail_closed=True)
        if self._version(path) != version:
            raise EditRefused("Settings changed. Open Configuration again before editing.")
        # Includes env/managed changes that could change the meaning of a numbered slot.
        # Never sent to Discord and never used as a component ID.
        revision = (version, sha256(repr((effective, managed)).encode()).digest())
        return path, revision, raw, effective, managed
