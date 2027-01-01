"""One reader window serves every workspace view: a second `mixhub` terminal (`hub-2`) must still show previews."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import tui


class ReaderFollowsAnyViewTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name)
        self.root = home / "hub"
        (self.root / "data").mkdir(parents=True)
        self.hub = server.Hub(str(home), str(self.root))
        self.hub.processes = lambda: []
        self.hub.open_files = lambda _: {}
        self.data = self.root / "data"
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "HUB_OUTER_SESSION", "HUB_POOL_SESSION")}
        p = patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def make(self, **kw):
        scr = MagicMock()
        scr.getmaxyx.return_value = (30, 100)
        with patch.object(tui.HubTUI, "_init_colors"):
            return tui.HubTUI(scr, hub_instance=self.hub, caf=MagicMock(), seen_path=str(self.data / "seen.json"), **kw)

    def put(self, name, sid, ago):
        path = self.data / name
        path.write_text(json.dumps({"tool": "claude", "id": sid, "title": sid}), encoding="utf-8")
        t = time.time() - ago
        os.utime(path, (t, t))
        return path

    def test_reader_follows_the_view_that_clicked_last(self):
        reader = self.make(reader_only=True)
        main = self.put("active_selection.json", "main-pick", ago=60)
        second = self.put("active_selection_hub-2.json", "second-pick", ago=1)
        self.assertEqual(Path(reader._active_selection_path()), second)
        os.utime(main, None)  # the first terminal clicks again
        self.assertEqual(Path(reader._active_selection_path()), main)

    def test_reader_with_only_the_first_view_is_unchanged(self):
        reader = self.make(reader_only=True)
        self.assertEqual(Path(reader._active_selection_path()), self.data / "active_selection.json")

    def preview(self, returncode):
        """A sidebar click on a sleeping session, then the reader's turn: every tmux step in order."""
        sidebar, reader, steps = self.make(sidebar_only=True), self.make(reader_only=True), []
        sidebar.sessions, sidebar.selected_idx = [{"id": "s1", "tool": "claude", "title": "s1", "cwd": "/"}], 0
        reader.draw = lambda: steps.append("draw")

        def run(cmd, **kw):
            steps.append(" ".join(c for c in cmd if c in ("select-window", "select-pane", "kill-window")))
            return MagicMock(returncode=returncode, stdout="", stderr="")

        with patch.dict(os.environ, {"TMUX": "/x,1,0"}), patch("subprocess.run", run), patch("subprocess.Popen") as popen, \
                patch("mixhub.tmux.outer.get_outer_hub_pane_ids", return_value=("%1", "%2")), \
                patch("mixhub.tmux.pool.find_hubpool_window_for_session", return_value=None):
            sidebar._on_sidebar_selection_changed(focus=True)
            early = [c for c in popen.call_args_list if "select-pane" in c.args[0] and "-T" not in c.args[0]]
            steps.clear()
            reader._sync_reader_selection()
        return early, [x for x in steps if x]

    def test_a_preview_gets_the_keyboard_only_once_it_is_on_screen(self):
        early, steps = self.preview(0)
        self.assertEqual(early, [])
        self.assertEqual(steps[-3:], ["draw", "select-window", "select-pane"])

    def test_a_preview_that_never_showed_does_not_get_the_keyboard(self):
        self.assertNotIn("select-pane", self.preview(1)[1])

    def test_sidebars_keep_their_own_file(self):
        self.put("active_selection_hub-2.json", "second-pick", ago=1)
        self.put("active_selection.json", "main-pick", ago=60)
        self.assertEqual(Path(self.make(sidebar_only=True)._active_selection_path()), self.data / "active_selection.json")
        with patch.dict(os.environ, {"HUB_OUTER_SESSION": "hub-2"}):
            self.assertEqual(Path(self.make(sidebar_only=True)._active_selection_path()),
                             self.data / "active_selection_hub-2.json")

    def test_a_click_in_the_second_view_switches_that_views_reader(self):
        """The shared reader used to select `pool:reader`, so a preview picked in `hub-2` showed up in `hub` and the
        second terminal stayed on whatever session it was showing."""
        with patch.dict(os.environ, {"HUB_OUTER_SESSION": "hub-2", "HUB_POOL_SESSION": "pool-view-2"}):
            side = self.make(sidebar_only=True)
            side._write_active_selection({"tool": "claude", "id": "s2", "title": "x"}, activate_reader=True)
        sel = json.loads((self.data / "active_selection_hub-2.json").read_text(encoding="utf-8"))
        self.assertEqual(sel["poolSession"], "pool-view-2")
        reader = self.make(reader_only=True)
        reader.sessions = [{"tool": "claude", "id": "s2", "title": "x"}]
        reader.selected_idx = 0
        with patch.dict(os.environ, {"TMUX": "x"}), \
                patch("mixhub.tui.hubtui.selection_sync.subprocess.Popen") as pop, patch.object(reader, "draw"), \
                patch.object(reader, "refresh_data"):
            reader._sync_reader_selection()
            self.assertEqual(os.environ.get("HUB_POOL_SESSION"), "pool-view-2")
        cmd = pop.call_args.args[0]
        self.assertEqual(cmd[3:6], ["select-window", "-t", "pool-view-2:reader"])

    def test_first_view_selection_says_pool(self):
        side = self.make(sidebar_only=True)
        side._write_active_selection({"tool": "claude", "id": "s1", "title": "x"})
        sel = json.loads((self.data / "active_selection.json").read_text(encoding="utf-8"))
        self.assertEqual(sel["poolSession"], "pool")


if __name__ == "__main__":
    unittest.main()
