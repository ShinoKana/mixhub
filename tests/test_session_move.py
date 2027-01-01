import io
import json
import os
import time
import tarfile
import time

import pytest

from mixhub.move import session_move as M

SID = "11111111-aaaa-bbbb-cccc-222222222222"
PDIR = "-tmp-proj"


class FakeHub:
    def __init__(self, sessions=(), action_result=None, action_exc=None):
        self.sessions = list(sessions)
        self.action_result = action_result or {"ok": True}
        self.action_exc = action_exc
        self.actions = []

    def __call__(self):
        return self

    def discover(self):
        return {"%s:%s" % (s["tool"], s["id"]): s for s in self.sessions}

    def resolve_session_id(self, sid, tool=""):
        for s in self.sessions:
            if s["id"].startswith(sid):
                return dict(s)
        raise KeyError(sid)

    def action(self, tool, sid, action, body):
        self.actions.append((tool, sid, action))
        if self.action_exc:
            raise self.action_exc
        return self.action_result


class Box:
    """One 'machine': its own HOME, state root, cwd folder and hub."""
    def __init__(self, root, name="m"):
        self.home = str(root / name)
        self.state = str(root / (name + "-state"))
        self.cwd = str(root / name / "proj")
        os.makedirs(self.cwd)
        os.makedirs(self.state)
        self.hub = FakeHub()

    @property
    def projects(self):
        return os.path.join(self.home, ".claude", "projects")

    def add(self, text="a\nb\n", live=False, tool="claude", extra=True, sid=SID):
        d = os.path.join(self.projects, PDIR)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, sid + ".jsonl")
        with open(path, "w") as f:
            f.write(text)
        if extra:
            os.makedirs(os.path.join(d, sid, "subagents"), exist_ok=True)
            with open(os.path.join(d, sid, "subagents", "x.jsonl"), "w") as f:
                f.write("sub\n")
        self.hub.sessions = [{"id": sid, "tool": tool, "cwd": self.cwd, "path": path, "isLive": live,
                              "processes": [{"pid": 1, "resident": True}] if live else []}]
        return path

    def pack(self, move_id=None):
        b = io.BytesIO()
        M.pack(SID, b, hub_factory=self.hub, home=self.home, move_id=move_id)
        return b.getvalue()

    def unpack(self, data):
        return M.unpack(io.BytesIO(data), hub_factory=self.hub, home=self.home, state=self.state)


@pytest.fixture(autouse=True)
def _quiet_ps(monkeypatch):
    monkeypatch.setattr(M, "_ps_lines", lambda: [])


@pytest.fixture
def boxes(tmp_path):
    return Box(tmp_path, "a"), Box(tmp_path, "b")


def make_tar(members, meta=None, cwd="/tmp"):
    meta = {"id": SID, "tool": "claude", "cwd": cwd, "projectDir": PDIR, **(meta or {})}
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w") as tf:
        def add(name, data=b"x", type=tarfile.REGTYPE, link=""):
            ti = tarfile.TarInfo(name)
            ti.type, ti.linkname = type, link
            ti.size = len(data) if type == tarfile.REGTYPE else 0
            tf.addfile(ti, io.BytesIO(data) if type == tarfile.REGTYPE else None)
        add("meta.json", json.dumps(meta).encode())
        for m in members:
            add(*m) if isinstance(m, tuple) else add(m)
    return b.getvalue()


MAIN = "%s/%s.jsonl" % (PDIR, SID)


# ---- pack
def test_pack_refuses_live(boxes):
    a, _ = boxes
    a.add(live=True)
    with pytest.raises(M.MoveError, match="sleep"):
        a.pack()


def test_pack_refuses_non_claude(boxes):
    a, _ = boxes
    a.add(tool="codex")
    with pytest.raises(M.MoveError, match="only Claude"):
        a.pack()


def test_pack_roundtrip(boxes):
    a, b = boxes
    a.add()
    res = b.unpack(a.pack())
    assert res["ok"] and len(res["written"]) == 2
    assert open(os.path.join(b.projects, MAIN)).read() == "a\nb\n"
    assert open(os.path.join(b.projects, PDIR, SID, "subagents", "x.jsonl")).read() == "sub\n"


# ---- unpack validation
@pytest.mark.parametrize("bad,why", [
    ([(MAIN, b"x"), ("%s/%s/l" % (PDIR, SID), b"", tarfile.SYMTYPE, "/etc/passwd")], "regular"),
    ([(MAIN, b"x"), ("%s/%s/../../evil" % (PDIR, SID), b"y")], "unsafe"),
    ([(MAIN, b"x"), ("/abs/path", b"y")], "unsafe"),
    ([(MAIN, b"x"), ("%s/other.jsonl" % PDIR, b"y")], "not part of session"),
    ([(MAIN, b"x"), (MAIN, b"y")], "duplicate"),
    ([("%s/%s/only-folder" % (PDIR, SID), b"y")], "no transcript"),
    ([(MAIN, b"x"), ("%s/%s" % (PDIR, SID), b"", tarfile.DIRTYPE)], "regular"),
])
def test_unpack_rejects_and_writes_nothing(boxes, bad, why):
    _, b = boxes
    with pytest.raises(M.MoveError, match=why):
        b.unpack(make_tar(bad, cwd=b.cwd))
    assert not os.path.exists(b.projects) or not os.listdir(b.projects)


def test_unpack_rejects_wrong_meta_id(boxes):
    _, b = boxes
    with pytest.raises(M.MoveError):
        b.unpack(make_tar([MAIN], meta={"id": "../../x"}, cwd=b.cwd))
    with pytest.raises(M.MoveError, match="not part of session"):
        b.unpack(make_tar([MAIN], meta={"id": "99999999-aaaa-bbbb-cccc-222222222222"}, cwd=b.cwd))


def test_unpack_refuses_garbage_and_non_claude(boxes):
    _, b = boxes
    with pytest.raises(M.MoveError):
        b.unpack(b"not a tar at all" * 100)
    with pytest.raises(M.MoveError, match="only Claude"):
        b.unpack(make_tar([MAIN], meta={"tool": "codex"}, cwd=b.cwd))


def test_unpack_refuses_missing_cwd(boxes):
    a, b = boxes
    a.add()
    data = make_tar([MAIN], cwd="/nonexistent/zzz")
    with pytest.raises(M.MoveError, match="/nonexistent/zzz"):
        b.unpack(data)
    assert not os.path.exists(b.projects)


def test_unpack_refuses_live_here(boxes):
    a, b = boxes
    a.add()
    data = a.pack()
    b.add(live=True)
    with pytest.raises(M.MoveError, match="running"):
        b.unpack(data)


# ---- overwrite rules
def test_identical_skips(boxes):
    a, b = boxes
    a.add()
    data = a.pack()
    b.unpack(data)
    res = b.unpack(data)
    assert res["written"] == [] and len(res["skipped"]) == 2 and res["state"] == "unchanged"


def test_prefix_replaces(boxes):
    a, b = boxes
    a.add(text="a\n")
    b.unpack(a.pack())
    a.add(text="a\nb\nc\n")
    res = b.unpack(a.pack())
    assert MAIN in res["written"]
    assert open(os.path.join(b.projects, MAIN)).read() == "a\nb\nc\n"
    assert not [f for f in os.listdir(os.path.join(b.projects, PDIR)) if f.endswith(".mixhub-part")]


def test_diverged_refuses_and_writes_nothing(boxes):
    a, b = boxes
    a.add(text="a\nX\n")
    data = a.pack()
    b.add(text="a\nY\n", extra=False)
    b.hub.sessions = []
    before = open(os.path.join(b.projects, MAIN)).read()
    with pytest.raises(M.MoveError, match="diverged"):
        b.unpack(data)
    assert open(os.path.join(b.projects, MAIN)).read() == before
    assert not os.path.exists(os.path.join(b.projects, PDIR, SID))  # the folder part was not written either


