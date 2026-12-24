"""The other machine(s): read their session list over ssh, cached, never blocking the UI.

Preferences: `"peers": [{"name": "Remote", "ssh": "remote"}]` (ssh host alias; key-based login, no prompts).
A background poller runs `mixhub ls --json` on each peer and writes `<state>/peers/<name>.json`;
only the terminal sidebar polls; the sidebar and the web (machine rows only) read that cache (`read_cached`).
"""
from __future__ import annotations

import json
import math
import os
import shlex
import subprocess
import threading
import time
from typing import Optional

FORMAT = 1
POLL_S = 10.0
STALE_S = 45.0
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=6")
REMOTE_LS = "\"$SHELL\" -lc 'mixhub ls --json'"


def _num(v, lo: float = 0.0):
    """A finite number >= `lo` (not a bool), else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < lo:
        return None
    return v


def clean_system(raw) -> dict:
    """The peer's optional `system` block, keeping only what is well formed; a damaged field is dropped on its own."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    t = raw.get("cpuTicks")
    if isinstance(t, (list, tuple)) and len(t) == 4 and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in t):
        out["cpuTicks"] = list(t)
    boot = raw.get("bootSec")
    if isinstance(boot, int) and not isinstance(boot, bool) and boot > 0:
        out["bootSec"] = boot
    total = _num(raw.get("memoryTotalMiB"), 1.0)
    used = _num(raw.get("memoryUsedMiB"))
    if total is not None and used is not None and used <= total * 1.01:
        out["memoryTotalMiB"], out["memoryUsedMiB"] = total, used
    if raw.get("pressure") in (1, 2, 4) and not isinstance(raw.get("pressure"), bool):
        out["pressure"] = raw["pressure"]
    return out


def cpu_between_polls(prev: dict, cur_system: dict, cur_hostname, cur_at: float):
    """CPU % between the previous cached sample and this one; `None` (unknown) after a reboot or a different machine,
    when a counter went back, when no time passed, when the samples are too far apart, or when there is no previous one."""
    from mixhub.hub.metrics import CPU_SAMPLE_MAX_GAP_S, cpu_percent_between
    old = prev.get("system") or {}
    if not old.get("cpuTicks") or not cur_system.get("cpuTicks"):
        return None
    if old.get("bootSec") != cur_system.get("bootSec"):
        return None
    if prev.get("hostname") and cur_hostname and prev["hostname"] != cur_hostname:
        return None
    gap = cur_at - float(prev.get("systemAt") or 0.0)
    if not 0 < gap <= CPU_SAMPLE_MAX_GAP_S:
        return None
    return cpu_percent_between(old["cpuTicks"], cur_system["cpuTicks"])


def load_peers(prefs: Optional[dict] = None) -> list:
    if prefs is None:
        try:
            from mixhub.core.prefs import load_preferences
            prefs = load_preferences() or {}
        except Exception:  # noqa: BLE001
            prefs = {}
    out = []
    for p in prefs.get("peers") or []:
        if isinstance(p, dict) and p.get("name") and p.get("ssh"):
            out.append({"name": str(p["name"]), "ssh": str(p["ssh"])})
    return out


def _cache_dir() -> str:
    from mixhub.core.paths import ensure_state_root
    d = os.path.join(str(ensure_state_root()), "data", "peers")
    os.makedirs(d, exist_ok=True)
    return d


def ssh_argv(peer: dict, remote_cmd: str, tty: bool = False) -> list:
    return ["ssh", *(("-t",) if tty else ()), *SSH_OPTS, peer["ssh"], remote_cmd]


def fetch(peer: dict, timeout: float = 8.0, run=subprocess.run) -> dict:
    """One `mixhub ls --json` round trip. Always returns a dict with ok/error; never raises."""
    t0 = time.time()
    try:
        r = run(ssh_argv(peer, REMOTE_LS), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout", "fetchedAt": t0}
    except OSError as exc:
        return {"ok": False, "error": "ssh failed: %s" % exc, "fetchedAt": t0}
    if r.returncode != 0:
        err = (r.stderr or "").strip().splitlines()
        return {"ok": False, "error": (err[-1] if err else "exit %d" % r.returncode)[:200], "fetchedAt": t0}
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return {"ok": False, "error": "not JSON (is MixHub on the peer up to date?)", "fetchedAt": t0}
    if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("sessions"), list):
        return {"ok": False, "error": "unsupported list format from peer", "fetchedAt": t0}
    out = {"ok": True, "host": data.get("host"), "hostname": data.get("hostname"), "sessions": data["sessions"], "fetchedAt": t0,
           "latencyMs": int((time.time() - t0) * 1000)}
    system = clean_system(data.get("system"))
    if system:
        out["system"] = system
    return out


