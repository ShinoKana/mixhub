"""Move buttons: `Move to <Peer>` / `Bring here` / moved-away note; each click is just a pool window running a CLI."""
import json
import os
import shlex
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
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
        app._own_machine = "Work"
        app.stdscr.getmaxyx.return_value = (2, 90)
        return app

    def header_items(self, app):
        hdr = app._compute_preview_bar_state(2, 90, 0, False)["hdr"]
        return [(lbl.strip(), act) for _, lbl, act in hdr["relay_items"]]

    def machines(self, app):
        hdr = app._compute_preview_bar_state(2, 90, 0, False)["hdr"]
        return [(lbl.strip(), act) for _, lbl, act in hdr["machines"]]

    def test_running_session_header_names_the_machines(self):
        app = self.header_app()
        self.assertEqual(self.machines(app), [("·", "here"), ("Work", "at"), ("", "here"), ("⇢ Remote", "move_to:Remote")])
        self.assertEqual([a for _, _, a in app._relay_hits[0]], ["move_to:Remote"])  # where it runs is not a button
        self.assertEqual(self.header_items(app), [])

    def test_the_machine_you_sit_at_stays_left_and_the_arrow_turns(self):
        def line(own, peers, seen_from_peer=False):
            app = self.header_app()
            app._own_machine, app._peers_cfg = own, [{"name": n, "ssh": n.lower()} for n in peers]
            app._seen_from_peer = seen_from_peer
            items = app._compute_preview_bar_state(2, 90, 0, False)["hdr"]["machines"]
            for (x0, t, _), (x1, _, _) in zip(items, items[1:]):
                self.assertEqual(x0 + len(t), x1)
            return "".join(t for _, t, _ in items), [(t, a) for _, t, a in items if a != "here"]  # the bright name first or last: where it runs
        # sitting at Work: its own session, then one on Remote (drawn by Remote)
        self.assertEqual(line("Work", ["Remote"]), (" · Work ⇢ Remote", [("Work", "at"), ("⇢ Remote", "move_to:Remote")]))
        self.assertEqual(line("Remote", ["Work"], True), (" · Work ⇠ Remote", [("Work ⇠", "move_to:Work"), ("Remote", "at")]))
        # sitting at Remote
        self.assertEqual(line("Remote", ["Work"])[0], " · Remote ⇢ Work")
        self.assertEqual(line("Work", ["Remote"], True)[0], " · Remote ⇠ Work")
        self.assertEqual(line("Work", ["A", "Z"])[0], " · Work ⇢ A  ⇢ Z")

    def test_a_header_opened_from_the_other_machine_never_shows_the_arrow_the_wrong_way(self):
        from mixhub.move import remote_cmds as R
        app = self.header_app()
        app._isolated_state = False
        views, asked = [], []

        def tmux(argv, **kw):
            asked.append(argv)
            return SimpleNamespace(returncode=0, stdout="\n".join("\t".join(v) for v in views))

        def tick(after=0.0):  # one turn of the header's loop, `after` seconds later
            clock[0] += after
            app._check_seen_from_peer()
            return "".join(t for t, _ in self.machines(app))
        clock = [1000.0]
        marker = str(self.home / "peer_views" / "latest")
        with patch.object(R, "peer_view_marker", lambda: marker), patch.object(R.subprocess, "run", tmux), \
                patch.object(R.seen_from_peer, "__defaults__", (tmux,)), patch.dict(os.environ, {"TMUX_PANE": "%5"}), \
                patch("mixhub.tui.hubtui.peers_view.time.monotonic", lambda: clock[0]):
            self.assertEqual(tick(), "·Work⇢ Remote")
            self.assertEqual(asked, [])  # nothing was ever opened from there: tmux is not asked
            R.note_peer_view("w-claude-another-one")
            self.assertEqual(tick(0.1), "·Work⇢ Remote")  # some other window: this header stays as it is
            views.append(("%5", "pool", "0", "1"))
            R.note_peer_view(f"w-claude-{LOCAL_ID[:12]}")
            before = len(asked)
            self.assertEqual(tick(0.1), "")  # being opened from there: no arrow until it is known
            self.assertEqual(len(asked), before)
            self.assertEqual(tick(0.4), "")  # tmux has not put it on their screen yet
            views[0:0] = [("%5", "view-ab12", "1", "1")]
            self.assertEqual(tick(0.4), "·Remote ⇠Work")
            self.assertEqual(len(asked), before + 2)
            self.assertEqual(tick(0.4), "·Remote ⇠Work")
            self.assertEqual(len(asked), before + 2)  # known: back to one look every 3 s

    def test_a_quiet_header_wakes_when_a_window_is_opened_from_the_other_machine(self):
        from mixhub.move import remote_cmds as R
        app = self.header_app()
        app._isolated_state = False
        marker = str(self.home / "peer_views" / "latest")
        r, w = os.pipe()
        try:
            with patch.object(R, "peer_view_marker", lambda: marker), patch("sys.stdin", os.fdopen(r)), \
                    patch.object(type(app), "_sync_terminal_size"):
                threading.Timer(0.3, R.note_peer_view, ("w-claude-x",)).start()
                t0 = time.monotonic()
                app._wait_reader_event_kqueue()
                self.assertLess(time.monotonic() - t0, 1.5)
                app._seen_from_peer = None  # not known yet: look again soon (`time.sleep` here means the wait failed)
                with patch("mixhub.tui.hubtui.loop.time.sleep") as failed:
                    app._wait_reader_event_kqueue()
                failed.assert_not_called()
                self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            os.close(w)

    def test_header_machine_click_opens_m_window(self):
        app = self.header_app()
        app._compute_preview_bar_state(2, 90, 0, False)
        x0, _, _ = app._relay_hits[0][0]
        with patch("mixhub.tui.hubtui.peers_view.shutil.which", return_value="/bin/mixhub"):
            app._handle_mouse((0, x0 + 3, 0, False))
        n = self.windows(app)
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0][4], f"m-{LOCAL_ID[:12]}")
        self.assertEqual(n[0][5], P.window_command(["/bin/mixhub", "move", LOCAL_ID, "--to", "Remote", "--ask"], "Remote"))

    def test_header_has_no_machines_without_peers_or_for_other_agents(self):
        self.assertEqual(self.machines(self.header_app(peers=False)), [])
        self.assertEqual(self.machines(self.header_app(tool="codex")), [])

    def test_header_machines_read_on_from_the_folder_and_id(self):
        app = self.header_app()
        texts = self.drawn_texts(app)
        self.assertIn(" · Work ⇢ Remote", "".join(texts))

    def test_header_row1_offers_restart_to_update(self):
        app = self.header_app(cliVersion="2.1.351")
        with patch("mixhub.core.cli_version.installed_claude_version", return_value="2.1.354"):
            self.assertEqual(self.header_items(app),
                             [("↻ Restart to update", "cli_restart")])
            texts = self.drawn_texts(app)
            self.assertIn(" ↻ Restart to update ", texts)
            app._compute_preview_bar_state(2, 90, 0, False)
            x0, _, act = app._relay_hits[1][0]
            self.assertEqual(act, "cli_restart")
            with patch.object(type(app), "_restart_this_session_now") as rs:
                app._handle_mouse((0, x0 + 2, 1, False))
            rs.assert_called_once()
            # while it works a note takes the button's place and is not clickable
            app._ver_hint_note = ("restarting…", time.monotonic() + 30)
            self.assertEqual(self.header_items(app)[0], ("restarting…", "label"))
            self.assertNotIn("cli_restart", [a for _, _, a in app._relay_hits.get(1, [])])
            self.assertIn(" restarting… ", self.drawn_texts(app))

    def test_a_finished_restart_leaves_no_note_and_no_button(self):
        app = self.header_app(cliVersion="2.1.351")
        with patch("mixhub.core.cli_version.installed_claude_version", return_value="2.1.354"):
            app._ver_hint_note = ("", time.monotonic() + 6)
            self.assertEqual(self.header_items(app), [])

    def test_an_expired_note_is_dropped_and_redrawn(self):
        app = self.header_app(cliVersion="2.1.351")
        app._ver_hint_note = ("can't restart now: it is working", time.monotonic() + 0.05)
        app._dirty = False
        r, w = os.pipe()
        try:
            with patch("sys.stdin", os.fdopen(r)), patch.object(type(app), "_sync_terminal_size"):
                t0 = time.monotonic()
                app._wait_reader_event_kqueue()
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertIsNone(app._ver_hint_note)
            self.assertTrue(app._dirty)
        finally:
            os.close(w)

    def test_header_up_to_date_has_no_restart(self):
        app = self.header_app(cliVersion="2.1.354")
        with patch("mixhub.core.cli_version.installed_claude_version", return_value="2.1.354"):
            self.assertEqual(self.header_items(app), [])

    def test_auto_restart_pass_only_with_the_preference(self):
        app = self.make()
        self.local(app, isLive=True, cliVersion="2.1.351")
        with patch("mixhub.hub.cli_restart.installed_claude_version", return_value="2.1.354"), \
                patch("mixhub.hub.cli_restart.run_pass", return_value=[]) as rp, \
                patch.object(type(app), "_restart_worker_hub", return_value=object()):
            with patch("mixhub.hub.cli_restart.auto_enabled", return_value=False):
                app._maybe_restart_old_sessions()
            self.assertIsNone(getattr(app, "_cli_restart_thread", None))
            with patch("mixhub.hub.cli_restart.auto_enabled", return_value=True):
                app._maybe_restart_old_sessions()
                app._cli_restart_thread.join(2)
        rp.assert_called_once()
        self.assertEqual(rp.call_args.kwargs["limit"], 1)
        self.assertEqual(rp.call_args.kwargs["exclude_ids"], {LOCAL_ID})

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
        texts = self.drawn_texts(app)
        self.assertIn("R", texts)  # the row carries the machine's letter, like any session that is there
        self.assertFalse(any("→ Local one" in t for t in texts))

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

    # --- the row while and after its session moves --------------------------------------------------------
    def section_of(self, app, title):
        out, label = [], ""
        for r in app._sidebar_display_rows():
            if r["kind"] == "header":
                label = r["label"]
            elif r["kind"] == "session" and r["session"]["title"] == title:
                out.append((label, r["idx"] == app.selected_idx))
        return out

    def test_a_moved_row_stays_in_active_and_selected(self):
        t0 = time.time()
        row = {**self.local_row(), "title": "Moving", "inWorkingSet": True}
        moved = Path(self.root) / "data" / "moved"
        moved.mkdir(parents=True)
        peer = lambda at, *rows: P.write_cache("Remote", {"ok": True, "host": "Remote", "sessions": [raw(), *rows],
                                                          "fetchedAt": at}, cache_dir=self.cache)
        app = self.make()
        app.state_root = str(self.root)
        wrote = []

        def step(**now):
            row.update(now)
            app.refresh_data(force=True)
            return self.section_of(app, "Moving")
        with patch.object(app.hub, "listing", lambda q: {"sessions": [dict(row)], "counts": {}}), \
                patch.object(app, "_write_active_selection", lambda s, **k: wrote.append(s["id"])):
            step()
            app.selected_idx = next(i for i, s in enumerate(app.sessions) if s["id"] == LOCAL_ID)
            self.assertEqual(step(), [("Active", True)])
            (moved / f"{LOCAL_ID}.json").write_text(json.dumps({"to": "Remote", "at": t0 + 1, "role": "source", "state": "moving"}))
            (moved / f"{LOCAL_ID}.progress").write_text(json.dumps({"at": time.time()}))
            asleep = dict(isLive=False, inWorkingSet=False, agentState="dormant")
            self.assertEqual(step(**asleep), [("Active", True)])  # stopped here, not running there yet
            arriving = raw(LOCAL_ID, title="Moving", isLive=False, inWorkingSet=False, agentState="dormant", movedAway=True)
            peer(t0 + 5, arriving)  # a poll in the middle of it sees the locked copy arrive
            self.assertEqual(step(), [("Active", True)])
            app._peer_poller.poke.reset_mock()
            (moved / f"{LOCAL_ID}.json").write_text(json.dumps({"to": "Remote", "at": t0 + 9, "role": "source"}))
            (moved / f"{LOCAL_ID}.progress").unlink()
            peer(t0 + 5)
            self.assertEqual(step(), [("Active", True)])  # done, but the peer's list is from before that
            app._peer_poller.poke.assert_called_once()    # ask it now instead of at the next poll
            self.assertEqual(wrote, [])
            peer(t0 + 10, raw(LOCAL_ID, title="Moving"))
            self.assertEqual(step(), [("Active", True)])
            self.assertEqual(app.current_session()["id"], f"peer:Remote:claude:{LOCAL_ID}")
            self.assertEqual(step(), [("Active", True)])
            self.assertEqual(wrote, [f"peer:Remote:claude:{LOCAL_ID}"])
            peer(t0 + 20)  # closed there since, and no longer listed: the copy here is an old session
            self.assertEqual(step(), [("Recent", True)])
            self.assertEqual(app.current_session()["id"], LOCAL_ID)

    def test_a_session_moved_back_stays_selected(self):
        row = {**self.local_row(), "title": "Back"}
        app = self.make(sessions=[raw(LOCAL_ID, title="Back")])
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        P.write_cache("Remote", {"ok": True, "host": "Remote", "fetchedAt": time.time(),
                                 "sessions": [raw(LOCAL_ID, title="Back", isLive=False, movedAway=True)]}, cache_dir=self.cache)
        with patch.object(app.hub, "listing", lambda q: {"sessions": [dict(row)], "counts": {}}):
            app.refresh_data(force=True)
        self.assertEqual(self.section_of(app, "Back"), [("Active", True)])
        self.assertEqual(app.current_session()["id"], LOCAL_ID)

    # --- interrupted / incoming markers ------------------------------------------------------------------
    def mark_rec(self, app, sid=LOCAL_ID, **rec):
        d = Path(app.state_root) / "data" / "moved"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{sid}.json").write_text(json.dumps({"at": time.time(), **rec}))
        app._refresh_moved()

    def test_a_move_in_progress_shows_how_far_it_is_and_nothing_to_click(self):
        app = self.make()
        self.local(app)
        d = Path(app.state_root) / "data" / "moved"
        self.mark_rec(app, to="Remote", role="source", state="moving", move="m1")
        (d / f"{LOCAL_ID}.progress").write_text(json.dumps({"at": time.time()}))
        app._refresh_moved()
        self.assertEqual(self.labels(app), ["Moving to Remote…"])
        app._dirty = False
        (d / f"{LOCAL_ID}.progress").write_text(json.dumps({"at": time.time(), "percent": 42}))
        app._refresh_moved()
        self.assertTrue(app._dirty)
        self.assertEqual(self.labels(app), ["Moving to Remote… · 42%"])
        self.assertFalse(app.move_pill_specs(app.current_session(), "B")[0][2])
        (d / f"{LOCAL_ID}.progress").write_text(json.dumps({"at": time.time() - 60, "percent": 42}))
        app._refresh_moved()
        self.assertEqual(self.labels(app), ["Finish move to Remote"])  # the mover died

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
