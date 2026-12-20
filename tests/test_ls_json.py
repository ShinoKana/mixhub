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
