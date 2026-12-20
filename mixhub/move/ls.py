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


def snapshot(live_only: bool = False) -> dict:
    res = _hub().listing({})
    rows = []
    for s in res["sessions"]:
        if live_only and not s.get("isLive"):
            continue
        row = {k: s.get(k) for k in FIELDS}
        procs = s.get("processes") or []
        # Running inside MixHub's own tmux pool (so the other machine can attach to it) vs. a terminal elsewhere
        row["inMixHubWindow"] = bool(procs) and all(p.get("resident") for p in procs)
        rows.append(row)
    return {"format": FORMAT, "host": res.get("host"), "hostname": res.get("hostname"), "sessions": rows}


def main(argv) -> int:
    live = "--live" in argv
    snap = snapshot(live_only=live)
    if "--json" in argv:
        json.dump(snap, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    for s in snap["sessions"]:
        mark = "●" if s["isLive"] else " "
        print(f"{mark} {s['tool']:<8} {s['id'][:8]}  {(s.get('title') or '')[:50]}")
    return 0
