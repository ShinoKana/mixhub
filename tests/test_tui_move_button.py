"""Move buttons: `Move to <Peer>` / `Bring here` / moved-away note; each click is just a pool window running a CLI."""
import json
import os
import shlex
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_tui_peers as TP  # noqa: E402
from test_tui_peers import LOCAL_ID, RID, raw  # noqa: E402
from mixhub.move import peers as P  # noqa: E402


class MoveButtonTest(TP.PeersTuiTest):
    def local(self, app, **kw):
        row = {**self.local_row(), "isLive": False, "agentState": "dormant", **kw}
        app.sessions.insert(0, row)
        app.selected_idx = 0
        return row

    def labels(self, app, pmode="B"):
        return [x[0] for x in app._sync_preview_focus(app.current_session(), pmode, False)]

    def mark(self, app, sid=LOCAL_ID, to="Mio"):
        d = Path(app.state_root) / "data" / "moved"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{sid}.json").write_text(json.dumps({"to": to, "at": time.time()}))
        app._refresh_moved()

    def windows(self, app):
        return [c[1] for c in app.tmux.calls if c[1][0] == "new-window"]

    # --- which pills ---------------------------------------------------------------------------------------
    def test_local_claude_gets_move_pill(self):
        app = self.make()
        self.local(app)
        self.assertEqual(self.labels(app), ["Resume", "Move to Mio"])

    def test_no_peers_no_pill(self):
        app = self.make(peers=False)
        app._peers_cfg = []
        self.local(app)
        self.assertEqual(self.labels(app), ["Resume"])

    def test_not_for_codex_external_or_new(self):
        app = self.make()
        self.local(app, tool="codex")
        self.assertEqual(self.labels(app), ["Resume"])
        app.sessions[0]["tool"] = "claude"
        self.assertEqual(self.labels(app, "C"), ["Resume", "Go to Tab"])
        app.sessions[0]["id"] = "new-123"
        self.assertEqual(self.labels(app), ["Resume"])

    def test_peer_row_has_bring_here(self):
        app = self.make()
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        self.assertEqual(self.labels(app), ["Open on Mio", "Bring here"])

    def test_peer_codex_row_has_no_bring_here(self):
        app = self.make(sessions=[raw(tool="codex")])
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        self.assertEqual(self.labels(app), ["Open on Mio"])

    # --- clicks build the window ---------------------------------------------------------------------------
    def click(self, app, label):
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        key = next(k for l, k, _ in specs if l == label)
        with patch("mixhub.tui.hubtui.peers_view.shutil.which", return_value="/bin/mixhub"):
            app._execute_preview_action(key)

    def test_move_to_click_opens_m_window(self):
        app = self.make()
        self.local(app)
        self.click(app, "Move to Mio")
        n = self.windows(app)
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0][4], f"m-{LOCAL_ID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--to", "Mio", "--ask"], "Mio"))
        self.assertIn(("pool", ("select-window", "-t", f"pool:m-{LOCAL_ID[:12]}")), app.tmux.calls)

    def test_bring_here_click(self):
        app = self.make()
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        self.click(app, "Bring here")
        n = self.windows(app)
        self.assertEqual(n[0][4], f"m-{RID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", RID, "--from", "Mio", "--ask"], "Mio"))

    def test_second_click_reuses_window(self):
        app = self.make()
        self.local(app)
        self.click(app, "Move to Mio")
        app.tmux.windows["pool"] = ["reader", f"m-{LOCAL_ID[:12]}"]
        self.click(app, "Move to Mio")
        self.assertEqual(len(self.windows(app)), 1)

    # --- moved marker ----------------------------------------------------------------------------------------
    def test_moved_marker_changes_meta_pills_and_row(self):
        app = self.make()
        self.local(app)
        self.mark(app)
        self.assertEqual(self.labels(app), ["Open on Mio", "Bring back here"])
        app.rendered_lines = None
        app.loaded_key = None
        with patch.object(app.hub, "transcript_window", return_value=([], False)):
            lines = app.build_transcript_lines(40)
        text = " | ".join(t for _, t in lines)
        self.assertIn("→ Mio", text)
        self.assertIn("Moved to Mio", text)
        self.assertTrue(any("→ Local one" in t for t in self.drawn_texts(app)))

    def test_moved_marker_is_ignored_without_peers_and_for_others(self):
        app = self.make()
        self.local(app)
        self.mark(app, sid="other-id-12345")
        self.assertEqual(self.labels(app), ["Resume", "Move to Mio"])
        self.mark(app)
        app._peers_cfg = []
        app._refresh_moved()
        self.assertEqual(self.labels(app), ["Resume"])

    def test_marker_written_by_the_other_machine_matches_the_peer_by_host_name(self):
        # "Bring here" run on Mio records this Mac as Mio knows it (its host name), not as this Mac's
        # Preferences name it ("Mio"): match the peer by the host name its `mixhub ls` reports.
        app = self.make()
        P.write_cache("Mio", {"ok": True, "host": "Mio", "hostname": "Mac-mini", "sessions": [raw()],
                              "fetchedAt": time.time()}, cache_dir=self.cache)
        self.local(app)
        d = Path(app.state_root) / "data" / "moved"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{LOCAL_ID}.json").write_text(json.dumps({"to": "Mac-mini", "toHost": "Mac-mini", "at": time.time()}))
        app._refresh_moved()
        self.assertEqual(self.labels(app), ["Open on Mio", "Bring back here"])
        self.click(app, "Bring back here")
        self.assertIn("--from", self.windows(app)[0][5])
        self.assertIn("Mio", self.windows(app)[0][5])

    def test_peer_session_running_in_a_plain_terminal_offers_nothing_that_would_fail(self):
        # Running in a normal terminal on Mio: attach and move both refuse there, so say so instead of offering them.
        app = self.make(sessions=[raw(inMixHubWindow=False)])
        app.selected_idx = next(i for i, r in enumerate(app.sessions) if r.get("_peer"))
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        self.assertEqual([(l, en) for l, _, en in specs], [("Running in a terminal on Mio", False)])

    def test_enter_on_a_peer_row_in_a_plain_terminal_does_not_attach(self):
        app = self.make(sessions=[raw(inMixHubWindow=False)])
        app.selected_idx = next(i for i, r in enumerate(app.sessions) if r.get("_peer"))
        self.assertFalse(app.open_peer_session(app.current_session()))
        self.assertEqual(self.windows(app), [])
        self.assertIn("terminal", app.status_msg)

    def test_moved_open_works_when_the_row_is_not_in_the_visible_list(self):
        # Only the 5 most recent Mio sessions are listed; a moved session must still open by its id.
        app = self.make(sessions=[raw(sid="someone-else-0000")])
        self.local(app)
        self.mark(app)
        self.click(app, "Open on Mio")
        self.assertTrue(self.windows(app))
        self.assertIn(LOCAL_ID, " ".join(map(str, self.windows(app)[0])))

    def test_bring_back_here_click(self):
        app = self.make()
        self.local(app)
        self.mark(app)
        self.click(app, "Bring back here")
        self.assertEqual(self.windows(app)[0][5],
                         P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--from", "Mio", "--ask"], "Mio"))

    def test_moved_open_finds_peer_row_or_opens_by_id(self):
        app = self.make(sessions=[raw(sid=LOCAL_ID)])
        self.local(app)
        self.mark(app)
        self.click(app, "Open on Mio")
        self.assertEqual(self.windows(app)[0][4], f"r-Mio-claude-{LOCAL_ID[:12]}")
        app2 = self.make()
        self.local(app2)
        self.mark(app2)
        self.click(app2, "Open on Mio")  # not in the listed recent ones: opened by id all the same
        self.assertEqual(self.windows(app2)[0][4], f"r-Mio-claude-{LOCAL_ID[:12]}")

    def test_moved_marker_read_once_per_refresh_not_per_draw(self):
        app = self.make()
        self.local(app)
        self.mark(app)
        with patch("mixhub.tui.hubtui.peers_view.os.listdir", side_effect=AssertionError) as ld:
            self.drawn_texts(app)
            self.labels(app)
        ld.assert_not_called()

    # --- interrupted / incoming markers ------------------------------------------------------------------
    def mark_rec(self, app, sid=LOCAL_ID, **rec):
        d = Path(app.state_root) / "data" / "moved"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{sid}.json").write_text(json.dumps({"at": time.time(), **rec}))
        app._refresh_moved()

    def test_interrupted_move_offers_only_finish_move(self):
        app = self.make()
        self.local(app)
        self.mark_rec(app, to="Mio", role="source", state="moving", move="m1")
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        self.assertEqual([(l, en) for l, _, en in specs], [("Finish move to Mio", True)])
        self.assertEqual(self.labels(app, "C"), ["Finish move to Mio"])

    def test_finish_move_click_runs_the_same_ask_move(self):
        app = self.make()
        self.local(app)
        self.mark_rec(app, to="Mio", role="source", state="moving", move="m1")
        self.click(app, "Finish move to Mio")
        n = self.windows(app)
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0][4], f"m-{LOCAL_ID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--to", "Mio", "--ask"], "Mio"))

    def test_finish_move_resolves_peer_by_host_name(self):
        app = self.make()
        P.write_cache("Mio", {"ok": True, "host": "Mio", "hostname": "Mac-mini", "sessions": [raw()],
                              "fetchedAt": time.time()}, cache_dir=self.cache)
        self.local(app)
        self.mark_rec(app, to="Mac-mini", toHost="Mac-mini", role="source", state="moving")
        self.assertEqual(self.labels(app), ["Finish move to Mio"])
        self.click(app, "Finish move to Mio")
        self.assertIn("Mio", self.windows(app)[0][5])
        self.assertIn("--to", self.windows(app)[0][5])

    def test_finish_move_unknown_peer_sets_status_and_opens_nothing(self):
        app = self.make()
        self.local(app)
        self.mark_rec(app, to="Ghost", role="source", state="moving")
        self.assertEqual(self.labels(app), ["Finish move to Ghost"])
        self.click(app, "Finish move to Ghost")
        self.assertEqual(self.windows(app), [])
        self.assertIn("Ghost", app.status_msg)

    def test_incoming_marker_shows_one_disabled_arriving_pill(self):
        app = self.make()
        self.local(app)
        self.mark_rec(app, to="Mio", role="incoming", move="m2")
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        self.assertEqual([(l, en) for l, _, en in specs], [("Arriving from Mio…", False)])

    def test_settled_source_marker_keeps_open_and_bring_back(self):
        app = self.make()
        self.local(app)
        self.mark_rec(app, to="Mio", role="source", move="m3")
        self.assertEqual(self.labels(app), ["Open on Mio", "Bring back here"])


if __name__ == "__main__":
    unittest.main()


# Reuse PeersTuiTest's isolated setUp, not its tests: they already run in test_tui_peers.py.
for _name in [n for n in dir(TP.PeersTuiTest) if n.startswith("test_") and n not in MoveButtonTest.__dict__]:
    setattr(MoveButtonTest, _name, None)