def test_local_ahead_is_diverged(boxes):
    a, b = boxes
    a.add(text="a\n")
    data = a.pack()
    b.add(text="a\nmore\n", extra=False)
    b.hub.sessions = []
    with pytest.raises(M.MoveError, match="diverged"):
        b.unpack(data)


def test_diverged_in_subfile_blocks_main_write(boxes):
    a, b = boxes
    a.add(text="long\nlonger\n")
    data = a.pack()
    b.add(text="long\n", extra=True)
    b.hub.sessions = []
    with open(os.path.join(b.projects, PDIR, SID, "subagents", "x.jsonl"), "w") as f:
        f.write("different\n")
    with pytest.raises(M.MoveError, match="diverged"):
        b.unpack(data)
    assert open(os.path.join(b.projects, MAIN)).read() == "long\n"


# ---- marker
def test_mark_moved_and_unpack_locks_the_copy_until_handover(boxes):
    a, b = boxes
    assert M.moved_to(SID, state=a.state) is None
    M.mark_moved(SID, "Remote", state=a.state, now=5.0)
    assert M.moved_to(SID, state=a.state) == {"to": "Remote", "at": 5.0, "role": "source"}
    assert os.path.isfile(os.path.join(a.state, "data", "moved", SID + ".json"))
    # the session coming back to a clears it
    b.add()
    data = b.pack()
    b.hub.sessions = []
    a.unpack(data)
    # the copy arrives locked to the sender; `move` unlocks it only at the hand-over (`session unmark`)
    assert M.moved_to(SID, state=a.state)["to"] == M.local_host()
    M.clear_moved(SID, state=a.state)
    assert M.moved_to(SID, state=a.state) is None


def test_mark_moved_rejects_bad_id(tmp_path):
    with pytest.raises(M.MoveError):
        M.mark_moved("../x", "Remote", state=str(tmp_path))
    assert M.moved_to("../x", state=str(tmp_path)) is None


# ---- sleep
def test_sleep_ok_and_already_stopped():
    h = FakeHub([{"id": SID, "tool": "claude", "isLive": True, "processes": [{"pid": 1}]}])
    assert M.sleep(SID, h) == {"ok": True, "id": SID, "state": "stopped"}
    assert h.actions == [("claude", SID, "hibernate")]
    h = FakeHub([{"id": SID, "tool": "claude", "isLive": False, "processes": []}])
    assert M.sleep(SID, h)["state"] == "already_stopped"


def test_sleep_refusals():
    s = [{"id": SID, "tool": "claude", "isLive": True, "processes": [{"pid": 1}]}]
    r = M.sleep(SID, FakeHub(s, action_exc=ValueError("This session runs outside MixHub; quit it in its own terminal")))
    assert not r["ok"] and r["reason"] == "external" and "outside MixHub" in r["error"]
    r = M.sleep(SID, FakeHub(s, action_result={"ok": False, "reason": "busy: working", "error": "busy: working"}))
    assert not r["ok"] and "busy" in r["error"]
    assert not M.sleep("nope", FakeHub())["ok"]


def test_main_sleep_exit_code(capsys):
    s = [{"id": SID, "tool": "claude", "isLive": True, "processes": [{"pid": 1}]}]
    assert M.main_sleep([SID, "--json"], FakeHub(s, action_result={"ok": False, "reason": "busy", "error": "busy"})) == 1
    assert M.main_sleep([SID, "--json"], FakeHub(s)) == 0


def test_sleep_rejects_unknown_options_before_stopping_anything(capsys):
    s = [{"id": SID, "tool": "claude", "isLive": True, "processes": [{"pid": 1}]}]
    h = FakeHub(s)
    assert M.main_sleep([SID, "--dry-run"], h) == 2
    assert h.actions == []
    assert "dry-run" in capsys.readouterr().err


# ---- orchestrator
class FakeMachine:
    """Runs `mixhub ARGS` against a Box in-process; `fail` maps a command key to (rc, stdout, stderr)."""
    def __init__(self, box, name, git=None, fail=None):
        self.box, self.name, self.git = box, name, git
        self.fail = fail or {}
        self.home = None  # what `session probe` reports as this machine's home, when a test sets it
        self.runs_mixhub = set()  # probed paths that are the repo this machine's MixHub runs from
        self.git_map = {}  # probed path -> its git root (None: not in a repo); anything else follows `git`
        self.fail_apply_on = None  # a repo root whose `carry apply` fails
        self.carry_have = {"ok": True, "exists": True, "isRepo": True, "commits": ["c1", "c2"]}
        self.log, self.calls = [], []
        self.carry_plan = {"unpushed_commits": 1, "staged": [], "unstaged": [{"path": "f"}], "untracked": [],
                           "origin_url": "u", "head": "h", "warnings": ["w1"], "not_carried": [], "midop": None}

    def run(self, args, stdin=None, stdout=None):
        key = " ".join(args[:2]) if args[0] in ("session", "carry") else args[0]
        self.log.append(key)
        self.calls.append(list(args))
        if key in self.fail:
            rc, out, err = self.fail[key]
            return M.Result(rc, out, err)
        b = self.box
        j = lambda d: M.Result(0, json.dumps(d))
        if key == "session info":
            pb = int(args[args.index("--prefix-bytes") + 1]) if "--prefix-bytes" in args else None
            return j(M.info(args[2], b.hub, b.state, prefix_bytes=pb))
        if key == "session probe":
            h = {"home": self.home} if self.home else {}
            h["runsMixhub"] = args[2] in self.runs_mixhub
            if args[2] in self.git_map:
                root = self.git_map[args[2]]
                return j({"ok": True, "exists": True, "isDir": True, "host": self.name.lower(), "gitRoot": root, **h})
            return j({"ok": True, "exists": os.path.isdir(b.cwd), "isDir": os.path.isdir(b.cwd), "host": self.name.lower(),
                      "gitRoot": (self.git if isinstance(self.git, str) else args[2]) if self.git else None, **h})
        if key == "carry plan":
            return j(self.carry_plan)
        if key == "carry have":
            return j(self.carry_have)
        if key == "carry pack":
            stdout.write(b"BUNDLE")
            return M.Result(0)
        if key == "carry sent":
            return M.Result(0)
        if key == "carry apply":
            if args[2] == self.fail_apply_on:
                return M.Result(1, "", "apply refused")
            assert stdin.read() == b"BUNDLE"
            return j({"ok": True, "changed": True})
        if key == "sleep":
            return j(M.sleep(args[1], b.hub))
        if key == "session pack":
            try:
                M.pack(args[2], stdout, b.hub, b.home, move_id=M._opt(args, "--move"))
            except M.MoveError as exc:
                return M.Result(1, "", str(exc))
            return M.Result(0)
        if key == "session unpack":
            try:
                return j(M.unpack(stdin, b.hub, b.home, b.state))
            except M.MoveError as exc:
                return M.Result(1, json.dumps({"ok": False, "error": str(exc)}))
        if key == "open":
            return j({"ok": True, "window": "w-claude-x", "state": "resumed"})
        if key == "session mark-moved":
            host = args[args.index("--host") + 1] if "--host" in args else None
            M.mark_moved(args[2], args[args.index("--to") + 1], state=b.state, to_host=host,
                         move_id=M._opt(args, "--move"), role="incoming" if "--incoming" in args else "source",
                         moving="--moving" in args, carry=M._opts(args, "--carry"))
            return M.Result(0, "{}")
        if key == "session unmark":
            if not M.clear_moved(args[2], state=b.state, move_id=M._opt(args, "--move")):
                return M.Result(1, json.dumps({"ok": False, "error": "lock belongs to another move"}))
            return M.Result(0, "{}")
        raise AssertionError(key)


