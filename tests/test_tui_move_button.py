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

    def mark(self, app, sid=LOCAL_ID, to="Remote"):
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
        self.assertEqual(self.labels(app), ["Resume", "Move to Remote"])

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
        self.assertEqual(self.labels(app), ["Open on Remote", "Bring here"])

    def test_peer_codex_row_has_no_bring_here(self):
        app = self.make(sessions=[raw(tool="codex")])
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        self.assertEqual(self.labels(app), ["Open on Remote"])

    # --- clicks build the window ---------------------------------------------------------------------------
    def click(self, app, label):
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        key = next(k for l, k, _ in specs if l == label)
        with patch("mixhub.tui.hubtui.peers_view.shutil.which", return_value="/bin/mixhub"):
            app._execute_preview_action(key)

    def test_move_to_click_opens_m_window(self):
        app = self.make()
        self.local(app)
        self.click(app, "Move to Remote")
        n = self.windows(app)
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0][4], f"m-{LOCAL_ID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--to", "Remote", "--ask"], "Remote"))
        self.assertIn(("pool", ("select-window", "-t", f"pool:m-{LOCAL_ID[:12]}")), app.tmux.calls)

    def test_bring_here_click(self):
        app = self.make()
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        self.click(app, "Bring here")
        n = self.windows(app)
        self.assertEqual(n[0][4], f"m-{RID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", RID, "--from", "Remote", "--ask"], "Remote"))

    def test_second_click_reuses_window(self):
        app = self.make()
        self.local(app)
        self.click(app, "Move to Remote")
        app.tmux.windows["pool"] = ["reader", f"m-{LOCAL_ID[:12]}"]
        self.click(app, "Move to Remote")
        self.assertEqual(len(self.windows(app)), 1)

    # --- a running session: its header row carries the move -------------------------------------------------
    # Clicking a running session goes straight to its window, so the preview pill above is never seen for it.
    def header_app(self, peers=True, **kw):
        app = self.make(peers=peers)
        if not peers:
            app._peers_cfg = []
        row = {**self.local_row(), **kw}
        app.sessions.insert(0, row)
        app.selected_idx = 0
        app.sidebar_only = False
        app.reader_only = True
        app.header_only = True
        app.header_target = (row["tool"], row["id"])
        app.stdscr.getmaxyx.return_value = (2, 90)
        return app

    def header_items(self, app):
        hdr = app._compute_preview_bar_state(2, 90, 0, False)["hdr"]
        return [(lbl.strip(), act) for _, lbl, act in hdr["relay_items"]]

    def test_running_session_header_offers_move(self):
        app = self.header_app()
        self.assertEqual(self.header_items(app), [("Move to Remote", "move_to:Remote")])
        x0, x1, act = app._relay_hits[1][0]
        self.assertEqual(act, "move_to:Remote")
        self.assertLessEqual(x1, 90 - 1)

    def test_header_move_click_opens_m_window(self):
        app = self.header_app()
        app._compute_preview_bar_state(2, 90, 0, False)
        x0, _, _ = app._relay_hits[1][0]
        with patch("mixhub.tui.hubtui.peers_view.shutil.which", return_value="/bin/mixhub"):
            app._handle_mouse((0, x0 + 1, 1, False))
        n = self.windows(app)
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0][4], f"m-{LOCAL_ID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--to", "Remote", "--ask"], "Remote"))

    def test_header_has_no_move_without_peers_or_for_other_agents(self):
        self.assertEqual(self.header_items(self.header_app(peers=False)), [])
        self.assertEqual(self.header_items(self.header_app(tool="codex")), [])

    def test_header_drawn_with_move_label(self):
        app = self.header_app()
        texts = self.drawn_texts(app)
        self.assertTrue(any("Move to Remote" in t for t in texts))

    # --- moved marker ----------------------------------------------------------------------------------------
    def test_moved_marker_changes_meta_pills_and_row(self):
        app = self.make()
        self.local(app)
        self.mark(app)
        self.assertEqual(self.labels(app), ["Open on Remote", "Bring back here"])
        app.rendered_lines = None
        app.loaded_key = None
        with patch.object(app.hub, "transcript_window", return_value=([], False)):
            lines = app.build_transcript_lines(40)
        text = " | ".join(t for _, t in lines)
        self.assertIn("→ Remote", text)
        self.assertIn("Moved to Remote", text)
        self.assertTrue(any("→ Local one" in t for t in self.drawn_texts(app)))

    def test_moved_marker_is_ignored_without_peers_and_for_others(self):
        app = self.make()
        self.local(app)
        self.mark(app, sid="other-id-12345")
        self.assertEqual(self.labels(app), ["Resume", "Move to Remote"])
        self.mark(app)
        app._peers_cfg = []
        app._refresh_moved()
        self.assertEqual(self.labels(app), ["Resume"])

    def test_marker_written_by_the_other_machine_matches_the_peer_by_host_name(self):
        # "Bring here" run on Remote records this Mac as Remote knows it (its host name), not as this Mac's
        # Preferences name it ("Remote"): match the peer by the host name its `mixhub ls` reports.
        app = self.make()
        P.write_cache("Remote", {"ok": True, "host": "Remote", "hostname": "Mac-mini", "sessions": [raw()],
                              "fetchedAt": time.time()}, cache_dir=self.cache)
        self.local(app)
        d = Path(app.state_root) / "data" / "moved"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{LOCAL_ID}.json").write_text(json.dumps({"to": "Mac-mini", "toHost": "Mac-mini", "at": time.time()}))
        app._refresh_moved()
        self.assertEqual(self.labels(app), ["Open on Remote", "Bring back here"])
        self.click(app, "Bring back here")
        self.assertIn("--from", self.windows(app)[0][5])
        self.assertIn("Remote", self.windows(app)[0][5])

    def test_peer_session_running_in_a_plain_terminal_offers_nothing_that_would_fail(self):
        # Running in a normal terminal on Remote: attach and move both refuse there, so say so instead of offering them.
        app = self.make(sessions=[raw(inMixHubWindow=False)])
        app.selected_idx = next(i for i, r in enumerate(app.sessions) if r.get("_peer"))
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        self.assertEqual([(l, en) for l, _, en in specs], [("Running in a terminal on Remote", False)])

    def test_enter_on_a_peer_row_in_a_plain_terminal_does_not_attach(self):
        app = self.make(sessions=[raw(inMixHubWindow=False)])
        app.selected_idx = next(i for i, r in enumerate(app.sessions) if r.get("_peer"))
        self.assertFalse(app.open_peer_session(app.current_session()))
        self.assertEqual(self.windows(app), [])
        self.assertIn("terminal", app.status_msg)

    def test_moved_open_works_when_the_row_is_not_in_the_visible_list(self):
        # Only the 5 most recent Remote sessions are listed; a moved session must still open by its id.
        app = self.make(sessions=[raw(sid="someone-else-0000")])
        self.local(app)
        self.mark(app)
        self.click(app, "Open on Remote")
        self.assertTrue(self.windows(app))
        self.assertIn(LOCAL_ID, " ".join(map(str, self.windows(app)[0])))

    def test_bring_back_here_click(self):
        app = self.make()
        self.local(app)
        self.mark(app)
        self.click(app, "Bring back here")
        self.assertEqual(self.windows(app)[0][5],
                         P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--from", "Remote", "--ask"], "Remote"))

    def test_moved_open_finds_peer_row_or_opens_by_id(self):
        app = self.make(sessions=[raw(sid=LOCAL_ID)])
        self.local(app)
        self.mark(app)
        self.click(app, "Open on Remote")
        self.assertEqual(self.windows(app)[0][4], f"r-Remote-claude-{LOCAL_ID[:12]}")
        app2 = self.make()
        self.local(app2)
        self.mark(app2)
        self.click(app2, "Open on Remote")  # not in the listed recent ones: opened by id all the same
        self.assertEqual(self.windows(app2)[0][4], f"r-Remote-claude-{LOCAL_ID[:12]}")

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
        self.mark_rec(app, to="Remote", role="source", state="moving", move="m1")
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        self.assertEqual([(l, en) for l, _, en in specs], [("Finish move to Remote", True)])
        self.assertEqual(self.labels(app, "C"), ["Finish move to Remote"])

    def test_finish_move_click_runs_the_same_ask_move(self):
        app = self.make()
        self.local(app)
        self.mark_rec(app, to="Remote", role="source", state="moving", move="m1")
        self.click(app, "Finish move to Remote")
        n = self.windows(app)
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0][4], f"m-{LOCAL_ID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--to", "Remote", "--ask"], "Remote"))

    def test_finish_move_resolves_peer_by_host_name(self):
        app = self.make()
        P.write_cache("Remote", {"ok": True, "host": "Remote", "hostname": "Mac-mini", "sessions": [raw()],
                              "fetchedAt": time.time()}, cache_dir=self.cache)
        self.local(app)
        self.mark_rec(app, to="Mac-mini", toHost="Mac-mini", role="source", state="moving")
        self.assertEqual(self.labels(app), ["Finish move to Remote"])
        self.click(app, "Finish move to Remote")
        self.assertIn("Remote", self.windows(app)[0][5])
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
        self.mark_rec(app, to="Remote", role="incoming", move="m2")
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        self.assertEqual([(l, en) for l, _, en in specs], [("Arriving from Remote…", False)])

    def test_settled_source_marker_keeps_open_and_bring_back(self):
        app = self.make()
        self.local(app)
        self.mark_rec(app, to="Remote", role="source", move="m3")
        self.assertEqual(self.labels(app), ["Open on Remote", "Bring back here"])


if __name__ == "__main__":
    unittest.main()


# Reuse PeersTuiTest's isolated setUp, not its tests: they already run in test_tui_peers.py.
for _name in [n for n in dir(TP.PeersTuiTest) if n.startswith("test_") and n not in MoveButtonTest.__dict__]:
    setattr(MoveButtonTest, _name, None)
