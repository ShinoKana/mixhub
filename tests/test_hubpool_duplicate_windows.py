"""Opening a session whose `hubpool` window exists never starts a second copy, even when the name is ambiguous.

tmux can't select a window by name once two windows share it ("can't find window"). When the TG delivery script and
a Resume click both opened the same session, every later click took that failure for "no window" and started one more
`claude --resume` of the same session.
"""
import os
import unittest
from unittest import mock

from mixhub.tmux import pool

SID = "7501e2bb-e3ae-4747-ab6b-3b7da4fc0586"
WNAME = f"w-claude-{SID[:12]}"


class FakeTmux:
    """A `tmux -L hubpool` window table that resolves `-t` targets the way tmux does."""

    def __init__(self, names, sessions=("pool", "pool-view-2")):
        self.sessions = set(sessions)
        self.windows = [(f"@{i}", name) for i, name in enumerate(names, 1)]
        self.ps_tty = {}  # pid -> terminal; window @N runs on ttys00N
        self.calls = []

    def _resolve(self, target):
        name = target.split(":", 1)[-1]
        if name.startswith("@"):
            return [w for w in self.windows if w[0] == name]
        return [w for w in self.windows if w[1] == name]

    def run(self, argv, **kwargs):
        args = list(argv[3:]) if argv[:3] == ["tmux", "-L", "hubpool"] else list(argv)
        self.calls.append(args)
        out, rc = "", 0
        if args[:1] == ["ps"]:
            tty = self.ps_tty.get(int(args[args.index("-p") + 1]))
            return mock.Mock(returncode=0 if tty else 1, stdout=f"{tty}\n" if tty else "", stderr="")
        target = args[args.index("-t") + 1].split(":", 1)[0] if "-t" in args else "pool"
        if target not in self.sessions:
            rc = 1
        elif args[:1] == ["list-windows"]:
            fmt = args[args.index("-F") + 1]
            out = "".join(fmt.replace("#{window_id}", wid).replace("#{window_name}", name) + "\n"
                          for wid, name in self.windows)
        elif args[:1] == ["list-panes"]:
            fmt = args[args.index("-F") + 1]
            out = "".join(fmt.replace("#{pane_tty}", f"/dev/ttys00{wid[1:]}").replace("#{window_id}", wid)
                          .replace("#{window_name}", name) + "\n" for wid, name in self.windows)
        elif args[:1] == ["rename-window"]:
            wid = args[args.index("-t") + 1].split(":", 1)[-1]
            self.windows = [(w, args[-1] if w == wid else n) for w, n in self.windows]
        elif args[:1] == ["select-window"]:
            rc = 0 if len(self._resolve(args[args.index("-t") + 1])) == 1 else 1
        elif args[:1] == ["new-window"]:
            wid = f"@{len(self.windows) + 1}"
            self.windows.append((wid, args[args.index("-n") + 1]))
            out = wid + "\n" if "-P" in args else ""
        return mock.Mock(returncode=rc, stdout=out, stderr="")

    def new_windows(self):
        return [c for c in self.calls if c[:1] == ["new-window"]]