def machines(boxes, git=True, fa=None, fb=None):
    a, b = boxes
    a.add()
    return (FakeMachine(a, "A", git, fa), FakeMachine(b, "B", git, fb))


def run_move(ma, mb, **kw):
    return M.move(SID, {"name": "A", "run": ma.run}, {"name": "B", "run": mb.run}, **kw)


def test_move_happy_path(boxes):
    ma, mb = machines(boxes)
    res = run_move(ma, mb)
    assert res["ok"], res
    assert [s["step"] for s in res["steps"]] == ["preflight", "lock", "sleep", "carry", "transcript", "handover", "open"]
    assert ma.log.index("session mark-moved") < ma.log.index("sleep") and mb.log[-2:] == ["session unmark", "open"]
    assert M.moved_to(SID, state=boxes[0].state)["to"] == "B"
    assert os.path.isfile(os.path.join(boxes[1].projects, MAIN))


def test_move_non_git_skips_carry(boxes):
    ma, mb = machines(boxes, git=False)
    res = run_move(ma, mb)
    assert res["ok"] and "carry plan" not in ma.log and "carry pack" not in ma.log
    assert [s for s in res["steps"] if s["step"] == "carry"][0]["skipped"]


def test_move_refuses_codex(boxes):
    ma, mb = machines(boxes)
    boxes[0].add(tool="codex")
    res = run_move(ma, mb)
    assert not res["ok"] and "only Claude" in res["error"] and "sleep" not in ma.log


def test_move_refuses_external_without_stopping(boxes):
    ma, mb = machines(boxes)
    boxes[0].hub.sessions[0].update(isLive=True, processes=[{"pid": 1, "resident": False}])
    res = run_move(ma, mb)
    assert not res["ok"] and "normal terminal" in res["error"] and "sleep" not in ma.log


def test_dry_run_changes_nothing(boxes):
    ma, mb = machines(boxes)
    res = run_move(ma, mb, dry_run=True)
    assert res["ok"] and [s["step"] for s in res["steps"]] == ["preflight"]
    p = res["steps"][0]
    assert p["carry"] and p["warnings"] == ["w1"] and p["opensOn"] == "B"
    for k in ("sleep", "carry pack", "carry apply", "session pack", "session unpack", "open", "session mark-moved"):
        assert k not in ma.log + mb.log
    assert not os.path.exists(boxes[1].projects)


def test_dst_folder_missing_and_not_cloneable(boxes):
    ma, mb = machines(boxes, git=False)
    os.rmdir(boxes[1].cwd)
    res = run_move(ma, mb)
    assert not res["ok"] and "does not exist" in res["error"] and "sleep" not in ma.log


def test_stops_at_sleep_failure(boxes):
    ma, mb = machines(boxes, fa={"sleep": (1, json.dumps({"ok": False, "error": "busy: working"}), "")})
    res = run_move(ma, mb)
    assert not res["ok"] and "busy: working" in res["error"] and "nothing moved" in res["state"]
    assert "carry pack" not in ma.log and "session pack" not in ma.log
    assert M.moved_to(SID, state=boxes[0].state) is None  # unlocked again


def test_stops_at_carry_failure(boxes):
    ma, mb = machines(boxes, fb={"carry apply": (1, "", "target origin mismatch")})
    res = run_move(ma, mb)
    assert not res["ok"] and "mismatch" in res["error"]
    assert res["state"].startswith("stopped on A, repo not carried") and "unlocked on A again" in res["state"]
    assert "session pack" not in ma.log and "open" not in mb.log
    assert M.moved_to(SID, state=boxes[0].state) is None


def test_stops_at_unpack_failure(boxes):
    ma, mb = machines(boxes)
    boxes[1].add(text="zzz\n", extra=False)
    boxes[1].hub.sessions = []
    res = run_move(ma, mb)
    assert not res["ok"] and "diverged" in res["error"]
    assert "transcript not copied" in res["state"] and "stopped on A" in res["state"]
    assert "open" not in mb.log and ma.log[-1] == "session unmark"  # locked first, unlocked once B said it's idle
    assert M.moved_to(SID, state=boxes[0].state) is None


def test_stops_at_open_failure(boxes):
    ma, mb = machines(boxes, fb={"open": (1, json.dumps({"ok": False, "error": "window did not start"}), "")})
    res = run_move(ma, mb)
    assert not res["ok"] and "window did not start" in res["error"]
    assert "did not start" in res["state"] and "unlocked on A again" in res["state"]
    assert ma.log[-1] == "session unmark"
    assert M.moved_to(SID, state=boxes[0].state) is None and M.moved_to(SID, state=boxes[1].state)


def test_rerun_after_open_failure_continues(boxes):
    ma, mb = machines(boxes, fb={"open": (1, "", "boom")})
    assert not run_move(ma, mb)["ok"]
    mb.fail = {}
    res = run_move(ma, mb)
    assert res["ok"]
    assert [s for s in res["steps"] if s["step"] == "transcript"][0]["state"] == "unchanged"


def test_rerun_when_already_running_on_dest(boxes):
    ma, mb = machines(boxes)
    assert run_move(ma, mb)["ok"]
    path = os.path.join(boxes[1].projects, MAIN)
    boxes[1].hub.sessions = [{"id": SID, "tool": "claude", "cwd": boxes[1].cwd, "path": path, "isLive": True,
                              "processes": [{"pid": 2, "resident": True}]}]
    res = run_move(ma, mb)
    assert res["ok"] and "session unpack" not in mb.log[mb.log.index("open") + 1:]
    assert [x["step"] for x in res["steps"]] == ["preflight", "open"]  # already there: just open it


def test_carry_targets_the_repo_root_when_the_session_started_in_a_subfolder(boxes):
    # A session opened in ~/smc/tools must carry ~/smc: applying the bundle at the subfolder would
    # clone or patch a second copy of the repo inside the real one on the other machine.
    a, b = boxes
    root = os.path.dirname(a.cwd)
    ma, mb = machines(boxes, git=root)
    res = run_move(ma, mb)
    assert res["ok"], res
    carry_calls = [c for c in ma.calls + mb.calls if c[0] == "carry"]
    assert sorted(c[1] for c in carry_calls) == ["apply", "have", "pack", "plan", "sent"]
    assert all(c[2] == root for c in carry_calls), carry_calls


# ---- `move --ask` (inside a terminal window)
# ---- --carry: extra repos
def carry_calls(m, verb):
    return [c[2] for c in m.calls if c[0] == "carry" and c[1] == verb]


def test_extra_repo_is_carried_after_the_cwd_repo(boxes):
    ma, mb = machines(boxes)
    ma.git_map = {"/x/other": "/x/other"}
    res = run_move(ma, mb, carry=["/x/other"])
    assert res["ok"], res
    assert carry_calls(ma, "pack") == [boxes[0].cwd, "/x/other"]
    assert carry_calls(mb, "apply") == [boxes[0].cwd, "/x/other"]
    assert [s["step"] for s in res["steps"]] == ["preflight", "lock", "sleep", "carry", "carry", "transcript", "handover", "open"]
    assert [s["repo"] for s in res["steps"] if s["step"] == "carry"] == [boxes[0].cwd, "/x/other"]


def test_carry_path_resolves_to_its_git_root_and_duplicates_are_carried_once(boxes):
    ma, mb = machines(boxes)
    ma.git_map = {"/x/o/sub": "/x/o", "/x/o": "/x/o", "/x/o/sub2": "/x/o", boxes[0].cwd + "/deep": boxes[0].cwd}
    res = run_move(ma, mb, carry=["/x/o/sub", "/x/o", "/x/o/sub2", boxes[0].cwd + "/deep"])
    assert res["ok"], res
    assert carry_calls(ma, "pack") == [boxes[0].cwd, "/x/o"]
    assert carry_calls(ma, "plan") == [boxes[0].cwd, "/x/o"]


