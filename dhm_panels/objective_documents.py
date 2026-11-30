"""Two read-only Objectif operations over operator-staged documentation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .modes import Scope

MAX_DOCUMENT_BYTES = 64 * 1024
_DOC_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[1-9][0-9]{0,19}")


class DocumentOperation(str, Enum):
    READ = "document.read"
    VERIFY = "document.sha256"


@dataclass(frozen=True)
class DocumentRequest:
    operation: DocumentOperation
    document: str

    @classmethod
    def parse(cls, goal: str) -> DocumentRequest | None:
        prefix, separator, document = goal.partition(": ")
        operation = {"Read": DocumentOperation.READ, "Verify": DocumentOperation.VERIFY}.get(prefix)
        if separator and operation is not None and _DOC_ID.fullmatch(document):
            return cls(operation, document)
        return None


@dataclass(frozen=True)
class DocumentEvidence:
    operation: DocumentOperation
    sha256: str
    size: int


class DocumentChanged(ValueError):
    """The observed content did not match the operator-approved snapshot."""


def _operator_controlled(metadata: os.stat_result) -> bool:
    return metadata.st_uid in (0, os.geteuid()) and not metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _bounded_file(plugin_directory: Path, scope_parts: tuple[str, ...], name: str, limit: int) -> bytes:
    # Open each directory relative to its already-open parent; a symlink swap
    # cannot redirect either this walk or the final file open. No resolve().
    if plugin_directory.anchor != "/" or ".." in plugin_directory.parts:
        raise ValueError("Invalid document directory")
    ancestors = plugin_directory.parts[1:]
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open("/", flags)
        stack.callback(os.close, parent)
        for depth, component in enumerate((*ancestors, *scope_parts)):
            parent = os.open(component, flags, dir_fd=parent)
            stack.callback(os.close, parent)
            # The plugin directory plus objectif-docs/guild/forum/thread must
            # be operator-controlled. Ancestors also may not be symlinks.
            if depth >= len(ancestors) - 1 and not _operator_controlled(os.fstat(parent)):
                raise ValueError("Document directory is not operator-controlled")
        entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or not _operator_controlled(entry):
            raise ValueError("Not a single-link regular file")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= limit
                or (entry.st_dev, entry.st_ino) != (before.st_dev, before.st_ino) or not _operator_controlled(before)):
            raise ValueError("Not a bounded regular file")
        data = bytearray()
        while len(data) <= limit:
            chunk = os.read(fd, min(8192, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        if (len(data) != before.st_size or after.st_nlink != 1
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError("Unstable file")
        return bytes(data)


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(pairs) != len(fields):
        raise ValueError("Duplicate grant fields")
    return fields


class ProjectDocuments:
    def __init__(self, plugin_directory: Path):
        self.plugin_directory = plugin_directory

    def _scope_parts(self, scope: Scope, request: DocumentRequest) -> tuple[str, ...]:
        if (not all(_ID.fullmatch(part or "") for part in (scope.guild_id, scope.parent_id, scope.thread_id))
                or not _DOC_ID.fullmatch(request.document)):
            raise ValueError("Invalid document scope or ID")
        assert scope.thread_id is not None
        return ("objectif-docs", scope.guild_id, scope.parent_id, scope.thread_id)

    def pin(self, scope: Scope, owner: str, request: DocumentRequest) -> str | None:
        try:
            parts = self._scope_parts(scope, request)
            data = json.loads(_bounded_file(self.plugin_directory, parts, request.document + ".json", 2048).decode("utf-8"),
                              object_pairs_hook=_unique_fields)
            if (not isinstance(data, dict) or data.keys() != {"owner_id", "sha256", "operations"}
                    or data["owner_id"] != owner or not _ID.fullmatch(owner)
                    or not isinstance(data["sha256"], str) or not _DIGEST.fullmatch(data["sha256"])
                    or not isinstance(data["operations"], list) or not 1 <= len(data["operations"]) <= 2
                    or any(item not in (DocumentOperation.READ, DocumentOperation.VERIFY)
                           for item in data["operations"])
                    or len(set(data["operations"])) != len(data["operations"])
                    or request.operation not in data["operations"]):
                return None
            return data["sha256"]
        except (OSError, ValueError, RecursionError):
            return None

    def observe(self, scope: Scope, request: DocumentRequest) -> DocumentEvidence:
        data = _bounded_file(self.plugin_directory, self._scope_parts(scope, request), request.document + ".md",
                             MAX_DOCUMENT_BYTES)
        data.decode("utf-8")
        return DocumentEvidence(request.operation, hashlib.sha256(data).hexdigest(), len(data))

    def verify(self, scope: Scope, request: DocumentRequest, pin: str,
               previous: DocumentEvidence | None = None) -> DocumentEvidence:
        # Reopen, never verify file content from the ledger or a model. A Read
        # commits only if a second observation also agrees with the first.
        observed = self.observe(scope, request)
        if observed.sha256 != pin or (previous is not None and observed != previous):
            raise DocumentChanged
        return observed
