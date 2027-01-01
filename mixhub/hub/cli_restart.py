#!/usr/bin/env python3
"""`mixhub.hub.cli_restart`: put Claude sessions that run an older Claude Code onto the one installed now.

A running session keeps the build it started with, so a newer model stays out of reach until it restarts. This
restarts it in place: the same pool window and pane, `claude --resume <id>` through the usual wrapper, so the view
never moves and the conversation goes on. It only happens at a moment that is safe:

- the sleep checks pass (idle, no subagents, no open tool call, no background task, no schedule cron or timer, no
  child process of its own, e.g. a server it started);
- no unsent text sits in its prompt;
- nobody is looking at its window (the current window of an attached pool view), unless the user asked for this one;
- its last activity is at least `QUIET_SEC` old, unless the user asked for this one.

Anything else waits for a later pass. `Preferences` `"auto_restart_old_sessions": true` lets the sidebar do this by
itself once a minute; `mixhub restart-old` does one pass by hand.
"""
from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import time

from mixhub.core.cli_version import _VERSION_RE, _as_tuple, installed_claude_version, running_claude_versions
from mixhub.core.prefs import load_preferences
from mixhub.proc.guard import inspect_live_process, safe_kill_process, verify_process_identity
from mixhub.proc.identity import ProcessIdentity, parse_lstart_epoch

QUIET_SEC = 120.0
LOCK_STALE_SEC = 300.0
_TMUX = ["tmux", "-L", "hubpool"]


def auto_enabled(prefs: dict | None = None) -> bool:
    return (load_preferences() if prefs is None else prefs).get("auto_restart_old_sessions") is True


def version_behind(s: dict) -> tuple[str, str] | None:
    """`(running, installed)` when a Claude session runs an older build than the `claude` on PATH."""
    if not s or s.get("tool") != "claude":
        return None
    running = str(s.get("cliVersion") or running_claude_versions().get(str(s.get("id") or ""), ""))
    installed = installed_claude_version()
    if not _VERSION_RE.match(running) or not installed or _as_tuple(running) >= _as_tuple(installed):
        return None
    return running, installed


def _tmux(args: list[str], run=subprocess.run) -> str:
    env = dict(os.environ)
    env.pop("TMUX", None)
    try:
        r = run(_TMUX + args, capture_output=True, text=True, env=env, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if getattr(r, "returncode", 1) == 0 and isinstance(getattr(r, "stdout", None), str) else ""


def viewed_windows(run=subprocess.run) -> set[str]:
    """Names of the windows shown right now: the current window of every pool session a client is attached to."""
    out = _tmux(["list-windows", "-a", "-F", "#{session_attached}\t#{window_active}\t#{window_name}"], run)
    names = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] not in ("", "0") and parts[1] == "1":
            names.add(parts[2])
    return names


def cli_pane(wname: str, run=subprocess.run) -> tuple[str, bool] | None:
    """`(pane_id, dead)` of the window's CLI pane: the one whose command runs the `--on-exit` wrapper."""
    out = _tmux(["list-panes", "-t", f"pool:{wname}", "-F", "#{pane_id}\t#{pane_dead}\t#{pane_start_command}"], run)
    for line in out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and "--on-exit" in parts[2]:
            return parts[0], parts[1] == "1"
    return None


def panes_by_tty(processes: list, run=subprocess.run) -> list[tuple[str, str, bool]]:
    """`(window_id, pane_id, dead)` of the pool panes these processes run on, whatever their windows are called."""
    ttys = {str(p.get("tty") or "").removeprefix("/dev/") for p in processes} - {""}
    out = _tmux(["list-panes", "-s", "-t", "pool", "-F", "#{window_id}\t#{pane_id}\t#{pane_dead}\t#{pane_tty}"], run) if ttys else ""
    rows = (line.split("\t") for line in out.splitlines())
    return [(r[0], r[1], r[2] == "1") for r in rows if len(r) == 4 and r[3].removeprefix("/dev/") in ttys]


def unsent_text(pane_id: str, s: dict, run=subprocess.run) -> str | None:
    from mixhub.tui import drafts
    raw = _tmux(["capture-pane", "-e", "-p", "-t", pane_id], run)
    return drafts.unsent_text(raw, last_sent_prompt=str(s.get("lastPrompt") or ""))


