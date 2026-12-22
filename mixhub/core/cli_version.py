#!/usr/bin/env python3
"""`mixhub.core.cli_version`: Installed Claude Code version against the version a live session started with.

A session on an older build keeps running it until it is restarted. Claude Code's own `/restart` refuses after a
`cd`; `mixhub.hub.cli_restart` restarts it in its pool pane instead (from the header hint, `mixhub restart-old`, or
by itself with `auto_restart_old_sessions`).
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import time

_VERSION_RE = re.compile(r"^\d+(\.\d+)+$")
_CACHE_SEC = 30.0
_installed_cache: dict[str, tuple[float, str]] = {}
_running_cache: dict[str, tuple[float, dict[str, str]]] = {}


def installed_claude_version() -> str:
    """Version of the `claude` on PATH, read from the native installer's symlink target: `versions/<x.y.z>`, or
    `versions/bundles/<x.y.z>@<hash>/claude.app/...` on newer builds. Empty when it can't be told without running the
    binary (npm installs, wrappers)."""
    now = time.monotonic()
    hit = _installed_cache.get("claude")
    if hit and now - hit[0] < _CACHE_SEC:
        return hit[1]
    ver = ""
    path = shutil.which("claude")
    if path:
        for part in reversed(os.path.realpath(path).split(os.sep)):
            name = part.split("@", 1)[0]
            if _VERSION_RE.match(name):
                ver = name
                break
    _installed_cache["claude"] = (now, ver)
    return ver


def running_claude_versions() -> dict[str, str]:
    """`{sessionId: version}` from the live processes' `~/.claude/sessions/<pid>.json`, for a `--header` pane that
    has no discovery of its own."""
    now = time.monotonic()
    hit = _running_cache.get("claude")
    if hit and now - hit[0] < _CACHE_SEC:
        return hit[1]
    found: dict[str, str] = {}
    for fp in glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "sessions", "*.json")):
        try:
            with open(fp, encoding="utf-8") as f:
                info = json.load(f)
            pid, sid, ver = int(info["pid"]), str(info["sessionId"]), str(info.get("version") or "")
            os.kill(pid, 0)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if ver:
            found[sid] = ver
    _running_cache["claude"] = (now, found)
    return found


def _as_tuple(ver: str) -> tuple[int, ...]:
    return tuple(int(x) for x in ver.split("."))


def old_version_hint(s: dict) -> str:
    """`Claude Code 2.1.316 · 2.1.318 installed` for a Claude session started on an older build, else empty. The
    session header shows it on Row 0 as the reason for the `↻ Restart to update` button on Row 1."""
    if not s or s.get("tool") != "claude":
        return ""
    running = str(s.get("cliVersion") or running_claude_versions().get(str(s.get("id") or ""), ""))
    if not _VERSION_RE.match(running):
        return ""
    installed = installed_claude_version()
    if not installed or _as_tuple(running) >= _as_tuple(installed):
        return ""
    return f"Claude Code {running} · {installed} installed"