def test_carry_with_a_non_git_cwd_carries_only_the_named_repos(boxes):
    ma, mb = machines(boxes, git=False)
    ma.git_map = {"/x/o": "/x/o"}
    res = run_move(ma, mb, carry=["/x/o"])
    assert res["ok"], res
    assert carry_calls(ma, "pack") == ["/x/o"]
    assert "skipped" not in [s for s in res["steps"] if s["step"] == "carry"][0]


def test_non_repo_carry_path_is_refused_in_preflight_and_nothing_changes(boxes):
    ma, mb = machines(boxes)
    ma.git_map = {"/x/plain": None}
    res = run_move(ma, mb, carry=["/x/plain"])
    assert not res["ok"] and "/x/plain" in res["error"] and res["state"] == "nothing changed"
    for k in ("session mark-moved", "sleep", "carry pack"):
        assert k not in ma.log
    assert M.moved_to(SID, state=boxes[0].state) is None


def test_extra_repo_midop_or_missing_on_destination_is_refused_in_preflight(boxes):
    ma, mb = machines(boxes)
    ma.git_map = {"/x/o": "/x/o"}
    ma.carry_plan = {**ma.carry_plan, "midop": "rebase"}
    res = run_move(ma, mb, carry=["/x/o"])
    assert not res["ok"] and "rebase" in res["error"] and "sleep" not in ma.log


def test_failure_on_the_second_repo_unlocks_the_source_and_names_what_was_carried(boxes):
    ma, mb = machines(boxes)
    ma.git_map = {"/x/o": "/x/o"}
    mb.fail_apply_on = "/x/o"
    res = run_move(ma, mb, carry=["/x/o"])
    assert not res["ok"] and "apply refused" in res["error"]
    assert "already carried to B: %s" % boxes[0].cwd in res["state"]
    assert "/x/o not carried" in res["state"] and "unlocked on A again" in res["state"]
    assert "session pack" not in ma.log and "open" not in mb.log
    assert M.moved_to(SID, state=boxes[0].state) is None


def test_finish_after_an_interrupted_move_still_carries_the_named_repos(boxes):
    # "Finish move" reruns `mixhub move ID --to PEER --ask` without the original --carry flags.
    ma, mb = machines(boxes, fb={"open": (255, "", "ssh: connect to host remote: Operation timed out")})
    ma.git_map = {"/x/o": "/x/o"}
    assert not run_move(ma, mb, carry=["/x/o"])["ok"]
    assert M.moved_to(SID, state=boxes[0].state)["state"] == "moving"
    mb.fail = {}
    mb.calls.clear()
    res = run_move(ma, mb)
    assert res["ok"] and "/x/o" in carry_calls(mb, "apply")


def test_a_second_move_cannot_take_over_a_lock_set_after_its_preflight(boxes):
    # Move 1 passed preflight (no lock); move 2 locks first; move 1's lock must be refused, not replace it.
    ma, mb = machines(boxes)
    real = ma.run

    def run(args, stdin=None, stdout=None):
        if args[:2] == ["session", "mark-moved"] and not getattr(run, "raced", False):
            run.raced = True
            M.mark_moved(SID, "B", state=boxes[0].state, move_id="other", moving=True)
        if args[:2] == ["session", "mark-moved"]:
            try:
                return real(args, stdin, stdout)
            except M.MoveError as exc:
                return M.Result(1, "", str(exc))
        return real(args, stdin, stdout)
    res = M.move(SID, {"name": "A", "run": run}, {"name": "B", "run": mb.run})
    assert not res["ok"] and res["error"].startswith("lock:")
    assert M.moved_to(SID, state=boxes[0].state)["move"] == "other"
    assert "sleep" not in ma.log


def test_finish_reuses_the_interrupted_moves_id(boxes):
    ma, mb = machines(boxes, fb={"open": (255, "", "ssh: connect to host remote: Operation timed out")})
    first = run_move(ma, mb)
    mb.fail = {}
    second = run_move(ma, mb)
    assert second["ok"] and second["move"] == first["move"]


def test_json_steps_and_plan_list_each_repo(boxes):
    ma, mb = machines(boxes)
    ma.git_map = {"/x/o": "/x/o"}
    res = run_move(ma, mb, carry=["/x/o"], dry_run=True)
    p = res["steps"][0]
    assert [x["repo"] for x in p["extraRepos"]] == ["/x/o"] and p["extraRepos"][0]["unpushed"] == 1
    text = M.format_plan(res)
    assert "also carrying repo /x/o: 1 unpushed commit(s)" in text and "warning (/x/o): w1" in text
    assert "not a git repo" not in text


def test_plan_says_a_non_repo_folder_carries_nothing_from_other_repos(boxes):
    ma, mb = machines(boxes, git=False)
    res = run_move(ma, mb, dry_run=True)
    want = ("The session's folder %s is not a git repo: changes it made inside other repos are not carried. "
            "Add --carry <repo> for each." % boxes[0].cwd)
    assert want in M.format_plan(res) and want in M.format_move(res)
    ma.git_map = {"/x/o": "/x/o"}
    res = run_move(ma, mb, dry_run=True, carry=["/x/o"])
    assert "not a git repo" not in M.format_plan(res)


def test_move_rejects_unknown_options_and_dry_run_with_ask(ask_env, capsys):
    ma, mb, calls, run = ask_env
    asker = Asker("")
    assert run(["--dry-run"], input_fn=asker) == 2
    assert run(["--dryrun"], input_fn=asker) == 2
    assert asker.prompts == [] and ma.log == [] and mb.log == []
    assert "--dry-run" in capsys.readouterr().err


def test_different_home_directories_refuse_before_anything_is_stopped(boxes):
    ma, mb = machines(boxes)
    ma.home, mb.home = os.path.dirname(boxes[0].cwd), "/home/user"  # the session's folder is under A's home
    res = run_move(ma, mb)
    assert not res["ok"] and "home" in res["error"] and res["state"] == "nothing changed"
    for k in ("session mark-moved", "sleep", "carry pack"):
        assert k not in ma.log
    assert M.moved_to(SID, state=boxes[0].state) is None
    mb.home = ma.home  # same home: fine
    assert run_move(ma, mb)["ok"]


def test_folder_outside_home_moves_even_when_homes_differ(boxes):
    ma, mb = machines(boxes)
    ma.home, mb.home = "/Users/other", "/home/user"
    assert run_move(ma, mb)["ok"]


def test_destination_repo_that_runs_mixhub_is_refused_before_anything_is_stopped(boxes):
    for carry, where in (([], boxes[0].cwd), (["/x/self"], "/x/self")):
        ma, mb = machines(boxes)
        ma.git_map = {"/x/self": "/x/self"}
        mb.runs_mixhub = {where}
        res = run_move(ma, mb, carry=carry)
        assert not res["ok"] and "runs from" in res["error"] and res["state"] == "nothing changed"
        for k in ("session mark-moved", "sleep", "carry pack"):
            assert k not in ma.log
        assert M.moved_to(SID, state=boxes[0].state) is None


