"""A window's name can outlive the session it was given to (`/clear`, an OpenCode tab): what closes a window, or puts
text into it, goes by who runs on its terminal."""
import os
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from mixhub.hub import cli_restart, lifecycle
from mixhub.tmux import headers, onexit, pool
from mixhub.tui.drafts import load_unsent_drafts, save_unsent_draft

A, B = "aaaaaaaa-1111-4222-8333-444444444444", "bbbbbbbb-1111-4222-8333-444444444444"
WA, WB = f"w-claude-{A[:12]}", f"w-claude-{B[:12]}"


class Tmux:
    """Windows `[id, name, tty, screen, start command]`; answers any `-F` format."""
    def __init__(self, *windows, fail=()):
        self.windows, self.calls, self.fail = [list(w) for w in windows], [], fail

    def __call__(self, argv, **kw):
        args = list(argv)
        if args[0] != "tmux":
            return subprocess.CompletedProcess(args, 1, "", "")
        args = args[3:]
        self.calls.append(args)
        out = ""
        if args[0] in self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "can't")
        target = args[args.index("-t") + 1] if "-t" in args else ""
        if args[0] in ("list-windows", "list-panes"):
            rows = self.windows
            if args[0] == "list-panes" and ":" in target:
                rows = [w for w in rows if target.split(":", 1)[1] in (w[0], w[1])]
            for wid, name, tty, _, start in rows:
                row = args[args.index("-F") + 1]
                for k, v in {"session_name": "pool", "window_id": wid, "window_name": name, "pane_tty": f"/dev/{tty}", "pane_id": "%" + wid[1:],
                             "pane_dead": "0", "pane_start_command": start, "window_active": "0", "pane_height": "40"}.items():
                    row = row.replace("#{%s}" % k, v)
                out += row + "\n"
        elif args[0] == "capture-pane":
            out = next((w[3] for w in self.windows if "%" + w[0][1:] == target), "")
        elif args[0] == "new-window" and "-P" in args:
            out = "@9\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    def of(self, name):
        return [c for c in self.calls if c[0] == name]


RULE = "─" * 40
BOX = f"old\n{RULE}\n❯ %s\n{RULE}\n"
CLI = "sh -c 'claude; python -m mixhub.tui --on-exit claude x'"


def typed(monkeypatch, *windows):
    monkeypatch.setattr(cli_restart.subprocess, "run", Tmux(*windows))
    hub = lifecycle.LifecycleMixin.__new__(type("H", (lifecycle.LifecycleMixin,), {}))
    hub._fresh_proc_table = lambda: {1: {}}
    hub.sleep_blockers = lambda *a, **k: []
    s = {"id": A, "tool": "claude", "processes": [{"pid": 5, "tty": "ttys005", "resident": True}]}
    return hub.hibernate_refusal(s, s["processes"])


def test_sleep_is_refused_while_the_prompt_cannot_be_read(monkeypatch):
    assert typed(monkeypatch, ["@1", WA, "ttys005", BOX % "", CLI]) is None
    assert typed(monkeypatch, ["@1", WA, "ttys005", BOX % "half", CLI]) == "unsent text in its prompt"
    assert typed(monkeypatch, ["@1", WA, "ttys005", "a full-screen viewer", CLI]) == "its prompt can't be read"
    assert typed(monkeypatch, ["@1", "other", "ttys006", BOX % "", CLI]) == "its prompt can't be read"


def test_the_prompt_is_found_by_terminal_whatever_the_window_is_called(monkeypatch):
    assert typed(monkeypatch, ["@1", "w-claude-other", "ttys005", BOX % "half", "zsh"]) == "unsent text in its prompt"


def closer(monkeypatch, tmux, running):
    monkeypatch.setattr(lifecycle.subprocess, "run", tmux)
    hub = lifecycle.LifecycleMixin.__new__(type("H", (lifecycle.LifecycleMixin,), {"processes": lambda self: running}))
    hub.home, hub.scanned = "/tmp", 0
    hub.get = lambda *a, **k: {"id": A, "tool": "claude", "cwd": "/tmp", "processes": []}
    hub.save = lambda *a: None
    hub._remove_from_working_set = lambda *a: None
    return hub


def test_closing_the_session_before_a_clear_leaves_the_new_one_running(monkeypatch):
    tmux = Tmux(["@1", WA, "ttys005", "", CLI])
    closer(monkeypatch, tmux, [{"pid": 5, "tty": "ttys005", "tool": "claude"}]).close_session("claude", A)
    assert tmux.of("kill-window") == []
    tmux = Tmux(["@1", WA, "ttys005", "", CLI])
    closer(monkeypatch, tmux, []).close_session("claude", A)
    assert [c[-1] for c in tmux.of("kill-window")] == ["pool:@1"]


