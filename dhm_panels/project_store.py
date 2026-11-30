"""A narrow, profile-local adapter for Hermes's canonical project store."""

from __future__ import annotations

import re
import stat
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from ..dhm_install.state import locked, read

FOLDER_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")


class ProjectRefused(Exception):
    """Only static, Discord-safe messages may be used with this exception."""


def _canonical_directory(path: Path) -> bool:
    return path.is_absolute() and path.resolve() == path and path.is_dir()


def _regular_or_missing(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return True


def creation_root(home: Path, directory: Path, guild: str, channel: str) -> Path | None:
    config = directory / "project-root.json"
    if not _regular_or_missing(config):
        return None
    policy = read(config)
    if (policy is None or set(policy) != {"guild_id", "channel_id", "root"}
            or policy["guild_id"] != guild or policy["channel_id"] != channel
            or not isinstance(policy["root"], str) or not policy["root"]):
        return None
    root = Path(policy["root"])
    if (not _canonical_directory(root) or home.is_relative_to(root) or root.is_relative_to(home)
            or Path.home().resolve().is_relative_to(root)):
        return None
    return root


@contextmanager
def _connect(home: Path, *, readonly=False):
    from hermes_cli import projects_db

    path = home / "projects.db"
    if not _canonical_directory(home) or not all(
        _regular_or_missing(home / f"projects.db{suffix}") for suffix in ("", "-shm", "-wal", "-journal")
    ):
        raise ProjectRefused("This profile's project store is unavailable.")
    if readonly:
        # Read live WAL data without creating or migrating the canonical store.
        if not path.is_file():
            yield projects_db, None
            return
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            yield projects_db, conn
    else:
        with projects_db.connect_closing(path) as conn:
            yield projects_db, conn


def project_list(home: Path) -> str:
    with _connect(home, readonly=True) as (store, conn):
        projects = store.list_projects(conn) if conn is not None else []
    count = len(projects)
    if not count:
        return "## Hermes projects\nNo active projects in this profile."
    # Inline code prevents user-authored Markdown, mentions or links from rendering.
    def literal(value):
        return "`" + ("".join(c for c in value if not unicodedata.category(c).startswith("C"))
                      .replace("`", "'").replace("\u2028", " ").replace("\u2029", " ")[:75] or "—") + "`"

    lines = [f"## Hermes projects · {count} active"]
    lines.extend(f"- {literal(p.name)} · {literal(p.slug)}" for p in projects[:20])
    if count > 20:
        lines.append("Showing the first 20. Use Desktop or `hermes project list` for the full list.")
    return "\n".join(lines)


def create_project(home: Path, directory: Path, guild: str, channel: str, root: Path,
                   name: str, folder: str) -> tuple[str, bool]:
    name = name.strip()
    if (not 1 <= len(name) <= 64 or any(not ch.isprintable() for ch in name)
            or not FOLDER_KEY.fullmatch(folder)):
        raise ProjectRefused("Use a printable project name and a lowercase folder key (letters, digits, - or _).")
    primary = root / folder
    with locked(directory):
        if creation_root(home, directory, guild, channel) != root:
            raise ProjectRefused("The configured project root changed. Reopen Create project.")
        if not _canonical_directory(primary):
            raise ProjectRefused("Choose an existing direct subfolder of the approved root (no symlinks).")

        def matches(project):
            return (project is not None and not project.archived and project.name == name
                    and project.primary_path == str(primary) and len(project.folders) == 1
                    and project.folders[0].is_primary and project.folders[0].path == str(primary))

        with _connect(home) as (store, conn):
            existing = store.find_by_primary_path(conn, str(primary), include_archived=True)
            if existing is not None and not matches(existing):
                raise ProjectRefused("That folder already belongs to a different or archived Hermes project.")
            # Native slug allocation may suffix a slug already used by another project.
            project_id = existing.id if existing is not None else store.create_project(
                conn, name=name, slug=folder, folders=[str(primary)], primary_path=str(primary),
            )
        # Verify the canonical record and its primary folder on a fresh connection.
        with _connect(home, readonly=True) as (store, conn):
            verified = store.get_project(conn, project_id) if conn is not None else None
            owners = [p.id for p in store.list_projects(conn, include_archived=True)
                      if any(f.path == str(primary) and f.is_primary for f in p.folders)] if conn else []
        if verified is None or not matches(verified) or verified.id != project_id or owners != [project_id]:
            raise ProjectRefused("Project save could not be verified. Check Desktop before retrying.")
        return project_id, existing is None