def test_destination_repo_that_runs_mixhub_is_left_alone_when_both_sides_already_match(tmp_path):
    clean = {"unpushed_commits": 0, "staged": [], "unstaged": [], "untracked": [], "origin_url": "u",
             "branch": "main", "head": "h", "warnings": [], "not_carried": [], "midop": None}
    cases = [([], None, {}), (["/x/self"], "/x/self", {}),  # identical on both sides: moves, carries nothing into it
             ([], None, {"head": "h2"}), ([], None, {"untracked": [{"path": "n", "size": 1}]}),
             ([], None, {"branch": "other"})]  # anything differs: refused as before
    for i, (carry, where, change) in enumerate(cases):
        boxes = (Box(tmp_path, "a%d" % i), Box(tmp_path, "b%d" % i))
        ma, mb = machines(boxes)
        ma.git_map = {"/x/self": "/x/self"}
        where = where or boxes[0].cwd
        mb.runs_mixhub = {where}
        ma.carry_plan, mb.carry_plan = dict(clean), dict(clean, **change)
        res = run_move(ma, mb, carry=carry)
        if not change:
            assert res["ok"], res
            assert where not in [c[2] for c in ma.calls if c[:2] == ["carry", "pack"]]
        else:
            assert not res["ok"] and "runs from" in res["error"] and "sleep" not in ma.log, change


def test_a_sleeping_session_stays_asleep_when_moved_from_the_command_line(boxes):
    ma, mb = machines(boxes)
    plan = run_move(ma, mb, wake=False, dry_run=True)
    assert "stays asleep on B" in M.format_move(plan)
    res = run_move(ma, mb, wake=False)
    assert res["ok"] and res["state"] == "asleep on B" and "open" not in mb.log
    assert M.moved_to(SID, state=boxes[0].state)["to"] == "B" and M.moved_to(SID, state=boxes[1].state) is None


def test_main_move_passes_every_carry_flag(ask_env):
    ma, mb, calls, run = ask_env
    ma.git_map = {"/x/o": "/x/o", "/x/p": "/x/p"}
    assert run(["--carry", "/x/o", "--carry", "/x/p"], input_fn=Asker("")) == 0
    assert carry_calls(ma, "pack") == [boxes_cwd(ma), "/x/o", "/x/p"]


def boxes_cwd(m):
    return m.box.cwd


class Asker:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, prompt=""):
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        a = self.answers.pop(0)
        if a is KeyboardInterrupt:
            raise KeyboardInterrupt
        return a


@pytest.fixture
def ask_env(boxes, monkeypatch):
    from mixhub.move import peers as P
    monkeypatch.setattr(P, "load_peers", lambda *a, **k: [{"name": "B", "ssh": "b"}])
    monkeypatch.delenv("TMUX", raising=False)
    ma, mb = machines(boxes)
    calls = {"tmux": [], "exec": []}

    def tmux(args, pool=False):
        calls["tmux"].append((pool, list(args)))
        return 0, ""

    def run(argv, direction="--to", **kw):
        # `--to B`: A is this machine. `--from B`: B is this machine, the session starts on A.
        runners = (lambda peer: ({"name": "A", "run": ma.run}, {"name": "B", "run": mb.run})) if direction == "--to" else \
                  (lambda peer: ({"name": "B", "run": mb.run}, {"name": "A", "run": ma.run}))
        return M.main_move([SID, direction, "B", "--ask"] + argv, runners=runners, tmux=tmux,
                           execvp=lambda f, a: calls["exec"].append(list(a)), **kw)
    return ma, mb, calls, run


def test_ask_cancel_changes_nothing(ask_env, capsys, boxes):
    ma, mb, calls, run = ask_env
    for ans in (Asker(KeyboardInterrupt), Asker()):  # Ctrl-C and EOF
        assert run([], input_fn=ans) == 0
    out = capsys.readouterr().out
    assert "Move" in out and "it is not running on A right now" in out and "opens on B" in out and "Cancelled" in out
    assert "warning: w1" in out and "1 unpushed commit(s), 0 staged, 1 unstaged, 0 untracked" in out
    for k in ("sleep", "session pack", "open", "session mark-moved"):
        assert k not in ma.log + mb.log
    assert M.moved_to(SID, state=boxes[0].state) is None
    assert not calls["tmux"] and not calls["exec"]


def test_ask_success_to_peer_renames_window_and_attaches(ask_env, monkeypatch, capsys, boxes):
    ma, mb, calls, run = ask_env
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/hubpool,1,0")
    seen = []

    def tmux(args, pool=False):
        seen.append(list(args))
        if args[0] == "display":
            return 0, "/tmp/tmux-1/hubpool|pool|@7"
        return 0, "reader\nm-x"
    res = M.main_move([SID, "--to", "B", "--ask"], input_fn=Asker(""),
                      runners=lambda peer: ({"name": "A", "run": ma.run}, {"name": "B", "run": mb.run}), tmux=tmux,
                      execvp=lambda f, a: calls["exec"].append(list(a)))
    assert res == 0 and M.moved_to(SID, state=boxes[0].state)["to"] == "B"
    assert ["rename-window", "-t", "@7", "r-B-claude-" + SID[:12]] in seen
    assert calls["exec"][0][:2] == ["ssh", "-t"] and "mixhub attach %s" % SID in calls["exec"][0][-1]
    assert "ok   open" in capsys.readouterr().out


def test_ask_success_to_peer_reuses_existing_window(ask_env, monkeypatch, boxes):
    ma, mb, calls, run = ask_env
    monkeypatch.setenv("TMUX", "x")
    seen = []

    def tmux(args, pool=False):
        seen.append(list(args))
        return (0, "/s/hubpool|pool|@7") if args[0] == "display" else (0, "reader\nr-B-claude-" + SID[:12])
    M.main_move([SID, "--to", "B", "--ask"], input_fn=Asker(""), tmux=tmux,
                runners=lambda peer: ({"name": "A", "run": ma.run}, {"name": "B", "run": mb.run}),
                execvp=lambda f, a: calls["exec"].append(a))
    assert ["select-window", "-t", "pool:r-B-claude-" + SID[:12]] in seen
    assert not any(c[0] == "rename-window" for c in seen) and not calls["exec"]


def test_ask_success_to_here_selects_the_window(ask_env, boxes):
    ma, mb, calls, run = ask_env
    assert run([], direction="--from", input_fn=Asker("")) == 0
    assert calls["tmux"] == [(True, ["select-window", "-t", "pool:w-claude-x"])]
    assert not calls["exec"]
    assert M.moved_to(SID, state=boxes[0].state)["to"] == "B"  # the source marks where it went (this machine is named B in the fake)


def test_ask_failure_prints_state_and_waits(ask_env, capsys, boxes):
    ma, mb, calls, run = ask_env
    mb.fail = {"open": (1, json.dumps({"ok": False, "error": "window did not start"}), "")}
    ask = Asker("", "")
    assert run([], input_fn=ask) == 0
    out = capsys.readouterr().out
    assert "window did not start" in out and "State: " in out and "did not start there" in out
    assert ask.prompts[-1].startswith("Press Enter to close")
    assert not calls["tmux"] and not calls["exec"]


def test_ask_preflight_refusal_waits_and_changes_nothing(ask_env, capsys):
    ma, mb, calls, run = ask_env
    ma.box.hub.sessions[0].update(isLive=True, processes=[{"pid": 1, "resident": False}])
    ask = Asker("")
    assert run([], input_fn=ask) == 0
    out = capsys.readouterr().out
    assert "normal terminal" in out and "Nothing was changed" in out and "sleep" not in ma.log
    assert ask.prompts == ["Press Enter to close. "]


def test_source_is_marked_before_the_destination_opens(boxes):
    # Once the destination runs it, the source must already refuse to resume it: no window where both can.
    ma, mb = machines(boxes)
    seen = {}
    real = mb.run

    def run(args, stdin=None, stdout=None):
        if args[0] == "open":
            seen["marked"] = M.moved_to(SID, state=boxes[0].state)
        return real(args, stdin=stdin, stdout=stdout)
    res = M.move(SID, {"name": "A", "run": ma.run}, {"name": "B", "run": run})
    assert res["ok"], res
    assert seen["marked"] and seen["marked"]["to"] == "B"
    assert seen["marked"]["toHost"] == "b"  # the destination's own host name, for a machine that calls it otherwise


