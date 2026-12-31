"""Operator-owned fleet identity pins. Never derive trust from report fields."""

import os
import re


def approved_ticket(work_id: str, *, allow_short: bool = False) -> str | None:
    prefix, separator, ticket = work_id.rpartition(":")
    if not re.fullmatch(r"AGE-[1-9][0-9]{0,9}", ticket, re.I | re.ASCII):
        return None
    if not separator:
        return ticket.upper() if allow_short else None
    project = os.environ.get("AGENTIC_OS_FLEET_PROJECT", "")
    # Use the same canonical names as the installed project registry.
    from .scaffold import normalize_domain, validate_name

    try:
        domain, name = project.split(":")
        if normalize_domain(domain) != domain:
            return None
        validate_name(name, "project")
    except ValueError:
        return None
    return ticket.upper() if prefix == project else None


def pull_request_pattern() -> re.Pattern[str]:
    repository = os.environ.get("AGENTIC_OS_FLEET_REPOSITORY", "")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", repository):
        return re.compile(r"(?!)")  # Unconfigured or invalid pins permit no links.
    return re.compile(r"https://github\.com/" + re.escape(repository) + r"/pull/[1-9][0-9]{0,9}/?")
