"""`mixhub ls [--json] [--live]`: this machine's sessions, small and stable enough for the other machine to read over ssh.

Only listing metadata leaves the machine (tool, id, title, cwd, state, times; the times and states unread and the
completion bell need). Prompts and transcript text never do.
"""
from __future__ import annotations

import json
import sys

FORMAT = 1
FIELDS = ("tool", "id", "title", "cwd", "isLive", "agentState", "updatedAt", "pinned", "inWorkingSet", "activeSubagents",
          "attentionAt", "lastUserAt", "hasAssistantReply", "tailStatus")


def _hub():
    from mixhub.hub.hub import Hub
    return Hub()


def system_block() -> dict | None:
    """This machine's raw counters for the other machine to difference (`--json` only): CPU ticks, boot time, Memory
    Used estimate / total in MiB, kernel memory pressure. Zero-subprocess path only; whatever cannot be read is left out."""
    try:
        from mixhub.hub.metrics import read_system_sample
        sample = read_system_sample()
    except Exception:  # noqa: BLE001
        return None
    if not sample:
        return None
    block = {k: sample[k] for k in ("cpuTicks", "bootSec", "memoryUsedMiB", "memoryTotalMiB", "pressure") if sample.get(k) is not None}
    if "cpuTicks" in block:
        block["cpuTicks"] = list(block["cpuTicks"])
    return block or None


def _rss_mib(s: dict):
    """The session's resident memory (what `liveMemoryMB` adds up) when it has a recognised process; else nothing."""
    if not s.get("processes"):
        return None
    try:
        mb = float(s.get("rss_mb") or 0)
    except (TypeError, ValueError):
        return None
    return round(mb, 1) if mb > 0 else None


def snapshot(live_only: bool = False) -> dict:
    from mixhub.move.session_move import moved_to
    res = _hub().listing({})
    rows = []
    for s in res["sessions"]:
        if live_only and not s.get("isLive"):
            continue
        row = {k: s.get(k) for k in FIELDS}
        procs = s.get("processes") or []
        # Running inside MixHub's own tmux pool (so the other machine can attach to it) vs. a terminal elsewhere
        row["inMixHubWindow"] = bool(procs) and all(p.get("resident") for p in procs)
        rss = _rss_mib(s)
        if rss is not None:
            row["rssMiB"] = rss
        if s.get("tool") == "claude" and moved_to(s["id"]):
            row["movedAway"] = True  # the locked copy a move left behind: the machine that has the session hides it
        rows.append(row)
    return {"format": FORMAT, "host": res.get("host"), "hostname": res.get("hostname"), "sessions": rows}


def main(argv) -> int:
    live = "--live" in argv
    snap = snapshot(live_only=live)
    if "--json" in argv:
        system = system_block()
        if system:
            snap["system"] = system
        json.dump(snap, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    for s in snap["sessions"]:
        mark = "●" if s["isLive"] else " "
        print(f"{mark} {s['tool']:<8} {s['id'][:8]}  {(s.get('title') or '')[:50]}")
    return 0
