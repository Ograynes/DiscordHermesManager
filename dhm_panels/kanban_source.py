"""Explicit, read-only access to the installed Hermes Kanban board."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import sqlite3

from ..dhm_install.discord import SetupError
from ..dhm_install.state import read
from .modes import Scope

BOARD_BINDING = "kanban-board.json"
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")


def approved_board(directory: Path, scope: Scope, *, for_tasks=False, for_write=False) -> str | None:
    binding = read(directory / BOARD_BINDING)
    if (binding is None or binding.get("guild_id") != scope.guild_id or binding.get("forum_id") != scope.parent_id
            or ((for_tasks or for_write) and binding.get("sync_tasks") is not True)
            or (for_write and binding.get("manage_tasks") is not True)):
        return None
    slug = binding.get("board")
    if isinstance(slug, str) and _SLUG.fullmatch(slug) and slug != "default":
        return slug
    return None


def board_path(home: Path, slug: str) -> Path | None:
    from agent.delegation_context import kanban_path_is_fenced
    from hermes_cli import kanban_db as kb
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(home)
    try:
        if slug == kb.DEFAULT_BOARD or not kb.board_exists(slug):
            return None
        canonical = kb.boards_root().resolve() / slug
        path = kb.kanban_db_path(board=slug).resolve()
        metadata = kb.board_dir(slug) / "board.json"
        if (path != canonical / "kanban.db" or metadata.resolve() != canonical / "board.json"
                or not path.is_file() or kanban_path_is_fenced(path)):
            return None
        # Native read_board_metadata synthesizes defaults for malformed metadata.
        # Publishing requires proof of an existing named, non-archived board.
        data = json.loads(metadata.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or data.get("archived", False) is not False:
            return None
        return path
    except (FileNotFoundError, ValueError, RuntimeError):
        return None
    finally:
        reset_hermes_home_override(token)


@contextmanager
def board_reader(path: Path):
    # Native connect() may initialize or migrate. Read the same SQLite file
    # without using a writable connection (WAL commits remain visible).
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def task_statuses(path: Path) -> list[tuple[str, str]]:
    with board_reader(path) as conn:
        rows = conn.execute("SELECT id, status FROM tasks ORDER BY created_at, id").fetchall()
    if any(not isinstance(row["id"], str) or not row["id"] or not isinstance(row["status"], str) for row in rows):
        raise SetupError("Invalid task identity or status in the approved Kanban board")
    return [(row["id"], row["status"]) for row in rows]