def write_cache(name: str, result: dict, cache_dir: Optional[str] = None) -> None:
    d = cache_dir or _cache_dir()
    path = os.path.join(d, name + ".json")
    prev = read_cached(name, cache_dir=d)
    if not result.get("ok") and prev.get("lastGoodAt"):
        # Keep the last good snapshot (marked stale) instead of blanking the section on one failed poll
        keep = {k: prev[k] for k in ("host", "hostname") if prev.get(k) and not result.get(k)}
        for k in ("system", "systemAt", "cpuPercent"):
            if k in prev:
                keep[k] = prev[k]
        result = {**result, **keep, "sessions": prev.get("sessions") or [], "lastGoodAt": prev["lastGoodAt"]}
    elif result.get("ok"):
        result = {**result, "lastGoodAt": result["fetchedAt"]}
        if result.get("system"):
            result["systemAt"] = result["fetchedAt"]
            result["cpuPercent"] = cpu_between_polls(prev, result["system"], result.get("hostname"), result["fetchedAt"])
        # a good answer without `system` (the peer was downgraded) leaves no old figures behind
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(result, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_cached(name: str, cache_dir: Optional[str] = None, now: Optional[float] = None) -> dict:
    """What the UI shows. `stale` = no successful poll within STALE_S."""
    try:
        path = os.path.join(cache_dir or _cache_dir(), name + ".json")
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {"ok": False, "error": "not polled yet", "sessions": [], "stale": True}
    now = time.time() if now is None else now
    d.setdefault("sessions", [])
    d["stale"] = (now - float(d.get("lastGoodAt") or 0)) > STALE_S
    return d


def machine_status(cached: dict, now: Optional[float] = None) -> dict:
    """What a machine's status line shows, from `read_cached()`: `state` is `connecting`, `ok`, `nodata`, `retry`, `stale`
    or `offline`, `age` the seconds since the last good poll. Numbers (`cpu`, `used`, `total`, `pressure`; `None` = unknown)
    only come with `ok`: an old sample says nothing about the machine's room now."""
    now = time.time() if now is None else now
    last_good = cached.get("lastGoodAt")
    if not last_good:
        err = str(cached.get("error") or "")
        return {"state": "connecting" if not err or err == "not polled yet" else "offline", "age": None}
    age = max(0.0, now - float(last_good))
    if age > STALE_S:
        return {"state": "stale" if cached.get("ok") else "offline", "age": age}
    if not cached.get("ok"):
        return {"state": "retry", "age": age}
    sysd = cached.get("system") or {}
    if not sysd:
        return {"state": "nodata", "age": age}
    return {"state": "ok", "age": age, "cpu": cached.get("cpuPercent"), "used": sysd.get("memoryUsedMiB"),
            "total": sysd.get("memoryTotalMiB"), "pressure": sysd.get("pressure")}


class PeerPoller:
    """Daemon thread polling every peer every POLL_S seconds. Start once per process that shows peers."""

    def __init__(self, peers=None, interval: float = POLL_S, fetch_fn=fetch, cache_dir: Optional[str] = None):
        self.peers = load_peers() if peers is None else peers
        self.interval = interval
        self.fetch_fn = fetch_fn
        self.cache_dir = cache_dir
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    def start(self):
        if self.peers and not self._thread:
            self._thread = threading.Thread(target=self._loop, name="mixhub-peers", daemon=True)
            self._thread.start()
        return self

    def poke(self):
        """Poll now (e.g. after opening or moving a session)."""
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def poll_once(self):
        for p in self.peers:
            try:
                write_cache(p["name"], self.fetch_fn(p), cache_dir=self.cache_dir)
            except Exception:  # noqa: BLE001  (a peer must never take the UI down)
                pass

    def _loop(self):
        while not self._stop.is_set():
            self.poll_once()
            self._wake.wait(self.interval)
            self._wake.clear()


# Undo what a full-screen program on the peer switched on: mouse and focus reports, bracketed paste, alternate screen.
_TERM_RESET = "\\033[?1000l\\033[?1002l\\033[?1003l\\033[?1006l\\033[?1004l\\033[?2004l\\033[?1049l\\033[?25h"


def window_command(argv: list, peer_name: str, reconnect: bool = False, retry_s: int = 5) -> str:
    """Shell command for a local tmux window running `argv` (an ssh to the peer).

    If ssh fails (peer asleep, offline, MixHub missing there) the window stays open with the reason
    instead of vanishing, and closes on Enter. reconnect=True (only for a command that is safe to repeat,
    like attaching) retries a dropped connection (ssh exit 255) every `retry_s` seconds until Enter is pressed.
    """
    run = shlex.join(argv)
    failed = "printf '%s\\n%%s (ssh exit %%s). Press Enter to close.\\n' %s \"$rc\"; stty -echo 2>/dev/null; read _" % (
        _TERM_RESET, shlex.quote("Could not open this on %s" % peer_name))
    if not reconnect:
        return "%s; rc=$?; if [ $rc -ne 0 ]; then %s; fi" % (run, failed)
    lost = "printf '%s\\n%%s. Reconnecting; Enter closes this window.\\n' %s" % (
        _TERM_RESET, shlex.quote("Lost the connection to %s" % peer_name))
    # `sleep 1`: a shell whose `read` has no -t must not spin
    return ("while :; do %s; rc=$?; [ $rc -eq 255 ] || break; %s; stty -echo 2>/dev/null; "
            "if read -t %d _ 2>/dev/null; then rc=0; break; fi; sleep 1; stty echo 2>/dev/null; done; "
            "if [ $rc -ne 0 ]; then %s; fi") % (run, lost, retry_s, failed)


def remote(cmd: str) -> str:
    """Wrap a MixHub command for the peer's login shell (whatever it is: zsh, bash; non-interactive ssh has no Homebrew/~/.local/bin on PATH)."""
    return '"$SHELL" -lc %s' % shlex.quote(cmd)
