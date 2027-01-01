"""Writing to a session from the page: a message, one key, and the terminal screen that shows what they did.

Off unless Preferences has `"web_control": true`. A message only goes into an empty input box: never into a permission or
question menu, where it would become the answer, and never behind text typed at the terminal. A key names the menu the
page was showing, so a tap meant for one question can't answer the next.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

from mixhub.probe.capture import _captured_pane_result
from mixhub.probe.classify import classify_pane_text
from mixhub.tui.drafts import unsent_text

KEYS = {"esc": "Escape", "enter": "Enter", "up": "Up", "down": "Down", "left": "Left", "right": "Right", "tab": "Tab",
        "shift-tab": "BTab", "space": "Space", "backspace": "BSpace", "clear": "C-u", **{d: d for d in "123456789"}}
TAKES_TEXT_WHILE_WORKING = ("claude", "codex")  # they queue it; others wait
START_SECONDS = 45
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # keeps \t and \n; an ESC could end the bracketed paste


class Refused(Exception):
    """Nothing was typed. `code` is the page's `web.refused.<code>` text."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code


def tmux(*args) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    return subprocess.run(["tmux", "-L", "hubpool", *args], capture_output=True, text=True, timeout=5, env=env)


def open_window(sid: str) -> dict:
    """`mixhub open`: finds or wakes the session's window; refuses one that moved away or runs outside MixHub."""
    from mixhub.core.launch import CLI_MODULE, module_command
    try:
        r = subprocess.run(module_command(CLI_MODULE, "open", sid, "--detached", "--json"), capture_output=True, text=True,
                           timeout=60, env={k: v for k, v in os.environ.items() if k != "TMUX"})
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


class Control:
    def __init__(self, tmux=tmux, open_window=open_window, sleep=time.sleep, clock=time.monotonic):
        self.tmux, self.open_window, self.sleep, self.clock = tmux, open_window, sleep, clock
        self.guard, self.locks, self.done = threading.Lock(), {}, {}  # done: request id -> "pasted" | "sent"

    def lock(self, session: dict) -> threading.Lock:
        """One writer at a time per session: a key must not land between a message and its Enter."""
        with self.guard:
            return self.locks.setdefault(session["id"], threading.Lock())

    def live_pane(self, session: dict) -> str:
        """The pool pane on the terminal of the session's own process; "" when it isn't running in the pool."""
        ttys = {str(p.get("tty") or "").removeprefix("/dev/") for p in session.get("processes") or []} - {""}
        for line in self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_tty}").stdout.splitlines() if ttys else ():
            pane, _, tty = line.partition(" ")
            if tty.removeprefix("/dev/") in ttys:
                return pane
        return ""

    def look(self, pane: str) -> tuple[str, dict]:
        r = self.tmux("capture-pane", "-e", "-p", "-t", pane)
        if r.returncode:
            raise Refused("gone")
        return r.stdout, classify_pane_text(_captured_pane_result(r.stdout)["lines"])

    @staticmethod
    def menu(seen: dict) -> str:
        return (seen.get("fingerprint") or seen["state"]) if seen["state"].startswith("awaiting_") else ""

    def screen(self, session: dict) -> dict:
        pane = self.live_pane(session)
        if not pane:
            return {"live": False}
        text, seen = self.look(pane)
        return {"live": True, "text": text, "menu": self.menu(seen),
                "choices": [{"key": c["key"], "label": c["label"]} for c in seen.get("choices") or () if c.get("key") in KEYS]}

    def press(self, session: dict, key, menu) -> dict:
        if key not in KEYS:
            raise ValueError("Unknown key")
        with self.lock(session):
            pane = self.live_pane(session)
            if not pane:
                raise Refused("asleep")
            if self.menu(self.look(pane)[1]) != menu:
                raise Refused("changed")
            if self.tmux("send-keys", "-t", pane, KEYS[key]).returncode:
                raise Refused("gone")
        return {"ok": True}

    def send(self, session: dict, text, request_id="") -> dict:
        """Type `text` and press Enter, waking the session first. `request_id` makes a retry over a bad line harmless."""
        if not isinstance(text, str) or not isinstance(request_id, str):
            raise ValueError("text and id must be strings")
        text = CONTROL_CHARS.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).strip()
        if not text:
            raise ValueError("Empty message")
        with self.lock(session):
            done = self.done.get(request_id) if request_id else None
            if done == "pasted":  # it stands in the box since the last try: only its Enter is missing
                self._enter(self.live_pane(session), request_id)
            elif not done:
                self._type(self._ready_pane(session), text, request_id)
        return {"ok": True}

    def _ready_pane(self, session: dict) -> str:
        pane, waking = self.live_pane(session), False
        if not pane:
            res = self.open_window(session["id"])
            if not res.get("ok"):
                error = str(res.get("error") or "")
                raise Refused(error if error in ("moved", "external") else "no_window", error)
            waking = res.get("state") == "resumed"
            panes = self.tmux("list-panes", "-t", f"pool:{res['window']}", "-F", "#{pane_height} #{pane_id}").stdout.split("\n")
            pane = next((p.split()[1] for p in reversed(panes) if p.strip() and int(p.split()[0]) > 2), "")
            if not pane:
                raise Refused("gone")
        deadline, calm = self.clock() + START_SECONDS, 0
        while True:
            raw, seen = self.look(pane)
            if self.menu(seen):
                raise Refused("menu")
            box = unsent_text(raw, str(session.get("lastPrompt") or ""))
            if box:
                raise Refused("draft")
            calm = calm + 1 if box == "" else 0
            if calm >= (3 if waking else 1):  # a starting agent draws its box before it reads it
                break
            if not waking or self.clock() > deadline:
                raise Refused("no_box")
            self.sleep(0.5)
        if seen["state"] == "working" and session["tool"] not in TAKES_TEXT_WHILE_WORKING:
            raise Refused("working")
        return pane

    def _type(self, pane, text, request_id):
        # As a bracketed paste, so a newline doesn't submit. Not through a tmux buffer: that would be copied to the clipboard.
        if self.tmux("send-keys", "-t", pane, "-l", "--", f"\x1b[200~{text}\x1b[201~").returncode:
            raise Refused("gone")
        self._mark(request_id, "pasted")  # from here on a retry would type it twice
        self.sleep(0.4)
        self._enter(pane, request_id)

    def _enter(self, pane, request_id):
        """Enter for a message already in the box, unless a menu came up meanwhile: there it would be an answer."""
        try:
            entered = pane and not self.menu(self.look(pane)[1]) and not self.tmux("send-keys", "-t", pane, "Enter").returncode
        except Refused:
            entered = False
        if not entered:
            raise Refused("not_entered")
        self._mark(request_id, "sent")

    def _mark(self, request_id, state):
        if not request_id:
            return
        with self.guard:
            self.done[request_id] = state
            while len(self.done) > 200:
                self.done.pop(next(iter(self.done)))