def test_an_exit_closes_the_window_it_happened_in(monkeypatch, tmp_path):
    # started as A, renamed to B by an OpenCode tab; A was then opened again in a window of its own
    tmux = Tmux(["@1", WB, "ttys005", "", CLI], ["@2", WA, "ttys006", "", CLI])
    monkeypatch.setattr(onexit.subprocess, "run", tmux)
    monkeypatch.setenv("TMUX_PANE", "%1")
    onexit.handle_cli_on_exit("claude", A, WA, 0, str(tmp_path / "ws.json"))
    assert [c[-1] for c in tmux.of("kill-window")] == ["pool:@1"]


def test_a_window_without_a_header_keeps_its_agent_when_the_header_changes(monkeypatch):
    tmux = Tmux(["@1", WA, "ttys005", "", CLI])
    monkeypatch.setattr(headers.subprocess, "run", tmux)
    headers.set_window_header(WA, "claude", A)
    assert tmux.of("respawn-pane") == []
    tmux = Tmux(["@1", WA, "ttys005", "", "python -m mixhub.tui --header claude old"])
    monkeypatch.setattr(headers.subprocess, "run", tmux)
    headers.set_window_header(WA, "claude", A)
    assert [c[:4] for c in tmux.of("respawn-pane")] == [["respawn-pane", "-k", "-t", "%1"]]


@pytest.fixture
def activate(monkeypatch, tmp_path):
    def run(tmux, **kw):
        monkeypatch.setattr(pool.subprocess, "run", tmux)
        monkeypatch.setattr(pool._headers, "ensure_hubpool_window_header", lambda *a, **k: None)
        monkeypatch.setattr(pool, "find_hubpool_window_for_session", lambda *a, **k: None)
        return pool.activate_session_in_hubpool({"id": A, "tool": "claude", "cwd": "/tmp"}, "hub", focus_outer=False, **kw)
    return run


def test_a_session_that_did_not_open_keeps_its_draft_and_says_so(activate):
    save_unsent_draft(A, "half a thought")
    assert activate(Tmux(["@1", "reader", "ttys001", "", ""], fail=("new-window",))) is False
    assert load_unsent_drafts() == {A: "half a thought"}
    assert activate(Tmux(["@1", "reader", "ttys001", "", ""], fail=("send-keys",)))
    assert load_unsent_drafts() == {A: "half a thought"}
    assert activate(Tmux(["@1", "reader", "ttys001", "", ""]))
    assert load_unsent_drafts() == {}


def test_opening_a_session_in_one_view_leaves_the_others_where_they_are(activate):
    tmux = Tmux(["@1", "reader", "ttys001", "", ""])
    with mock.patch.dict(os.environ, {"HUB_POOL_SESSION": "pool"}):
        assert activate(tmux)
    assert "-d" in tmux.of("new-window")[0]
    assert ["select-window", "-t", "pool:@9"] in tmux.calls


def test_new_sessions_started_in_the_same_second_have_their_own_ids():
    from mixhub.tmux.commands import new_session_id
    from mixhub.tmux.new_sessions import _NEW_WIN_RE
    ids = {new_session_id() for _ in range(200)}
    assert len(ids) == 200 and all(_NEW_WIN_RE.match(f"w-claude-{i}") and len(i) <= 12 for i in ids)


def test_no_test_socket_is_left_in_the_code():
    from pathlib import Path
    import mixhub
    import re
    used = {m for p in Path(mixhub.__file__).parent.rglob("*.py") for m in re.findall(r'"-L", "(\w+)"', p.read_text(encoding="utf-8"))}
    assert used <= {"hubpool", "mixhub", "hub"}, used


def test_a_failed_send_from_the_sidebar_keeps_the_text():
    from mixhub.tui.hubtui.relay import RelayMixin
    save_unsent_draft(A, "please check")
    app = SimpleNamespace(hub=SimpleNamespace(action=lambda *a: {"ok": False, "message": "no window"}), unsent_drafts_path=None,
                          refresh_data=lambda **k: None, _dirty=False, status_msg="", loaded_key=None, msg_scroll=0)
    RelayMixin._deliver_message(app, {"id": A, "tool": "claude"}, "please check")
    assert load_unsent_drafts() == {A: "please check"} and "no window" in app.status_msg
