#!/usr/bin/env python3
"""`mixhub.tui.hubtui.peers_view`: Peer machines in the sidebar (rows from the cache, open / new over ssh in a local window).

Nothing here runs unless Preferences list `"peers"`. The UI only ever reads `peers.read_cached` (never ssh, never
blocking); `PeerPoller` runs on its own thread in the sidebar process. A peer session is a normal-looking row dict whose
`id` is `peer:<name>:<tool>:<id>` (so it can never collide with a local session in selection / seen / draft state) and
whose `_peer` dict holds the real tool / id / ssh alias.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time

from mixhub.core.session_rows import section_index
from mixhub.core.textwidth import disp_width
from mixhub.move import peers as _peers
from mixhub.tmux.commands import hubpool_win_name, new_session_id
from mixhub.tui.core.style import P_META, P_UNSEL, P_USER_BOX

PEER_ID_PREFIX = "peer:"
RECENT_NON_LIVE = 5
PEER_VIEW_RECHECK_S = 0.3
_NEW_TOOLS = ("claude", "codex", "agy")


def _win_safe(text: str) -> str:
    """tmux target syntax treats `:` `.` and spaces specially."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(text)).strip("-") or "x"


def peer_window_name(peer_name: str, tool: str, sid: str) -> str:
    return f"r-{_win_safe(peer_name)}-{_win_safe(tool)}-{_win_safe(sid)[:12]}"


