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

    def test_sidebars_keep_their_own_file(self):
        self.put("active_selection_hub-2.json", "second-pick", ago=1)
        self.put("active_selection.json", "main-pick", ago=60)
        self.assertEqual(Path(self.make(sidebar_only=True)._active_selection_path()), self.data / "active_selection.json")
        with patch.dict(os.environ, {"HUB_OUTER_SESSION": "hub-2"}):
            self.assertEqual(Path(self.make(sidebar_only=True)._active_selection_path()),
                             self.data / "active_selection_hub-2.json")


if __name__ == "__main__":
    unittest.main()
