#!/usr/bin/env python3
"""
Theme roles, `TmuxGateway` and its in-memory fake, and the one text-width implementation.
"""
from __future__ import annotations

import os
import sys
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mixhub.core.textwidth import char_width, disp_pad, disp_trunc, disp_width, disp_wrap
from mixhub.tmux.gateway import FakeTmux, TmuxGateway, clean_tmux_env
from mixhub.tui.core.style import (
    AGE_ROLES,
    DEFAULT_THEME,
    P_AGENT_CLAUDE,
    P_DONE,
    P_META,
    P_STAT_FAIL,
    P_STAT_T3,
    P_STAT_T4,
    P_UNSEL,
    P_USER_BOX,
    P_WHITE,
    Style,
    Theme,
)


class TuiCorePrimitivesTests(unittest.TestCase):
    def test_theme_enforces_five_state_age_roles_zero_bold_and_bg_minus_one(self) -> None:
        theme = Theme()
        self.assertEqual(
            AGE_ROLES,
            ("age.working", "age.wait", "age.unread", "age.failed", "age.seen"),
        )
        for role in AGE_ROLES:
            for state in ("rest", "selected", "hover", "active"):
                st = theme.style(role, state)
                self.assertFalse(st.bold, f"{role} ({state}) must have bold=False")
                self.assertEqual(st.bg, -1, f"{role} ({state}) must have bg=-1")

        self.assertEqual(theme.style("age.working").pair, P_DONE)
        self.assertIn(theme.style("age.wait").pair, (P_STAT_T3, P_STAT_T4))
        self.assertIn(theme.style("age.unread").pair, (35, P_STAT_T3))
        self.assertIn(theme.style("age.failed").pair, (P_STAT_T4, P_STAT_FAIL))
        self.assertEqual(theme.style("age.seen", "rest").pair, 4)
        self.assertEqual(theme.style("age.seen", "selected").pair, P_META)

        # Menu item hover uses P_USER_BOX + bold
        hov = theme.style("menu.item", "hover")
        self.assertEqual(hov.pair, P_USER_BOX)
        self.assertTrue(hov.bold)

    def test_tmux_gateway_and_fake_tmux(self) -> None:
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-501/default,123,0"}):
            cleaned = clean_tmux_env()
            self.assertNotIn("TMUX", cleaned)
            self.assertIn("TMUX", os.environ)

        gw = TmuxGateway(tmux_bin="/opt/homebrew/bin/tmux", pool_socket="hubpool")
        self.assertEqual(gw.build_argv(["list-panes"], server="outer"), ["tmux", "-L", "mixhub", "list-panes"])
        self.assertEqual(
            gw.build_argv(["list-windows"], server="pool"),
            ["tmux", "-L", "hubpool", "list-windows"],
        )

        fake = FakeTmux()
        self.assertTrue(fake.is_io_allowed())
        self.assertTrue(fake.has_session("hub", server="outer"))
        self.assertFalse(fake.has_session("nonexistent", server="outer"))
        fake.windows["pool"] = ["reader", "w-claude-1234567890ab"]
        self.assertEqual(fake.list_windows("pool", server="pool"), ["reader", "w-claude-1234567890ab"])
        fake.select_pane("%1", server="outer", async_run=True)
        self.assertEqual(fake.selected_panes, ["%1"])
        fake.send_keys("pool:w-claude-1234567890ab", "hello", server="pool", literal=True)
        self.assertEqual(fake.sent_keys, [("pool:w-claude-1234567890ab", "hello", True)])

    def test_disp_wrap_breaks_english_between_words(self) -> None:
        # The preview cut words mid-way ("instead of f / ailing"); CJK has no spaces and still wraps per character
        text = "so a short overlap waits instead of failing, and add a nightly job"
        lines = disp_wrap(text, 24)
        self.assertEqual(lines, ["so a short overlap waits", "instead of failing, and", "add a nightly job"])
        self.assertEqual(disp_wrap("x" * 30, 12), ["x" * 12, "x" * 12, "x" * 6])  # a word wider than the line
        cjk = disp_wrap("数据库迁移需求说明与回滚方案", 10)
        self.assertEqual("".join(cjk), "数据库迁移需求说明与回滚方案")
        self.assertTrue(all(disp_width(line) <= 10 for line in cjk))
        self.assertEqual(disp_wrap("  ● indented reply that wraps here", 20)[0], "  ● indented reply")

    def test_textwidth_deduplicated_across_tui_and_agy_claude_filter(self) -> None:
        import agy_claude_filter
        import tui

        self.assertIs(tui.char_width, char_width)
        self.assertIs(tui.disp_width, disp_width)
        self.assertIs(tui.disp_trunc, disp_trunc)
        self.assertIs(tui.disp_pad, disp_pad)
        self.assertIs(tui.disp_wrap, disp_wrap)
        self.assertIs(agy_claude_filter.char_width, char_width)
        self.assertEqual(agy_claude_filter._char_disp_width("你"), 2)
        self.assertEqual(agy_claude_filter._char_disp_width("a"), 1)
        self.assertEqual(agy_claude_filter._char_disp_width("◈"), 1)


if __name__ == "__main__":
    unittest.main()