def test_clean_repo_is_still_carried_so_the_checkout_matches(boxes):
    # No local changes on A, but B may sit on another branch or an older commit: carry aligns it
    # (carry apply is a no-op when B already matches).
    ma, mb = machines(boxes)
    ma.carry_plan = dict(ma.carry_plan, unpushed_commits=0, unstaged=[], warnings=[])
    res = run_move(ma, mb)
    assert res["ok"], res
    assert "carry pack" in ma.log and "carry apply" in mb.log


def test_ambiguous_prefix_is_refused_not_guessed(boxes):
    a, _ = boxes
    a.add()
    other = dict(a.hub.sessions[0], id=SID[:8] + "-ffff-ffff-ffff-ffffffffffff")
    a.hub.sessions.append(other)
    assert M.info(SID[:8], a.hub, a.state)["ok"] is False
    assert "ambiguous" in M.info(SID[:8], a.hub, a.state)["error"]
    res = M.sleep(SID[:8], a.hub)
    assert res["ok"] is False and "ambiguous" in res["error"] and a.hub.actions == []
    with pytest.raises(M.MoveError, match="ambiguous"):
        M.pack(SID[:8], io.BytesIO(), a.hub, a.home)
    assert M.info(SID, a.hub, a.state)["ok"] is True  # a full id is never ambiguous


def test_unpack_refuses_a_stream_missing_files_listed_in_meta(boxes):
    a, b = boxes
    data = make_tar([(MAIN, b"a\n")], meta={"files": 2}, cwd=b.cwd)
    with pytest.raises(M.MoveError, match="incomplete"):
        b.unpack(data)
    assert not os.path.exists(os.path.join(b.projects, MAIN))


def test_unpack_refuses_a_file_where_a_folder_must_go_and_writes_nothing(boxes):
    a, b = boxes
    os.makedirs(os.path.join(b.projects, PDIR))
    with open(os.path.join(b.projects, PDIR, SID), "w") as f:
        f.write("not a folder")
    data = make_tar([(MAIN, b"a\n"), (PDIR + "/" + SID + "/subagents/x.jsonl", b"s\n")], cwd=b.cwd)
    with pytest.raises(M.MoveError, match="not a folder"):
        b.unpack(data)
    assert not os.path.exists(os.path.join(b.projects, MAIN))


def test_runners_never_hand_the_terminal_to_ssh(monkeypatch):
    calls = []
    monkeypatch.setattr(M.subprocess, "run", lambda argv, **kw: calls.append(kw) or
                        type("R", (), {"returncode": 0, "stdout": b"", "stderr": b""})())
    M.local_runner(["ls"])
    M.ssh_runner({"name": "Remote", "ssh": "remote"})(["ls"])
    assert all(kw["stdin"] is M.subprocess.DEVNULL for kw in calls)


def test_open_with_no_answer_keeps_the_source_marked(boxes):
    # ssh dropped while opening: the destination may be running it. Unlocking the source on a lost
    # answer could leave it resumable on both machines; only an explicit "did not start" unlocks it.
    ma, mb = machines(boxes, fb={"open": (255, "", "ssh: connect to host remote: Operation timed out")})
    res = run_move(ma, mb)
    assert not res["ok"]
    assert "session unmark" not in ma.log
    assert M.moved_to(SID, state=boxes[0].state)["to"] == "B"
    assert "Re-run the move" in res["state"] and "unmark" in res["state"]



# ---- hand-over: at most one machine is unlocked for a session at any moment (astra review 12-19)

def test_sleep_with_no_known_process_never_takes_the_close_path():
    # No process known: report already stopped without calling the hub (its close path kills the window by name).
    h = FakeHub([{"id": SID, "tool": "claude", "isLive": False, "processes": []}])
    assert M.sleep(SID, h)["state"] == "already_stopped"
    assert h.actions == []


def test_sleep_and_pack_see_a_process_the_hub_hides(boxes, monkeypatch):
    # A headless `claude -p --resume ID` is hidden from the hub's list but still writes the transcript.
    a, _ = boxes
    a.add()
    monkeypatch.setattr(M, "_ps_lines", lambda: ["  4242 /usr/local/bin/claude -p --resume %s hello" % SID,
                                                 "  4343 /usr/local/bin/mixhub move %s --to Remote --ask" % SID])
    r = M.sleep(SID, a.hub)
    assert not r["ok"] and "4242" in r["error"] and a.hub.actions == []
    with pytest.raises(M.MoveError, match="4242"):
        a.pack()


def test_sleep_refuses_when_the_process_list_cannot_be_read(monkeypatch):
    def boom():
        raise M.MoveError("cannot read the process list")
    monkeypatch.setattr(M, "_ps_lines", boom)
    h = FakeHub([{"id": SID, "tool": "claude", "isLive": False, "processes": []}])
    r = M.sleep(SID, h)
    assert not r["ok"] and "process list" in r["error"]


def _spy(machine, hook):
    real = machine.run

    def run(args, stdin=None, stdout=None):
        hook(args)
        return real(args, stdin=stdin, stdout=stdout)
    return run


def test_source_is_locked_before_it_is_stopped_and_destination_until_handover(boxes):
    a, b = boxes
    ma, mb = machines(boxes)
    seen = {}

    def on_a(args):
        if args[0] == "sleep":
            seen["a_locked_at_sleep"] = M.moved_to(SID, state=a.state)

    def on_b(args):
        if args[:2] == ["session", "unmark"]:
            seen["b_locked_before_unmark"] = M.moved_to(SID, state=b.state)
        if args[0] == "open":
            seen["b_at_open"] = M.moved_to(SID, state=b.state)
            seen["a_at_open"] = M.moved_to(SID, state=a.state)
    res = M.move(SID, {"name": "A", "run": _spy(ma, on_a)}, {"name": "B", "run": _spy(mb, on_b)})
    assert res["ok"], res
    assert seen["a_locked_at_sleep"]["to"] == "B"
    assert seen["b_locked_before_unmark"]  # the copy on B can't be resumed until the hand-over
    assert seen["b_at_open"] is None and seen["a_at_open"]["to"] == "B"


def test_failed_copy_unlocks_the_source_only_when_the_destination_is_idle(boxes):
    ma, mb = machines(boxes, fb={"session unpack": (1, json.dumps({"ok": False, "error": "disk full"}), "")})
    res = run_move(ma, mb)
    assert not res["ok"] and M.moved_to(SID, state=boxes[0].state) is None  # B has nothing running: A is usable again
    assert "session unmark" in ma.log


def test_failed_copy_with_destination_unreachable_keeps_the_source_locked(boxes):
    ma, mb = machines(boxes, fb={"session unpack": (255, "", "ssh: timed out")})
    calls = {"n": 0}
    real = mb.run

    def run(args, stdin=None, stdout=None):
        if args[:2] == ["session", "info"]:
            calls["n"] += 1
            if calls["n"] > 1:  # unreachable after the preflight
                return M.Result(255, "", "ssh: timed out")
        return real(args, stdin=stdin, stdout=stdout)
    res = M.move(SID, {"name": "A", "run": ma.run}, {"name": "B", "run": run})
    assert not res["ok"]
    assert M.moved_to(SID, state=boxes[0].state)["to"] == "B"
    assert "locked" in res["state"]


def test_open_refused_by_destination_relocks_it_then_unlocks_the_source(boxes):
    ma, mb = machines(boxes, fb={"open": (1, json.dumps({"ok": False, "error": "window did not start"}), "")})
    res = run_move(ma, mb)
    assert not res["ok"]
    assert M.moved_to(SID, state=boxes[1].state) is not None   # B locked again
    assert M.moved_to(SID, state=boxes[0].state) is None       # A usable again


