"""Peer machines in the sidebar: rows, header status, open-on-peer window, no collision, no-peers unchanged."""
import json
import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import tui
from mixhub.move import peers as P
from mixhub.tmux.gateway import FakeTmux
from mixhub.tui.hubtui.peers_view import peer_status_label, peer_window_name

REMOTE = {"name": "Remote", "ssh": "remote"}
RID = "abcdef0123456789-aaaa"
LOCAL_ID = "11111111-1111-4111-8111-111111111111"


def raw(sid=RID, **kw):
    d = {"tool": "claude", "id": sid, "title": "Remote work", "cwd": "/Users/me/proj", "isLive": True,
         "agentState": "working", "updatedAt": time.time() - 30, "pinned": False, "inWorkingSet": True,
         "activeSubagents": 0, "inMixHubWindow": True}
    d.update(kw)
    return d


class PeersTuiTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.root = self.home / "hub"
        self.root.mkdir()
        self.cache = str(self.home / "peercache")
        os.makedirs(self.cache)
        self.hub = server.Hub(str(self.home), str(self.root))
        self.hub.processes = lambda: []
        self.hub.open_files = lambda _: {}
        self._tmux_env = os.environ.pop("TMUX", None)
        self.addCleanup(lambda: os.environ.__setitem__("TMUX", self._tmux_env) if self._tmux_env else None)

    def make(self, peers=True, sessions=None, **cache_kw):
        scr = MagicMock()
        scr.getmaxyx.return_value = (30, 32)
        if peers:
            P.write_cache("Remote", {"ok": True, "host": "Remote", "sessions": sessions if sessions is not None else [raw()],
                                  "fetchedAt": time.time() - cache_kw.get("ago", 0)}, cache_dir=self.cache)
        with patch.object(tui.HubTUI, "_init_colors"), patch("tui.curses.color_pair", side_effect=lambda p: p << 8):
            app = tui.HubTUI(scr, sidebar_only=True, hub_instance=self.hub, caf=MagicMock(),
                             seen_path=str(self.root / "data" / "seen.json"))
        if peers:
            app._peers_cfg = [REMOTE]
            app._peer_cache_dir = self.cache
            app._peer_poller = MagicMock()
            app.refresh_data(force=True, reorder=True)
        app.tmux = FakeTmux()
        app.tmux.sessions["pool"] = {"pool"}
        return app

    def local_row(self):
        return {"id": LOCAL_ID, "tool": "claude", "title": "Local one", "isLive": True, "agentState": "done_idle",
                "updatedAt": time.time() - 5, "cwd": "/w", "shortCwd": "/w"}

    def drawn_texts(self, app):
        with patch("tui.curses.color_pair", side_effect=lambda p: p << 8), patch.object(app, "_rebalance_sidebar_width_if_needed"):
            app.stdscr.addstr.reset_mock()
            app.draw()
            return [c.args[2] for c in app.stdscr.addstr.call_args_list if len(c.args) > 2 and isinstance(c.args[2], str)]

    # --- rows -----------------------------------------------------------------------------------------------
    def test_peer_section_renders_under_local_list(self):
        app = self.make()
        rows = app._sidebar_display_rows()
        hdr = [r for r in rows if r["kind"] == "header" and r.get("peer")]
        self.assertEqual([h["label"] for h in hdr], ["Remote"])
        sess = [r for r in rows if r["kind"] == "session" and r["session"].get("_peer")]
        self.assertEqual(len(sess), 1)
        self.assertGreater(rows.index(hdr[0]), -1)
        self.assertIs(rows[-1], sess[-1])
        self.assertEqual(sess[0]["session"]["id"], f"peer:Remote:claude:{RID}")
        texts = " ".join(self.drawn_texts(app))
        self.assertIn("Remote", texts)
        self.assertIn("↗ Remote", texts)
        for line in app.stdscr.addstr.call_args_list:
            a = line.args
            if isinstance(a[2], str):
                self.assertLessEqual(a[1] + tui.disp_width(a[2]), 32)

    def test_stale_header_and_errors(self):
        now = time.time()
        self.assertEqual(peer_status_label("Remote", {"stale": False}), "Remote")
        self.assertEqual(peer_status_label("Remote", {"stale": True, "lastGoodAt": now - 180}, now=now), "Remote · offline 3m")
        self.assertEqual(peer_status_label("Remote", {"stale": True, "error": "timeout"}, now=now), "Remote · timeout")
        self.assertEqual(peer_status_label("Remote", {"stale": True, "error": "not polled yet"}, now=now), "Remote · connecting")
        app = self.make(ago=300)
        self.assertEqual(app._sidebar_display_rows()[-2]["label"], "Remote · offline 5m")

    def test_live_plus_five_recent_nonlive_pinned_first(self):
        now = time.time()
        sess = [raw(f"old{i}", isLive=False, agentState="dormant", inWorkingSet=False, updatedAt=now - 1000 - i, title=f"Old {i}")
                for i in range(8)]
        sess.append(raw("live1", title="Live"))
        sess.append(raw("pin1", isLive=False, agentState="dormant", pinned=True, updatedAt=now - 99999, title="Pinned"))
        app = self.make(sessions=sess)
        titles = [r["session"]["title"] for r in app._sidebar_display_rows() if r["kind"] == "session" and r["session"].get("_peer")]
        self.assertEqual(titles[0], "Pinned")
        self.assertEqual(titles[1], "Live")
        self.assertEqual(titles[2:], [f"Old {i}" for i in range(5)])

    # --- selection / no collision ------------------------------------------------------------------------------
    def test_same_id_peer_and_local_do_not_collide(self):
        app = self.make(sessions=[raw(LOCAL_ID)])
        app.sessions.insert(0, self.local_row())
        peer_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        app.selected_idx = peer_idx
        self.assertEqual(app.current_session()["id"], f"peer:Remote:claude:{LOCAL_ID}")
        self.assertNotEqual(app._session_key(app.sessions[peer_idx]), app._session_key(app.sessions[0]))
        self.assertFalse(app.is_session_unread(app.sessions[peer_idx]))
        app.refresh_data(force=True)
        self.assertEqual(app.current_session()["id"], f"peer:Remote:claude:{LOCAL_ID}")
        # Local rows list excludes the peer one even though the raw ids are equal
        local = [r for r in app._local_display_rows() if r["kind"] == "session"]
        self.assertTrue(all(not r["session"].get("_peer") for r in local))

    def test_peer_session_that_finishes_rings_and_stays_unread_until_opened(self):
        app = self.make(sessions=[raw()])
        peer_id = f"peer:Remote:claude:{RID}"
        app.selected_idx = -1
        now = time.time() + 5  # the turn ends a few seconds after the sidebar started
        P.write_cache("Remote", {"ok": True, "host": "Remote", "fetchedAt": now, "sessions": [raw(
            agentState="wait_input", updatedAt=now, attentionAt=now, lastUserAt=now - 40,
            hasAssistantReply=True, tailStatus="wait_input")]}, cache_dir=self.cache)
        bells = []
        with patch.object(app, "_emit_completion_bell", side_effect=lambda n: bells.append(n) or n):
            app.refresh_data(force=True)
            app.refresh_data(force=True)
        self.assertEqual(bells, [1])  # one bell for the finished turn, not one per refresh
        row = next(s for s in app.sessions if s.get("id") == peer_id)
        app.selected_idx = -1  # looking at something else (the row being read right now is never unread)
        self.assertTrue(app.is_session_unread(row))
        app._mark_session_seen(row)
        self.assertFalse(app.is_session_unread(row))

    def test_peer_row_keeps_the_fields_unread_needs_and_none_when_the_peer_is_older(self):
        app = self.make(sessions=[raw(attentionAt=5.0, lastUserAt=4.0, hasAssistantReply=False, tailStatus="ball_in_model"),
                                  raw("old-peer")])
        rows = {s["_peer"]["id"]: s for s in app.sessions if s.get("_peer")}
        self.assertEqual((rows[RID]["attentionAt"], rows[RID]["lastUserAt"]), (5.0, 4.0))
        self.assertIs(rows[RID]["hasAssistantReply"], False)
        self.assertEqual(rows[RID]["tailStatus"], "ball_in_model")
        # an older peer sends none of them: nothing is invented (False would hide unread, a 0 time would too)
        self.assertNotIn("hasAssistantReply", rows["old-peer"])
        self.assertNotIn("attentionAt", rows["old-peer"])

    def test_click_selects_peer_row_and_writes_peer_selection(self):
        app = self.make(sessions=[raw(isLive=False, agentState="done_idle", inMixHubWindow=False)])
        list_top, _, _ = app._list_bounds(30)
        rows = app._sidebar_display_rows()
        r_idx = next(i for i, r in enumerate(rows) if r["kind"] == "session" and r["session"].get("_peer"))
        sel = {}
        with patch.object(app, "_write_active_selection", side_effect=lambda s, **k: sel.update(id=s["id"], **k)):
            app._handle_mouse(parsed_event=(0, 5, list_top + r_idx - app.list_scroll, False))
        self.assertEqual(sel["id"], f"peer:Remote:claude:{RID}")
        self.assertTrue(sel["activate_reader"])
        self.assertEqual(app.tmux.calls, [])  # single click never touches tmux

    def test_single_click_opens_a_live_peer_session_like_a_local_one(self):
        # Local rows: a single click on a session running in the pool shows its CLI. Peer rows behave the same.
        app = self.make()
        list_top, _, _ = app._list_bounds(30)
        rows = app._sidebar_display_rows()
        r_idx = next(i for i, r in enumerate(rows) if r["kind"] == "session" and r["session"].get("_peer"))
        with patch.object(app, "_write_active_selection"):
            app._handle_mouse(parsed_event=(0, 5, list_top + r_idx - app.list_scroll, False))
        made = [c for c in app.tmux.calls if c[1][:1] == ["new-window"] or (c[1] and c[1][0] == "new-window")]
        self.assertTrue(made, app.tmux.calls)
        self.assertIn(peer_window_name("Remote", "claude", RID), " ".join(map(str, made[0][1])))

    def test_single_click_that_opens_a_peer_window_does_not_also_raise_the_reader(self):
        # Two windows asked to show at once fight for focus; local rows pass activate_reader=False when native.
        app = self.make()
        list_top, _, _ = app._list_bounds(30)
        rows = app._sidebar_display_rows()
        r_idx = next(i for i, r in enumerate(rows) if r["kind"] == "session" and r["session"].get("_peer"))
        with patch.object(app, "_write_active_selection") as w:
            app._handle_mouse(parsed_event=(0, 5, list_top + r_idx - app.list_scroll, False))
        self.assertTrue(w.called)
        self.assertFalse(w.call_args.kwargs.get("activate_reader"))

    def test_single_click_on_peer_session_running_outside_mixhub_does_not_open(self):
        app = self.make(sessions=[raw(inMixHubWindow=False)])
        list_top, _, _ = app._list_bounds(30)
        rows = app._sidebar_display_rows()
        r_idx = next(i for i, r in enumerate(rows) if r["kind"] == "session" and r["session"].get("_peer"))
        with patch.object(app, "_write_active_selection"):
            app._handle_mouse(parsed_event=(0, 5, list_top + r_idx - app.list_scroll, False))
        self.assertEqual(app.tmux.calls, [])

    def test_preview_is_metadata_only(self):
        app = self.make()
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        lines = app.build_transcript_lines(60)
        text = "\n".join(t for _, t in lines)
        self.assertIn("Remote work", text)
        self.assertIn("claude", text)
        self.assertIn("/Users/me/proj", text)
        self.assertIn("Enter opens it on Remote", text)
        self.assertEqual(app.user_turns, [])

    # --- open on peer -----------------------------------------------------------------------------------------
    def expected_cmd(self):
        return P.window_command(P.ssh_argv(REMOTE, P.remote(f"mixhub attach {RID}"), tty=True), "Remote")

    def test_enter_creates_window_with_ssh_command(self):
        app = self.make()
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        wname = f"r-Remote-claude-{RID[:12]}"
        self.assertEqual(peer_window_name("Remote", "claude", RID), wname)
        app._on_sidebar_selection_changed(activate_live=True)
        news = [c for c in app.tmux.calls if c[1][0] == "new-window"]
        self.assertEqual(len(news), 1)
        self.assertEqual(news[0], ("pool", ("new-window", "-t", "pool:", "-n", wname, self.expected_cmd())))
        self.assertIn(("pool", ("select-window", "-t", f"pool:{wname}")), app.tmux.calls)
        self.assertEqual(app._active_hubpool_win, wname)
        app._peer_poller.poke.assert_called()
        self.assertTrue(all(c[0] == "pool" for c in app.tmux.calls))

    def test_existing_window_is_focused_not_duplicated(self):
        app = self.make()
        wname = f"r-Remote-claude-{RID[:12]}"
        app.tmux.windows["pool"] = ["reader", wname]
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        app._on_sidebar_selection_changed(activate_live=True)
        self.assertEqual([c for c in app.tmux.calls if c[1][0] == "new-window"], [])
        self.assertIn(("pool", ("select-window", "-t", f"pool:{wname}")), app.tmux.calls)

    def test_open_button_zone_opens_instead_of_pinning(self):
        app = self.make()
        list_top, _, _ = app._list_bounds(30)
        rows = app._sidebar_display_rows()
        r_idx = next(i for i, r in enumerate(rows) if r["kind"] == "session" and r["session"].get("_peer"))
        with patch.object(app.hub, "action") as act:
            app._handle_mouse(parsed_event=(0, 29, list_top + r_idx, False))
        act.assert_not_called()
        self.assertEqual(len([c for c in app.tmux.calls if c[1][0] == "new-window"]), 1)

    def test_reader_enter_on_peer_opens_it(self):
        app = self.make()
        app.selected_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        specs = app._sync_preview_focus(app.current_session(), "B", False)
        self.assertEqual(specs[0], ("Open on Remote", "peer_open", True))
        app._execute_preview_action("peer_open")
        self.assertEqual(len([c for c in app.tmux.calls if c[1][0] == "new-window"]), 1)

    # --- new on peer ------------------------------------------------------------------------------------------
    def test_new_on_peer_menu_and_launch(self):
        app = self.make()
        with patch("tui.shutil.which", side_effect=lambda b: "/bin/" + b):
            app._new_session_items_cache = None
            keys = [r[0] for r in app.menu_session_items()]
            self.assertEqual(keys[0], "target")  # the per-agent "<Agent> on Remote" rows are gone: one target row instead
            self.assertFalse([k for k in keys if k.startswith("peer-new:")])
            app.set_new_target("Remote")
            app._launch_new_agent_session("codex")
        news = [c for c in app.tmux.calls if c[1][0] == "new-window"]
        self.assertEqual(len(news), 1)
        argv = news[0][1]
        self.assertRegex(argv[4], r"^r-Remote-new-\d+$")
        folder = shlex.quote(app._short_folder(app._new_session_folder()))  # the folder the card shows
        self.assertEqual(argv[5], P.window_command(P.ssh_argv(REMOTE, P.remote(f"mixhub new codex --cwd {folder} --attach"), tty=True), "Remote"))

    # --- no peers ---------------------------------------------------------------------------------------------
    def test_no_peers_changes_nothing(self):
        app = self.make(peers=False)
        app._peers_cfg = []
        app.sessions.insert(0, self.local_row())
        self.assertEqual(app._sidebar_display_rows(), app._local_display_rows())
        self.assertFalse(any(r.get("peer") for r in app._sidebar_display_rows()))
        with patch("tui.shutil.which", side_effect=lambda b: "/bin/" + b):
            app._new_session_items_cache = None
            self.assertEqual(app.menu_session_items()[:-1], app.new_session_items())  # + the `in <folder> ▾` row
        self.assertFalse(any("↗ Local" in t for t in self.drawn_texts(app)))
        self.assertIsNone(getattr(app, "_peer_poller", None))

    def test_isolated_runs_never_start_a_poller_or_read_real_prefs(self):
        app = self.make(peers=False)
        self.assertEqual(app._peer_cfg(), [])


if __name__ == "__main__":
    unittest.main()
