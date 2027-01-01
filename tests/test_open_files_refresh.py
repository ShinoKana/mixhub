"""Codex and agy can switch conversation inside one process: what they have open is read again now and then."""
from unittest.mock import patch

import server
from mixhub.hub import processes

OLD, NEW = "/s/rollout-11111111-1111-1111-1111-111111111111.jsonl", "/s/rollout-22222222-2222-2222-2222-222222222222.jsonl"


def scan(tmp_path, tool, later):
    hub = server.Hub(str(tmp_path), str(tmp_path / "hub"))
    hub.processes = lambda: [{"pid": 7, "start_time": "x", "args": [], "tool": tool, "tty": "ttys001"}]
    opened = [OLD]
    with patch.object(server.Hub, "open_files", lambda self, ps: {p["pid"]: {"cwd": "/w", "paths": list(opened)} for p in ps}):
        hub._scan_processes(True, 1000.0, None)
        opened[:] = later
        soon = hub._scan_processes(True, 1010.0, None)[1][7]["paths"]
        return soon, hub._scan_processes(True, 1000.0 + processes.LSOF_MAX_AGE_SEC + 1, None)[1][7]["paths"]


def test_a_switched_conversation_is_noticed(tmp_path):
    for tool in ("codex", "agy"):
        assert scan(tmp_path, tool, [NEW]) == ([OLD], [NEW])


def test_nothing_open_for_a_moment_keeps_the_last_answer(tmp_path):
    assert scan(tmp_path, "codex", ["/dev/null"]) == ([OLD], [OLD])


def test_claude_is_not_read_again(tmp_path):
    assert scan(tmp_path, "claude", [NEW]) == ([OLD], [OLD])
