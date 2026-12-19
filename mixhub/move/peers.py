"""The other machine(s): read their session list over ssh, cached, never blocking the UI.

Preferences: `"peers": [{"name": "Remote", "ssh": "remote"}]` (ssh host alias; key-based login, no prompts).
A background poller runs `mixhub ls --json` on each peer and writes `<state>/peers/<name>.json`;
the sidebar and the web only ever read that cache (`read_cached`).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
import time
from typing import Optional

FORMAT = 1
POLL_S = 10.0
STALE_S = 45.0
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=1")
REMOTE_LS = "\"$SHELL\" -lc 'mixhub ls --json'"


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
    return {"ok": True, "host": data.get("host"), "hostname": data.get("hostname"), "sessions": data["sessions"], "fetchedAt": t0,
            "latencyMs": int((time.time() - t0) * 1000)}


def write_cache(name: str, result: dict, cache_dir: Optional[str] = None) -> None:
    d = cache_dir or _cache_dir()
    path = os.path.join(d, name + ".json")
    prev = read_cached(name, cache_dir=d)
    if not result.get("ok") and prev.get("sessions"):
        # Keep the last good list visible (marked stale) instead of blanking the section on one failed poll
        keep = {k: prev[k] for k in ("host", "hostname") if prev.get(k) and not result.get(k)}
        result = {**result, **keep, "sessions": prev["sessions"], "lastGoodAt": prev.get("lastGoodAt") or prev.get("fetchedAt")}
    elif result.get("ok"):
        result = {**result, "lastGoodAt": result["fetchedAt"]}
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


def window_command(argv: list, peer_name: str) -> str:
    """Shell command for a local tmux window running `argv` (an ssh to the peer).

    If ssh fails (peer asleep, offline, MixHub missing there) the window stays open with the reason
    instead of vanishing, and closes on Enter.
    """
    msg = "Could not open this on %s" % peer_name
    return "%s; rc=$?; if [ $rc -ne 0 ]; then printf '\\n%%s (ssh exit %%s). Press Enter to close.\\n' %s \"$rc\"; read _; fi" % (
        shlex.join(argv), shlex.quote(msg))


def remote(cmd: str) -> str:
    """Wrap a MixHub command for the peer's login shell (whatever it is: zsh, bash; non-interactive ssh has no Homebrew/~/.local/bin on PATH)."""
    return '"$SHELL" -lc %s' % shlex.quote(cmd)
