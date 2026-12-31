"""Trusted local interface. Never place the request or evidence in process arguments."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

from .. import assignment_doctor as doctor
from .. import assignment_intent as intents
from ..state import db


def _dispatch(
    conn: sqlite3.Connection, action: str, data: dict, now: str, *, root: str | Path, closeout: str | None = None,
) -> dict:
    """Keep controller verification distinct from worker observation input."""
    if action == "register":
        intent = intents.register(conn, data, now=now)
    elif action == "revise":
        intent = intents.revise(conn, data["assignment_id"], data["changes"], coordinator=data["coordinator"],
                                expected_revision=data["expected_revision"], now=now)
    elif action == "observe":
        return doctor.observe(conn, data, now=now)
    elif action == "verify":
        if isinstance(data.get("evidence"), dict) and "closeout" in data["evidence"]:
            from ..assignment_closeout import validate_closeout

            if not closeout:
                raise ValueError("pass --closeout with the matching finalizer receipt")
            since = doctor.revision_start(conn, (data["assignment_id"], data["revision"]))
            validate_closeout(
                Path(closeout), thread=data["thread"], expected_ref=data["evidence"]["closeout"],
                since=since, now=now,
            )
        return doctor.verify(conn, data, now=now)
    else:
        conn.execute("BEGIN")
        if action in ("review", "brief"):
            fn = doctor.assess if action == "review" else doctor.recovery_brief
            return fn(conn, data["assignment_id"], now=now, stale_seconds=doctor.settings(root)[2])
        return {"decisions": doctor.history(conn, data["assignment_id"])}
    return {key: intent[key] for key in ("assignment_id", "revision", "attempt", "started_at")}


def handle(args: argparse.Namespace) -> int:
    """Read only the requested authority and return safe structured output."""
    try:
        if args.fix_missing or args.all_systems or args.check_remotes:
            raise ValueError("assignment operations cannot run structural repairs")
        if args.action in ("history", "review", "brief"):
            data = {"assignment_id": args.assignment_id}
            connect = db.connect_readonly
        else:
            if args.input == "-":
                raw = getattr(sys.stdin, "buffer", sys.stdin).read(65537)
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
            else:
                with Path(args.input).open("rb") as stream:
                    raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError("input exceeds 64 KiB")
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("expected an object")
            connect = db.connect
        path = db.default_db_path(args.root)
        if not path.is_file():
            raise ValueError("register a work item first")
        with closing(connect(path)) as conn:
            result = _dispatch(conn, args.action, data, doctor.utc_now(), root=args.root,
                               closeout=getattr(args, "closeout", None))
        if args.action == "brief":
            with open(args.output, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
                json.dump(result, out, indent=2)
            result = result["decision"]
        print(json.dumps(result, sort_keys=True))
        return 0
    except (KeyError, RecursionError, TypeError, ValueError, OSError, sqlite3.Error, db.StateDbError) as exc:
        # Validation messages are controlled by this package. Do not print raw JSON or SQL.
        message = str(exc) if type(exc) is ValueError else "invalid request or unavailable state"
        print(f"assignment doctor: {message}", file=sys.stderr)
        return 2


def register(parser: argparse.ArgumentParser) -> None:
    """Extend the existing doctor command without changing its default action."""
    group = parser.add_subparsers(dest="doctor_command")
    command = group.add_parser("assignment", help="Supervise an explicitly registered worker assignment.")
    actions = command.add_subparsers(dest="action", required=True)
    for name, purpose in (
        ("register", "Bind intent before dispatch or adopt a manual thread."),
        ("revise", "Record coordinator-approved steering or continuation."),
        ("observe", "Accept a current worker snapshot."),
        ("verify", "Attest independently inspected evidence for a specific snapshot."),
        ("review", "Read the current advisory decision."),
        ("history", "Read recorded decision changes."),
        ("brief", "Write current recovery context to a new private file for the coordinator."),
    ):
        action = actions.add_parser(name, help=purpose)
        if name in ("review", "history", "brief"):
            action.add_argument("assignment_id")
        else:
            action.add_argument("--input", default="-", help="JSON file or - for stdin.")
        if name == "brief":
            action.add_argument("--output", required=True, help="New private JSON file. Never sent automatically.")
        if name == "verify":
            action.add_argument("--closeout", help="Inspect a matching thread-closeout.yml for the closeout obligation.")
        action.set_defaults(handler=handle)
