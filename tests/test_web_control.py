"""Writing from the web page: off unless asked for, never into a menu or behind unsent text, never twice."""
import http.server
import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from mixhub.web.control import Control, Refused
from mixhub.web.handler import Handler

RULE = "─" * 60
IDLE = f"⏺ done\n{RULE}\n❯ \n{RULE}\n  ? for shortcuts\n"
DRAFT = IDLE.replace("❯ ", "❯ half a thought")
WORKING = f"✻ Baking… (12s · esc to interrupt)\n{RULE}\n❯ \n{RULE}\n"
MENU = "Bash command\n  rm notes.txt\nDo you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel\n"
SESSION = {"id": "s1", "tool": "claude", "processes": [{"tty": "ttys009"}]}


class Pane:
    """A pool with one window on ttys009; `screens` are shown one after another, the last one stays."""
    def __init__(self, *screens):
        self.screens, self.typed, self.now, self.opened = list(screens), [], 0.0, []

    def tmux(self, *args):
        out = ""
        if args[:2] == ("list-panes", "-a"):
            out = "%8 /dev/ttys008\n%9 /dev/ttys009\n"
        elif args[0] == "list-panes":
            out = "2 %8\n47 %9\n"
        elif args[0] == "capture-pane":
            out = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        elif args[0] == "send-keys":
            assert args[1:3] == ("-t", "%9")
            self.typed.append(args[3:])
        return SimpleNamespace(returncode=0, stdout=out)

    def control(self, opened=None):
        def open_window(sid):
            self.opened.append(sid)
            return opened or {"ok": True, "window": "w-claude-s1", "state": "resumed"}

        def sleep(s):
            self.now += s
        return Control(self.tmux, open_window, sleep, lambda: self.now)


def pasted(text):
    return [("-l", "--", f"\x1b[200~{text}\x1b[201~"), ("Enter",)]


def refusal(fn, *args):
    with pytest.raises(Refused) as e:
        fn(*args)
    return e.value.code


def test_a_message_is_pasted_whole_then_entered_and_a_retry_does_not_repeat_it():
    p = Pane(IDLE)
    c = p.control()
    c.send(SESSION, "line one\r\nline \x1b[201~two", "id1")
    assert p.typed == pasted("line one\nline [201~two")
    c.send(SESSION, "line one\nline two", "id1")
    assert len(p.typed) == 2 and not p.opened


@pytest.mark.parametrize("screen,code", [(MENU, "menu"), (DRAFT, "draft"), ("starting", "no_box")])
def test_nothing_is_typed_into_a_menu_a_draft_or_no_box(screen, code):
    p = Pane(screen)
    assert refusal(p.control().send, SESSION, "yes", "id1") == code
    assert p.typed == []


def test_a_working_claude_takes_a_message_and_a_working_gemini_does_not():
    p = Pane(WORKING)
    p.control().send(SESSION, "also this")
    assert p.typed == pasted("also this")
    q = Pane(WORKING)
    assert refusal(q.control().send, {**SESSION, "tool": "agy"}, "x") == "working" and q.typed == []


def test_a_sleeping_session_is_woken_and_waited_for():
    asleep = {**SESSION, "processes": []}
    p = Pane("", "loading", IDLE)
    p.control().send(asleep, "hello")
    assert p.opened == ["s1"] and p.typed == pasted("hello")
    assert refusal(Pane("").control().send, asleep, "hello") == "no_box", "gives up in the end"
    assert refusal(Pane(IDLE).control({"ok": False, "error": "moved"}).send, asleep, "x") == "moved"


def test_a_key_only_reaches_the_menu_it_was_meant_for():
    p = Pane(MENU)
    c = p.control()
    menu = c.screen(SESSION)["menu"]
    assert menu
    c.press(SESSION, "1", menu)
    assert p.typed == [("1",)]
    p.screens = [MENU.replace("notes.txt", "everything")]
    assert refusal(c.press, SESSION, "1", menu) == "changed"
    p.screens = [IDLE]
    assert refusal(c.press, SESSION, "enter", menu) == "changed"
    c.press(SESSION, "esc", "")
    assert p.typed == [("1",), ("Escape",)]
    with pytest.raises(ValueError):
        c.press(SESSION, "C-c", "")
    assert refusal(c.press, {**SESSION, "processes": []}, "esc", "") == "asleep"


@pytest.fixture
def call():
    pane, hub = Pane(MENU), SimpleNamespace(get=lambda tool, sid, force=False: SESSION)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.hub, httpd.control = hub, pane.control()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def request(path, body=None, **headers):
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/api/sessions/claude/s1/{path}",
                                     None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err)
    request.httpd, request.pane = httpd, pane
    yield request
    httpd.shutdown()
    httpd.server_close()


def test_routes(call):
    status, screen = call("screen")
    assert status == 200 and screen["live"] and "1. Yes" in screen["text"]
    status, refused = call("send", {"text": "x", "id": "a"})
    assert (status, refused["code"]) == (409, "menu")
    assert call("key", {"key": "1", "menu": screen["menu"]})[0] == 200
    assert call("screen", Origin="https://evil.example")[0] == 403
    assert call.pane.typed == [("1",)]
    call.httpd.control = None
    assert [call("screen")[0], call("send", {"text": "x"})[0], call("key", {"key": "1"})[0]] == [404, 404, 404]


def test_a_menus_answers_are_named_for_buttons():
    assert Pane(MENU).control().screen(SESSION)["choices"] == [{"key": "1", "label": "Yes"}, {"key": "2", "label": "No"}]
    assert Pane(IDLE).control().screen(SESSION)["choices"] == []


def test_a_message_whose_enter_failed_is_not_reported_as_sent_and_a_retry_only_presses_enter():
    p = Pane(IDLE)
    c, real = p.control(), p.tmux
    c.tmux = lambda *a: SimpleNamespace(returncode=1, stdout="") if a[-1] == "Enter" else real(*a)
    assert refusal(c.send, SESSION, "go on", "id1") == "not_entered"
    c.tmux, p.screens = real, [IDLE.replace("❯ ", "❯ go on")]
    assert c.send(SESSION, "go on", "id1") == {"ok": True}
    assert p.typed == pasted("go on")
    c.send(SESSION, "go on", "id1")
    assert len(p.typed) == 2


def test_enter_is_held_back_when_a_menu_came_up_after_the_paste():
    p = Pane(IDLE, MENU)
    assert refusal(p.control().send, SESSION, "go on", "id1") == "not_entered"
    assert p.typed == pasted("go on")[:1]


def test_a_key_waits_until_the_message_being_typed_is_entered():
    p = Pane(IDLE)
    c, pressed = p.control(), []

    def sleep(s):  # between the paste and its Enter
        t = threading.Thread(target=lambda: pressed.append(c.press(SESSION, "clear", "")))
        t.start()
        t.join(0.2)
    c.sleep = sleep
    c.send(SESSION, "go on", "id1")
    for _ in range(100):
        if pressed:
            break
        threading.Event().wait(0.02)
    assert p.typed == [*pasted("go on"), ("C-u",)]


def test_an_option_the_page_does_not_have_is_refused_not_ignored(call):
    call.pane.screens = [IDLE]
    assert call("send", {"text": ".", "dry_run": True})[0] == 400
    assert call.pane.typed == []


def test_what_is_typed_goes_by_who_runs_on_the_terminal_now(call):
    asked = []
    call.httpd.hub.get = lambda tool, sid, force=False: asked.append(force) or SESSION
    call("key", {"key": "1", "menu": ""})
    assert asked == [True]
