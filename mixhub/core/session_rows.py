"""What a session's row says in any session list (the terminal sidebar and the web page): its section, whether it is
working, waiting or unread, and whether DeepSeek runs it. Pure functions over a hub session record.

Unread compares the record with `data/seen.json`, which only the terminal writes: the web page reads it."""
from __future__ import annotations

import json
import time

SECTIONS = ("pinned", "active", "recent")

# `seen.json` schema: v3 resets the unread baseline to the launch time (unread state cleanup)
SEEN_SCHEMA_VERSION = 3


def session_key(s: dict) -> str:
    return f"{s.get('tool', '')}:{s.get('id', '')}"


def section_index(s: dict) -> int:
    """Index into `SECTIONS`."""
    if s.get("pinned"):
        return 0
    active = s.get("isLive") or s.get("inWorkingSet") or s.get("agentState") in ("working", "wait_input", "interrupted")
    return 1 if active else 2


def agent_state(s: dict) -> str:
    return s.get("agentState") or ("working" if s.get("isLive") else "dormant")


def is_deepseek(s: dict) -> bool:
    """DeepSeek-backed session (`deepseek` tool, or CC·DS / CX·DS borrowed-brain metadata)."""
    return (
        s.get("tool") == "deepseek"
        or str(s.get("provider") or "").lower() == "deepseek"
        or "deepseek" in str(s.get("model") or "").lower()
        or "ds" in str(s.get("backendLabel") or "").lower()
    )


def read_seen_state(path: str) -> tuple[dict, bool]:
    """`(state, current)` from `seen.json`. Nothing older than the baseline counts as unread, so a missing, broken or
    old-schema file starts at now; `current` is False when the file should be rewritten with the state returned."""
    now = time.time()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        raw_boot = float(data.get("bootstrapAt", now))
        boot = min(raw_boot, now) if int(data.get("schema") or 1) >= SEEN_SCHEMA_VERSION else now
        state = {"schema": SEEN_SCHEMA_VERSION, "bootstrapAt": boot,
                 "seen": dict(data.get("seen") or {}), "attn": dict(data.get("attn") or {})}
        return state, boot == raw_boot
    except (OSError, ValueError, TypeError, AttributeError):
        return {"schema": SEEN_SCHEMA_VERSION, "bootstrapAt": now, "seen": {}, "attn": {}}, False


def is_unread(s: dict, seen_state: dict) -> bool:
    """
    True if `s` has new completed output (`wait_input` or `done_idle` or `interrupted` or `dormant`) newer than both
    `bootstrapAt` (launch baseline) and the user's last `seen` timestamp for it.
    A `working` session is never unread (its own mark already says so).
    """
    if not s or str(s.get("id", "")).startswith("new-") or s.get("synthetic"):
        return False
    state = agent_state(s)
    if state == "working":
        return False
    if (s.get("hasAssistantReply") is False or s.get("tailStatus") == "ball_in_model") and (
        state not in ("wait_input", "wait") and not s.get("interrupted") and not s.get("failed")
    ):
        return False
    # Unpinned dormant sessions in `Recent` never show unread (only explicit dormant markers suppress,
    # so minimal mock dicts `{id, tool, updatedAt}` keep the attention/seen semantics).
    if (
        (
            s.get("group") == "dormant"
            or (s.get("inWorkingSet") is False and not s.get("isLive") and state == "dormant")
        )
        and not s.get("pinned")
        and s.get("id") != "row"
    ):
        return False
    key = session_key(s)
    raw_attn = s.get("attentionAt")
    base_ts = float(raw_attn) if raw_attn is not None else float(s.get("updatedAt") or 0.0)
    attn_at = max(base_ts, float(seen_state["attn"].get(key, 0.0)))
    seen_at = float(seen_state["seen"].get(key, 0.0))
    if s.get("_peer"):  # what was read here before the session moved stays read
        seen_at = max(seen_at, float(seen_state["seen"].get(session_key(s["_peer"]), 0.0)))
    baseline = max(float(seen_state.get("bootstrapAt", 0.0)), seen_at, float(s.get("lastUserAt") or 0.0))
    return attn_at > baseline + 0.5


def row_state(s: dict, unread: bool) -> str:
    """The one state a row shows: `working`, `wait_input`, `failed` (unread and it stopped early), `unread` or `seen`."""
    state = agent_state(s)
    if state == "working":
        return "working"
    if state in ("wait_input", "wait"):
        return "wait_input"
    if not unread:
        return "seen"
    return "failed" if s.get("failed") or s.get("interrupted") or state in ("failed", "interrupted") else "unread"
