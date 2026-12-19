"""New-session target: `[ Remote ✓ ]  [ Local ]` chips on the card, default_peer, Home LAUNCH, offline peer, section order."""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_tui_peers as _tp  # a module import, so pytest doesn't collect PeersTuiTest twice
from mixhub.tui.widgets.popover import popover_card_x


class DefaultTargetTest(unittest.TestCase):
    def setUp(self):
        self.h = _tp.PeersTuiTest("setUp")
        self.h.setUp()
        self.addCleanup(self.h.temp.cleanup)
        p = patch("tui.shutil.which", side_effect=lambda b: "/bin/" + b)
        p.start()
        self.addCleanup(p.stop)

    def make(self, peers=True, default=None, **kw):
        app = self.h.make(peers=peers, **kw)
        app._new_session_items_cache = None
        app._default_peer_cfg = default or ""
        return app

    def launch(self, app, key="claude"):
        """Returns (local launches, peer launches) without touching tmux."""
        local, peer = [], []
        with patch.object(app, "_show_new_hubpool_window", side_effect=lambda *a, **k: local.append(a[0])), \
                patch.object(app, "_launch_peer_new", side_effect=lambda k: peer.append(k)), \
                patch.object(app, "_ensure_hubpool_ready"):
            app._launch_new_agent_session(key)
        return local, peer

    def click_row(self, app, key_or_idx, x=None):
        items = app.menu_session_items()
        idx = key_or_idx if isinstance(key_or_idx, int) else [r[0] for r in items].index(key_or_idx)
        nw = app.new_card_w()
        nx = popover_card_x(32, nw)
        app._handle_mouse(parsed_event=(0, x if x is not None else nx + 3, app.NEW_SESSION_CARD_Y + 1 + idx, False))

    def chip_x(self, app, target):
        nx = popover_card_x(32, app.new_card_w())
        c = next(c for c in app.new_target_chips(app.new_card_w() - 6) if c[0] == target)
        return nx + 2 + c[2] + 2

    # --- the card ------------------------------------------------------------------------------------------------
    def test_chip_row_only_with_peers(self):
        app = self.make(peers=False)
        self.assertNotIn("target", [r[0] for r in app.menu_session_items()])
        self.assertEqual(app.new_card_w(), app.POPOVER_W)
        self.assertEqual(app.new_target(), "")
        app = self.make()
        rows = app.menu_session_items()
        self.assertEqual(rows[0][0], "target")
        self.assertEqual(rows[-1][0], "folder")
        self.assertFalse([r for r in rows if " on Remote" in r[1] or r[0].startswith("peer-new:")])

    def test_labels_and_default_preselect(self):
        app = self.make()
        self.assertEqual(app.menu_session_items()[0][1], "[ Remote ]  [ Local ✓ ]")  # no default_peer: Local
        app = self.make(default="Remote")
        self.assertEqual(app.menu_session_items()[0][1], "[ Remote ✓ ]  [ Local ]")
        app = self.make(default="Nobody")  # not a configured peer: Local
        self.assertEqual(app.new_target(), "")

    def test_peer_target_offers_agents_missing_here(self):
        """The menu for Remote lists what `mixhub new` can start there, not only what is installed on this machine."""
        app = self.make(default="Remote")
        with patch("tui.shutil.which", side_effect=lambda b: "/bin/claude" if b == "claude" else None), \
                patch.object(app, "_available_agent_tools", return_value={"claude"}):
            self.assertEqual([r[0] for r in app.new_session_items()], ["claude"])
            self.assertEqual([r[0] for r in app.launchable_items()], ["claude", "codex", "agy"])
            app._new_target = ""  # Local: unchanged, only this machine's agents
            self.assertEqual([r[0] for r in app.launchable_items()], ["claude"])

    def test_no_peers_card_identical_to_before(self):
        app = self.make(peers=False)
        keys = [r[0] for r in app.menu_session_items()]
        self.assertEqual(keys, [r[0] for r in app.new_session_items()] + ["folder"])
        local, peer = self.launch(app)
        self.assertEqual((local, peer), (["claude"], []))

    def test_click_local_then_agent_launches_local(self):
        app = self.make(default="Remote")
        app._new_session_menu = True
        self.click_row(app, "target", x=self.chip_x(app, ""))
        self.assertTrue(app._new_session_menu)  # the card stays open
        self.assertEqual(app.new_target(), "")
        self.assertEqual(app.menu_session_items()[0][1], "[ Remote ]  [ Local ✓ ]")
        with patch.object(app, "_show_new_hubpool_window") as show, patch.object(app, "_launch_peer_new") as pn:
            self.click_row(app, "codex")
        show.assert_called_once()
        self.assertEqual(show.call_args.args[0], "codex")
        pn.assert_not_called()
        self.assertEqual(app.new_target(), "Remote")  # one launch only: back to the default

    def test_untouched_default_peer_launches_on_peer_with_folder(self):
        app = self.make(default="Remote")
        app._new_session_menu = True
        folder = os.path.expanduser("~")
        app._new_folder = folder
        self.assertEqual(app.new_folder_label(), "in ~ ▾")
        with patch.object(app, "_show_new_hubpool_window") as show:
            self.click_row(app, "claude")
        show.assert_not_called()
        new = [c for c in app.tmux.calls if c[1][0] == "new-window"]
        self.assertEqual(len(new), 1)
        self.assertRegex(new[0][1][4], r"^r-Remote-new-\d+$")
        want = _tp.P.window_command(_tp.P.ssh_argv(_tp.REMOTE, _tp.P.remote("mixhub new claude --cwd '~' --attach"), tty=True), "Remote")
        self.assertEqual(new[0][1][5], want)  # the folder the card shows

    def test_choose_peer_when_default_local(self):
        app = self.make()
        app._new_session_menu = True
        self.click_row(app, "target", x=self.chip_x(app, "Remote"))
        local, peer = self.launch(app, "agy")
        self.assertEqual((local, peer), ([], ["peer-new:Remote:agy"]))
        self.assertEqual(app.new_target(), "")

    def test_peer_target_hides_agents_it_cannot_start(self):
        app = self.make(default="Remote")
        keys = [r[0] for r in app.menu_session_items()]
        self.assertNotIn("opencode", keys)
        app.set_new_target("")
        self.assertIn("opencode", [r[0] for r in app.menu_session_items()])

    def test_keyboard_enter_and_digits_use_target(self):
        app = self.make(default="Remote")
        local, peer = self.launch(app, "claude")  # what Enter / `1` / `c` dispatch to
        self.assertEqual((local, peer), ([], ["peer-new:Remote:claude"]))
        app.cycle_new_target()  # `t`
        self.assertEqual(app.new_target(), "")
        app.cycle_new_target()
        self.assertEqual(app.new_target(), "Remote")

    def test_card_reopen_resets_choice(self):
        app = self.make(default="Remote")
        app.set_new_target("")
        app._note_sidebar_popover_opened("new_session")
        self.assertEqual(app.new_target(), "Remote")
        app.set_new_target("")
        app._new_session_menu = True
        app._dismiss_sidebar_popovers()
        self.assertEqual(app.new_target(), "Remote")

    # --- offline ---------------------------------------------------------------------------------------------------
    def test_offline_peer_says_so_and_starts_nothing(self):
        app = self.make(default="Remote", ago=600)
        local, peer = self.launch(app, "claude")
        self.assertEqual((local, peer), ([], []))
        self.assertEqual(app.status_msg, "Remote is offline; pick Local to start here")
        self.assertEqual([c for c in app.tmux.calls if c[1][0] == "new-window"], [])
        app.set_new_target("")
        local, _ = self.launch(app, "claude")
        self.assertEqual(local, ["claude"])

    # --- Home LAUNCH -------------------------------------------------------------------------------------------------
    def test_home_launch_uses_target(self):
        app = self.make(default="Remote")
        app.selected_idx = -1
        app._welcome_launchpad_rects = []
        with patch("tui.curses.color_pair", side_effect=lambda p: p << 8):
            app._draw_welcome_pane(33, 80, 1, 28)
        keys = [r[0] for r in app._welcome_launchpad_rects]
        self.assertIn("claude", keys)
        self.assertNotIn("opencode", keys)
        self.assertIn("target", keys)
        local, peer = self.launch(app, "claude")
        self.assertEqual((local, peer), ([], ["peer-new:Remote:claude"]))
        app.set_new_target("")
        app._welcome_launchpad_rects = []
        with patch("tui.curses.color_pair", side_effect=lambda p: p << 8):
            app._draw_welcome_pane(33, 80, 1, 28)
        self.assertIn("opencode", [r[0] for r in app._welcome_launchpad_rects])
        self.assertEqual(self.launch(app, "claude"), (["claude"], []))

    def test_home_without_peers_has_no_target_button(self):
        app = self.make(peers=False)
        app.selected_idx = -1
        app._welcome_launchpad_rects = []
        with patch("tui.curses.color_pair", side_effect=lambda p: p << 8):
            app._draw_welcome_pane(33, 80, 1, 28)
        self.assertNotIn("target", [r[0] for r in app._welcome_launchpad_rects])

    # --- section order ---------------------------------------------------------------------------------------------
    def test_peer_section_between_active_and_recent(self):
        app = self.make()
        now = time.time()
        live = {**self.h.local_row(), "id": "a1", "title": "Act"}
        old = {**self.h.local_row(), "id": "r1", "title": "Old", "isLive": False, "agentState": "dormant",
               "updatedAt": now - 99999}
        app.sessions = [live, old] + [s for s in app.sessions if s.get("_peer")]
        keys = [r["key"] for r in app._sidebar_display_rows() if r["kind"] == "header"]
        self.assertEqual(keys, ["active", "peer:Remote", "recent"])

    def test_peer_section_last_without_recent_and_no_peers_unchanged(self):
        app = self.make()
        app.sessions = [self.h.local_row()] + [s for s in app.sessions if s.get("_peer")]
        keys = [r["key"] for r in app._sidebar_display_rows() if r["kind"] == "header"]
        self.assertEqual(keys[-1], "peer:Remote")
        app = self.make(peers=False)
        app.sessions = [self.h.local_row()]
        self.assertNotIn("peer:Remote", [r.get("key") for r in app._sidebar_display_rows()])


if __name__ == "__main__":
    unittest.main()