def check(hub, s: dict, *, viewed: set[str] | None = None, asked: bool = False, now: float | None = None,
          proc_table: dict | None = None, run=subprocess.run) -> str | None:
    """`None` when `s` may be restarted onto the installed Claude Code now, else why not (shown to the user)."""
    if not version_behind(s):
        return "up to date"
    if s.get("_peer") or s.get("movedTo"):
        return "not on this machine"
    from mixhub.tmux.commands import hubpool_win_name
    wname = hubpool_win_name(s)
    if not asked:
        if wname in (viewed if viewed is not None else viewed_windows(run)):
            return "on screen"
        now = time.time() if now is None else now
        last = max(float(s.get("updatedAt") or 0), float(s.get("transcriptAt") or 0), float(s.get("lockMtime") or 0))
        if last and now - last < QUIET_SEC:
            return "active just now"
    procs = [p for p in s.get("processes") or [] if p.get("resident")]
    refusal = hub.hibernate_refusal(s, s.get("processes") or [], proc_table=proc_table)
    if refusal == "not_mixhub_window" or not procs:
        return "not running in a MixHub window"
    if refusal:
        return refusal
    pane = cli_pane(wname, run)
    if not pane or pane[1]:
        return "no CLI pane"
    typed = unsent_text(pane[0], s, run)
    if typed is None:
        return "its prompt can't be read"
    if typed:
        return "unsent text in its prompt"
    return None


_PLAIN = (
    ("agent_state:wait_input", "it is waiting for you"),
    ("agent_state:", "it is working"),
    ("tail_status:", "it is mid-reply"),
    ("not_fully_idle", "it is working"),
    ("active_subagents", "subagents are running"),
    ("active_schedule", "a schedule is set in it"),
    ("bg_", "a background command is running"),
    ("background", "a background command is running"),
    ("child_proc", "a program it started is running"),
)


def plain_reason(why: str) -> str:
    """A refusal from `check` / `run_pass` in a few plain words for the header."""
    why = str(why or "")
    if why.startswith("busy: "):
        first = why[6:].split(", ")[0]
        return next((text for key, text in _PLAIN if key in first), "it is busy")
    return {"unsent text in its prompt": "text typed but not sent", "up to date": "already up to date",
            "not running in a MixHub window": "it runs outside MixHub", "already restarting": "already restarting",
            "still running": "it would not stop",
            "did not start again": "it did not start again; click the session to resume it"}.get(why, why)


def _lock(sid: str) -> str | None:
    from mixhub.core.paths import DATA_DIR
    d = os.path.join(DATA_DIR, "cli_restart")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, re.sub(r"[^A-Za-z0-9_.-]", "_", sid) + ".lock")
    try:
        if time.time() - os.path.getmtime(path) > LOCK_STALE_SEC:
            os.remove(path)
    except OSError:
        pass
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return None
    return path