def test_destination_running_it_outside_mixhub_is_refused_before_anything_changes(boxes):
    a, b = boxes
    ma, mb = machines(boxes)
    path = b.add()
    b.hub.sessions = [{"id": SID, "tool": "claude", "cwd": b.cwd, "path": path, "isLive": True,
                       "processes": [{"pid": 9, "resident": False}]}]
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight"
    assert "sleep" not in ma.log and M.moved_to(SID, state=a.state) is None


def test_destination_running_a_same_length_different_history_is_not_skipped(boxes):
    a, b = boxes
    ma, mb = machines(boxes)
    path = b.add(text="x\ny\n")  # same length as A's "a\nb\n", different content
    b.hub.sessions = [{"id": SID, "tool": "claude", "cwd": b.cwd, "path": path, "isLive": True,
                       "processes": [{"pid": 9, "resident": True}]}]
    res = run_move(ma, mb)
    assert not res["ok"] and "different" in res["error"]
    assert "sleep" not in ma.log and M.moved_to(SID, state=a.state) is None


def test_unpack_never_touches_a_users_file_named_like_the_temp_file(boxes):
    a, b = boxes
    a.add()
    data = a.pack()
    os.makedirs(os.path.join(b.projects, PDIR), exist_ok=True)
    mine = os.path.join(b.projects, MAIN + ".mixhub-part")
    with open(mine, "w") as f:
        f.write("mine")
    b.unpack(data)
    with open(mine) as f:
        assert f.read() == "mine"


# ---- astra review round 2 (12-19 evening)

HEADER = "  5314 /usr/bin/python3 -P -m mixhub.tui --header claude %s" % SID
WRAPPER = "  5310 zsh -c cd /Users/me && trap : INT; claude --resume %s; rc=$?; exec env PYTHONPATH=x" % SID


def test_mixhubs_own_header_and_wrapper_are_not_taken_for_a_hidden_claude(monkeypatch):
    # Every MixHub window has these; counting them refused every move of a running session.
    monkeypatch.setattr(M, "_ps_lines", lambda: [HEADER, WRAPPER, "  5312 claude --resume %s" % SID])
    h = FakeHub([{"id": SID, "tool": "claude", "isLive": True, "processes": [{"pid": 5312, "resident": True}]}])
    assert M._agent_processes(SID) == [5312]
    r = M.sleep(SID, h)
    assert h.actions and h.actions[0][2] == "hibernate", r


def test_node_installed_claude_is_seen(monkeypatch):
    monkeypatch.setattr(M, "_ps_lines", lambda: [
        "  77 /opt/homebrew/bin/node /opt/homebrew/lib/node_modules/@anthropic-ai/claude-code/cli.js -p --resume %s" % SID])
    assert M._agent_processes(SID) == [77]


def test_sleep_names_the_process_it_stops_so_a_vanished_one_never_takes_the_close_path():
    h = FakeHub([{"id": SID, "tool": "claude", "isLive": True, "processes": [{"pid": 41, "resident": True}]}])
    seen = {}
    real = h.action

    def action(tool, sid, act, body):
        seen["body"] = body
        return real(tool, sid, act, body)
    h.action = action
    M.sleep(SID, h)
    assert seen["body"].get("pid") == 41


def test_pack_trusts_processes_not_the_live_flag(boxes):
    # Auto-slept sessions stay listed as Active (isLive) with no process: sleep says stopped, pack must agree.
    a, _ = boxes
    a.add()
    a.hub.sessions[0].update(isLive=True, processes=[])
    a.pack()  # no raise


def test_destination_process_list_error_refuses_before_anything_changes(boxes, monkeypatch):
    ma, mb = machines(boxes, fb={"session info": (1, json.dumps({"ok": False, "error": "cannot read the process list"}), "")})
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight" and "sleep" not in ma.log


def test_unknown_session_with_a_running_claude_is_not_called_idle(boxes, monkeypatch):
    _, b = boxes
    monkeypatch.setattr(M, "_ps_lines", lambda: ["  88 claude -p --resume %s" % SID])
    r = M.info(SID, b.hub, b.state)
    assert r["ok"] is False and "88" in r["error"] and not r["error"].startswith("not found")


def test_open_without_answer_does_not_advise_unlocking_the_source_alone(boxes):
    ma, mb = machines(boxes, fb={"open": (255, "", "ssh: timed out")})
    res = run_move(ma, mb)
    assert "mark-moved" in res["state"]  # lock it on B first, only then unlock A


def test_unreadable_marker_counts_as_locked(tmp_path):
    d = tmp_path / "data" / "moved"
    d.mkdir(parents=True)
    (d / (SID + ".json")).write_text("{not json")
    assert M.moved_to(SID, state=str(tmp_path)) is not None


def test_incoming_copy_blocks_a_move_out_of_that_machine(boxes):
    # A→B paused after the copy reached B: B must not start its own B→A move from that copy.
    a, b = boxes
    ma, mb = machines(boxes)
    b.add()
    M.mark_moved(SID, "a", state=b.state, to_host="a", move_id="m1", role="incoming")
    res = M.move(SID, {"name": "B", "run": mb.run}, {"name": "A", "run": ma.run})
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight"
    assert "sleep" not in mb.log


def test_a_lock_is_only_removed_by_the_move_that_set_it(tmp_path):
    M.mark_moved(SID, "B", state=str(tmp_path), move_id="m2")
    assert M.clear_moved(SID, state=str(tmp_path), move_id="m1") is False
    assert M.moved_to(SID, state=str(tmp_path))["move"] == "m2"
    assert M.clear_moved(SID, state=str(tmp_path), move_id="m2") is True


def test_replaced_transcript_is_kept_as_a_backup(boxes):
    a, b = boxes
    a.add(text="a\nb\nc\n")
    data = a.pack()
    b.add(text="a\nb\n")
    b.hub.sessions[0].update(isLive=False, processes=[])
    res = b.unpack(data)
    assert res.get("backups"), res
    with open(os.path.join(res["backups"], MAIN)) as f:
        assert f.read() == "a\nb\n"


def test_a_move_in_progress_blocks_one_in_the_opposite_direction(boxes):
    # A→B has locked A and is still going; starting B→A now must not overwrite A's lock or unlock A.
    a, b = boxes
    ma, mb = machines(boxes)
    b.add()
    M.mark_moved(SID, "B", state=a.state, move_id="m1", moving=True)
    res = M.move(SID, {"name": "B", "run": mb.run}, {"name": "A", "run": ma.run})
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight", res
    assert M.moved_to(SID, state=a.state)["move"] == "m1"


def test_unpack_never_overwrites_the_lock_of_a_move_out_that_is_still_going(boxes):
    a, b = boxes
    a.add()
    data = a.pack(move_id="m2")
    b.add()
    b.hub.sessions[0].update(isLive=False, processes=[])
    M.mark_moved(SID, "A", state=b.state, move_id="m1", moving=True)
    with pytest.raises(M.MoveError, match="moving it"):
        b.unpack(data)
    assert M.moved_to(SID, state=b.state)["move"] == "m1"


def test_finished_move_leaves_the_source_marked_done_so_bringing_it_back_works(boxes):
    ma, mb = machines(boxes)
    a, b = boxes
    res = run_move(ma, mb)
    assert res["ok"], res
    lock = M.moved_to(SID, state=a.state)
    assert lock and lock.get("state") != "moving"
    b.hub.sessions = [{"id": SID, "tool": "claude", "cwd": b.cwd, "path": os.path.join(b.projects, MAIN),
                       "isLive": False, "processes": []}]
    back = M.move(SID, {"name": "B", "run": mb.run}, {"name": "A", "run": ma.run})
    assert back["ok"], (back["steps"][-1], back.get("state"))
    assert M.moved_to(SID, state=a.state) is None and M.moved_to(SID, state=b.state)