class DuplicateWindowTest(unittest.TestCase):
    def activate(self, tmux, processes=(), **kw):
        session = {"id": SID, "tool": "claude", "cwd": "/tmp", "processes": list(processes)}
        with mock.patch.object(pool.subprocess, "run", side_effect=tmux.run), \
                mock.patch.object(pool.subprocess, "Popen"), \
                mock.patch.object(pool._headers, "ensure_hubpool_window_header"), \
                mock.patch.object(pool, "_enforce_hubpool_header_height", create=True), \
                mock.patch.object(pool, "find_hubpool_window_for_session", return_value=None):
            return pool.activate_session_in_hubpool(session, "hub", force_takeover=True, focus_outer=False, **kw)

    def test_two_windows_with_the_same_name_are_reused_not_joined_by_a_third(self):
        tmux = FakeTmux(["reader", WNAME, WNAME])
        self.assertTrue(self.activate(tmux))
        self.assertEqual(tmux.new_windows(), [])
        self.assertIn(["select-window", "-t", "pool:@2"], [c[:3] for c in tmux.calls])

    def test_a_second_view_selects_the_window_in_its_own_session(self):
        tmux = FakeTmux(["reader", WNAME])
        with mock.patch.dict(os.environ, {"HUB_POOL_SESSION": "pool-view-2"}):
            self.assertTrue(self.activate(tmux))
        self.assertIn(["select-window", "-t", "pool-view-2:@2"], [c[:3] for c in tmux.calls])

    def test_a_view_that_is_gone_is_rebuilt_instead_of_starting_the_session_again(self):
        # A dropped connection ends that view; its sidebar stays, and each click used to start one more copy.
        tmux = FakeTmux(["reader", WNAME], sessions=["pool"])

        def rebuild(outer, view):
            self.assertEqual((outer, view), ("hub", "pool-view-2"))
            tmux.sessions.add(view)
        with mock.patch.dict(os.environ, {"HUB_POOL_SESSION": "pool-view-2"}), \
                mock.patch.object(pool._workspace, "ensure_outer_dual_pane_layout", side_effect=rebuild) as built:
            self.assertTrue(self.activate(tmux))
            self.assertTrue(self.activate(tmux))
        built.assert_called_once()
        self.assertEqual(tmux.new_windows(), [])
        self.assertIn(["select-window", "-t", "pool-view-2:@2"], [c[:3] for c in tmux.calls])

    def test_a_window_that_cannot_be_selected_is_still_not_started_twice(self):
        tmux = FakeTmux(["reader", WNAME], sessions=["pool"])
        with mock.patch.dict(os.environ, {"HUB_POOL_SESSION": "pool-view-2"}), \
                mock.patch.object(pool._workspace, "ensure_outer_dual_pane_layout"):
            self.assertTrue(self.activate(tmux))
        self.assertEqual(tmux.new_windows(), [])

    def test_a_session_running_in_a_window_of_another_name_is_shown_there(self):
        # `claude --resume X --fork-session` in a window someone named by hand: it was opened a second time.
        tmux = FakeTmux(["reader", "my fork"])
        tmux.ps_tty = {77: "ttys002"}
        running = [{"pid": 77, "tty": "ttys002", "resident": True}]
        self.assertTrue(self.activate(tmux, running))
        self.assertEqual(tmux.new_windows(), [])
        self.assertIn(["select-window", "-t", "pool:@2"], [c[:3] for c in tmux.calls])
        self.assertEqual(tmux.windows[1], ("@2", WNAME))

    def test_a_window_named_after_the_session_before_clear_is_reused_under_its_name(self):
        tmux = FakeTmux(["reader", "w-claude-0ther000-aaa"])
        tmux.ps_tty = {77: "ttys002"}
        self.assertTrue(self.activate(tmux, [{"pid": 77, "tty": "ttys002", "resident": True}]))
        self.assertEqual(tmux.new_windows(), [])
        self.assertEqual(tmux.windows[1], ("@2", "w-claude-0ther000-aaa"))

    def test_a_terminal_since_reused_by_another_session_is_not_taken(self):
        tmux = FakeTmux(["reader", "someone else"])
        self.assertTrue(self.activate(tmux, [{"pid": 77, "tty": "ttys002", "resident": True}]))
        self.assertEqual(len(tmux.new_windows()), 1)
        self.assertEqual(tmux.windows[1], ("@2", "someone else"))

    def test_a_background_start_selects_nothing(self):
        for windows in (["reader"], ["reader", WNAME]):
            tmux = FakeTmux(windows)
            self.assertTrue(self.activate(tmux, select=False))
            self.assertTrue(all("-d" in c for c in tmux.new_windows()))
            self.assertEqual([c for c in tmux.calls if c[:1] == ["select-window"]], [])

    def test_a_missing_window_is_created_once_and_selected_by_id(self):
        tmux = FakeTmux(["reader"])
        self.assertTrue(self.activate(tmux))
        self.assertEqual(len(tmux.new_windows()), 1)
        # A same-named window opened meanwhile by another process must not make this selection ambiguous
        self.assertIn(["select-window", "-t", "pool:@2"], [c[:3] for c in tmux.calls])


if __name__ == "__main__":
    unittest.main()
