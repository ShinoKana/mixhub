"""The web page only looks: what it can read, the two things it can change, and rows that agree with the sidebar."""
import http.server
import json
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

from mixhub import i18n
from mixhub.core import session_rows
from mixhub.hub.hub import Hub
from mixhub.web.handler import Handler

STATIC = Path(__file__).resolve().parents[1] / "mixhub" / "web" / "static"
SID = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
BRIDGE = "session_01AbCdEfGh"


def write_session(home, sid, prompt="fix the parser", reply="done"):
    path = home / f".claude/projects/-work-app/{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user", "cwd": "/work/app", "message": {"role": "user", "content": prompt}},
            {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                              "content": [{"type": "text", "text": reply}]}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.fixture
def hub(tmp_path):
    root = tmp_path / "hub"
    (root / "data").mkdir(parents=True)
    write_session(tmp_path, SID)
    h = Hub(str(tmp_path), str(root))
    h.processes = lambda: []
    h.open_files = lambda _: {}
    return h


def run_claude(hub, sid=SID, status="idle", pid=123, **fields):
    path = Path(hub.home) / f".claude/sessions/{pid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "sessionId": sid, "cwd": "/work/app", "status": status, **fields}))
    hub.processes = lambda: [{"pid": pid, "ppid": 1, "tty": "ttys013", "rss_mb": 100.0, "etime": "01:00", "tool": "claude",
                              "args": ["claude", "--resume", sid], "resident": True}]
    hub._last_proc_table = {pid: {"pid": pid, "ppid": 1, "tty": "ttys013", "args": "claude --resume " + sid}}
    hub.scanned = 0


@pytest.fixture
def call(hub):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.hub = hub
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def request(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}{path}", data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err)

    yield request
    httpd.shutdown()
    httpd.server_close()


def only_row(call):
    status, data = call("/api/sessions")
    assert status == 200 and len(data["sessions"]) == 1
    return data["sessions"][0]


# --- routes -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/api/channels/status", "/api/channels/hooks-config", "/api/doctor",
                                  "/api/handoff/" + SID, "/api/handoff/..%2F..%2FPreferences"])
def test_removed_reads_are_gone(call, hub, path):
    (Path(hub.root) / "Preferences.md").write_text("private")
    status, data = call(path)
    assert status == 404 and "private" not in json.dumps(data)


@pytest.mark.parametrize("path", ["/api/hibernate-idle", "/api/handoff", "/api/sync-rules", "/api/channels/notify"]
                         + [f"/api/sessions/claude/{SID}/{a}" for a in
                            ("send", "focus", "hibernate", "resume", "handoff", "metadata", "close")])
def test_post_changes_nothing_but_pin_and_name(call, hub, path):
    with mock.patch.object(hub, "action") as action:
        assert call(path, {"dry_run": True, "text": "x"})[0] == 404
    action.assert_not_called()


def test_pin_and_rename_still_work(call):
    assert call(f"/api/sessions/claude/{SID}/pin", {"pinned": True})[0] == 200
    assert call(f"/api/sessions/claude/{SID}/rename", {"title": "Parser fix"})[0] == 200
    row = only_row(call)
    assert (row["title"], row["pinned"], row["section"]) == ("Parser fix", True, "pinned")


def test_health_still_answers(call):
    assert call("/api/health")[1]["service"] == "agent-session-hub"


def test_an_open_conversation_brings_its_resume_command(call):
    status, data = call(f"/api/sessions/claude/{SID}")
    assert status == 200 and data["messageCount"] == 2
    assert data["session"]["resumeCommand"] == f"cd /work/app && claude --resume {SID}"


def test_a_session_moved_to_another_machine_has_no_resume_command(call):
    with mock.patch("mixhub.tmux.pool._moved_elsewhere", return_value={"to": "Remote"}):
        assert "resumeCommand" not in call(f"/api/sessions/claude/{SID}")[1]["session"]


# --- what a row says --------------------------------------------------------------------------------------------------

def test_reply_link_for_a_live_session_on_remote_control(call, hub):
    run_claude(hub, bridgeSessionId=BRIDGE, name="secret-name", nameSource="derived",
               messagingSocketPath="/secret/socket", version="9.9.9")
    row = only_row(call)
    assert row["replyUrl"] == "https://claude.ai/code/" + BRIDGE
    assert call(f"/api/sessions/claude/{SID}")[1]["session"]["replyUrl"] == row["replyUrl"]
    text = json.dumps(row)
    for private in ("secret", "9.9.9", "ttys013", "bridgeSessionId", '"pid"', "processes"):
        assert private not in text


@pytest.mark.parametrize("bad", [None, "", "abc", "session_", "session_a/../b", "session_a?x=1", "session_a\n", 7, ["session_a"]])
def test_no_reply_link_without_a_well_formed_id(call, hub, bad):
    run_claude(hub, bridgeSessionId=bad)
    assert "replyUrl" not in only_row(call)


def test_no_reply_link_once_the_process_is_gone(call, hub):
    run_claude(hub, bridgeSessionId=BRIDGE)
    hub.processes = lambda: []
    (Path(hub.root) / "active_working_set.json").write_text(json.dumps({"sessions": ["claude:" + SID]}))
    row = only_row(call)
    assert row["section"] == "active" and "replyUrl" not in row


