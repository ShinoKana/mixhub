"""Every hibernate entry point (single web, bulk web, auto) shares one set of safety checks (bug S2)."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hub as th

C = th.C
from mixhub.proc.identity import ProcessIdentity

PT = {123: {"pid": 123, "ppid": 1, "tty": "ttys013", "args": "claude --resume " + C}}


class HibernateSafetyTest(th.HubTest):
    # Reuse HubTest's fixtures only, not its ~80 tests.
    locals().update({n: None for n in dir(th.HubTest) if n.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.hub._last_proc_table = PT

    def busy(self):
        """A resident idle-process session whose agent is waiting for approval with a running subagent."""
        self.live_claude(**self.RESIDENT)
        for name in ("get", "discover"):
            orig = getattr(self.hub, name)

            def wrap(*a, _orig=orig, _name=name, **k):
                out = _orig(*a, **k)
                for s in ([out] if _name == "get" else out.values()):
                    s.update(agentState="wait_input", activeSubagents=1)
                return out
            setattr(self.hub, name, wrap)

    def tmux_calls(self):
        calls = []

        def fake_run(args, **kw):
            calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")
        return calls, fake_run

    def no_state(self):
        p = Path(self.hub.state_path)
        return not p.exists() or "claude:" + C not in json.loads(p.read_text()).get("sessions", {})

    def test_text_typed_but_not_sent_keeps_the_session_awake(self):
        self.live_claude(**self.RESIDENT)
        with patch.object(self.hub, "sleep_blockers", return_value=[]), patch("server.os.kill") as kill, \
                patch.object(self.hub, "_typed_not_sent", return_value="half a question", create=True):
            res = self.hub.action("claude", C, "hibernate", {})
        self.assertFalse(res["ok"])
        self.assertIn("not sent", res["error"])
        kill.assert_not_called()
        self.assertTrue(self.no_state())

    def test_single_hibernate_refuses_waiting_session_with_subagent(self):
        self.busy()
        with patch("server.os.kill") as kill:
            res = self.hub.action("claude", C, "hibernate", {"dry_run": True})
            self.assertFalse(res["ok"])
            res = self.hub.action("claude", C, "hibernate", {})
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("error"))
        kill.assert_not_called()
        self.assertTrue(self.no_state())

    def real_window_hibernate(self, run_fn, **patches):
        """Call hibernate() the way the real hub does (tmux window handling on), with tmux faked by `run_fn`."""
        self.live_claude(**self.RESIDENT)
        sess = self.hub.get("claude", C, force=True)
        procs = [self.process("claude", 123, **self.RESIDENT)]
        self.hub.__dict__.pop("processes")
        self.hub.processes = lambda: []
        del self.hub.__dict__["processes"]
        with patch.object(type(self.hub), "processes", lambda s: [], create=True), \
                patch("mixhub.hub.lifecycle.subprocess.run", run_fn), \
                patch("mixhub.hub.lifecycle.safe_kill_process", return_value=True) as kill:
            ctx = [patch(k, **v) for k, v in patches.items()]
            for c in ctx: c.start()
            try:
                res = self.hub.hibernate(sess, procs, dry=False, keep_working_set=True)
            finally:
                for c in ctx: c.stop()
        return res, kill

    def test_identity_change_does_not_kill_window_or_record(self):
        calls, fake_run = self.tmux_calls()
        # RESIDENT carries a made-up boot id, so the live identity check fails: the PID is not what we recorded.
        res, kill = self.real_window_hibernate(fake_run)
        self.assertFalse(res["ok"])
        self.assertFalse([c for c in calls if "kill-window" in c], calls)
        kill.assert_not_called()
        self.assertTrue(self.no_state())

    def test_kill_window_failure_is_not_ok_and_not_recorded(self):
        def fake_run(args, **kw):
            return subprocess.CompletedProcess(args, 1, "", "server error")
        res, _ = self.real_window_hibernate(fake_run, **{"mixhub.hub.lifecycle.verify_process_identity": {"return_value": True, "create": True}})
        self.assertFalse(res["ok"])
        self.assertTrue(self.no_state())
        self.assertFalse((Path(self.hub.root) / "data" / "hibernating" / C).exists())


if __name__ == "__main__":
    unittest.main()
