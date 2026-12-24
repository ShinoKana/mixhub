"""What must keep a session from being put to sleep."""
import datetime
import json
import time

import pytest

from mixhub.hub.hub import Hub


def iso(ago):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ago)).isoformat()


def tool_use(ago, **inp):
    return {"type": "assistant", "timestamp": iso(ago), "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "ScheduleWakeup", "input": inp}]}}


def user(content):
    return {"type": "user", "timestamp": iso(40), "message": {"role": "user", "content": content}}


RESULT = user([{"type": "tool_result", "tool_use_id": "t1", "content": "Next wakeup scheduled"}])
NOTICE = user("<task-notification><task-id>x</task-id></task-notification>")
WAKE = tool_use(50, delaySeconds=1200)


@pytest.mark.parametrize("rows, pending", [
    ([WAKE, RESULT], True),
    ([WAKE, RESULT, NOTICE], True),
    ([WAKE, RESULT, user("the wakeup's prompt")], False),
    ([WAKE, RESULT, tool_use(30, stop=True), RESULT], False),
    ([WAKE, RESULT, tool_use(4000, delaySeconds=60), RESULT], False),
])
def test_a_scheduled_wakeup_counts_until_it_fires(tmp_path, rows, pending):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    blockers = Hub(home=str(tmp_path))._claude_transcript_sleep_blockers(str(path), time.time())
    assert ("claude_schedule_wakeup" in blockers) is pending


def test_work_in_a_folder_a_tool_server_serves_is_not_the_server(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    server = tmp_path / "srv" / "tools.js"
    server.parent.mkdir()
    server.write_text("")
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {
        "fs": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", str(projects)]},
        "own": {"command": "node", "args": [str(server)]}}}))
    hub = Hub(home=str(tmp_path))
    session = {"tool": "claude", "id": "s1", "agentState": "done_idle", "processes": [{"pid": 100, "tty": "ttys001"}]}

    def blockers(cmd):
        return hub.sleep_blockers(session, proc_table={
            "100": {"pid": 100, "ppid": 50, "tty": "ttys001", "args": "claude"},
            "200": {"pid": 200, "ppid": 100, "tty": "??", "args": cmd}})

    assert blockers(f"python3 {projects}/train.py")
    assert not blockers(f"node {server}")
