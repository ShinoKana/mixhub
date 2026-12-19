"""A session moved to the other machine must not be resumed here too: that would fork one conversation in two."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mixhub.move import session_move as M
from mixhub.tmux import pool as P

SID = "0f1e2d3c-4b5a-4968-8776-655443322110"


class MovedGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = self.tmp.name
        p = patch("mixhub.core.paths.ensure_state_root", return_value=Path(self.state))
        p.start()
        self.addCleanup(p.stop)

    def test_activate_refuses_a_session_moved_away_and_starts_nothing(self):
        M.mark_moved(SID, "Remote", state=self.state)
        app = MagicMock()
        run, calls = self._fake_tmux(["reader"])
        with patch.object(P.subprocess, "run", run):
            ok = P.activate_session_in_hubpool({"id": SID, "tool": "claude", "cwd": "/"}, "outer", app=app)
        self.assertFalse(ok)
        self.assertTrue(all("list-windows" in c for c in calls))
        app._ensure_hubpool_ready.assert_not_called()
        self.assertIn("Remote", app.status_msg)

    def test_activate_refuses_when_only_a_stale_cached_window_name_is_left(self):
        # The cache still lists the old window, but tmux no longer has it: resuming would start a second copy.
        M.mark_moved(SID, "Remote", state=self.state)
        app = MagicMock()
        stale = "w-claude-" + SID[:12]
        P._HUBPOOL_WINS_CACHE["wins"] = {stale}
        self.addCleanup(P._HUBPOOL_WINS_CACHE.pop, "wins", None)
        probe = MagicMock(return_value=MagicMock(returncode=0, stdout="reader\n", stderr=""))
        with patch.object(P.subprocess, "run", probe):
            ok = P.activate_session_in_hubpool({"id": SID, "tool": "claude", "cwd": "/"}, "outer", app=app)
        self.assertFalse(ok)
        self.assertFalse(any("new-window" in (c.args[0] if c.args else []) for c in probe.call_args_list))
        self.assertIn("Remote", app.status_msg)

    def _fake_tmux(self, windows, select_rc=0, new_rc=0):
        """A tmux stand-in: `windows` is what list-windows reports right now."""
        calls = []

        def run(args, **kw):
            calls.append(list(args))
            out = ""
            if "list-windows" in args:
                fmt = args[args.index("-F") + 1]
                out = "".join((f"@{i} {w}\n" if "window_id" in fmt else f"{w}\n") for i, w in enumerate(windows, 1))
            rc = 0
            if "select-window" in args:
                rc = select_rc
            if "new-window" in args:
                rc = new_rc
                out = "@9\n" if rc == 0 else ""
            return MagicMock(returncode=rc, stdout=out, stderr="")
        return run, calls

    def test_moved_with_fresh_cache_but_window_gone_refuses(self):
        # Cache is < 0.25 s old and still lists the window; tmux no longer has it.
        import time
        M.mark_moved(SID, "Remote", state=self.state)
        w = "w-claude-" + SID[:12]
        P._HUBPOOL_WINS_CACHE.update({"ts": time.monotonic(), "wins": {w}})
        self.addCleanup(P._HUBPOOL_WINS_CACHE.update, {"ts": 0.0, "wins": set()})
        run, calls = self._fake_tmux(["reader"])
        app = MagicMock()
        with patch.object(P.subprocess, "run", run):
            ok = P.activate_session_in_hubpool({"id": SID, "tool": "claude", "cwd": "/"}, "outer", app=app)
        self.assertFalse(ok)
        self.assertFalse(any("new-window" in c for c in calls))
        self.assertIn("Remote", app.status_msg)

    def test_moved_window_exists_but_select_fails_never_creates(self):
        M.mark_moved(SID, "Remote", state=self.state)
        w = "w-claude-" + SID[:12]
        P._HUBPOOL_WINS_CACHE.update({"ts": 0.0, "wins": set()})
        run, calls = self._fake_tmux(["reader", w], select_rc=1)
        app = MagicMock()
        with patch.object(P.subprocess, "run", run):
            ok = P.activate_session_in_hubpool({"id": SID, "tool": "claude", "cwd": "/"}, "outer", app=app)
        self.assertFalse(ok)
        self.assertFalse(any("new-window" in c for c in calls))
        self.assertIn("Remote", app.status_msg)

    def test_moved_window_exists_and_selects(self):
        M.mark_moved(SID, "Remote", state=self.state)
        w = "w-claude-" + SID[:12]
        P._HUBPOOL_WINS_CACHE.update({"ts": 0.0, "wins": set()})
        run, calls = self._fake_tmux(["reader", w])
        with patch.object(P.subprocess, "run", run), patch.object(P._headers, "ensure_hubpool_window_header"), \
                patch.object(P.subprocess, "Popen"), patch.object(P._outer, "focus_outer_right_pane"):
            ok = P.activate_session_in_hubpool({"id": SID, "tool": "claude", "cwd": "/"}, "outer", app=None)
        self.assertTrue(ok)
        self.assertFalse(any("new-window" in c for c in calls))

    def test_moved_window_left_with_only_its_header_is_not_given_a_new_cli(self):
        # The CLI pane exited, the `--header` pane stayed: re-attaching the header would respawn `claude --resume`.
        M.mark_moved(SID, "Remote", state=self.state)
        w = "w-claude-" + SID[:12]
        P._HUBPOOL_WINS_CACHE.update({"ts": 0.0, "wins": set()})
        run, calls = self._fake_tmux(["reader", w])

        def run_header_only(args, **kw):
            res = run(args, **kw)
            if "list-panes" in args:
                res.stdout = "%1|0|2|mixhub --header claude x|/\n"
            return res
        with patch.object(P.subprocess, "run", run_header_only), patch.object(P.subprocess, "Popen"), \
                patch.object(P._outer, "focus_outer_right_pane"):
            P.activate_session_in_hubpool({"id": SID, "tool": "claude", "cwd": "/"}, "outer", app=None)
        self.assertFalse(any(c[1:3] == ["-L", "hubpool"] and ("split-window" in c or "new-window" in c)
                             for c in calls))

    def test_failed_new_window_is_not_recorded_in_the_cache(self):
        P._HUBPOOL_WINS_CACHE.update({"ts": 0.0, "wins": set()})
        self.addCleanup(P._HUBPOOL_WINS_CACHE.update, {"ts": 0.0, "wins": set()})
        run, calls = self._fake_tmux(["reader"], new_rc=1)
        s = {"id": SID, "tool": "claude", "cwd": "/"}
        with patch.object(P.subprocess, "run", run), patch.object(P._headers, "ensure_hubpool_window_header"), \
                patch.object(P, "_enforce_hubpool_header_height"), patch.object(P._outer, "focus_outer_right_pane"), \
                patch.object(P, "interactive_resume_cmd", return_value=["claude", "--resume", SID]), \
                patch.object(P._commands, "_build_hubpool_cli_wrapper_cmd", return_value="true"):
            P.activate_session_in_hubpool(s, "outer", app=None)
        self.assertTrue(any("new-window" in c for c in calls))
        self.assertNotIn("w-claude-" + SID[:12], P._HUBPOOL_WINS_CACHE["wins"])

    def test_activate_unaffected_without_a_marker(self):
        self.assertIsNone(P._moved_elsewhere({"id": SID, "tool": "claude"}))

    def test_marker_cleared_by_bringing_it_back(self):
        M.mark_moved(SID, "Remote", state=self.state)
        self.assertEqual(P._moved_elsewhere({"id": SID, "tool": "claude"})["to"], "Remote")
        M.clear_moved(SID, state=self.state)
        self.assertIsNone(P._moved_elsewhere({"id": SID, "tool": "claude"}))

    def test_open_reports_moved(self):
        from mixhub.move import remote_cmds as R
        M.mark_moved(SID, "Remote", state=self.state)
        hub = MagicMock()
        hub.discover.return_value = {"claude:" + SID: {"id": SID}}
        hub.resolve_session_id.return_value = {"id": SID, "tool": "claude", "isLive": False, "processes": []}
        d = R.Deps(hub=lambda: hub, find_window=lambda sid: None, activate=MagicMock(), tmux=MagicMock(),
                   ensure_pool=MagicMock(), header=MagicMock(), hooks=MagicMock())
        res = R.open_session(SID, d)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "moved")
        self.assertEqual(res["movedTo"], "Remote")
        d.activate.assert_not_called()

    def test_web_resume_refuses_a_moved_session(self):
        from mixhub.hub.hub import Hub
        M.mark_moved(SID, "Remote", state=self.state)
        hub = Hub.__new__(Hub)
        with patch.object(Hub, "get", return_value={"id": SID, "tool": "claude", "cwd": "/", "isLive": False,
                                                       "processes": []}), \
                patch("mixhub.hub.actions.run") as run:
            with self.assertRaises(ValueError) as cm:
                hub.action("claude", SID, "resume", {})
        self.assertIn("Remote", str(cm.exception))
        run.assert_not_called()


    def test_renaming_a_moved_session_never_writes_into_its_locked_transcript(self):
        # Fable review 12-19: the rename appended to the locked copy, which then looked "continued here".
        from mixhub.hub.hub import Hub
        M.mark_moved(SID, "Remote", state=self.state)
        hub = Hub.__new__(Hub)
        with patch.object(Hub, "get", return_value={"id": SID, "tool": "claude", "cwd": "/", "path": "/x.jsonl",
                                                       "isLive": False, "processes": []}), \
                patch.object(Hub, "state", return_value={"sessions": {}}), \
                patch.object(Hub, "save") as save, \
                patch.object(Hub, "_sync_native_rename") as native:
            res = hub.action("claude", SID, "rename", {"title": "new name"})
        self.assertTrue(res["ok"])
        save.assert_called_once()
        native.assert_not_called()

    def test_headless_send_refuses_a_moved_session(self):
        from mixhub.hub import send as S
        M.mark_moved(SID, "Remote", state=self.state)
        ran = []
        with patch.object(S, "find_controlled_tmux_pane", return_value=None):
            res = S.send_to_session({"id": SID, "tool": "claude", "cwd": "/", "isLive": False, "processes": []},
                                    "hi", allow_headless_exec=True, headless_runner=lambda c, d: ran.append(c))
        self.assertFalse(res["ok"])
        self.assertIn("Remote", res.get("message", ""))
        self.assertEqual(ran, [])


if __name__ == "__main__":
    unittest.main()
