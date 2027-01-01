"""`mixhub open|attach|new`: what the other machine runs here over non-interactive ssh.

No workspace, browser or TUI needs to be open; the hubpool tmux server and its `pool` session are created detached
when missing. On a Mac reached over ssh they are not: a pool started from an ssh login can't read the login keychain,
so every agent in it would be logged out. There the pool comes from the desktop session (`mixhub pool-agent install`,
a LaunchAgent that keeps it running). Nothing here ever stops or takes over an agent MixHub did not start: a session live in a terminal outside
MixHub is refused (`error: "external"`).
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable

from mixhub.core.launch import CLI_MODULE, module_command

NEW_TOOLS = ("claude", "codex", "agy")


def _clean_env() -> dict:
    env = dict(os.environ)
    env.pop("TMUX", None)
    local_bin = os.path.expanduser("~/.local/bin")
    parts = env.get("PATH", "").split(":")
    if local_bin not in parts:  # non-interactive ssh shells often lack it
        env["PATH"] = f"{local_bin}:{env['PATH']}" if env.get("PATH") else local_bin
    return env


def _tmux(args, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", "-L", "hubpool", *args], capture_output=True, text=True, env=_clean_env(), **kw)


POOL_AGENT = "com.mixhub.hubpool"
POOL_HELP = ("MixHub's window pool isn't running in this Mac's desktop session, and started over ssh it can't read the "
             "login keychain (Claude would be logged out). On this Mac: someone must be logged in on its screen (after "
             "a restart too), and `mixhub pool-agent install` must have been run there once.")


class PoolError(RuntimeError):
    pass


def _over_ssh_on_mac() -> bool:
    return sys.platform == "darwin" and bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"))


def _kickstart_pool_agent() -> bool:
    try:
        r = subprocess.run(["launchctl", "kickstart", "gui/%d/%s" % (os.getuid(), POOL_AGENT)],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _ensure_pool(run: Callable, over_ssh: bool | None = None, kick: Callable | None = None,
                 sleep: Callable = time.sleep) -> None:
    if run(["has-session", "-t", "pool"]).returncode == 0:
        return
    if _over_ssh_on_mac() if over_ssh is None else over_ssh:
        if (kick or _kickstart_pool_agent)():
            for _ in range(40):
                if run(["has-session", "-t", "pool"]).returncode == 0:
                    return
                sleep(0.25)
        raise PoolError(POOL_HELP)
    from mixhub.tmux import commands as _commands
    from mixhub.tmux import workspace as _workspace
    run(["new-session", "-d", "-s", "pool", "-n", "reader", _commands._reader_cmd()])
    try:
        _workspace.configure_tmux_mouse_and_copy("hubpool", env=_clean_env(), show_status=False)
    except Exception:
        pass


def _real_deps() -> "Deps":
    from mixhub.hub.hub import Hub
    from mixhub.tmux import headers as _headers
    from mixhub.tmux import pool as _pool
    from mixhub.tmux.outer import current_pool_session_name
    return Deps(hub=Hub, find_window=lambda sid: _pool.find_hubpool_window_for_session(sid, allow_probe=True),
                activate=_pool.activate_session_in_hubpool, tmux=_tmux, ensure_pool=_ensure_pool,
                header=_headers.ensure_hubpool_window_header, hooks=_headers._install_hubpool_header_hooks,
                pool_session=current_pool_session_name())


@dataclass
class Deps:
    hub: Callable
    find_window: Callable
    activate: Callable
    tmux: Callable
    ensure_pool: Callable
    header: Callable
    hooks: Callable
    pool_session: str = "pool"


def _window_by_tty(d: "Deps", procs: list) -> str | None:
    ttys = set()
    for p in procs:
        for t in [p.get("tty")] + list(p.get("wrapper_ttys") or []):
            if t and t not in ("?", "??"):
                ttys.add(os.path.basename(str(t)))
    if not ttys:
        return None
    r = d.tmux(["list-panes", "-a", "-F", "#{pane_tty}\t#{window_name}"])
    for line in (getattr(r, "stdout", "") or "").splitlines():
        tty, _, name = line.partition("\t")
        if os.path.basename(tty.strip()) in ttys and name.strip():
            return name.strip()
    return None


def _give_back_name(d: "Deps", hub, sid: str, win: str) -> bool:
    """A window still named after `sid` whose agent went on to another session (`/clear`) gets that session's name, so
    what is meant for `sid` can't land there. False when the window is nobody else's."""
    from mixhub.tmux.commands import hubpool_win_name
    for other in hub.discover().values():
        if str(other.get("id")) != sid and other.get("processes") and _window_by_tty(d, other["processes"]) == win:
            return d.tmux(["rename-window", "-t", f"{d.pool_session}:{win}", hubpool_win_name(other)]).returncode == 0
    return False


def _fail(error: str, **extra) -> dict:
    return {"ok": False, "window": None, "state": None, "error": error, **extra}


def open_session(sid: str, d: Deps) -> dict:
    """Make the session run in this machine's hubpool. Never touches an external terminal's agent."""
    hub = d.hub()
    try:
        ids = sorted({str(x.get("id")) for x in hub.discover().values()})
    except Exception:
        ids = []
    cands = [i for i in ids if i.startswith(sid)]
    if sid not in cands and len(cands) > 1:  # resolve_session_id would silently pick one
        return _fail("ambiguous prefix, candidates: " + ", ".join(cands[:8]))
    try:
        s = hub.resolve_session_id(sid)
    except KeyError:
        return _fail(f"not found: {sid}")
    sid_full = s["id"]
    win = d.find_window(sid_full)
    if win and not s.get("processes") and _give_back_name(d, hub, sid_full, win):
        win = None
    if win:
        return {"ok": True, "window": win, "state": "already_live", "error": None}
    from mixhub.tmux.pool import _moved_elsewhere
    moved = _moved_elsewhere(s)
    if moved:
        return _fail("moved", movedTo=moved.get("to"))
    procs = s.get("processes") or []
    if s.get("isLive") and procs and any(not p.get("resident") for p in procs):
        return _fail("external")
    if procs:
        # Running in the pool under another name (a `mixhub new` window stays w-<tool>-new-N until a sidebar renames
        # it): find it by its terminal. Never start a second copy of a running session.
        win = _window_by_tty(d, procs)
        if win:
            return {"ok": True, "window": win, "state": "already_live", "error": None}
        return _fail("it is running here but its window wasn't found; not starting a second copy")
    try:
        d.ensure_pool(d.tmux)
    except PoolError as exc:
        return _fail(str(exc))
    try:
        d.hooks()
    except Exception:
        pass
    # force_takeover=False; app=None skips the lock release entirely, and we refused external sessions above.
    # select=False: a running workspace keeps showing what it shows.
    d.activate(s, None, force_takeover=False, app=None, focus_outer=False, select=False)
    win = d.find_window(sid_full)
    # The finder may be cache-backed: confirm with tmux itself that the window really exists.
    listed = (d.tmux(["list-windows", "-t", d.pool_session, "-F", "#{window_name}"]).stdout or "").split()
    if not win or win not in listed:
        return _fail("window did not start")
    return {"ok": True, "window": win, "state": "resumed", "error": None}


def attach_argv(window: str, view: str | None = None, pool: str = "pool") -> list[str]:
    """A grouped session of `pool`: its own current window, so other clients keep seeing what they see."""
    view = view or "view-" + secrets.token_hex(3)
    follow = shlex.join(module_command(CLI_MODULE, "view-follow", view, window))
    return ["tmux", "-L", "hubpool", "new-session", "-t", pool, "-s", view, ";",
            "set-option", "destroy-unattached", "on", ";", "select-window", "-t", f"{view}:{window}", ";",
            "set-hook", "-t", view, "session-window-changed", "run-shell -b " + shlex.quote(follow)]


def follow_view(view: str, window: str, run: Callable, wait_s: float = 15, sleep=time.sleep) -> str:
    """tmux moves a view whose window closed on to the next one, which is another session: what is typed there would
    reach the wrong agent. Show the reader page instead, go back when the session returns (a restart), else detach."""
    names = lambda: (run(["list-windows", "-t", view, "-F", "#{window_name}"]).stdout or "").split()
    here = names()
    if not here or window in here:
        return "kept"
    if (run(["show-options", "-qv", "-t", view, "@hub_following"]).stdout or "").strip():
        return "busy"
    run(["set-option", "-t", view, "@hub_following", "1"])
    if "reader" in here:
        run(["select-window", "-t", f"{view}:reader"])
    for _ in range(int(wait_s / 0.25)):
        sleep(0.25)
        here = names()
        if not here:
            return "closed"
        if window in here:
            run(["select-window", "-t", f"{view}:{window}"])
            run(["set-option", "-u", "-t", view, "@hub_following"])
            return "back"
    run(["kill-session", "-t", view])
    return "detached"


def main_view_follow(argv) -> int:
    if len(argv) != 2 or not argv[0].startswith("view-"):
        return 2
    follow_view(argv[0], argv[1], _tmux)
    return 0


PEER_VIEW_STARTING_S = 15  # an attach this young may not be on screen yet


def peer_view_marker() -> str:
    """Exists while the other machine may be looking at a window here, so headers only ask tmux when it can matter.
    Alone in its folder: headers watch that folder, so an attach wakes them at once."""
    from mixhub.core.paths import STATE_ROOT
    return os.path.join(STATE_ROOT, "data", "peer_views", "latest")


def note_peer_view(window: str) -> None:
    """The other machine is about to show `window`."""
    marker = peer_view_marker()
    folder = os.path.dirname(marker)
    tmp = folder + ".tmp.%d" % os.getpid()
    try:
        os.makedirs(folder, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(window)
        os.replace(tmp, marker)
    except OSError:
        pass


def peer_view() -> tuple | None:
    """`(window, when)` of the last window opened from the other machine, or None."""
    try:
        with open(peer_view_marker(), encoding="utf-8") as f:
            return f.read(), os.fstat(f.fileno()).st_mtime
    except OSError:
        return None


def seen_from_peer(pane_id: str, run=subprocess.run) -> bool | None:
    """True when `pane_id` is on screen only through `mixhub attach` (a `view-…` session, which only the other machine
    opens), None when it is on no screen. Removes the marker once no such view is left."""
    marker = peer_view_marker()
    try:
        age = time.time() - os.stat(marker).st_mtime
    except OSError:
        return False
    try:
        r = run(["tmux", "-L", "hubpool", "list-panes", "-a", "-F",
                 "#{pane_id}\t#{session_name}\t#{session_attached}\t#{window_active}"],
                capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0:
        return False
    rows = [ln.split("\t") for ln in r.stdout.splitlines() if ln.count("\t") == 3]
    views = [v for v in rows if v[1].startswith("view-") and v[2] != "0"]
    if not views and age > PEER_VIEW_STARTING_S:
        try:
            os.unlink(marker)
        except OSError:
            pass
    showing = {v[1].startswith("view-") for v in rows if v[0] == pane_id and v[2] != "0" and v[3] == "1"}
    return showing == {True} if showing else None


def _exec_attach(window: str, d: Deps, execvp) -> int:
    argv = attach_argv(window, pool=d.pool_session)
    note_peer_view(window)
    os.environ.pop("TMUX", None)
    execvp(argv[0], argv)
    return 0


def attach(sid: str, d: Deps, isatty=None, execvp=os.execvp) -> int:
    isatty = isatty or (lambda: sys.stdin.isatty())
    if not isatty():
        sys.stderr.write("mixhub attach needs a terminal (use ssh -t).\n")
        return 2
    res = open_session(sid, d)
    if not res["ok"]:
        sys.stderr.write(f"mixhub attach: {res['error']}\n")
        return 1
    return _exec_attach(res["window"], d, execvp)


def _launch_inner(tool: str) -> str:
    from mixhub.core.launch import AGY_FILTER_MODULE, module_command
    cmd = {"claude": "claude", "codex": "codex", "agy": shlex.join(module_command(AGY_FILTER_MODULE))}[tool]
    return f'export PATH="$HOME/.local/bin:$PATH"; {cmd}'


def new_session(tool: str, cwd: str | None, d: Deps) -> dict:
    """The launchpad's way (`SessionActionsMixin._launch_new_agent_session`): a `w-<tool>-new-N` window in the pool."""
    tool = (tool or "").lower()
    if tool == "gemini":
        tool = "agy"
    if tool not in NEW_TOOLS:
        return {"ok": False, "window": None, "tool": tool, "cwd": cwd, "error": f"unknown tool {tool!r} (claude|codex|agy)"}
    home = os.path.expanduser("~")
    cwd = os.path.abspath(os.path.expanduser(cwd)) if cwd else home
    if not os.path.isdir(cwd):  # e.g. a folder picked on the other machine that was never synced here: start nothing
        why = "not a directory" if os.path.exists(cwd) else "folder not on this machine"
        return {"ok": False, "window": None, "tool": tool, "cwd": cwd, "error": f"{why}: {cwd}"}
    try:
        from mixhub.rules.trust import ensure_workspace_trusted
        ensure_workspace_trusted(cwd)
    except Exception:
        pass
    from mixhub.tmux import commands as _commands
    suffix = _commands.new_session_id()
    wname = f"w-{tool}-{suffix}"
    cmd = _commands._build_hubpool_cli_wrapper_cmd(tool, suffix, wname, cwd, _launch_inner(tool))
    try:
        d.ensure_pool(d.tmux)
    except PoolError as exc:
        return {"ok": False, "window": None, "tool": tool, "cwd": cwd, "error": str(exc)}
    try:
        d.hooks()
    except Exception:
        pass
    from mixhub.tmux.home_shell import ADOPTED_OPT
    # Marked in the same tmux command: an open sidebar closes unselected new windows that hold no conversation yet
    r = d.tmux(["new-window", "-d", "-t", d.pool_session + ":", "-n", wname, "-c", cwd, cmd,
                ";", "set-option", "-w", "-t", f"{d.pool_session}:{wname}", ADOPTED_OPT, f"{tool} {suffix}"])
    if getattr(r, "returncode", 0) != 0:
        return {"ok": False, "window": None, "tool": tool, "cwd": cwd, "error": (r.stderr or "tmux new-window failed").strip()}
    try:
        d.header(wname, tool, suffix)
    except Exception:
        pass
    return {"ok": True, "window": wname, "tool": tool, "cwd": cwd, "error": None}


