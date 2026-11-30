"""Durable profile-local setup journal, separate from the runtime scope file."""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from tempfile import NamedTemporaryFile

from .discord import SetupError, obj, snowflake

SLOTS = ("admin_role", "category", "config_channel", "kanban_forum")
JOURNAL = "provisioning.json"
SCOPE = "provisioned.json"


@contextmanager
def locked(directory: Path):
    # SQLite's OS lock is released on process death and works on Windows too.
    # This must be a local profile on a single designated provisioning host.
    with closing(sqlite3.connect(directory / ".provision.lock.db", timeout=0)) as db:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
                raise SetupError("Another provisioning command holds this profile's setup lock.") from None
            raise
        yield


def read(path: Path) -> dict | None:
    try:
        return obj(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (ValueError, SetupError):
        raise SetupError("Provisioning state is invalid; restore it from a known-good backup.") from None


def write(path: Path, value: dict) -> None:
    # Persist the intent before sending a Discord POST. Use an atomic durable
    # replace; a killed writer must not leave half of an identity in the file.
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            json.dump(value, out, indent=2, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def open_journal(directory: Path, guild_id: str, bot_id: str, application_id: str, owner_id: str) -> dict:
    scope = {"schema_version": 1, "guild_id": guild_id, "bot_id": bot_id,
             "application_id": application_id, "guild_owner_id": owner_id}
    data = read(directory / JOURNAL)
    published = read(directory / SCOPE)
    if data is None:
        if published is not None:
            raise SetupError("Setup journal is missing; restore it before provisioning again.")
        return {**scope, "nonce": secrets.token_hex(12), "ids": {}, "pending": None}
    if any(data.get(key) != value for key, value in scope.items()):
        raise SetupError("This Hermes profile is bound to a different Discord guild, bot, application or owner.")
    nonce, ids, pending = data.get("nonce"), obj(data.get("ids")), data.get("pending")
    if (not isinstance(nonce, str) or not re.fullmatch(r"[a-f0-9]{24}", nonce)
            or set(ids) != set(SLOTS[:len(ids)]) or pending not in (None, *SLOTS[len(ids):len(ids) + 1])):
        raise SetupError("Setup journal is invalid; restore it from a known-good backup.")
    resource_ids = {snowflake(value) for value in ids.values()}
    if len(resource_ids) != len(ids) or resource_ids & {guild_id, bot_id, application_id, owner_id}:
        raise SetupError("Setup journal contains invalid resource identities.")
    if published is not None and (len(ids) != len(SLOTS) or published != provisioned_scope(data)):
        raise SetupError("Published scope and setup journal disagree; restore matching state before provisioning.")
    return data


def provisioned_scope(data: dict) -> dict:
    return {**{key: data[key] for key in ("schema_version", "guild_id", "bot_id", "application_id", "guild_owner_id")},
            **{f"{key}_id": data["ids"][key] for key in SLOTS}}
