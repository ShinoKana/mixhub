"""New-session windows: which session each one becomes, and which empty ones may be closed."""
from unittest.mock import patch

import pytest

from mixhub.tmux import new_sessions as N


def row(n, tool="claude"):
    return {"id": f"new-{n}", "tool": tool, "hubpoolWindow": f"w-{tool}-new-{n}"}


def session(sid, tty, tool="claude"):
    return {"id": sid, "tool": tool, "processes": [{"pid": 9, "tty": tty, "resident": True}]}


def matched(rows, sessions, windows):
    with patch.object(N, "_windows_by_tty", return_value=windows):
        return {k: v["id"] for k, v in N.match_new_windows(rows, sessions).items()}


def test_first_message_in_the_older_of_two_windows_names_that_window():
    windows = {"ttys001": "w-claude-new-1", "ttys002": "w-claude-new-2"}
    assert matched([row(2), row(1)], [session("s1", "ttys001")], windows) == {"new-1": "s1"}
    assert matched([row(2), row(1)], [session("s1", "/dev/ttys001"), session("s2", "ttys002")], windows) == {
        "new-1": "s1", "new-2": "s2"}


def test_a_session_in_another_terminal_never_takes_a_new_window():
    assert matched([row(1)], [session("s9", "ttys099")], {"ttys001": "w-claude-new-1"}) == {}


def test_without_terminals_only_an_unambiguous_pair_is_matched():
    assert matched([row(1)], [session("s1", "")], {}) == {"new-1": "s1"}
    assert matched([row(1), row(2)], [session("s1", "")], {}) == {}
    assert matched([row(1), row(2, "codex")], [session("s1", "")], {}) == {"new-1": "s1"}


@pytest.mark.parametrize("adopted", [True, False])
def test_a_marked_window_is_in_use_for_the_sweep_and_for_a_click(adopted):
    with patch.dict(N._NEW_HUBPOOL_SESSIONS, {"w-claude-new-1": {"adopted": adopted}}), \
            patch.object(N, "_new_window_conversation_started", return_value=False):
        assert N._new_window_in_use("w-claude-new-1", "claude") is adopted
