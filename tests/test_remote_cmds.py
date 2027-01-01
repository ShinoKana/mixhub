import json
import os
import subprocess
import types

import pytest

from mixhub.move import remote_cmds as R

SID = "11111111-aaaa-bbbb-cccc-222222222222"
WIN = "w-claude-11111111-aaa"


class Hub:
    def __init__(self, sessions):
        self.sessions = sessions

    def discover(self):
        return {s["id"]: s for s in self.sessions}

    def resolve_session_id(self, prefix, tool=""):
        m = [s for s in self.sessions if s["id"].startswith(prefix)]
        if not m:
            raise KeyError("Session not found: " + prefix)
        return dict(m[0])


def sess(sid=SID, tool="claude", **kw):
    return {"id": sid, "tool": tool, "isLive": False, "processes": [], "cwd": "/tmp", **kw}


class Rec:
    """Records every call so tests can prove nothing destructive happened."""
    def __init__(self, windows=()):
        self.windows = list(windows)
        self.calls = []
        self.activated = []
        self.ensured = 0

    def deps(self, sessions, **kw):
        def find(sid):
            for w in self.windows:
                if w.endswith("-" + sid[:12]):
                    return w
            return None

        def activate(s, outer=None, force_takeover=True, app=None, focus_outer=True, select=True):
            self.selected = select
            self.activated.append((s["id"], force_takeover, app, focus_outer))
            self.windows.append("w-%s-%s" % (s["tool"], s["id"][:12]))
            return True

        def run(args, **k):
            self.calls.append(tuple(args))
            out = ""
            if args[0] == "display-message":
                out = "@1\n"
            if args[0] == "new-window":
                out = "@9\n"
            if args[0] == "list-windows":
                out = "reader\n" + "".join(w + "\n" for w in self.windows)
            return subprocess.CompletedProcess(args, 0, out, "")

        return R.Deps(hub=lambda: Hub(sessions), find_window=find, activate=activate, tmux=run,
                      ensure_pool=lambda run: setattr(self, "ensured", self.ensured + 1),
                      header=lambda *a, **k: self.calls.append(("header",) + a), hooks=lambda: None,
                      pool_session="pool", **kw)


def test_open_dormant_resumes_detached_without_takeover():
    r = Rec()
    out = R.open_session(SID[:8], r.deps([sess()]))
    assert out == {"ok": True, "window": WIN, "state": "resumed", "error": None}
    assert r.activated == [(SID, False, None, False)]
    assert r.ensured == 1


def test_open_never_changes_what_a_running_workspace_shows():
    r = Rec()
    R.open_session(SID, r.deps([sess()]))
    assert r.selected is False
    assert not [c for c in r.calls if c[0] == "select-window"]


def test_open_already_live_in_pool_is_noop():
    r = Rec(windows=[WIN])
    out = R.open_session(SID, r.deps([sess(isLive=True, processes=[{"resident": True}])]))
    assert out == {"ok": True, "window": WIN, "state": "already_live", "error": None}
    assert r.activated == []


def test_open_external_live_is_refused_and_nothing_is_stopped():
    r = Rec()
    out = R.open_session(SID, r.deps([sess(isLive=True, processes=[{"resident": False, "pid": 5}])]))
    assert out["ok"] is False and out["error"] == "external" and out["window"] is None
    assert r.activated == []
    assert not any(c[0] in ("kill-window", "kill-pane", "kill-session", "send-keys") for c in r.calls)


def test_open_unknown_and_ambiguous():
    r = Rec()
    assert R.open_session("zzz", r.deps([sess()]))["error"].startswith("not found")
    a, b = sess("abc1" + "0" * 8), sess("abc2" + "0" * 8)
    out = R.open_session("abc", r.deps([a, b]))
    assert out["ok"] is False and "ambiguous" in out["error"] and a["id"] in out["error"] and b["id"] in out["error"]
    assert r.activated == []


def test_open_fails_when_window_never_appears():
    r = Rec()
    d = r.deps([sess()])
    d.activate = lambda *a, **k: True
    out = R.open_session(SID, d)
    assert out["ok"] is False and out["error"]


def test_open_does_not_trust_the_cache_when_the_window_is_gone():
    # activate "succeeds" but tmux has no window; the (stale) cache-backed finder still reports one.
    r = Rec()
    d = r.deps([sess()])
    seen = []
    d.activate = lambda *a, **k: seen.append(1) or True
    d.find_window = lambda sid: WIN if seen else None  # after activation the (stale) cache claims a window
    base = d.tmux

    def run(args, **k):  # fresh tmux query: only the reader exists
        if args[0] == "list-windows":
            return subprocess.CompletedProcess(args, 0, "reader\n", "")
        return base(args, **k)
    d.tmux = run
    out = R.open_session(SID, d)
    assert out["ok"] is False and out["error"] == "window did not start"


