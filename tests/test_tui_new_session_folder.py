"""The folder a new session starts in: default unchanged, recent list, chosen folder reaches local and peer launches."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_tui_peers as _tp  # a module import, so pytest doesn't collect PeersTuiTest twice

HOME = os.path.expanduser("~")


class FolderTest(unittest.TestCase):
    def setUp(self):
        self.h = _tp.PeersTuiTest("setUp")  # reuse its isolated Hub / FakeTmux / no-poller app builder
        self.h.setUp()
        self.temp = self.h.temp
        self.addCleanup(self.temp.cleanup)
        self.make = self.h.make
        self.d = Path(self.temp.name) / "dirs"
        self.dirs = []
        for n in ("a", "b", "c"):
            (self.d / n).mkdir(parents=True)
            self.dirs.append(str(self.d / n))

    def app_with(self, rows, peers=False):
        app = self.make(peers=peers)
        app.sessions = rows
        return app

    def srow(self, i, cwd, age, **kw):
        return {"id": f"s{i}", "tool": "claude", "cwd": cwd, "updatedAt": time_ago(age), **kw}

    def launch(self, app, key="claude"):
        from mixhub.tui.hubtui import actions as _act
        with patch.dict(_act._NEW_HUBPOOL_SESSIONS, clear=False), patch("subprocess.run") as run, patch.object(app, "_ensure_hubpool_ready"), \
                patch.dict(os.environ, {"TMUX": "x,1,0"}), patch("mixhub.tui.hubtui.actions._workspace"), \
                patch("mixhub.tui.hubtui.actions._outer"), patch("mixhub.tui.hubtui.actions._headers"), \
                patch("mixhub.tui.hubtui.actions._pool"), patch("mixhub.tui.hubtui.actions._commands"), \
                patch.object(app, "_write_active_selection"), patch.object(app, "_mark_session_seen"):
            app._launch_new_agent_session(key)
        return [c.args[0] for c in run.call_args_list if c.args and "new-window" in c.args[0]]

    def test_default_folder_unchanged(self):
        app = self.app_with([self.srow(1, self.dirs[0], 5)])
        app.selected_idx = -1
        self.assertEqual(app._new_session_folder(), os.getcwd())  # no session selected: MixHub's own cwd
        app.selected_idx = 0
        self.assertEqual(app._new_session_folder(), self.dirs[0])
        self.assertEqual(app.menu_session_items()[-1][0], "folder")

    def test_recent_order_dedupe_cap_and_home(self):
        rows = [self.srow(1, self.dirs[0], 50), self.srow(2, self.dirs[1], 10), self.srow(3, self.dirs[0], 5),
                self.srow(4, "/nope/missing", 1), self.srow(5, HOME, 2), self.srow(6, self.dirs[2], 20, _peer={"name": "Remote"})]
        app = self.app_with(rows)
        self.assertEqual(app.recent_folders(), [self.dirs[0], self.dirs[1], HOME])
        many = []
        for i in range(12):
            p = self.d / f"x{i}"
            p.mkdir()
            many.append(self.srow(i, str(p), i))
        out = self.app_with(many).recent_folders()
        self.assertEqual(len(out), 8)
        self.assertEqual(out[-1], HOME)
        self.assertEqual(out[0], str(self.d / "x0"))

    def test_folder_list_pick_and_launch_uses_it(self):
        app = self.app_with([self.srow(1, self.dirs[0], 5), self.srow(2, self.dirs[1], 9)])
        app.selected_idx = 0
        app._new_session_menu = True
        app._launch_new_agent_session("folder")
        self.assertTrue(app._new_session_menu)
        keys = [r[0] for r in app.menu_session_items()]
        self.assertEqual(keys[:2], ["folder:0", "folder:1"])
        app._launch_new_agent_session("folder:1")
        self.assertEqual([r[0] for r in app.menu_session_items()][-1], "folder")
        self.assertIn("b ▾", app.new_folder_label())
        calls = self.launch(app)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index("-c") + 1], self.dirs[1])
        self.assertIsNone(app._new_folder)  # one launch only

    def test_untouched_launch_uses_selected_session_folder(self):
        app = self.app_with([self.srow(1, self.dirs[0], 5)])
        app.selected_idx = 0
        calls = self.launch(app)
        self.assertEqual(calls[0][calls[0].index("-c") + 1], self.dirs[0])

    def test_peer_launch_passes_chosen_folder_in_one_ssh_call(self):
        # One ssh into the new window, like the default launch: the TUI never waits on the network, and a folder
        # the peer lacks makes the remote `mixhub new` fail inside that window, where the user sees why.
        app = self.app_with([self.srow(1, self.dirs[0], 5)], peers=True)
        app._new_folder = HOME + "/smc-gone"
        with patch("subprocess.run") as run, patch.object(app, "_open_peer_window", return_value=True) as opn:
            app._launch_new_agent_session("peer-new:Remote:claude")
        run.assert_not_called()
        import shlex
        argv = opn.call_args.args[1]
        self.assertIn("remote", argv)
        inner = shlex.split(argv[-1])[-1]  # what the peer's login shell runs
        self.assertEqual(shlex.split(inner), ["mixhub", "new", "claude", "--cwd", "~/smc-gone", "--attach"])
        self.assertIsNone(app._new_folder)

    def test_peer_launch_uses_the_folder_the_label_shows(self):
        # The card says `in <folder>`; the session on Remote must start there, chosen or not.
        app = self.app_with([self.srow(1, HOME, 5)], peers=True)
        app.selected_idx = 0
        self.assertEqual(app.new_folder_label(), "in ~ ▾")
        with patch.object(app, "_open_peer_window", return_value=True) as opn:
            app._launch_new_agent_session("peer-new:Remote:claude")
        import shlex
        inner = shlex.split(opn.call_args.args[1][-1])[-1]
        self.assertEqual(shlex.split(inner), ["mixhub", "new", "claude", "--cwd", "~", "--attach"])
        app = self.app_with([self.srow(1, self.dirs[0], 5)], peers=True)
        app.selected_idx = 0
        with patch.object(app, "_open_peer_window", return_value=True) as opn:
            app._launch_new_agent_session("peer-new:Remote:claude")
        self.assertIn(self.dirs[0], opn.call_args.args[1][-1])


def time_ago(s):
    import time
    return time.time() - s


if __name__ == "__main__":
    unittest.main()
