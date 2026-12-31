"""Check one controller-supplied finalizer receipt against an assignment attempt.

A content reference binds the inspected bytes. It does not identify the author
or grant authority to attest a worker's output.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
import stat

import yaml

from .conversation_logging import session_key


_MAX_BYTES = 65536


class _ReceiptLoader(yaml.SafeLoader):
    """The finalizer emits a shallow tree with unique string keys and no aliases."""

    depth = 0

    def compose_node(self, parent, index):
        if self.depth >= 12 or self.check_event(yaml.AliasEvent) or self.peek_event().tag is not None:
            raise ValueError("unsupported YAML structure")
        self.depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self.depth -= 1

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _ in node.value:
            if key.tag != "tag:yaml.org,2002:str" or key.value in keys:
                raise ValueError("invalid receipt mapping")
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)


def _read(path: Path) -> bytes:
    # Inspect the opened descriptor to prevent a file-type race. A pipe must
    # never block the controller or provide an unbounded stream.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                raise ValueError
            with os.fdopen(fd, "rb", closefd=False) as stream:
                content = stream.read(_MAX_BYTES + 1)
            if len(content) > _MAX_BYTES:
                raise ValueError
            return content
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError):
        raise ValueError("closeout must be a readable regular file of at most 64 KiB") from None


def _utc(value: str) -> datetime:
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value
    ):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    raise ValueError("closeout requires valid UTC timestamps")


def validate_closeout(path: Path, *, thread: str, expected_ref: str, since: str, now: str) -> None:
    """Require an explicit completed closeout for this session and current attempt."""
    content = _read(path)
    if expected_ref != "sha256:" + hashlib.sha256(content).hexdigest():
        raise ValueError("closeout evidence digest mismatch")
    try:
        data = yaml.load(content.decode("utf-8"), Loader=_ReceiptLoader)
    except (yaml.YAMLError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("invalid closeout YAML") from None
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported closeout schema")
    info, decision = data.get("thread"), data.get("closeout")
    if not isinstance(info, dict) or not isinstance(decision, dict):
        raise ValueError("missing thread or closeout decision")
    try:
        key = session_key(thread) if isinstance(thread, str) and thread.strip() else None
    except UnicodeError:
        key = None
    if not key or info.get("source_session_key") != key:
        raise ValueError("closeout does not match the assignment thread")
    for value in (info.get("id"), info.get("work_level"), info.get("routed_layer"), decision.get("summary")):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("incomplete finalizer metadata")
    for field in ("source_of_truth", "receipts"):
        refs = decision.get(field)
        if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref.strip() for ref in refs):
            raise ValueError("missing closeout references")
    if info.get("closeout_mode") not in ("artifact-closeout", "implementation-closeout", "cleanup"):
        raise ValueError("closeout mode does not attest completion")
    if (
        decision.get("final_state") != "finalized"
        or decision.get("blockers") != []
        or "next_action" not in decision
        or decision["next_action"] is not None
    ):
        raise ValueError("closeout is unresolved")
    started, finished = _utc(info.get("started_at")), _utc(info.get("finished_at"))
    # A thread can predate a worker retry. Only the finalization must fall
    # inside the current attempt, and its own timestamps must be ordered.
    if started >= finished or not _utc(since) <= finished <= _utc(now):
        raise ValueError("closeout timing does not match the current attempt")