def _age_label(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 90:
        return f"{max(1, s)}s"
    if s < 5400:
        return f"{round(s / 60)}m"
    if s < 36 * 3600:
        return f"{round(s / 3600)}h"
    return f"{round(s / 86400)}d"


def one_row_per_session(local: list, peer: list) -> list:
    """Both lists as one. A session whose files were copied to the other machine is in both: keep the running one,
    else the pinned one, else the one here. Claude sessions are left alone: a move locks the copy it leaves behind, and
    one running on both machines must be seen."""
    rank = lambda s: (bool(s.get("isLive")), bool(s.get("pinned")))
    here = {(s.get("tool"), s.get("id")): s for s in local if s.get("tool") != "claude"}
    drop = set()
    for p in peer:
        mine = here.get((p["_peer"]["tool"], p["_peer"]["id"]))
        if mine is not None:
            drop.add(id(mine if rank(p) > rank(mine) else p))
    return [s for s in [*local, *peer] if id(s) not in drop]


def _peer_session(peer: dict, raw: dict, cached: dict) -> dict:
    tool = str(raw.get("tool") or "claude")
    rid = str(raw.get("id") or "")
    cwd = str(raw.get("cwd") or "")
    home = os.path.expanduser("~")
    # what unread and the completion bell read; an older peer sends none, and nothing is made up for it
    attn = {k: raw[k] for k in ("attentionAt", "lastUserAt", "hasAssistantReply", "tailStatus") if raw.get(k) is not None}
    # RSS of the session's recognised processes on the peer (only when it sent one); shown for the selected row
    rss = raw.get("rssMiB")
    if isinstance(rss, (int, float)) and not isinstance(rss, bool) and rss > 0:
        attn["rss_mb"] = float(rss)
    return {
        **attn,
        "tool": tool,
        "id": f"{PEER_ID_PREFIX}{peer['name']}:{tool}:{rid}",
        "title": str(raw.get("title") or rid[:12]),
        "cwd": cwd,
        "shortCwd": cwd.replace(home, "~", 1) if cwd else "~",
        "path": "",
        "isLive": bool(raw.get("isLive")),
        "agentState": raw.get("agentState") or ("working" if raw.get("isLive") else "dormant"),
        "updatedAt": float(raw.get("updatedAt") or 0.0),
        "pinned": bool(raw.get("pinned")),
        "inWorkingSet": bool(raw.get("inWorkingSet")),
        "activeSubagents": int(raw.get("activeSubagents") or 0),
        "processes": [],
        "_peer": {
            "name": peer["name"], "ssh": peer["ssh"], "tool": tool, "id": rid,
            "host": cached.get("host") or peer["name"], "stale": bool(cached.get("stale")),
            "inMixHubWindow": bool(raw.get("inMixHubWindow")), "movedAway": bool(raw.get("movedAway")),
        },
    }


def pick_peer_sessions(sessions: list) -> list:
    """Live + pinned always, then the `RECENT_NON_LIVE` most recent others; pinned first, then live, then recent."""
    keep = [s for s in sessions if s.get("pinned") or s.get("isLive") or s.get("agentState") in ("working", "wait_input")]
    rest = sorted((s for s in sessions if s not in keep), key=lambda s: -float(s.get("updatedAt") or 0.0))
    keep.sort(key=lambda s: (not s.get("pinned"), -float(s.get("updatedAt") or 0.0)))
    return keep + rest[:RECENT_NON_LIVE]


class PeerViewMixin:
    """Peer rows in the sidebar plus opening / starting sessions on a peer through a local `r-…` window."""

    # ---- configuration / cache (no blocking I/O) -------------------------------------------------------------
    def _peer_cfg(self) -> list:
        cfg = getattr(self, "_peers_cfg", None)
        if cfg is None:
            cfg = []
            try:
                from mixhub.core.prefs import load_preferences
                path = os.path.join(self.state_root, "Preferences") if getattr(self, "_isolated_state", False) else None
                cfg = _peers.load_peers(load_preferences(path))
            except Exception:  # noqa: BLE001
                cfg = []
            self._peers_cfg = cfg
        return cfg

    def _ensure_peer_poller(self) -> None:
        if getattr(self, "_peer_poller", None) is not None or not self.sidebar_only:
            return
        if getattr(self, "_isolated_state", False):  # tests inject `_peer_poller`; never spawn ssh from an isolated run
            return
        try:
            self._peer_poller = _peers.PeerPoller(peers=self._peer_cfg()).start()
        except Exception:  # noqa: BLE001
            self._peer_poller = None

    def _peer_poke(self) -> None:
        p = getattr(self, "_peer_poller", None)
        if p is not None:
            try:
                p.poke()
            except Exception:  # noqa: BLE001
                pass

    def _peer_session_rows(self) -> list:
        """Fresh peer rows from the cache. Called from `refresh_data`."""
        cfg = self._peer_cfg()
        if not cfg:
            return []
        self._ensure_peer_poller()
        cache_dir = getattr(self, "_peer_cache_dir", None)
        out, snaps = [], {}
        for p in cfg:
            cached = _peers.read_cached(p["name"], cache_dir=cache_dir)
            snaps[p["name"]] = cached
            rows = [_peer_session(p, raw, cached) for raw in cached.get("sessions") or [] if isinstance(raw, dict) and raw.get("id")]
            out.extend(pick_peer_sessions(rows))
        self._peer_cached = snaps  # the footer's machine row reads this (never the disk)
        return out

    # ---- new-session target (`[ Remote ✓ ]  [ Local ]` row on the card) -----------------------------------------------
    def _default_peer_name(self) -> str:
        """`"default_peer"` from Preferences if it names a configured peer, else `""` (= Local). Read once."""
        cached = getattr(self, "_default_peer_cfg", None)
        if cached is None:
            cached = ""
            try:
                from mixhub.core.prefs import load_preferences
                path = os.path.join(self.state_root, "Preferences") if getattr(self, "_isolated_state", False) else None
                cached = str((load_preferences(path) or {}).get("default_peer") or "")
            except Exception:  # noqa: BLE001
                cached = ""
            self._default_peer_cfg = cached
        return cached if any(p["name"] == cached for p in self._peer_cfg()) else ""

    def new_target(self) -> str:
        """Machine the next new session starts on: a peer name, or `""` for this one. Chosen on the card for one
        launch; untouched = the default peer. No peers configured = always local."""
        cfg = self._peer_cfg()
        if not cfg:
            return ""
        chosen = getattr(self, "_new_target", None)
        if chosen is not None:
            return chosen if chosen == "" or any(p["name"] == chosen for p in cfg) else ""
        return self._default_peer_name()

    def set_new_target(self, name: str | None) -> None:
        self._new_target = name
        self._dirty = True

    def cycle_new_target(self) -> None:
        names = [p["name"] for p in self._peer_cfg()] + [""]
        cur = self.new_target()
        self.set_new_target(names[(names.index(cur) + 1) % len(names)] if cur in names else "")

    def new_target_chips(self, width: int) -> list:
        """`[(target, text, x0, x1)]`, x relative to the start of the card's label area; peers first, then Local."""
        names = [p["name"] for p in self._peer_cfg()] + [""]
        cur = self.new_target()
        for boxed in (True, False):
            out, x = [], 0
            for n in names:
                txt = (n or "Local") + (" ✓" if n == cur else "")
                txt = f"[ {txt} ]" if boxed else txt
                out.append((n, txt, x, x + disp_width(txt)))
                x += disp_width(txt) + (2 if boxed else 3)
            if out[-1][3] <= width or not boxed:
                return out
        return out

    def new_card_w(self) -> int:
        """The New-session card is a little wider when it carries the target row (unchanged without peers)."""
        return self.POPOVER_W + (4 if self._peer_cfg() else 0)

    def new_target_row_text(self) -> str:
        return "  ".join(c[1] for c in self.new_target_chips(10 ** 6))

    def _peer_offline(self, name: str) -> bool:
        return bool(_peers.read_cached(name, cache_dir=getattr(self, "_peer_cache_dir", None)).get("stale"))

    def route_new_to_target(self, tool: str) -> bool:
        """True when this launch belongs to a peer (started, or refused with a status line); False = start it here."""
        name = self.new_target()
        if not name:
            return False
        self._new_target = None
        if self._peer_offline(name):
            self._new_target = name  # keep the choice: the user may just retry once it is back
            self.status_msg = f"{name} is offline; pick Local to start here"
            self._dirty = True
            return True
        if tool not in _NEW_TOOLS:
            self.status_msg = f"{tool} can only start on this machine; pick Local"
            self._dirty = True
            return True
        self._launch_peer_new(f"peer-new:{name}:{tool}")
        return True

    # ---- new-session menu --------------------------------------------------------------------------------------
    def launchable_items(self) -> list:
        """`new_session_items()` for this machine; for a peer, every agent `mixhub new` can start (what is installed
        here says nothing about the peer; a missing CLI fails visibly in the window)."""
        if self.new_target():
            return [r for r in self.NEW_SESSION_ITEMS if r[0] in _NEW_TOOLS]
        return list(self.new_session_items())

    def menu_session_items(self) -> list:
        """`New Session` card rows: the target chips (only with peers), the agents, then `in <folder> ▾`.
        While the folder list is open the card shows the recent folders instead."""
        if getattr(self, "_folder_menu", False):
            return [(f"folder:{i}", self._short_folder(f), P_UNSEL, P_USER_BOX) for i, f in enumerate(self.recent_folders())]
        items = list(self.launchable_items())
        if self._peer_cfg():
            items.insert(0, ("target", self.new_target_row_text(), P_UNSEL, P_USER_BOX))
        items.append(("folder", self.new_folder_label(), P_META, P_USER_BOX))
        return items

    def new_folder_label(self) -> str:
        return f"in {self._short_folder(self._new_session_folder())} ▾"

    def _launch_peer_new(self, key: str) -> None:
        self._new_session_menu = False
        _, name, tool = (key.split(":", 2) + ["", ""])[:3]
        peer = next((p for p in self._peer_cfg() if p["name"] == name), None)
        if peer is None or tool not in _NEW_TOOLS:
            self._dirty = True
            return
        wname = f"r-{_win_safe(name)}-{new_session_id()}"
        # The folder the card shows (`in … ▾`), chosen or default. `~/rel` so the peer expands its own home; a folder
        # it lacks makes `mixhub new` fail in the window, visibly.
        folder = getattr(self, "_new_folder", None) or self._new_session_folder()
        self._new_folder = None
        cwd = shlex.quote(self._short_folder(folder))
        cmd = _peers.remote(f"mixhub new {shlex.quote(tool)} --cwd {cwd} --attach")
        self._open_peer_window(wname, _peers.ssh_argv(peer, cmd, tty=True), f"new {tool} on {name}", name)

    # ---- open an existing peer session -----------------------------------------------------------------------
    def open_peer_session(self, s: dict) -> bool:
        """Create (or focus) the local `r-<peer>-<tool>-<id12>` window running `ssh -t <peer> mixhub attach <id>`."""
        meta = (s or {}).get("_peer")
        if not meta:
            return False
        if s.get("isLive") and not meta.get("inMixHubWindow"):
            # Running in a plain terminal over there: `mixhub attach` would refuse, and attaching must never take it over.
            self.status_msg = f"Running in a terminal on {meta['name']}: not attachable from here"
            self._dirty = True
            return False
        peer = {"name": meta["name"], "ssh": meta["ssh"]}
        wname = peer_window_name(meta["name"], meta["tool"], meta["id"])
        argv = _peers.ssh_argv(peer, _peers.remote(f"mixhub attach {shlex.quote(meta['id'])}"), tty=True)
        return self._open_peer_window(wname, argv, f"{meta['name']}: {s.get('title', '')}", meta["name"], reconnect=True)

    def _open_peer_window(self, wname: str, argv: list, what: str, peer_name: str = "the other machine",
                          reconnect: bool = False) -> bool:
        gw = self.tmux
        pool = os.environ.get("HUB_POOL_SESSION") or "pool"
        if not gw.is_io_allowed():
            self.status_msg = "Open on peer needs the MixHub workspace (tmux)"
            self._dirty = True
            return False
        try:
            if not gw.has_session(pool, server="pool"):
                self.status_msg = "MixHub workspace is not running"
                self._dirty = True
                return False
            if wname not in gw.list_windows(pool, server="pool"):
                gw.run(["new-window", "-t", f"{pool}:", "-n", wname, _peers.window_command(argv, peer_name, reconnect)], server="pool",
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=False)
            gw.run(["select-window", "-t", f"{pool}:{wname}"], server="pool",
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=False)
        except OSError:
            self.status_msg = "Could not open the peer window"
            self._dirty = True
            return False
        self._active_hubpool_win = wname
        if not gw.is_fake:
            try:
                from mixhub.tmux import outer as _outer
                from mixhub.tmux.outer import current_outer_session_name
                _outer.focus_outer_right_pane(current_outer_session_name())
            except Exception:  # noqa: BLE001
                pass
        self.status_msg = f"↗ {what}"
        self._peer_poke()
        self._dirty = True
        return True

    # ---- moving a session between machines (a small CLI in a pool window) ---------------------------------------
    def _refresh_moved(self) -> None:
        """One listdir of `<state>/data/moved` per refresh (never per draw); empty unless peers are configured."""
        moved: dict = {}
        kinds: dict = {}
        since: dict = {}
        if self._peer_cfg():
            d = os.path.join(self.state_root, "data", "moved")
            try:
                names = os.listdir(d)
            except OSError:
                names = []
            for n in names:
                if not n.endswith(".json"):
                    continue
                try:
                    import json
                    with open(os.path.join(d, n), encoding="utf-8") as f:
                        rec = json.load(f)
                    if isinstance(rec, dict) and rec.get("to"):
                        moved[n[:-5]] = self._peer_name_for(rec)
                        role = str(rec.get("role") or "source")
                        kinds[n[:-5]] = ("moving" if role == "source" and rec.get("state") == "moving"
                                         else "incoming" if role == "incoming" else "")
                        since[n[:-5]] = float(rec.get("at") or 0.0)
                except (OSError, ValueError, TypeError):
                    pass
        running = {}
        if any(kinds.values()):
            from mixhub.move.session_move import progress_of
            running = {i: p for i, k in kinds.items() if k for p in [progress_of(i, self.state_root)] if p}
        if (moved, kinds, running) != (getattr(self, "_moved_map", None), getattr(self, "_moved_kind", None),
                                       getattr(self, "_move_running", None)):
            self._dirty = True
        if since != getattr(self, "_moved_since", since):  # a move started or ended: the peer's list is out of date
            self._peer_poke()
        self._moved_map, self._moved_kind, self._move_running, self._moved_since = moved, kinds, running, since

    def _keep_moving_rows_in_place(self, fresh: list) -> None:
        """A session on its way to a peer runs nowhere for a moment. Its row stays in Active while the move works on it,
        then until the peer has sent a list made after the move ended (from then on the peer's row says how it is)."""
        since = getattr(self, "_moved_since", None)
        if not since:
            return
        was_active = {s.get("id") for s in self.sessions if not s.get("_peer") and section_index(s) == 1}
        for s in fresh:
            sid = s.get("id")
            if sid in since and sid in was_active and not s.get("_peer"):
                listed = (getattr(self, "_peer_cached", None) or {}).get(self._moved_map[sid]) or {}
                if sid in self._move_running or since[sid] > float(listed.get("lastGoodAt") or 0.0):
                    s["inWorkingSet"] = True

    def _row_shown_for(self, sid: str) -> str:
        """The id of the row that stands for `sid` in the list: after a move it is the session's other copy."""
        real = lambda i: i.split(":", 3)[-1] if i.startswith(PEER_ID_PREFIX) else i
        same = [s for s in self.sessions if real(str(s.get("id") or "")) == real(sid)]
        if not any(s["id"] != sid for s in same):
            return sid
        shown = [s["id"] for _, s in self._sidebar_pairs() if any(s is x for x in same)]
        return sid if sid in shown or not shown else shown[0]

    def _peer_name_for(self, rec: dict) -> str:
        """The Preferences name of the machine a marker points to. A move started on the other machine records this
        Mac's host name there and that machine's host name here (`toHost`), so match it against each peer's cached
        `mixhub ls` host names when `to` is not a configured peer name."""
        cfg = self._peer_cfg()
        to = str(rec.get("to"))
        if any(p["name"] == to for p in cfg):
            return to
        wanted = {str(x).lower() for x in (rec.get("toHost"), to) if x}
        for p in cfg:
            cached = _peers.read_cached(p["name"], cache_dir=getattr(self, "_peer_cache_dir", None))
            if {str(cached.get(k) or "").lower() for k in ("hostname", "host")} & wanted:
                return p["name"]
        return to

    def moved_peer_of(self, s: dict | None) -> str | None:
        """Peer name this local session was moved to (marker present), else None."""
        if not s or s.get("_peer"):
            return None
        return (getattr(self, "_moved_map", None) or {}).get(str(s.get("id") or ""))

    def move_pill_specs(self, s: dict | None, pmode: str) -> list:
        """Extra bottom-bar pills for the move feature: [(label, action_key, enabled)]. Empty with no peers."""
        cfg = self._peer_cfg()
        if not s or not cfg:
            return []
        meta = s.get("_peer")
        if meta:
            return [("Bring here", "peer_bring", True)] if meta.get("tool") == "claude" else []
        if s.get("tool") != "claude" or str(s.get("id", "")).startswith("new-") or s.get("synthetic"):
            return []
        moved = self.moved_peer_of(s)
        kind = (getattr(self, "_moved_kind", None) or {}).get(str(s.get("id") or ""), "") if moved else ""
        going = (getattr(self, "_move_running", None) or {}).get(str(s.get("id") or "")) if kind else None
        if going:  # a move is working on it right now: nothing to click, least of all Resume
            pct = f" · {going['percent']}%" if going.get("percent") is not None else ""
            return [((f"Moving to {moved}…" if kind == "moving" else f"Arriving from {moved}…") + pct, "noop", False)]
        if kind == "moving":  # interrupted move out of here: re-running it is the only way to finish
            return [(f"Finish move to {moved}", "move_to:" + moved, True)]
        if kind == "incoming":  # a copy arrived and waits for the hand-over: nothing to click yet
            return [(f"Arriving from {moved}…", "noop", False)]
        if moved:
            return [(f"Open on {moved}", "moved_open", True), ("Bring back here", "moved_back", True)]
        if pmode != "B":  # running outside MixHub: the move would refuse
            return []
        return [(f"Move to {p['name']}", f"move_to:{p['name']}", True) for p in cfg]

    def header_move_specs(self, s: dict | None) -> list:
        """`[(label, action_key)]` for the `--header` row of a session running here: clicking a running session goes
        straight to its window, so the preview's `Move to <Peer>` pill is never seen for it. Empty with no peers."""
        if not s or s.get("_peer") or self.moved_peer_of(s):
            return []
        return [(lbl, act) for lbl, act, en in self.move_pill_specs(s, "B") if en and act.startswith("move_to:")]

    def own_machine_name(self) -> str:
        """This machine by name, as the other one would call it: `host_label` from Preferences, else the host name."""
        name = getattr(self, "_own_machine", None)
        if name is None:
            from mixhub.core.prefs import load_preferences
            from mixhub.hub.util import clean_hostname
            path = os.path.join(self.state_root, "Preferences") if getattr(self, "_isolated_state", False) else None
            try:
                name = str((load_preferences(path) or {}).get("host_label") or "").strip()
            except Exception:  # noqa: BLE001
                name = ""
            if not name:
                name = clean_hostname()
                name = name.capitalize() if name.islower() else name
            self._own_machine = name
        return name

    def _check_seen_from_peer(self) -> None:
        """`--header`, each time it wakes: is the other machine the one looking at this window? None (no arrow) from the
        moment it opens this window until tmux has it on screen. No tmux call while nothing is attached from there."""
        if not self._peer_cfg() or getattr(self, "_isolated_state", False):
            return
        from mixhub.move.remote_cmds import PEER_VIEW_STARTING_S, peer_view, seen_from_peer
        now = time.monotonic()
        seen = was = getattr(self, "_seen_from_peer", False)
        view = peer_view()
        starting = bool(view and view[0] == hubpool_win_name(self.current_session() or {"tool": ""})
                        and time.time() - view[1] < PEER_VIEW_STARTING_S)
        if view != getattr(self, "_peer_view", None):
            self._peer_view = view
            if starting:
                seen, self._seen_from_peer_at = None, now
        if now - getattr(self, "_seen_from_peer_at", -99.0) >= (3.0 if seen is not None else PEER_VIEW_RECHECK_S):
            self._seen_from_peer_at = now
            seen = seen_from_peer(os.environ.get("TMUX_PANE") or "")
            if seen is None and not (was is None and starting):
                seen = False
        if seen != was:
            self._seen_from_peer = seen
            self._dirty = True

    def header_machine_items(self, s: dict | None, x: int, x_max: int) -> list:
        """`[(x, text, action)]` from column `x`: where this session runs (part of the dim meta line) and a click to move
        it. The machine you sit at is always on the left, and only the arrow turns: ` · Work ⇢ Remote` for a session
        here, ` · Work ⇠ Remote` for one on Remote (its header is drawn over there and seen here). With more machines:
        ` · Work ⇢ A  ⇢ B`. The bright name (`at`) is where the session runs; the click target stays dim until hovered,
        or it reads as if the session were already there. Empty when it can't move, won't fit, or who
        is looking is not known yet."""
        moves = [(a.split(":", 1)[1], a) for _, a in self.header_move_specs(s)]
        if not moves:
            return []
        own = self.own_machine_name()
        seen_from_peer = getattr(self, "_seen_from_peer", False)
        if len(moves) == 1 and seen_from_peer is None:
            return []
        if len(moves) == 1 and seen_from_peer:
            parts = [(" · ", "here"), (f"{moves[0][0]} ⇠", moves[0][1]), (" ", "here"), (own, "at")]
        else:
            parts = [(" · ", "here"), (own, "at"), (" ", "here")]
            for k, (name, act) in enumerate(moves):
                parts += ([("  ", "here")] if k else []) + [(f"⇢ {name}", act)]
        out = []
        for txt, act in parts:
            out.append((x, txt, act))
            x += disp_width(txt)
        return out if x <= x_max else []

    def start_move(self, sid: str, peer_name: str, direction: str) -> bool:
        """direction `to`|`from`: a pool window `m-<id12>` running `mixhub move ID --to|--from PEER --ask` here."""
        peer = next((p for p in self._peer_cfg() if p["name"] == peer_name), None)
        if peer is None or direction not in ("to", "from") or not sid:
            if peer is None and peer_name:
                self.status_msg = f"No machine named {peer_name} under \"peers\" in Preferences"
                self._dirty = True
            return False
        exe = shutil.which("mixhub")
        argv = [exe, "move", sid, f"--{direction}", peer_name, "--ask"] if exe else \
            [sys.executable, "-m", "mixhub", "move", sid, f"--{direction}", peer_name, "--ask"]
        return self._open_peer_window(f"m-{_win_safe(sid)[:12]}", argv, f"move {'to' if direction == 'to' else 'from'} {peer_name}", peer_name)

    def run_move_action(self, s: dict, action_key: str) -> bool:
        if action_key == "peer_bring":
            m = s["_peer"]
            return self.start_move(m["id"], m["name"], "from")
        if action_key.startswith("move_to:"):
            return self.start_move(s["id"], action_key.split(":", 1)[1], "to")
        if action_key == "moved_back":
            return self.start_move(s["id"], self.moved_peer_of(s) or "", "from")
        if action_key == "moved_open":
            name = self.moved_peer_of(s)
            row = next((r for r in self.sessions if (r.get("_peer") or {}).get("name") == name
                        and (r.get("_peer") or {}).get("id") == s.get("id")), None)
            if row is None:  # only the most recent ones are listed: open it by id
                peer = next((p for p in self._peer_cfg() if p["name"] == name), None)
                if peer is None:
                    self.status_msg = f"No machine named {name} under \"peers\" in Preferences"
                    self._dirty = True
                    return False
                row = {"title": s.get("title", ""), "_peer": {"name": name, "ssh": peer["ssh"], "tool": "claude",
                                                             "id": s["id"]}}
            return self.open_peer_session(row)
        return False

    # ---- metadata-only preview -------------------------------------------------------------------------------
    def peer_preview_lines(self, s: dict, box_w: int) -> list:
        from mixhub.core.textwidth import disp_trunc
        m = s["_peer"]
        state = s.get("agentState") or "dormant"
        when = ""
        if s.get("updatedAt"):
            when = _age_label(time.time() - float(s["updatedAt"])) + " ago"
        rows = [
            ("heading", disp_trunc(s.get("title") or "", box_w)),
            ("meta", disp_trunc(f"{m['tool']} · {s.get('shortCwd', '')} · {m['id'][:8]}", box_w)),
            ("blank", ""),
            ("meta", disp_trunc(f"on {m['host']} ({m['name']})", box_w)),
            ("meta", disp_trunc(f"state: {state}{' · live' if s.get('isLive') else ''}", box_w)),
            ("meta", disp_trunc(f"cwd: {s.get('cwd') or '~'}", box_w)),
            ("meta", disp_trunc(f"last update: {when or 'unknown'}", box_w)),
        ]
        if m.get("stale"):
            rows.append(("dim", disp_trunc(f"{m['name']} is unreachable: this may be out of date", box_w)))
        rows += [("blank", ""), ("dim", disp_trunc(f"Enter opens it on {m['name']} (the transcript lives there).", box_w))]
        return rows
