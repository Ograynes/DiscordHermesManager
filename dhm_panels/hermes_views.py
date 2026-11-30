"""Redacted, read-only projections of native Hermes stores."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3

from ..dhm_install.state import read
from .components import ConfigSummary, KanbanStatus
from .modes import Actor, Scope

BOARD_BINDING = "kanban-board.json"
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_STATUSES = {status.value: status for status in KanbanStatus}


class HermesViews:
    def __init__(self, home: Path, directory: Path):
        self.home, self.directory = home, directory

    def configuration(self, scope: Scope, actor: Actor) -> ConfigSummary:
        from hermes_cli.config import split_model_config_default
        from hermes_cli.config_effective import load_user_config_effective
        from hermes_cli.fallback_config import get_fallback_chain
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        # A Discord SDK callback does not enter a gateway turn's profile scope.
        token = set_hermes_home_override(self.home)
        try:
            config = load_user_config_effective(self.home / "config.yaml", fail_closed=True)
            model = config.get("model")
            candidate = (model.get("default") or model.get("model")) if isinstance(model, dict) else model
            configured, _ = split_model_config_default(candidate)
            return ConfigSummary(bool(configured), len(get_fallback_chain(config)))
        finally:
            reset_hermes_home_override(token)

    def kanban(self, scope: Scope, actor: Actor) -> dict[KanbanStatus, int] | None:
        from agent.delegation_context import kanban_path_is_fenced
        from hermes_cli import kanban_db as kb

        binding = read(self.directory / BOARD_BINDING)
        if binding is None or binding.get("guild_id") != scope.guild_id or binding.get("forum_id") != scope.parent_id:
            return None
        slug = binding.get("board")
        if (not isinstance(slug, str) or _SLUG.fullmatch(slug) is None or slug == kb.DEFAULT_BOARD
                or not kb.board_exists(slug) or kb.read_board_metadata(slug).get("archived")):
            return None
        path = kb.kanban_db_path(board=slug).resolve()
        if (not path.is_file() or path.parent != kb.board_dir(slug).resolve() or kanban_path_is_fenced(path)):
            return None
        # The normal native connect() initializes/migrates files. Use its path and
        # stats API, but make it impossible for this read-only panel to do either.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
            conn.row_factory = sqlite3.Row
            stats = kb.board_stats(conn)["by_status"]
        counts: dict[KanbanStatus, int] = {}
        for status, count in stats.items():
            key = _STATUSES.get(status, KanbanStatus.OTHER)
            counts[key] = counts.get(key, 0) + count
        return counts

    def events(self, scope: Scope, actor: Actor) -> None:
        return None