def restart_in_place(hub, s: dict, run=subprocess.run, sleep=time.sleep) -> dict:
    """Stop the CLI in its pane and resume the same session there on the installed build. Call `check` first."""
    from mixhub.hub.shell import resume_cwd
    from mixhub.tmux import commands as _commands
    from mixhub.tmux.session_state import _clear_hibernating, _hibernating_marker_path

    sid, tool = str(s["id"]), str(s["tool"])
    behind = version_behind(s) or ("", installed_claude_version())
    wname = _commands.hubpool_win_name(s)
    pane = cli_pane(wname, run)
    if not pane:
        return {"ok": False, "id": sid, "reason": "no CLI pane"}
    pane_id = pane[0]
    procs = [p for p in s.get("processes") or [] if p.get("resident")]
    idents = []
    for p in procs:
        if not (p.get("boot_id") and p.get("start_time")):
            return {"ok": False, "id": sid, "reason": "process identity unknown"}
        ident = ProcessIdentity(boot_id=str(p["boot_id"]), pid=int(p["pid"]), start_time=str(p["start_time"]))
        if not verify_process_identity(ident):
            return {"ok": False, "id": sid, "reason": "process changed"}
        idents.append(ident)
    lock = _lock(sid)
    if not lock:
        return {"ok": False, "id": sid, "reason": "already restarting"}
    marker = _hibernating_marker_path(sid)
    try:
        # The marker makes the wrapper's on-exit leave the session alone (no `/exit` handling, window kept);
        # remain-on-exit keeps the pane after the wrapper ends, so it can be respawned where it is.
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
        _tmux(["set-option", "-p", "-t", pane_id, "remain-on-exit", "on"], run)

        def alive(ident: ProcessIdentity) -> bool:
            live = inspect_live_process(ident.pid)
            if live is None:
                try:
                    os.kill(ident.pid, 0)
                except ProcessLookupError:
                    return False
                except OSError:
                    return True
                return True
            a, b = parse_lstart_epoch(str(live[0]).split()), parse_lstart_epoch(str(ident.start_time).split())
            return a == b if a is not None and b is not None else str(live[0]) == str(ident.start_time)

        def wait_gone(left: list, secs: float) -> list:
            deadline = time.monotonic() + secs
            while left and time.monotonic() < deadline:
                left = [i for i in left if alive(i)]
                if left:
                    sleep(0.1)
            return left

        for ident in idents:
            safe_kill_process(ident, signal.SIGTERM, kill_fn=os.kill)
        left = wait_gone(idents, 5.0)
        for ident in left:
            safe_kill_process(ident, signal.SIGINT, kill_fn=os.kill)
        left = wait_gone(left, 3.0)
        if left:
            _tmux(["set-option", "-p", "-u", "-t", pane_id, "remain-on-exit"], run)
            return {"ok": False, "id": sid, "reason": "still running", "pids": [i.pid for i in left]}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = cli_pane(wname, run)
            if not cur or cur[1]:
                break
            sleep(0.1)
        cwd = resume_cwd(s)
        if not os.path.isdir(cwd):
            cwd = os.path.expanduser("~")
        try:
            from mixhub.rules.trust import ensure_workspace_trusted
            ensure_workspace_trusted(cwd, home_dir=getattr(hub, "home", None))
        except Exception:
            pass
        inner = " ".join(shlex.quote(x) for x in _commands.interactive_resume_cmd(s))
        cmd = _commands._build_hubpool_cli_wrapper_cmd(tool, sid, wname, cwd, inner)
        _tmux(["respawn-pane", "-k", "-t", pane_id, "-c", cwd, cmd], run)
        sleep(0.3)  # a command that can't start ends at once
        cur = cli_pane(wname, run)
        _tmux(["set-option", "-p", "-u", "-t", pane_id, "remain-on-exit"], run)
        if hasattr(hub, "scanned"):
            hub.scanned = 0
        if not cur or cur[1]:
            return {"ok": False, "id": sid, "reason": "did not start again"}
        return {"ok": True, "id": sid, "from": behind[0], "to": behind[1], "window": wname}
    finally:
        _clear_hibernating(sid)
        try:
            os.remove(lock)
        except OSError:
            pass


def run_pass(hub, *, ids: list[str] | None = None, exclude_ids=(), dry_run: bool = False, limit: int | None = None,
             run=subprocess.run) -> list[dict]:
    """One pass over the live Claude sessions behind the installed build: `[{id, title, from, to, action, why}]`.
    `ids` restarts only those (prefixes allowed) and counts as the user asking: on-screen and quiet-time waits are
    skipped. `limit` caps how many restart in this pass."""
    sessions = [s for s in hub.discover(True).values() if s.get("tool") == "claude"]
    if ids:
        sessions = [s for s in sessions if any(str(s.get("id", "")).startswith(i) for i in ids)]
    viewed = viewed_windows(run)
    excl = set(exclude_ids or ())
    out, done = [], 0
    for s in sorted(sessions, key=lambda x: float(x.get("updatedAt") or 0)):
        behind = version_behind(s)
        if not behind:
            if ids:
                out.append({"id": s["id"], "title": s.get("title", ""), "action": "skip", "why": "up to date"})
            continue
        row = {"id": s["id"], "title": s.get("title", ""), "from": behind[0], "to": behind[1]}
        why = "excluded" if s["id"] in excl else check(hub, s, viewed=viewed, asked=bool(ids), run=run)
        if why or (limit is not None and done >= limit):
            out.append({**row, "action": "wait", "why": why or "next pass"})
            continue
        if dry_run:
            out.append({**row, "action": "would restart", "why": ""})
            done += 1
            continue
        res = restart_in_place(hub, s, run=run)
        out.append({**row, "action": "restarted" if res.get("ok") else "failed", "why": res.get("reason", "")})
        done += 1
    return out