def test_attach_argv_is_a_grouped_session():
    argv = R.attach_argv("w-claude-1", view="view-abc", pool="pool")
    assert argv[:-6] == ["tmux", "-L", "hubpool", "new-session", "-t", "pool", "-s", "view-abc", ";",
                    "set-option", "destroy-unattached", "on", ";", "select-window", "-t", "view-abc:w-claude-1"]
    assert argv[-6:-1] == [";", "set-hook", "-t", "view-abc", "session-window-changed"]
    assert argv[-1].startswith("run-shell -b ") and "view-follow view-abc w-claude-1" in argv[-1]


class ViewTmux:
    """One view on a pool whose windows change after a number of looks."""

    def __init__(self, *looks):
        self.looks, self.calls, self.busy = list(looks), [], ""

    def __call__(self, args, **kw):
        out = ""
        if args[0] == "list-windows":
            out = "\n".join(self.looks.pop(0) if len(self.looks) > 1 else self.looks[0])
        elif args[0] == "show-options":
            out = self.busy
        else:
            self.calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0, out, "")


def test_a_view_never_stays_on_another_session():
    go = lambda t: R.follow_view("view-a", "w-1", t, wait_s=1, sleep=lambda s: None)
    t = ViewTmux(["reader", "w-2"], ["reader", "w-2"], ["reader", "w-2", "w-1"])  # restarted
    assert go(t) == "back"
    assert [c for c in t.calls if c[0] == "select-window"] == [("select-window", "-t", "view-a:reader"), ("select-window", "-t", "view-a:w-1")]
    t = ViewTmux(["reader", "w-2"])  # gone for good
    assert go(t) == "detached" and t.calls[-1] == ("kill-session", "-t", "view-a")
    assert not [c for c in t.calls if c[-1] == "view-a:w-2"]
    t = ViewTmux(["reader", "w-1"])  # its window is there: someone picked another one on purpose
    assert go(t) == "kept" and not t.calls
    t = ViewTmux(["reader", "w-2"])
    t.busy = "1"
    assert go(t) == "busy" and not t.calls


def test_attach_execs_tmux_after_open(capsys):
    r = Rec()
    execs = []
    rc = R.attach(SID, r.deps([sess()]), isatty=lambda: True, execvp=lambda f, a: execs.append((f, a)))
    assert execs and execs[0][0] == "tmux" and execs[0][1][:5] == ["tmux", "-L", "hubpool", "new-session", "-t"]
    assert r.activated


def test_attach_without_tty_fails_and_does_nothing(capsys):
    r = Rec()
    execs = []
    rc = R.attach(SID, r.deps([sess()]), isatty=lambda: False, execvp=lambda f, a: execs.append(a))
    assert rc != 0 and not execs and r.activated == []
    assert "terminal" in capsys.readouterr().err.lower()


def test_attach_refuses_external(capsys):
    r = Rec()
    execs = []
    rc = R.attach(SID, r.deps([sess(isLive=True, processes=[{"resident": False}])]), isatty=lambda: True,
                  execvp=lambda f, a: execs.append(a))
    assert rc != 0 and not execs and "external" in capsys.readouterr().err


def test_new_creates_window_with_launchpad_command(tmp_path):
    r = Rec()
    out = R.new_session("codex", str(tmp_path), r.deps([]))
    assert out["ok"] and out["tool"] == "codex" and out["cwd"] == str(tmp_path)
    assert out["window"].startswith("w-codex-new-")
    nw = [c for c in r.calls if c[0] == "new-window"][0]
    assert "-d" in nw and out["window"] in nw and str(tmp_path) in nw
    cmd = nw[nw.index(";") - 1]
    assert "codex" in cmd and "--on-exit" in cmd and out["window"] in cmd
    assert r.ensured == 1


def test_new_window_is_marked_so_an_open_sidebar_keeps_it(tmp_path):
    """The sidebar closes unselected `new-N` windows with no conversation as abandoned; one started in the background
    is waiting for its first message. The mark goes in the same tmux command: no moment without it."""
    from mixhub.tmux.home_shell import ADOPTED_OPT
    r = Rec()
    out = R.new_session("claude", str(tmp_path), r.deps([]))
    nw = [c for c in r.calls if c[0] == "new-window"][0]
    assert ";" in nw
    mark = nw[nw.index(";") + 1:]
    assert mark[0] == "set-option" and "-w" in mark and f"pool:{out['window']}" in mark
    assert mark[-2] == ADOPTED_OPT and mark[-1]