def test_sections_and_states_follow_the_shared_rules(call, hub):
    # Asleep but still in the working set: Active, as in the sidebar.
    now = time.time()
    seen = Path(hub.root) / "data/seen.json"
    seen.write_text(json.dumps({"schema": 3, "bootstrapAt": now - 100, "seen": {}, "attn": {"claude:" + SID: now - 10}}))
    before = seen.read_bytes()
    base = {"id": SID, "tool": "claude", "title": "t", "updatedAt": now - 10}
    cases = [
        ({"isLive": True, "agentState": "working"}, ("active", "working")),  # new output, but working is never unread
        ({"isLive": True, "agentState": "wait_input"}, ("active", "wait_input")),
        ({"isLive": False, "inWorkingSet": True, "agentState": "done_idle"}, ("active", "unread")),
        ({"isLive": True, "agentState": "done_idle", "interrupted": True}, ("active", "failed")),
        ({"isLive": True, "agentState": "done_idle", "lastUserAt": now}, ("active", "seen")),
        ({"isLive": False, "inWorkingSet": False, "agentState": "dormant"}, ("recent", "seen")),
    ]
    for fields, want in cases:
        listing = {"sessions": [{**base, **fields}], "counts": {}, "host": "h", "warnings": []}
        with mock.patch.object(hub, "listing", return_value=listing):
            row = only_row(call)
        assert (row["section"], row["state"]) == want, fields
    assert seen.read_bytes() == before  # the page never marks anything as read


def test_nothing_is_unread_before_the_terminal_was_ever_opened(call, hub):
    done = {"id": SID, "tool": "claude", "title": "t", "updatedAt": time.time() - 1, "isLive": True, "agentState": "done_idle"}
    with mock.patch.object(hub, "listing", return_value={"sessions": [done], "counts": {}, "host": "h", "warnings": []}):
        assert only_row(call)["state"] == "seen"
    assert not (Path(hub.root) / "data/seen.json").exists()


def test_rows_come_section_by_section_newest_first(call, hub):
    rows = [{"id": i, "tool": "claude", "title": i, "updatedAt": at, **extra} for i, at, extra in (
        ("old-live", 10, {"isLive": True}), ("recent", 90, {}), ("asleep", 50, {"inWorkingSet": True}),
        ("pin-old", 5, {"pinned": True}), ("pin-new", 6, {"pinned": True}))]
    with mock.patch.object(hub, "listing", return_value={"sessions": rows, "counts": {}, "host": "h", "warnings": []}):
        got = call("/api/sessions")[1]["sessions"]
    assert [r["id"] for r in got] == ["pin-new", "pin-old", "asleep", "old-live", "recent"]


def test_the_sidebar_uses_the_same_functions():
    from mixhub.tui.hubtui.attention import AttentionMixin
    from mixhub.tui.hubtui.refresh import RefreshMixin

    app = mock.Mock(selected_idx=-1, sessions=[], _seen_state={"bootstrapAt": 0, "seen": {}, "attn": {}})
    s = {"id": "x", "tool": "claude", "agentState": "done_idle", "updatedAt": 5}
    assert AttentionMixin.is_session_unread(app, s) is True is session_rows.is_unread(s, app._seen_state)
    assert RefreshMixin._session_bucket is session_rows.section_index


# --- assets -----------------------------------------------------------------------------------------------------------

def test_every_asset_the_page_names_is_served(call, hub):
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    names = re.findall(r'(?:src|href)="/([\w.]+)"', html)
    assert len(names) >= 3
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.hub = hub
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        for name in names:
            with urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_port}/{name}") as resp:
                assert resp.status == 200, name
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_each_css_selector_is_written_once():
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.S)
    seen, context, buf = [], [], ""
    for ch in css:
        if ch == "{":
            head = " ".join(buf.split())
            if not head.startswith("@") and not any("keyframes" in c for c in context):
                seen.append((tuple(context), head))
            context.append(head)
            buf = ""
        elif ch == "}":
            context.pop()
            buf = ""
        elif ch == ";":
            buf = ""
        else:
            buf += ch
    assert [s for s in set(seen) if seen.count(s) > 1] == []


def test_no_web_text_is_left_over():
    used = "".join(p.read_text(encoding="utf-8") for p in STATIC.iterdir() if p.suffix in (".js", ".html"))
    keys = set(re.findall(r"web\.[\w.]+", used))
    families = tuple(k for k in keys if k.endswith("."))  # t('web.state.' + state)
    assert len(families) == 3
    for lang in i18n.LANGUAGES:
        assert [k for k in i18n.table(lang) if k.startswith("web.") and k not in keys and not k.startswith(families)] == [], lang


def test_reply_link_text():
    assert [i18n.t("web.reply", lang) for lang in ("en", "zh", "ja")] == ["Reply in Claude", "在 Claude 里回复", "Claude で返信"]


