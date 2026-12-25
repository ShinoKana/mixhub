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
from mixhub.tui.hubtui.peers_view import peer_window_name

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
            app._own_machine = "Laptop"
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

    def test_a_session_copied_to_the_other_machine_is_listed_once(self):
        from mixhub.tui.hubtui.peers_view import one_row_per_session as one
        row = lambda **k: {"tool": "codex", "id": "c1", **k}
        there = lambda **k: {"tool": "codex", "id": "peer:x", "_peer": {"tool": "codex", "id": "c1"}, **k}
        for mine, other, kept in ((row(), there(), 0), (row(), there(pinned=True), 1), (row(isLive=True), there(pinned=True), 0),
                                  (row(pinned=True), there(isLive=True), 1)):
            self.assertEqual(one([mine], [other]), [[mine, other][kept]])
        self.assertEqual(len(one([row(tool="claude")], [{**there(), "_peer": {"tool": "claude", "id": "c1"}}])), 2)

    # --- rows -----------------------------------------------------------------------------------------------
    def test_peer_rows_sit_in_the_state_sections_and_name_their_machine(self):
        now = time.time()
        app = self.make(sessions=[raw(), raw("pin1", title="Pinned there", pinned=True, isLive=False, inWorkingSet=False,
                                            agentState="dormant", updatedAt=now - 500),
                                  raw("old1", title="Old there", isLive=False, inWorkingSet=False, agentState="dormant",
                                      updatedAt=now - 7200)])
        old = lambda i, ago: {**self.local_row(), "id": i, "title": i, "isLive": False, "agentState": "dormant", "updatedAt": now - ago}
        app.sessions[0:0] = [self.local_row(), old("newer", 3600), old("older", 9000)]
        rows = app._sidebar_display_rows()
        self.assertEqual(["" if r["kind"] == "spacer" else r["label"] if r["kind"] == "header" else r["session"]["title"] for r in rows],
                         ["Pinned", "Pinned there", "", "Active", "Local one", "Remote work", "", "Recent", "newer", "Old there", "older"])
        before = (app.selected_idx, set(app._collapsed_sections))
        app._handle_mouse(parsed_event=(0, 8, app._list_bounds(30)[0] + 2, False))  # a click on the blank line does nothing
        self.assertEqual((app.selected_idx, set(app._collapsed_sections)), before)
        self.assertEqual([r["count"] for r in rows if r["kind"] == "header"], [1, 2, 3])
        self.assertTrue(all(app.sessions[r["idx"]] is r["session"] for r in rows if r["kind"] == "session"))
        texts = self.drawn_texts(app)
        tags = [t for t in texts if t in ("R", "L")]
        self.assertEqual(tags, ["R", "R", "R"])  # only rows of the other machine carry a letter
        for line in app.stdscr.addstr.call_args_list:
            a = line.args
            if isinstance(a[2], str):
                self.assertLessEqual(a[1] + tui.disp_width(a[2]), 32)

    def test_machine_letters_grow_until_they_differ_and_need_a_second_machine(self):
        from mixhub.tui.sidebar_rows import machine_tags
        self.assertEqual(machine_tags(["laptop", "Remote"]), {"laptop": "L", "Remote": "R"})
        self.assertEqual(machine_tags(["mini", "macbook"]), {"mini": "Mi", "macbook": "Ma"})
        app = self.make(peers=False)
        app.sessions[0:0] = [self.local_row()]
        app._peers_cfg = []
        self.assertNotIn("L", self.drawn_texts(app))

    def test_exit_to_terminal_detaches_only_this_view(self):
        app = self.make(peers=False)
        self.assertNotIn("exit", [r[0] for r in app.mixhub_menu_items()])  # not in the tmux workspace: nothing to leave
        with patch.dict(os.environ, {"TMUX": "x", "HUB_OUTER_SESSION": "hub-2"}), \
             patch.object(app, "_check_sidebar_popover_focus_loss", return_value=False):
            app.provider_dropdown_open = True
            self.assertTrue(any("Exit to terminal" in t for t in self.drawn_texts(app)))
            app._handle_mouse(parsed_event=(0, 8, app.PROVIDER_CARD_Y + len(app.mixhub_menu_items()), False))
        self.assertIsNone(app.provider_filter)
        self.assertFalse(app.provider_dropdown_open)
        self.assertEqual([c[1] for c in app.tmux.calls if "detach-client" in c[1]], [("detach-client", "-s", "hub-2")])

    def test_a_moved_session_is_one_row(self):
        app = self.make(sessions=[raw(LOCAL_ID, title="Over there")])
        app.sessions.insert(0, self.local_row())
        app._moved_map, app._moved_kind = {LOCAL_ID: "Remote"}, {LOCAL_ID: ""}
        titles = lambda: [r["session"]["title"] for r in app._sidebar_display_rows() if r["kind"] == "session"]
        self.assertEqual(titles(), ["Over there"])
        app._moved_kind = {LOCAL_ID: "moving"}  # cut off half way: the copy here is what finishes the move
        self.assertEqual(titles(), ["Local one", "Over there"])
        app._moved_kind = {LOCAL_ID: ""}
        app.sessions.pop()  # the peer no longer lists it
        self.assertEqual(titles(), ["Local one"])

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
        # Not moved, just the same id on both machines: both rows are listed
        self.assertEqual(len([r for r in app._sidebar_display_rows() if r["kind"] == "session"]), 2)
        peer_idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer"))
        app.selected_idx = peer_idx
        self.assertEqual(app.current_session()["id"], f"peer:Remote:claude:{LOCAL_ID}")
        self.assertNotEqual(app._session_key(app.sessions[peer_idx]), app._session_key(app.sessions[0]))
        self.assertFalse(app.is_session_unread(app.sessions[peer_idx]))
        app.refresh_data(force=True)
        self.assertEqual(app.current_session()["id"], f"peer:Remote:claude:{LOCAL_ID}")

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

    def test_a_session_moved_here_is_one_row_not_also_its_locked_copy_on_the_peer(self):
        app = self.make(sessions=[raw("moved-here-1", title="Moved here", movedAway=True), raw()])
        app.sessions.insert(0, {**self.local_row(), "id": "moved-here-1", "title": "Moved here"})
        rows = [r["session"] for r in app._sidebar_display_rows() if r["kind"] == "session"]
        self.assertEqual([bool(s.get("_peer")) for s in rows if s["title"] == "Moved here"], [False])
        self.assertIn("Remote work", [s["title"] for s in rows])

    def test_what_was_read_here_before_a_move_stays_read(self):
        now = time.time()
        app = self.make(sessions=[raw(isLive=True, agentState="done_idle", updatedAt=now, attentionAt=now, lastUserAt=now - 40,
                                      hasAssistantReply=True)])
        app._seen_state = {"bootstrapAt": now - 100, "seen": {}, "attn": {}}
        app.selected_idx = -1
        row = next(s for s in app.sessions if s.get("_peer"))
        self.assertTrue(app.is_session_unread(row))
        app._seen_state["seen"][f"{row['_peer']['tool']}:{row['_peer']['id']}"] = now + 1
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

    # --- machine rows in the footer (CPU / memory) ----------------------------------------------------------
    def put_system(self, app, ticks, at, **kw):
        sysd = {"cpuTicks": ticks, "bootSec": 77, "memoryUsedMiB": 45 * 1024.0, "memoryTotalMiB": 48 * 1024.0, "pressure": 1}
        sysd.update(kw)
        P.write_cache("Remote", {"ok": True, "host": "Remote", "hostname": "mini", "sessions": [], "fetchedAt": at,
                                 "system": sysd}, cache_dir=self.cache)
        app.refresh_data(force=True)

    def footer_rows(self, app, h=30):
        app.stdscr.getmaxyx.return_value = (h, 32)
        app._sys_metrics_ts, app._sys_metrics_val = time.monotonic() + 1e9, {
            "sysCpuPercent": 32, "sysMemoryUsedMB": 14.8 * 1024, "sysMemoryTotalMB": 16384.0, "sysMemoryPercent": 90,
            "sysMemoryPressureLevel": 2}
        with patch("tui.curses.color_pair", side_effect=lambda p: p << 8), patch.object(app, "_rebalance_sidebar_width_if_needed"):
            app.stdscr.addstr.reset_mock()
            app.draw()
        rows = {}
        for c in app.stdscr.addstr.call_args_list:
            y, x, text = c.args[:3]
            rows.setdefault(y, {})[x] = (text, c.args[3] if len(c.args) > 3 else 0)
        return rows

    def line(self, row):
        out = [" "] * 32
        for x, (text, _) in sorted(row.items()):
            for i, ch in enumerate(text):
                if x + i < 32:
                    out[x + i] = ch
        return "".join(out).rstrip()

    def test_footer_one_row_per_machine_and_cpu_is_unknown_on_the_first_read_then_computed(self):
        app = self.make()
        now = time.time()
        with patch("os.getloadavg", side_effect=AssertionError("load average")):
            self.put_system(app, [100, 50, 850, 0], now - 10)
            rows = self.footer_rows(app)
            self.assertEqual(self.line(rows[28]), "   Remote  --% 45.0/48G")
            self.assertEqual(self.line(rows[29])[:24], " ▴ Laptop  32% 14.8/16G!")
            self.assertEqual(rows[29][25][0], tui.WEB_LINK_LABEL)
            self.put_system(app, [200, 100, 1000, 0], now - 1)
            self.assertEqual(self.line(self.footer_rows(app)[28]), "   Remote  50% 45.0/48G")

    def test_memory_is_colored_by_pressure_not_by_how_full_it_is(self):
        app = self.make()
        self.put_system(app, [1, 1, 1, 0], time.time() - 1)  # 45 of 48 GB, pressure normal
        rows = self.footer_rows(app)
        self.assertEqual(rows[28][15], ("45.0/48G", tui.P_STAT_T1 << 8))
        self.assertEqual(rows[29][15], ("14.8/16G!", tui.P_STAT_T3 << 8))  # the local machine is under warn pressure
        self.put_system(app, [1, 1, 1, 0], time.time() - 1, pressure=4)
        self.assertEqual(self.footer_rows(app)[28][15], ("45.0/48G!!", tui.P_STAT_T4 << 8))
        self.put_system(app, [1, 1, 1, 0], time.time() - 1, pressure=None)
        self.assertEqual(self.footer_rows(app)[28][15], ("45.0/48G?", tui.P_DIM << 8))

    def test_footer_offline_and_stale_show_no_numbers(self):
        app = self.make(ago=0)
        self.assertEqual(self.line(self.footer_rows(app)[28]), "   Remote no data")  # an older peer: sessions only
        self.put_system(app, [1, 1, 1, 0], time.time() - 80)
        self.assertEqual(self.line(self.footer_rows(app)[28]), "   Remote stale 80s")
        P.write_cache("Remote", {"ok": False, "error": "timeout", "fetchedAt": time.time()}, cache_dir=self.cache)
        app.refresh_data(force=True)
        self.assertEqual(self.line(self.footer_rows(app)[28]), "   Remote offline 80s")

    def test_machine_names_get_the_room_there_is_and_both_rows_line_up(self):
        from mixhub.tui.hubtui.footer import machine_cells, machine_name_width
        ok = lambda used, total, pressure=1: {"state": "ok", "cpu": 100, "used": used * 1024, "total": total * 1024, "pressure": pressure}

        def rows(names, width, sts=(ok(121.5, 128), ok(14.8, 16, 2))):
            limits = (width - 1, width - 2 - 5 - 1)  # the lower row ends in `↗ web`
            n = machine_name_width(names, min(limits))
            out = [machine_cells(name, st, limit, n) for name, st, limit in zip(names, sts, limits)]
            for cells, limit in zip(out, limits):
                for (x, t, _), (x1, _, _) in zip(cells, cells[1:] + [(limit + 1, "", "")]):
                    self.assertLess(x + tui.disp_width(t), x1)  # a space between two cells, nothing past the edge
            self.assertEqual(*[[x for x, _, _ in cells] for cells in out])
            return [[t for _, t, _ in cells] for cells in out]
        self.assertEqual(rows(("Mini", "Mac"), 32), [["Mini", "100%", "121.5/128G"], ["Mac", "100%", "14.8/16G!"]])
        self.assertEqual(rows(("Remote", "Laptop"), 32), [["Remote", "100%", "121.5/128G"], ["Laptop", "100%", "14.8/16G!"]])
        self.assertEqual(rows(("Station", "Laptop"), 32), [["Station", "100%", "121.5/128G"], ["Laptop", "100%", "15/16G!"]])
        self.assertEqual(rows(("Workstation", "Laptop"), 32)[0][0], "Workst…")  # a long name gives way to the numbers
        self.assertEqual(rows(("Workstation", "Laptop"), 44), [["Workstation", "100%", "121.5/128G"], ["Laptop", "100%", "14.8/16G!"]])
        self.assertEqual(rows(("Remote", "Laptop"), 28), [["Remote", "100%", "121.5/128G"], ["Laptop", "100%", "15G!"]])

    def test_footer_without_peers_keeps_the_single_machine_row_and_the_quota_place(self):
        app = self.make(peers=False)
        rows = self.footer_rows(app)
        self.assertEqual(self.line(rows[29])[:20], "  ▴ cpu 32%  mem 90%")
        self.assertNotIn("Local", "".join(t for r in rows.values() for t, _ in r.values()))

    def test_footer_fits_32_columns_and_tight_heights(self):
        app = self.make()
        self.put_system(app, [1, 1, 1, 0], time.time() - 1, pressure=4, memoryUsedMiB=47.8 * 1024)
        for h in (16, 14, 12):
            rows = self.footer_rows(app, h=h)
            self.assertIn("Remote", self.line(rows[h - 2]))
            self.assertIn("Laptop", self.line(rows[h - 1]))
            for r in rows.values():
                for x, (text, _) in r.items():
                    self.assertLessEqual(x + tui.disp_width(text), 32)

    def test_footer_blocks_are_set_apart_by_a_blank_row(self):
        """Sessions, quota and machines each stand apart: one blank row above the quota, one above the machine rows."""
        from mixhub.tui.hubtui import footer as F
        quota = [{"key": k, "rem_5h": 70, "rem_wk": 60, "reset_5h": "20:40", "reset_wk": "12/23"} for k in ("cc", "cx", "agy")]
        many = [raw(f"{i:02d}" + "a" * 34, title=f"work {i}") for i in range(40)]  # live peer rows fill the list
        for peers, machines in ((True, 2), (False, 1)):
            app = self.make(peers=peers, sessions=many)
            agents = [r for r in F._FOOTER_AGENTS if r[0] in ("cc", "cx", "agy")]
            with patch.object(F._quota, "get_cli_quota_metrics", return_value=quota), \
                    patch.object(type(app), "_footer_agents", lambda _self: agents):
                self.footer_rows(app)  # learns how many quota rows there are
                rows = self.footer_rows(app)
            texts = {y: self.line({x: v for x, v in r.items() if x < 31}).strip() for y, r in rows.items()}
            q_ys = sorted(y for y, t in texts.items() if t.split()[:1] in (["claude"], ["codex"], ["gemini"]))
            self.assertEqual(q_ys, [30 - machines - 1 - 3 + i for i in range(3)])
            self.assertEqual(texts.get(q_ys[0] - 1, ""), "", "blank row between the sessions and the quota")
            self.assertEqual(texts.get(q_ys[-1] + 1, ""), "", "blank row between the quota and the machine rows")
            self.assertEqual(q_ys[-1] + 2, 30 - machines)
            _, bottom, _ = app._list_bounds(30)
            self.assertEqual(bottom, q_ys[0] - 1)
            if peers:
                self.assertTrue(texts.get(bottom - 1), "the list still runs down to the blank row")

    def test_tight_heights_drop_the_blank_rows_first(self):
        app = self.make()
        app._footer_quota_n = 3
        self.assertEqual(app._list_bounds(16)[1], 16 - 5)
        self.assertEqual(app._list_bounds(30)[1], 30 - 7)
        app._footer_quota_n = 0
        self.assertEqual(app._list_bounds(30)[1], 30 - 3)

    def test_clicking_a_machine_row_collapses_quota_and_machines_stay(self):
        app = self.make()
        self.footer_rows(app)
        before = bool(getattr(app, "footer_quota_collapsed", False))
        app._handle_mouse(parsed_event=(0, 6, 28, False))
        self.assertNotEqual(bool(app.footer_quota_collapsed), before)
        rows = self.footer_rows(app)
        self.assertIn("Remote", self.line(rows[28]))
        self.assertIn("Laptop", self.line(rows[29]))

    def test_peer_session_rss_comes_through(self):
        app = self.make(sessions=[raw(rssMiB=812.4), raw("no-rss")])
        rows = {s["_peer"]["id"]: s for s in app.sessions if s.get("_peer")}
        self.assertEqual(rows[RID]["rss_mb"], 812.4)
        self.assertNotIn("rss_mb", rows["no-rss"])

    def test_selected_running_session_shows_its_rss_and_others_do_not(self):
        app = self.make(sessions=[raw(rssMiB=1300.0), raw("quiet", title="Quiet one"), raw("dead", isLive=False, title="Dead one", rssMiB=50.0)])
        idx = next(i for i, s in enumerate(app.sessions) if s.get("_peer", {}).get("id") == RID)
        quiet = next(i for i, s in enumerate(app.sessions) if s.get("_peer", {}).get("id") == "quiet")
        dead = next(i for i, s in enumerate(app.sessions) if s.get("_peer", {}).get("id") == "dead")
        for sel, want in ((-1, None), (idx, "1.3G"), (quiet, None), (dead, None)):
            app.selected_idx = sel
            texts = self.drawn_texts(app)
            self.assertEqual("1.3G" in texts, want == "1.3G", (sel, texts))
            self.assertFalse(any(t in ("0M", "50M") for t in texts))
        app.selected_idx = idx
        self.drawn_texts(app)
        calls = [c.args for c in app.stdscr.addstr.call_args_list if len(c.args) > 2 and c.args[2] == "1.3G"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1] + 4, 5 + 21 - len(" R"))  # right end of the title area, before the machine letter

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
        return P.window_command(P.ssh_argv(REMOTE, P.remote(f"mixhub attach {RID}"), tty=True), "Remote", reconnect=True)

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
        self.assertFalse(any(r["session"].get("_peer") for r in app._sidebar_display_rows() if r["kind"] == "session"))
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