def test_diverged_history_is_refused_before_the_repo_is_touched(boxes):
    # Real run 12-19: the transcript step refused, but the repo had already been carried.
    a, b = boxes
    ma, mb = machines(boxes)
    b.add(text="a\nX\n")
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight", res["steps"][-1]
    assert "both" in res["steps"][-1]["error"]
    assert "carry apply" not in mb.log and "sleep" not in ma.log and "session mark-moved" not in ma.log


def test_destination_with_a_newer_copy_is_refused_before_anything_changes(boxes):
    a, b = boxes
    ma, mb = machines(boxes)
    b.add(text="a\nb\nc\n")
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight", res["steps"][-1]
    assert "newer" in res["steps"][-1]["error"] and "sleep" not in ma.log


def test_destination_with_an_older_copy_still_moves(boxes):
    a, b = boxes
    ma, mb = machines(boxes)
    b.add(text="a\n")
    assert run_move(ma, mb)["ok"]


def test_a_renamed_session_can_still_come_back(boxes):
    # Fable review 12-19: /rename on the other machine changes <sid>/custom-title.json; that must not read as
    # "continued on both machines". The incoming side file wins and the old one is kept as a backup.
    a, b = boxes
    a.add(text="a\nb\nc\n")
    side = os.path.join(a.projects, PDIR, SID, "custom-title.json")
    with open(side, "w") as f:
        f.write('{"customTitle": "renamed there"}')
    data = a.pack()
    b.add(text="a\nb\n")
    with open(os.path.join(b.projects, PDIR, SID, "custom-title.json"), "w") as f:
        f.write('{"customTitle": "old name"}')
    res = b.unpack(data)
    assert res["ok"] and res.get("backups"), res
    with open(os.path.join(b.projects, PDIR, SID, "custom-title.json")) as f:
        assert "renamed there" in f.read()
    with open(os.path.join(res["backups"], PDIR, SID, "custom-title.json")) as f:
        assert "old name" in f.read()


@pytest.mark.parametrize("flag", ["automated", "consultant", "isTemp", "parentId"])
def test_a_session_mixhub_cannot_see_running_is_never_moved(boxes, flag):
    # Fable review 12-19: discovery drops the processes of these (e.g. a `claude -p` run with no id on its command
    # line), so "asleep" means nothing for them.
    a, b = boxes
    ma, mb = machines(boxes)
    a.hub.sessions[0][flag] = "p" if flag == "parentId" else True
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight", res["steps"][-1]
    assert "sleep" not in ma.log and "session mark-moved" not in ma.log


def test_machines_running_different_mixhub_versions_refuse_before_anything_changes(boxes):
    # Fable review 12-19: nothing checked that both machines speak the same move protocol.
    ma, mb = machines(boxes)
    real = mb.run

    def old(args, stdin=None, stdout=None):
        r = real(args, stdin=stdin, stdout=stdout)
        if args[:2] == ["session", "info"]:
            d = json.loads(r.out)
            d.pop("protocol", None)
            return M.Result(r.rc, json.dumps(d), r.err)
        return r
    mb.run = old
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight" and "update it on both" in res["steps"][-1]["error"]
    assert "sleep" not in ma.log


def test_the_bundle_carries_what_the_destination_lacks_so_it_never_fetches(boxes):
    # Fable review 12-19: over ssh the destination has no git credentials; asked first what it has.
    ma, mb = machines(boxes)
    res = run_move(ma, mb)
    assert res["ok"], res["steps"][-1]
    pack = [c for c in ma.calls if c[:2] == ["carry", "pack"]][0]
    assert pack[pack.index("--have") + 1] == "c1,c2"
    assert mb.log.index("carry have") < ma.log.index("session mark-moved")  # asked before anything changed


def test_destination_that_cannot_answer_about_the_repo_refuses_before_anything_changes(boxes):
    ma, mb = machines(boxes, fb={"carry have": (1, "", "boom")})
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight" and "sleep" not in ma.log


def test_destination_folder_that_is_not_a_repo_refuses_before_anything_changes(boxes):
    ma, mb = machines(boxes)
    mb.carry_have = {"ok": True, "exists": True, "isRepo": False, "commits": []}
    res = run_move(ma, mb)
    assert not res["ok"] and res["steps"][-1]["step"] == "preflight" and "sleep" not in ma.log


def test_a_running_move_reports_progress_and_cleans_up(boxes, tmp_path):
    ma, mb = machines(boxes)
    st = str(tmp_path / "mover")
    seen = []

    def run(args, stdin=None, stdout=None):
        if args[:2] == ["session", "unpack"]:
            size = os.fstat(stdin.fileno()).st_size
            os.lseek(stdin.fileno(), size // 2, os.SEEK_SET)
            progress.write()
            seen.append(M.progress_of(SID, st))
            os.lseek(stdin.fileno(), 0, os.SEEK_SET)
        return mb.run(args, stdin=stdin, stdout=stdout)

    with M.Progress(st) as progress:
        res = M.move(SID, {"name": "A", "run": ma.run}, {"name": "B", "run": run}, progress=progress)
        assert res["ok"], res
    assert 45 <= seen[0]["percent"] <= 50
    assert M.progress_of(SID, st) is None
    assert not [n for n in os.listdir(os.path.join(st, "data", "moved")) if "progress" in n]


def test_a_dry_run_and_a_dead_mover_report_no_progress(boxes, tmp_path):
    ma, mb = machines(boxes)
    st = str(tmp_path / "mover")
    with M.Progress(st) as progress:
        M.move(SID, {"name": "A", "run": ma.run}, {"name": "B", "run": mb.run}, dry_run=True, progress=progress)
    assert not os.path.exists(os.path.join(st, "data", "moved"))
    progress = M.Progress(st)
    progress.start(SID)
    now = M.time.time()
    assert M.progress_of(SID, st, now=now) and not M.progress_of(SID, st, now=now + 60)  # killed: goes stale
    progress.__exit__()


def test_a_second_try_while_the_first_is_still_sending_changes_nothing(boxes, monkeypatch):
    # It took over the running move's id; when it failed, it unlocked the source under the first one.
    ma, mb = machines(boxes)
    M.mark_moved(SID, "B", state=boxes[0].state, move_id="first", moving=True)
    monkeypatch.setattr(M, "progress_of", lambda sid: {"at": time.time(), "pid": os.getpid() + 1})
    res = run_move(ma, mb, progress=M.Progress(boxes[0].state))
    assert not res["ok"] and "right now" in res["error"]
    assert "session mark-moved" not in ma.log and M.moved_to(SID, state=boxes[0].state)["move"] == "first"


def test_a_lost_answer_to_the_hand_over_never_suggests_unlocking_both(boxes):
    ma, mb = machines(boxes)
    real = mb.run

    def run(args, stdin=None, stdout=None):
        res = real(args, stdin, stdout)
        return M.Result(255, "", "connection closed") if args[:2] == ["session", "unmark"] else res
    mb.run = run
    res = run_move(ma, mb)
    assert not res["ok"] and M.moved_to(SID, state=boxes[1].state) is None and M.moved_to(SID, state=boxes[0].state)
    assert "re-run the move" in res["state"].lower() and "--incoming" in res["state"]


def test_an_older_copy_set_aside_on_the_destination_is_named_in_the_result(boxes):
    ma, mb = machines(boxes)
    real = mb.run
    mb.run = lambda args, stdin=None, stdout=None: (
        M.Result(0, json.dumps({"ok": True, "changed": True, "recoveryStash": "stash@{0}", "recoveryStashCommit": "abc123"}))
        if args[:2] == ["carry", "apply"] else real(args, stdin, stdout))
    res = run_move(ma, mb)
    assert [s.get("setAside") for s in res["steps"] if s["step"] == "carry"] == ["abc123"]
    assert "abc123" in M.format_move(res)
