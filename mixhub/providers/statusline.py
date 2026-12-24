"""`mixhub statusline claude|agy`: a statusline command that records each agent's quota for the MixHub footer.

Claude Code and AGY pipe a JSON status (model, and on Claude `rate_limits`) into their statusline command on every
refresh. Pointing that setting at `mixhub statusline <tool>` keeps the footer's 5h / weekly quota exact instead of
inferred from transcripts. The snapshot lands in the state directory (`data/claude-statusline.json`,
`data/agy-statusline.json`); the footer also reads the older `/tmp/*-statusline.json` files.
"""
from __future__ import annotations

import datetime
import glob
import json
import os
import sys
import time

from mixhub.core import paths
from mixhub.core.jsonfile import update_json, write_json

# Snapshots whose 5h / weekly reset differs by less than this belong to the same window.
SAME_WINDOW_SEC = 90
_TAIL_BYTES = 256 * 1024


def claude_quota_path() -> str:
    return os.path.join(paths.STATE_ROOT, "data", "claude-statusline.json")


def agy_statusline_path() -> str:
    return os.path.join(paths.STATE_ROOT, "data", "agy-statusline.json")


def _last_reply_at(transcript: str) -> float | None:
    """When the newest assistant message near the end of `transcript` was written."""
    try:
        with open(transcript, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - _TAIL_BYTES))
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if b'"assistant"' not in line:
            continue
        try:
            row = json.loads(line)
            if row.get("type") == "assistant":
                return datetime.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, AttributeError):
            continue  # a cut first line, or a row of another shape
    return None


def reading_time(transcript: str) -> float | None:
    """When this session (or its newest subagent) last heard from the API: how old its `rate_limits` are. A window
    re-renders the numbers of its last reply at any time, so the time of the render says nothing."""
    if not transcript:
        return None
    subagents = glob.glob(os.path.join(glob.escape(os.path.splitext(transcript)[0]), "subagents", "*.jsonl"))
    try:
        newest = [max(subagents, key=os.path.getmtime)] if subagents else []
    except OSError:
        newest = []
    return max(filter(None, map(_last_reply_at, [transcript, *newest])), default=None)


def claude_windows(status: dict, now: float) -> dict:
    """`rate_limits.five_hour` / `seven_day` as footer buckets (`claude-5h`, `claude-weekly`). `dated` tells whether
    `observed_at` is the time of the reading itself or, for want of it, the time of this render."""
    limits = status.get("rate_limits")
    out = {}
    if not isinstance(limits, dict):
        return out
    read_at = reading_time(str(status.get("transcript_path") or ""))
    for src, dst in (("five_hour", "claude-5h"), ("seven_day", "claude-weekly")):
        w = limits.get(src)
        if not isinstance(w, dict) or (w.get("used_percentage") is None and w.get("resets_at") is None):
            continue
        used = max(0.0, min(100.0, float(w.get("used_percentage") or 0.0)))
        out[dst] = {
            "remaining_fraction": (100.0 - used) / 100.0,
            "reset_time": w.get("resets_at"),
            "observed_at": now if read_at is None else min(read_at, now),
            "started": bool(w.get("resets_at") is not None or used > 0.0),
            "dated": read_at is not None,
        }
    return out


def _supersedes(new: dict, old: dict) -> bool:
    """Whether `new` replaces `old`: a later window always does; within one window, the later reading does, whether
    it is higher or lower (a usage reset raises what is left)."""
    old_reset, new_reset = old.get("reset_time"), new.get("reset_time")
    if isinstance(old_reset, (int, float)) and isinstance(new_reset, (int, float)):
        if abs(new_reset - old_reset) > SAME_WINDOW_SEC:
            return new_reset > old_reset
        return bool(new.get("dated")) and new["observed_at"] >= float(old.get("observed_at") or 0.0)
    return True


def merge_windows(old: dict, new: dict) -> dict:
    """Several Claude sessions report at once, each with the numbers of its own last reply: keep the newest of each."""
    merged = dict(old)
    for key, reading in new.items():
        if not isinstance(merged.get(key), dict) or _supersedes(reading, merged[key]):
            merged[key] = reading
    return merged


def record_claude(status: dict, now: float | None = None) -> dict:
    """Merge this refresh's windows into the snapshot file; return the windows now on record."""
    now = time.time() if now is None else now
    new = claude_windows(status, now)
    path = claude_quota_path()

    def merge(doc: dict) -> None:
        doc["quota"] = merge_windows(doc.get("quota") or {}, new)
        doc["updated_at"] = now

    if new:
        try:
            return update_json(path, merge)["quota"]
        except (OSError, ValueError, AttributeError):  # unreadable: start over, the next replies fill it again
            doc: dict = {}
            merge(doc)
            write_json(path, doc)
            return doc["quota"]
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("quota") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def status_line(status: dict, windows: dict) -> str:
    model = status.get("model")
    name = model.get("display_name") or model.get("id") if isinstance(model, dict) else model
    parts = [str(name)] if name else []
    for key, label in (("claude-5h", "5h"), ("claude-weekly", "wk")):
        w = windows.get(key)
        if isinstance(w, dict) and isinstance(w.get("remaining_fraction"), (int, float)):
            parts.append(f"{label} {round(w['remaining_fraction'] * 100)}%")
    return " · ".join(parts)


def main(argv: list[str]) -> int:
    tool = argv[0] if argv else ""
    if tool not in ("claude", "agy"):
        print("Usage: mixhub statusline claude|agy   (reads the agent's status JSON on stdin)", file=sys.stderr)
        return 2
    raw = sys.stdin.read()
    try:
        status = json.loads(raw) if raw.strip() else {}
    except ValueError:
        status = {}
    if not isinstance(status, dict):
        status = {}
    try:
        if tool == "claude":
            windows = record_claude(status)
        else:
            os.makedirs(os.path.dirname(agy_statusline_path()), exist_ok=True)
            with open(agy_statusline_path(), "w", encoding="utf-8") as f:
                f.write(raw)
            windows = {}
    except OSError:
        windows = {}
    print(status_line(status, windows))
    return 0