def test_tailscale_serve_lets_in_one_account(hub):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.hub = hub
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    host, me = "box.example.ts.net:8445", "me@example.com"

    def status(user=None, write=False, **headers):
        headers = {"Host": host, **({"Tailscale-User-Login": user} if user else {}), **headers}
        data = b'{"pinned": true}' if write else None
        path = f"/api/sessions/claude/{SID}/pin" if write else "/api/sessions"
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}{path}", data=data,
                                     headers={**headers, **({"Content-Type": "application/json"} if write else {})})
        try:
            with urllib.request.urlopen(req) as res:
                return res.status
        except urllib.error.HTTPError as exc:
            return exc.code

    try:
        assert status(me) == 403  # off unless configured
        httpd.remote = {"host": host, "user": me}
        assert status(me) == 200
        assert status(me, write=True, Origin="https://" + host) == 200
        assert status(me, Origin="https://evil.example") == 403
        assert status("other@example.com") == 403
        assert status() == 403  # tagged devices and direct requests carry no login
        assert status(me, Host="evil.example") == 403
        for broken in ({"host": host}, {"host": host, "user": ""}, {"host": "", "user": me}, "yes", None):
            httpd.remote = broken
            assert status(me) == 403 and status() == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_long_conversation_comes_a_piece_at_a_time(hub, call):
    path = Path(hub.home) / f".claude/projects/-work-app/{SID}.jsonl"
    rows = []
    for n in range(1500):
        rows += [{"type": "user", "cwd": "/work/app", "message": {"role": "user", "content": f"question {n}"}},
                 {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "id": f"t{n}", "input": {"command": "x" * 9000}}]}},
                 {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"answer {n}"}]}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    hub.scanned = 0

    def read(query=""):
        _, data = call(f"/api/sessions/claude/{SID}{query}")
        return data, [m["text"] for m in data["messages"] if m["kind"] == "message"]

    data, texts = read()
    assert texts[-1] == "answer 1499" and "question 0" not in texts and data["more"] is True
    assert len(json.dumps(data)) < 500_000
    assert max(len(m["text"]) for m in data["messages"]) <= 4000
    assert any(m.get("sourceTruncated") for m in data["messages"] if m["role"] == "tool")
    more, longer = read("?tail=1048576")
    assert longer[-len(texts):] == texts and len(longer) > len(texts) and more["more"] is True
    whole, all_texts = read("?tail=33554432")
    assert all_texts[0] == "question 0" and len(all_texts) == 3000 and whole["more"] is False
    for bad in ("?tail=x", "?tail=-1", "?tail=0"):
        assert read(bad)[1] == texts



# --- a slow line ------------------------------------------------------------------------------------------------------

def test_rows_the_page_has_are_sent_as_their_place(call, hub):
    write_session(Path(hub.home), OTHER, prompt="second")
    path = f"/api/sessions/claude/{SID}"
    first, talk = call("/api/sessions")[1], call(path)[1]
    again = call("/api/sessions?have=" + first["version"])[1]
    assert (again["sessions"], again["version"]) == ([0, 1], first["version"])
    assert call(f"{path}?have={talk['version']}")[1]["messages"] == list(range(len(talk["messages"])))
    call(path + "/rename", {"title": "New name"})
    rows = call("/api/sessions?have=" + first["version"])[1]["sessions"]
    assert sorted(type(r).__name__ for r in rows) == ["dict", "int"]
    assert all(isinstance(r, dict) for r in call("/api/sessions?have=unknown")[1]["sessions"])


def test_answers_are_compressed_when_the_browser_takes_it(call, hub):
    import gzip
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.hub = hub
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        for path, word in (("/api/sessions", b"fix the parser"), ("/app.js", b"function route"), ("/i18n.js", b"MIXHUB_I18N")):
            req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}{path}", headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=10) as r:
                assert r.headers["Content-Encoding"] == "gzip" and word in gzip.decompress(r.read())
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_phone_gets_the_start_of_tool_output(hub):
    from mixhub.web.rows import web_conversation
    hub.transcript_window = lambda *a, **k: ([{"role": "tool", "text": "x" * 9000}, {"role": "assistant", "text": "y" * 9000}], False)
    session = hub.get("claude", SID)
    assert [len(m["text"]) for m in web_conversation(hub, session)["messages"]] == [4000, 9000]
    assert [len(m["text"]) for m in web_conversation(hub, session, brief=True)["messages"]] == [300, 9000]


def test_the_pages_own_files_are_not_sent_twice(hub):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.hub = hub
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        with urllib.request.urlopen(base + "/app.js", timeout=10) as r:
            tag = r.headers["ETag"]
        for sent in (tag, "W/" + tag):  # a proxy may weaken it
            with pytest.raises(urllib.error.HTTPError) as unchanged:
                urllib.request.urlopen(urllib.request.Request(base + "/app.js", headers={"If-None-Match": sent}), timeout=10)
            assert unchanged.value.code == 304 and unchanged.value.read() == b""
        with urllib.request.urlopen(base + "/api/sessions", timeout=10) as r:
            assert r.headers["Cache-Control"] == "no-store" and not r.headers["ETag"]
    finally:
        httpd.shutdown()
        httpd.server_close()