def _emit(res: dict, as_json: bool) -> None:
    if as_json:
        json.dump(res, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    elif res.get("ok"):
        print(f"{res.get('state') or 'started'}: {res['window']}")
    else:
        sys.stderr.write(f"mixhub: {res.get('error')}\n")


def _flag_value(argv: list, name: str):
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def _positional(argv: list, value_flags=("--cwd",)) -> list:
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
        elif a in value_flags:
            skip = True
        elif not a.startswith("--"):
            out.append(a)
    return out


def main_open(argv) -> int:
    pos = _positional(argv)
    if len(pos) != 1 or "--detached" not in argv:
        sys.stderr.write("Usage: mixhub open SESSION_ID --detached [--json]\n")
        return 2
    res = open_session(pos[0], _real_deps())
    _emit(res, "--json" in argv)
    return 0 if res["ok"] else 1


def main_attach(argv) -> int:
    win = _flag_value(argv, "--window")  # a window `mixhub new --detached` just made
    pos = _positional(argv, ("--cwd", "--window"))
    if win and not pos:
        return _exec_attach(win, _real_deps(), os.execvp) if sys.stdin.isatty() else 2
    if len(pos) != 1:
        sys.stderr.write("Usage: mixhub attach SESSION_ID\n")
        return 2
    return attach(pos[0], _real_deps())


def main_new(argv) -> int:
    pos = _positional(argv)
    if len(pos) != 1 or ("--detached" in argv) == ("--attach" in argv):
        sys.stderr.write("Usage: mixhub new claude|codex|agy [--cwd DIR] (--detached|--attach) [--json]\n")
        return 2
    d = _real_deps()
    if "--attach" in argv and not sys.stdin.isatty():
        sys.stderr.write("mixhub new --attach needs a terminal (use ssh -t).\n")
        return 2
    res = new_session(pos[0], _flag_value(argv, "--cwd"), d)
    if "--attach" in argv and res["ok"]:
        return _exec_attach(res["window"], d, os.execvp)
    _emit(res, "--json" in argv or "--detached" in argv)
    return 0 if res["ok"] else 1


# ---------------------------------------------------------------- the pool's LaunchAgent (Mac reached over ssh)

def pool_agent_plist(log_path: str, lang: str = "en_US.UTF-8") -> str:
    """Runs `mixhub pool-agent ensure` in the desktop (Aqua) session at login and every minute: the pool, and every
    agent started in it, then belongs to that session and can read the login keychain."""
    from xml.sax.saxutils import escape
    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>%s</string>
  <key>ProgramArguments</key>
  <array><string>/bin/zsh</string><string>-lc</string><string>mixhub pool-agent ensure</string></array>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>60</integer>
  <key>AbandonProcessGroup</key><true/>
  <key>EnvironmentVariables</key><dict><key>LANG</key><string>%s</string></dict>
  <key>StandardOutPath</key><string>%s</string>
  <key>StandardErrorPath</key><string>%s</string>
</dict>
</plist>
""" % (POOL_AGENT, escape(lang), escape(log_path), escape(log_path))


def main_pool_agent(argv, run: Callable = subprocess.run, home: str | None = None) -> int:
    if argv[:1] == ["install"] and sys.platform != "darwin":
        sys.stderr.write("pool-agent install is macOS only (it installs a LaunchAgent).\n")
        return 1
    home = home or os.path.expanduser("~")
    plist = os.path.join(home, "Library", "LaunchAgents", POOL_AGENT + ".plist")
    target = "gui/%d" % os.getuid()
    sub = argv[0] if argv else ""
    if sub == "ensure":  # what the LaunchAgent runs, inside the desktop session
        _ensure_pool(lambda a: _tmux(a), over_ssh=False)
        return 0
    if sub == "install":
        os.makedirs(os.path.dirname(plist), exist_ok=True)
        log = os.path.join(home, "Library", "Logs", "mixhub-pool-agent.log")
        tmp = plist + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            lang = os.environ.get("LANG") or ""
            f.write(pool_agent_plist(log, lang if "UTF-8" in lang.upper() else "en_US.UTF-8"))
        os.replace(tmp, plist)
        r = run(["launchctl", "bootstrap", target, plist], capture_output=True, text=True)
        if r.returncode != 0 and run(["launchctl", "print", "%s/%s" % (target, POOL_AGENT)],
                                     capture_output=True, text=True).returncode != 0:
            print("Installed %s; it starts at the next login (loading it now failed: %s)."
                  % (plist, (r.stderr or "").strip() or r.returncode))
            return 0
        run(["launchctl", "kickstart", "%s/%s" % (target, POOL_AGENT)], capture_output=True, text=True)
        print("Installed and started %s: the window pool now runs in the desktop session." % POOL_AGENT)
        return 0
    if sub == "uninstall":
        run(["launchctl", "bootout", "%s/%s" % (target, POOL_AGENT)], capture_output=True, text=True)
        if os.path.exists(plist):
            os.remove(plist)
        print("Removed %s (a running pool is left as it is)." % POOL_AGENT)
        return 0
    if sub == "status":
        loaded = run(["launchctl", "print", "%s/%s" % (target, POOL_AGENT)], capture_output=True, text=True).returncode == 0
        pool = _tmux(["has-session", "-t", "pool"]).returncode == 0
        print("agent: %s, %s; pool: %s" % ("installed" if os.path.exists(plist) else "not installed",
                                          "loaded" if loaded else "not loaded", "running" if pool else "not running"))
        return 0
    sys.stderr.write("Usage: mixhub pool-agent install|status|uninstall\n"
                     "  Keeps MixHub's window pool in this Mac's desktop session, so sessions another machine opens\n"
                     "  here over ssh can use the login keychain (Claude stays logged in).\n")
    return 2
