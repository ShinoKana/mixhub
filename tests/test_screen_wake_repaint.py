"""After the screen sleeps or locks, Terminal.app can come back with most rows unpainted.

tmux believes those rows are on screen, so only rows that change later reappear (moving the selection up and
down brings them back one by one). The sidebar repaints the whole terminal once the screen is back.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import tui
from mixhub.tui.hubtui import loop as _loop
from mixhub.tui.screen_wake import ScreenWakeRepaint


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _watcher(states):
    """`states` is what the screen reports at each poll (True = asleep or locked)."""
    clock = Clock()
    repaints = []
    seq = iter(states)
    w = ScreenWakeRepaint(lambda: repaints.append(clock.t), away=lambda: next(seq), clock=clock)
    return w, clock, repaints


def _run_for(w, clock, seconds, step=0.5):
    end = clock.t + seconds
    while clock.t < end:
        w.tick()
        clock.t += step


class ScreenWakeRepaintTest(unittest.TestCase):
    def test_terminal_is_repainted_once_the_screen_is_back(self):
        w, clock, repaints = _watcher([False, True, True, False] + [False] * 20)
        _run_for(w, clock, 20)
        self.assertEqual(len(repaints), 2, repaints)
        back_at = 1000.0 + 3 * ScreenWakeRepaint.POLL_S
        self.assertGreaterEqual(repaints[0], back_at)
        self.assertLess(repaints[0], back_at + 3)

    def test_nothing_is_repainted_while_the_screen_stays_on(self):
        w, clock, repaints = _watcher([False] * 30)
        _run_for(w, clock, 40)
        self.assertEqual(repaints, [])

    def test_a_locked_screen_waits_for_the_unlock(self):
        # display on but still locked counts as away; the repaint comes after the unlock
        w, clock, repaints = _watcher([True, True, True, True, False] + [False] * 20)
        _run_for(w, clock, 8)
        self.assertEqual(repaints, [])
        _run_for(w, clock, 12)
        self.assertEqual(len(repaints), 2)

    def test_going_away_again_cancels_the_second_pass(self):
        w, clock, repaints = _watcher([True, False, True] + [True] * 20)
        _run_for(w, clock, 30)
        self.assertEqual(len(repaints), 1)

    def test_a_screen_state_that_cannot_be_read_never_repaints(self):
        w, clock, repaints = _watcher([None] * 30)
        _run_for(w, clock, 40)
        self.assertEqual(repaints, [])

    def test_the_screen_is_only_asked_every_poll_interval(self):
        asks = []
        w = ScreenWakeRepaint(lambda: None, away=lambda: asks.append(1) or False, clock=Clock())
        for _ in range(50):
            w.tick()
        self.assertEqual(len(asks), 1)


class SidebarRepaintsAfterWakeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        home = Path(self.temp.name)
        root = home / "hub"
        root.mkdir(parents=True)
        self.hub = server.Hub(str(home), str(root))
        self.hub.processes = lambda: []
        self.hub.open_files = lambda _: {}
        self.seen_path = str(root / "data" / "seen.json")

    def tearDown(self):
        self.temp.cleanup()

    def _sidebar(self):
        scr = MagicMock()
        scr.getmaxyx.return_value = (30, 32)
        with patch.object(tui.HubTUI, "_init_colors"), patch("tui.curses.color_pair", side_effect=lambda p: p << 8):
            return tui.HubTUI(scr, sidebar_only=True, hub_instance=self.hub, caf=MagicMock(), seen_path=self.seen_path)

    def _run_loop(self, sb, live):
        ticks = []

        class FakeWatcher:
            def __init__(self, repaint, **_):
                self.repaint = repaint

            def tick(self):
                ticks.append(self.repaint)

        sb.stdscr.getch.side_effect = [-1, -1, -1, KeyboardInterrupt()]
        with patch.object(_loop, "ScreenWakeRepaint", FakeWatcher), \
             patch.object(sb, "_is_live_tmux_pane", return_value=live), \
             patch.object(sb, "_ensure_live_tmux_mouse_bindings"), \
             patch.object(sb, "draw"), \
             patch.object(sb, "_wait_sidebar_event_kqueue"), \
             patch.object(sb, "_sync_sidebar_selection", return_value=False), \
             patch("tui.curses.mousemask"), patch("tui.curses.mouseinterval"), patch("tui.sys.stdout"):
            try:
                sb.run()
            except KeyboardInterrupt:
                pass
        return ticks

    def test_live_sidebar_checks_the_screen_on_every_loop_turn(self):
        sb = self._sidebar()
        ticks = self._run_loop(sb, live=True)
        self.assertGreaterEqual(len(ticks), 3)
        self.assertEqual(ticks[0], sb._repaint_outer_terminal)

    def test_sidebar_outside_a_real_tmux_never_watches_the_screen(self):
        sb = self._sidebar()
        self.assertEqual(self._run_loop(sb, live=False), [])

    def test_repaint_clears_and_redraws_the_whole_outer_terminal(self):
        sb = self._sidebar()
        with patch.object(_loop, "current_outer_session_name", return_value="hub-2"), \
             patch.object(_loop._outer, "set_outer_client_autowrap") as redraw, \
             patch.object(_loop, "log_tui_diag"):
            sb._repaint_outer_terminal()
        redraw.assert_called_once_with("hub-2", enabled=False)

    def test_test_runs_are_never_taken_for_a_live_tmux_pane(self):
        sb = self._sidebar()
        with patch.dict(os.environ, {"TMUX": "/tmp/tmux-1000/default,123,0"}):
            self.assertFalse(sb._is_live_tmux_pane())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TMUX", None)
            self.assertFalse(sb._is_live_tmux_pane())
        with patch.dict(os.environ, {"TMUX": "/private/tmp/tmux-501/real,1,0"}), \
             patch("mixhub.tui.hubtui.mouse.subprocess.run", MagicMock()):
            self.assertFalse(sb._is_live_tmux_pane())


if __name__ == "__main__":
    unittest.main()
