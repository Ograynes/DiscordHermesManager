"""Redacted, read-only projections of native Hermes stores."""

from __future__ import annotations

from pathlib import Path

from .components import ConfigSummary, KanbanStatus
from .kanban_source import approved_board, board_path, board_reader
from .modes import Actor, Scope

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

    def events(self, scope: Scope, actor: Actor) -> None:
        return None
