"""Desktop-facing session surface: Desktop-origin ingress and the local display sink.

The Desktop host submits its own turns here; nothing in this module is an
execution request, and no Discord write happens until the generic projection
loop (SessionSync.project_next) carries a confirmed turn to its sink.
"""
from __future__ import annotations

from .session_sync import Attachment, Binding, Intent, SessionSync, SyncRefused, Turn


class DesktopProjection:
    """Sink for the Discord -> Desktop display direction.

    Desktop reads the canonical transcript through SessionSync.transcript, so
    there is no external write to perform: apply() is inert and readback()
    confirms the local row scope. The receipt is local-only and is never reused
    as a native Discord ID.
    """

    surface = 'desktop'

    def apply(self, intent: Intent, turn: Turn) -> None:
        return None

    def readback(self, intent: Intent) -> str | None:
        return f'local:{intent.fingerprint[:32]}'


class DesktopEvents:
    """Ingress for authenticated Desktop host turns on one bound session."""

    def __init__(self, sync: SessionSync):
        self.sync = sync

    def _binding(self, profile: str, desktop_id: str) -> Binding:
        binding = self.sync.resolve_desktop(profile, desktop_id)
        if binding is None:
            raise SyncRefused('Unknown desktop session')
        return binding

    def submit(self, profile: str, desktop_id: str, *, native_id: str, author: str, version: int,
               text: str | None, files: tuple[Attachment, ...] = (), reply_to: str | None = None) -> bool:
        binding = self._binding(profile, desktop_id)
        turn = Turn('desktop', native_id, author, version, text, tuple(files), reply_to)
        return self.sync.ingest(binding, turn)

    def delete(self, profile: str, desktop_id: str, native_id: str) -> bool:
        binding = self._binding(profile, desktop_id)
        return self.sync.ingest(binding, Turn('desktop', native_id, '-', 0, None))
