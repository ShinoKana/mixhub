"""What the page is told about a session: a fixed set of fields, plus its section and state as the sidebar shows them."""
from __future__ import annotations

import os

from mixhub.core.session_rows import SECTIONS, is_deepseek, is_unread, read_seen_state, row_state, section_index

FIELDS = ("id", "tool", "title", "cwd", "updatedAt", "pinned", "isLive", "lastPrompt", "firstPrompt", "model",
          "reasoningEffort", "handoffChain")


def seen_state(hub) -> dict:
    """The terminal's read marks. Only read here: looking at a session on the page leaves it unread in the terminal."""
    return read_seen_state(os.path.join(hub.root, "data", "seen.json"))[0]


def web_row(s: dict, seen: dict) -> dict:
    row = {k: s[k] for k in FIELDS if s.get(k) not in (None, "")}
    row["section"] = SECTIONS[section_index(s)]
    row["state"] = row_state(s, is_unread(s, seen))
    row["deepseek"] = is_deepseek(s)
    if s.get("isLive") and s.get("bridgeSessionId"):
        row["replyUrl"] = "https://claude.ai/code/" + s["bridgeSessionId"]
    return row


def web_rows(hub, sessions) -> list[dict]:
    """The list as the page shows it: section by section, newest first."""
    seen = seen_state(hub)
    rows = [web_row(s, seen) for s in sessions]
    rows.sort(key=lambda r: (SECTIONS.index(r["section"]), -float(r.get("updatedAt") or 0)))
    return rows


def web_detail(hub, session) -> dict:
    """One open session: its row, and the command that resumes it unless it now lives on another machine."""
    from mixhub.hub.shell import resume_command
    from mixhub.tmux.pool import _moved_elsewhere

    row = web_row(session, seen_state(hub))
    if not session.get("synthetic") and not _moved_elsewhere(session):
        row["resumeCommand"] = resume_command(session)
    return row
