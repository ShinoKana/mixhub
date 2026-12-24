import json
from unittest import mock

from mixhub.move import ls as ls_mod


def _fake_listing(_query):
    return {
        "sessions": iter([
            {"tool": "claude", "id": "a" * 36, "title": "live one", "cwd": "/Users/me", "isLive": True,
             "agentState": "working", "updatedAt": 100.0, "pinned": True, "inWorkingSet": True,
             "processes": [{"pid": 1, "resident": True}], "lastPrompt": "secret prompt text"},
            {"tool": "codex", "id": "b" * 36, "title": "old", "cwd": "/Users/me/smc", "isLive": False,
             "agentState": "done_idle", "updatedAt": 50.0, "pinned": False, "processes": []},
        ]),
        "counts": {"total": 2},
        "hostname": "laptop",
        "host": "MacBook",
    }


def test_ls_json_lists_minimal_fields_and_host(capsys):
    hub = mock.MagicMock()
    hub.listing.side_effect = _fake_listing
    with mock.patch.object(ls_mod, "_hub", return_value=hub):
        assert ls_mod.main(["--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["format"] == 1
    assert out["host"] == "MacBook"
    assert [s["id"][:1] for s in out["sessions"]] == ["a", "b"]
    s0 = out["sessions"][0]
    assert s0["inMixHubWindow"] is True and s0["isLive"] is True and s0["agentState"] == "working"
    # Prompts and transcript text never leave the machine through this command
    assert "lastPrompt" not in s0 and "secret" not in json.dumps(out)


def test_ls_live_filter(capsys):
    hub = mock.MagicMock()
    hub.listing.side_effect = _fake_listing
    with mock.patch.object(ls_mod, "_hub", return_value=hub):
        ls_mod.main(["--json", "--live"])
    out = json.loads(capsys.readouterr().out)
    assert [s["tool"] for s in out["sessions"]] == ["claude"]


def test_ls_says_which_copy_a_move_left_behind(capsys):
    hub = mock.MagicMock()
    hub.listing.side_effect = _fake_listing
    with mock.patch.object(ls_mod, "_hub", return_value=hub), \
         mock.patch("mixhub.move.session_move.moved_to", return_value={"to": "Remote"}):
        ls_mod.main(["--json"])
    assert [s.get("movedAway") for s in json.loads(capsys.readouterr().out)["sessions"]] == [True, None]


def test_ls_json_carries_what_the_other_machine_needs_for_unread_and_bells(capsys):
    hub = mock.MagicMock()
    hub.listing.return_value = {"sessions": [
        {"tool": "claude", "id": "c" * 36, "title": "t", "cwd": "/w", "isLive": True, "agentState": "wait_input",
         "updatedAt": 9.0, "attentionAt": 8.0, "lastUserAt": 7.0, "hasAssistantReply": True, "tailStatus": "wait_input",
         "processes": [], "lastPrompt": "secret prompt text"}], "host": "M"}
    with mock.patch.object(ls_mod, "_hub", return_value=hub):
        ls_mod.main(["--json"])
    s = json.loads(capsys.readouterr().out)["sessions"][0]
    assert (s["attentionAt"], s["lastUserAt"], s["hasAssistantReply"], s["tailStatus"]) == (8.0, 7.0, True, "wait_input")
    assert "secret" not in json.dumps(s)  # times and states only, still no text


SAMPLE = {"cpuTicks": (1, 2, 3, 0), "bootSec": 9, "memoryUsedMiB": 100.5, "memoryTotalMiB": 200.0, "pressure": 2}


def _run(argv, sample):
    hub = mock.MagicMock()
    hub.listing.return_value = {"sessions": [
        {"tool": "claude", "id": "c" * 36, "title": "t", "cwd": "/w", "isLive": True, "rss_mb": 812.34,
         "processes": [{"pid": 1}]},
        {"tool": "claude", "id": "d" * 36, "title": "u", "cwd": "/w", "isLive": False, "rss_mb": 0.0, "processes": []}],
        "host": "M"}
    with mock.patch.object(ls_mod, "_hub", return_value=hub), \
            mock.patch("mixhub.hub.metrics.read_system_sample", return_value=sample):
        return ls_mod.main(argv)


def test_ls_json_adds_optional_system_block_and_keeps_format_1(capsys):
    _run(["--json"], dict(SAMPLE))
    out = json.loads(capsys.readouterr().out)
    assert out["format"] == 1
    assert out["system"] == {"cpuTicks": [1, 2, 3, 0], "bootSec": 9, "memoryUsedMiB": 100.5, "memoryTotalMiB": 200.0, "pressure": 2}


def test_ls_system_omits_what_it_could_not_read_and_text_output_is_unchanged(capsys):
    _run(["--json"], {**SAMPLE, "cpuTicks": None, "pressure": None})
    assert set(json.loads(capsys.readouterr().out)["system"]) == {"bootSec", "memoryUsedMiB", "memoryTotalMiB"}
    _run(["--json"], None)
    assert "system" not in json.loads(capsys.readouterr().out)
    _run([], dict(SAMPLE))
    assert "system" not in capsys.readouterr().out


def test_ls_json_carries_rss_only_for_sessions_with_a_process(capsys):
    _run(["--json"], None)
    rows = json.loads(capsys.readouterr().out)["sessions"]
    assert rows[0]["rssMiB"] == 812.3 and "rssMiB" not in rows[1]