def test_new_agy_uses_filter_and_bad_input(tmp_path):
    r = Rec()
    out = R.new_session("agy", str(tmp_path), r.deps([]))
    from mixhub.core.launch import AGY_FILTER_MODULE
    nw = [c for c in r.calls if c[0] == "new-window"][0]
    assert AGY_FILTER_MODULE in nw[nw.index(";") - 1]
    assert R.new_session("vim", str(tmp_path), r.deps([]))["ok"] is False
    n_before = len(r.calls)
    gone = R.new_session("claude", str(tmp_path / "nope"), r.deps([]))  # a folder this machine doesn't have
    assert gone["ok"] is False and "not on this machine" in gone["error"] and str(tmp_path / "nope") in gone["error"]
    assert not [c for c in r.calls[n_before:] if c[0] == "new-window"]  # nothing started, not even in ~
    afile = tmp_path / "f"
    afile.write_text("x")
    assert R.new_session("claude", str(afile), r.deps([]))["ok"] is False


def test_main_json_and_usage(capsys, monkeypatch):
    monkeypatch.setattr(R, "_real_deps", lambda: Rec().deps([sess()]))
    assert R.main_open(["--detached", "--json", SID]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "resumed"
    assert R.main_open([SID]) == 2  # --detached is required


# ---- real run 12-19: a pool created from an ssh login can't read the Mac's login keychain,
# so every Claude started in it is logged out ("Not logged in · Please run /login").

class _Run:
    def __init__(self, has=False):
        self.has, self.calls = has, []

    def __call__(self, args):
        self.calls.append(args[0])
        return types.SimpleNamespace(returncode=0 if (args[0] != "has-session" or self.has) else 1, stdout="", stderr="")


def test_pool_is_never_created_from_an_ssh_login_on_a_mac():
    run = _Run(has=False)
    kicked = []
    with pytest.raises(R.PoolError, match="desktop"):
        R._ensure_pool(run, over_ssh=True, kick=lambda: kicked.append(1) or False, sleep=lambda s: None)
    assert kicked and "new-session" not in run.calls


def test_pool_started_by_the_login_agent_is_used():
    run = _Run(has=False)

    def kick():
        run.has = True
        return True
    R._ensure_pool(run, over_ssh=True, kick=kick, sleep=lambda s: None)
    assert "new-session" not in run.calls


def test_pool_is_created_directly_when_not_over_ssh(monkeypatch):
    run = _Run(has=False)
    monkeypatch.setattr("mixhub.tmux.workspace.configure_tmux_mouse_and_copy", lambda *a, **k: None)
    R._ensure_pool(run, over_ssh=False)
    assert "new-session" in run.calls


def test_open_reports_a_missing_desktop_pool_instead_of_starting_logged_out():
    def no_pool(run):
        raise R.PoolError("not running in this Mac's desktop session")
    r = Rec()
    d = r.deps([sess()])
    d.ensure_pool = no_pool
    res = R.open_session(SID, d)
    assert res["ok"] is False and "desktop" in res["error"] and not r.activated


def test_new_reports_a_missing_desktop_pool(tmp_path):
    def no_pool(run):
        raise R.PoolError("not running in this Mac's desktop session")
    r = Rec()
    d = r.deps([])
    d.ensure_pool = no_pool
    res = R.new_session("claude", str(tmp_path), d)
    assert res["ok"] is False and "desktop" in res["error"]
    assert not any(c[0] == "new-window" for c in r.calls)


def test_pool_agent_plist_runs_in_the_desktop_session_and_keeps_the_pool():
    x = R.pool_agent_plist("/tmp/log")
    assert "<string>Aqua</string>" in x and "AbandonProcessGroup" in x and "StartInterval" in x
    assert "mixhub pool-agent ensure" in x and R.POOL_AGENT in x


def test_pool_agent_install_writes_only_its_plist_and_loads_it(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(R.sys, "platform", "darwin")
    calls = []

    def run(args, **k):
        calls.append(args[:2])
        return subprocess.CompletedProcess(args, 0, "", "")
    assert R.main_pool_agent(["install"], run=run, home=str(tmp_path)) == 0
    files = [p.name for p in (tmp_path / "Library" / "LaunchAgents").iterdir()]
    assert files == [R.POOL_AGENT + ".plist"]
    assert ["launchctl", "bootstrap"] in calls and ["launchctl", "kickstart"] in calls


def test_pool_agent_install_over_ssh_that_cannot_load_says_it_starts_at_login(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(R.sys, "platform", "darwin")
    def run(args, **k):
        return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5: Input/output error")
    assert R.main_pool_agent(["install"], run=run, home=str(tmp_path)) == 0
    assert "next login" in capsys.readouterr().out


# ---- Fable review 12-19: a session `mixhub new` started on the peer keeps its w-claude-new-N window (only a sidebar
# renames it); opening it by id must find that window, never start a second copy.

def test_session_running_in_a_new_window_is_never_started_twice():
    r = Rec(windows=["w-claude-new-12345"])
    out = R.open_session(SID, r.deps([sess(isLive=True, processes=[{"resident": True, "pid": 7, "tty": "ttys009"}])]))
    assert r.activated == [] and out["ok"] is False and "second" in out["error"]


def test_session_running_in_a_new_window_is_found_by_its_terminal():
    r = Rec(windows=["w-claude-new-12345"])
    d = r.deps([sess(isLive=True, processes=[{"resident": True, "pid": 7, "tty": "ttys009"}])])
    inner = d.tmux

    def tmux(args, **k):
        if args[0] == "list-panes":
            return subprocess.CompletedProcess(args, 0, "/dev/ttys003\treader\n/dev/ttys009\tw-claude-new-12345\n", "")
        return inner(args, **k)
    d.tmux = tmux
    out = R.open_session(SID, d)
    assert out == {"ok": True, "window": "w-claude-new-12345", "state": "already_live", "error": None}
    assert r.activated == []


def test_pool_agent_sets_a_utf8_locale_for_the_pool():
    # launchd starts jobs without LANG: CJK text in the windows would break.
    assert "<key>LANG</key><string>en_US.UTF-8</string>" in R.pool_agent_plist("/tmp/log")


def test_pool_agent_install_refuses_off_macos_before_touching_anything(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(R.sys, "platform", "linux")

    def run(args, **k):
        raise AssertionError("must not run launchctl")
    assert R.main_pool_agent(["install"], run=run, home=str(tmp_path)) == 1
    assert not (tmp_path / "Library").exists()
    assert "macOS" in capsys.readouterr().err


def test_seen_from_peer_only_through_an_attach_from_there(tmp_path, monkeypatch):
    marker = tmp_path / "data" / "peer_views" / "latest"
    monkeypatch.setattr(R, "peer_view_marker", lambda: str(marker))
    calls = []

    def run_with(*rows):
        def run(argv, **kw):
            calls.append(argv)
            return types.SimpleNamespace(returncode=0, stdout="\n".join("\t".join(r) for r in rows))
        return run
    here, there = ("%5", "pool", "1", "1"), ("%5", "view-ab12", "1", "1")
    assert R.seen_from_peer("%5", run=run_with(there)) is False and calls == []  # no marker: tmux is not asked
    r = Rec()
    R.attach(SID, r.deps([sess()]), isatty=lambda: True, execvp=lambda f, a: None)
    assert R.peer_view()[0] == WIN  # which window, so that only its header has to look
    assert [p.name for p in marker.parent.iterdir()] == ["latest"]
    assert R.seen_from_peer("%5", run=run_with(there)) is True
    assert R.seen_from_peer("%5", run=run_with(there, here)) is False  # on screen on this machine too
    assert R.seen_from_peer("%5", run=run_with(("%5", "pool", "0", "1"), there)) is True  # nobody attached here
    assert R.seen_from_peer("%9", run=run_with(there, ("%9", "view-ab12", "1", "0"))) is None  # on no screen at all
    assert R.seen_from_peer("%5", run=run_with(here)) is False and marker.exists()  # the attach may still be starting
    os.utime(marker, (1, 1))
    assert R.seen_from_peer("%5", run=run_with(here)) is False and not marker.exists() and R.peer_view() is None


def test_open_gives_a_window_taken_over_by_clear_back_its_name_and_opens_the_session_asked_for():
    # Claude A did `/clear` and is B now; the window still says A, so a message for A went to B.
    other = "22222222-aaaa-bbbb-cccc-222222222222"
    r = Rec(windows=[WIN])
    d = r.deps([sess(), sess(other, isLive=True, processes=[{"resident": True, "tty": "ttys007"}])])
    base = d.tmux

    def run(args, **k):
        if args[0] == "list-panes":
            return subprocess.CompletedProcess(args, 0, "/dev/ttys007\t%s\n" % r.windows[0], "")
        if args[0] == "rename-window":
            r.windows[0] = args[-1]
        return base(args, **k)
    d.tmux = run
    out = R.open_session(SID, d)
    assert r.windows[0] == "w-claude-22222222-aaa"
    assert out["state"] == "resumed" and r.activated
