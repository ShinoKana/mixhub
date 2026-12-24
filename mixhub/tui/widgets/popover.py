#!/usr/bin/env python3
"""
The floating sidebar menus (`relay`, `new_session`, `provider`): their items, hotkeys, place and drawing.
"""
from __future__ import annotations

from typing import Any, Sequence

try:
    import curses
except ImportError:  # pragma: no cover
    curses = None  # type: ignore[assignment]

from mixhub.core.textwidth import disp_pad, disp_width
from mixhub.tui.core.style import (
    P_AGENT_OPENCODE,
    P_AGENT_OPENCODE_SEL,
    P_AGENT_AGY,
    P_AGENT_AGY_SEL,
    P_AGENT_CLAUDE,
    P_AGENT_CLAUDE_SEL,
    P_AGENT_CODEX,
    P_AGENT_CODEX_SEL,
    P_DONE,
    P_DONE_SEL,
    P_META,
    P_UNSEL,
    P_USER_BOX,
)

POPOVER_W = 22
PROVIDER_CARD_Y = 1
PROVIDER_CARD_X = 4
NEW_SESSION_CARD_Y = 2

PROVIDER_FILTER_ITEMS: tuple[tuple[str | None, str, int, int], ...] = (
    (None, "All", P_UNSEL, P_USER_BOX),
    ("claude", "Claude Code", P_AGENT_CLAUDE, P_AGENT_CLAUDE_SEL),
    ("codex", "Codex", P_AGENT_CODEX, P_AGENT_CODEX_SEL),
    ("opencode", "OpenCode", P_AGENT_OPENCODE, P_AGENT_OPENCODE_SEL),
    ("gemini", "Gemini", P_AGENT_AGY, P_AGENT_AGY_SEL),
)

NEW_SESSION_ITEMS: tuple[tuple[str, str, int, int], ...] = (
    ("claude", "Claude Code", P_AGENT_CLAUDE, P_AGENT_CLAUDE_SEL),
    ("codex", "Codex", P_AGENT_CODEX, P_AGENT_CODEX_SEL),
    ("opencode", "OpenCode", P_AGENT_OPENCODE, P_AGENT_OPENCODE_SEL),
    ("agy", "Gemini", P_AGENT_AGY, P_AGENT_AGY_SEL),
)

RELAY_TO_ITEMS: tuple[tuple[str, str, int, int], ...] = (
    ("claude", "Claude Code", P_AGENT_CLAUDE, P_AGENT_CLAUDE_SEL),
    ("agy", "Gemini", P_AGENT_AGY, P_AGENT_AGY_SEL),
    ("codex", "Codex", P_AGENT_CODEX, P_AGENT_CODEX_SEL),
    ("deepseek", "DeepSeek", P_DONE, P_DONE_SEL),
)

PROVIDER_HOTKEYS: dict[int, str | None] = {
    ord("1"): None, ord("a"): None, ord("A"): None,
    ord("2"): "claude", ord("c"): "claude", ord("C"): "claude",
    ord("3"): "codex", ord("x"): "codex", ord("X"): "codex",
    ord("4"): "gemini", ord("g"): "gemini", ord("G"): "gemini",
    ord("5"): "deepseek", ord("d"): "deepseek", ord("D"): "deepseek",
}

NEW_SESSION_HOTKEYS: dict[int, str] = {
    ord("1"): "claude", ord("c"): "claude", ord("C"): "claude",
    ord("2"): "codex", ord("x"): "codex", ord("X"): "codex",
    ord("3"): "agy", ord("g"): "agy", ord("G"): "agy",
    ord("4"): "deepseek", ord("d"): "deepseek", ord("D"): "deepseek",
    10: "claude", 13: "claude",
}

RELAY_HOTKEYS: dict[int, str] = {
    ord("1"): "claude", ord("c"): "claude", ord("C"): "claude",
    ord("2"): "agy", ord("g"): "agy", ord("G"): "agy",
    ord("3"): "codex", ord("x"): "codex", ord("X"): "codex",
    ord("4"): "deepseek", ord("d"): "deepseek", ord("D"): "deepseek",
}


def popover_card_x(left_w: int, width: int = POPOVER_W) -> int:
    return max(2, min(int(left_w) - int(width) - 1, 4))


def relay_to_card_y(list_top: int, list_bottom: int, n_items: int = len(RELAY_TO_ITEMS)) -> int:
    return max(list_top, min(list_top + 2, list_bottom - n_items - 2))


def draw_popover_card_to_stdscr(
    stdscr: Any,
    card_y: int,
    card_x: int,
    card_w: int,
    title: str,
    items: Sequence[tuple[str | None, str, int, int, str]],
    hx: int,
    hy: int,
    left_w: int,
) -> None:
    """
    Shared 1-path curses drawer for floating sidebar popovers (`Filter` / `New Session` / `⋯` / `⇄ Relay To`).
    Blanks covered rows across `[0, left_w - 1)` first so 2-column CJK characters underneath are never split.
    """
    if stdscr is None or curses is None:
        return
    blank = " " * max(1, left_w - 1)
    try:
        for ry in range(card_y, card_y + len(items) + 2):
            stdscr.addstr(ry, 0, blank, curses.color_pair(P_UNSEL))
        if title:
            top = "╭─ " + title + " " + ("─" * max(1, card_w - disp_width(title) - 5)) + "╮"
        else:
            top = "╭" + ("─" * (card_w - 2)) + "╮"
        stdscr.addstr(card_y, card_x, top, curses.color_pair(P_META))
        for idx, (_, label, rest_pair, hov_sel_pair, right_badge) in enumerate(items):
            iy = card_y + 1 + idx
            is_hov = hy == iy and card_x <= hx < card_x + card_w
            attr = (curses.color_pair(hov_sel_pair) | curses.A_BOLD) if is_hov else curses.color_pair(rest_pair)
            stdscr.addstr(iy, card_x, "│", curses.color_pair(P_META))
            stdscr.addstr(iy, card_x + 1, f" {disp_pad(label, card_w - 6)} {right_badge or ' '} ", attr)
            stdscr.addstr(iy, card_x + card_w - 1, "│", curses.color_pair(P_META))
        stdscr.addstr(card_y + len(items) + 1, card_x, "╰" + ("─" * (card_w - 2)) + "╯", curses.color_pair(P_META))
    except Exception:
        pass
