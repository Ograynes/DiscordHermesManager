"""Redacted, read-only projections of native Hermes stores."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from .components import APPROVAL_STATES, ConfigSummary, KanbanStatus
from .kanban_source import approved_board, board_path, board_reader
from .modes import Actor, Scope

_STATUSES = {status.value: status for status in KanbanStatus}
APPROVALS_DB = "prompt-approvals.sqlite"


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
        from hermes_cli import kanban_db as kb

        slug = approved_board(self.directory, scope)
        if slug is None or (path := board_path(self.home, slug)) is None:
            return None
        with board_reader(path) as conn:
            stats = kb.board_stats(conn)["by_status"]
        counts: dict[KanbanStatus, int] = {}
        for status, count in stats.items():
            key = _STATUSES.get(status, KanbanStatus.OTHER)
            counts[key] = counts.get(key, 0) + count
        return counts

    def execution(self, scope: Scope, actor: Actor) -> dict[str, int] | None:
        """Counts of review/execution decisions for the provisioned server, read from the
        stand-alone bot's real approvals ledger (prompt-approvals.sqlite) in read-only mode.

        Only the closed state vocabulary crosses over: no message IDs, text, digests,
        audience hashes or author IDs leave Hermes. A missing or unreadable store means
        "unavailable", never a fabricated projection.
        """
        path = self.directory / APPROVALS_DB
        if not path.is_file():
            return None
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
                rows = conn.execute(
                    "SELECT state, COUNT(*) FROM prompt_approvals WHERE guild = ? GROUP BY state",
                    (scope.guild_id,),
                ).fetchall()
        except (sqlite3.Error, OSError, ValueError):
            return None
        counts: dict[str, int] = {}
        for state, count in rows:
            if state not in APPROVAL_STATES or type(count) is not int:
                return None
            counts[state] = count
        return counts

    def events(self, scope: Scope, actor: Actor) -> None:
        return None
