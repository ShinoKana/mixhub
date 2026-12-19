"""Two holes on the sleep path: a stale pid falling through to an unchecked close, and a refused signal reported as success."""
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(__file__))
import test_hub as th  # noqa: E402

C = th.C


class StopPathHoles(th.HubTest):
    locals().update({n: None for n in dir(th.HubTest) if n.startswith("test_")})

    def busy(self):
        self.live_claude(**self.RESIDENT)
        for name in ("get", "discover"):
            orig = getattr(self.hub, name)

            def wrap(*a, _orig=orig, _name=name, **k):
                out = _orig(*a, **k)
                for s in ([out] if _name == "get" else out.values()):
                    s.update(agentState="wait_input", activeSubagents=1)
                return out
            setattr(self.hub, name, wrap)

    def spy_hibernate(self):
        calls = []

        def fake(s, procs, dry, keep_working_set=False):
            calls.append([p["pid"] for p in procs])
            return {"ok": True, "dry_run": dry, "saved": not dry}
        self.hub.hibernate = fake
        return calls

    def test_stale_pid_is_refused_not_closed(self):
        self.busy()
        calls = self.spy_hibernate()
        res = self.hub.action("claude", C, "hibernate", {"pid": 99999})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "pid_gone")
        self.assertEqual(calls, [])

    def test_matching_pid_still_checks_busy(self):
        self.busy()
        calls = self.spy_hibernate()
        res = self.hub.action("claude", C, "hibernate", {"pid": 123})
        self.assertFalse(res["ok"])
        self.assertTrue(res["reason"].startswith("busy"))
        self.assertEqual(calls, [])

    def test_explicit_close_keeps_working_on_busy_session(self):
        self.busy()
        calls = self.spy_hibernate()
        self.assertTrue(self.hub.action("claude", C, "close", {})["ok"])
        self.assertTrue(self.hub.action("claude", C, "move_to_recent", {})["ok"])
        self.assertEqual(len(calls), 2)

    def test_refused_signal_with_live_process_is_still_running(self):
        self.live_claude(**self.RESIDENT)
        sess = self.hub.get("claude", C, force=True)
        procs = [self.process("claude", 123, **self.RESIDENT)]
        with patch("mixhub.hub.lifecycle.verify_process_identity", return_value=True), \
                patch("mixhub.hub.lifecycle.safe_kill_process", return_value=False), \
                patch("mixhub.hub.lifecycle.time.sleep"), \
                patch("mixhub.hub.lifecycle.time.monotonic", side_effect=range(10000)):
            res = self.hub.hibernate(sess, procs, dry=False, keep_working_set=False)
        self.assertFalse(res["ok"])
        self.assertFalse(res["saved"])
        self.assertEqual(res["reason"], "still_running")
        self.assertEqual(res["pendingPids"], [123])
        self.assertFalse(os.path.exists(self.hub.state_path) and json.load(open(self.hub.state_path)).get("sessions", {}).get("claude:" + C))

    def test_refused_signal_but_process_gone_succeeds(self):
        # Already exited: the signal is "refused", yet the process is absent by identity, so sleep is recorded.
        self.live_claude(**self.RESIDENT)
        sess = self.hub.get("claude", C, force=True)
        procs = [self.process("claude", 123, **self.RESIDENT)]
        self.hub.processes = lambda: []
        with patch("mixhub.hub.lifecycle.verify_process_identity", return_value=True), \
                patch("mixhub.hub.lifecycle.safe_kill_process", return_value=False), \
                patch("mixhub.hub.lifecycle.inspect_live_process", return_value=None), \
                patch("mixhub.hub.lifecycle._pid_exists", return_value=False):
            res = self.hub.hibernate(sess, procs, dry=False, keep_working_set=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["saved"])

    def test_ps_timeout_with_pid_still_present_is_not_gone(self):
        # `ps` timed out (inspect returns None) and the agent list misses it, but the kernel still has the pid:
        # unknown is not gone, so nothing is recorded.
        self.live_claude(**self.RESIDENT)
        sess = self.hub.get("claude", C, force=True)
        procs = [self.process("claude", 123, **self.RESIDENT)]
        self.hub.processes = lambda: []
        with patch("mixhub.hub.lifecycle.verify_process_identity", return_value=True), \
                patch("mixhub.hub.lifecycle.safe_kill_process", return_value=False), \
                patch("mixhub.hub.lifecycle.inspect_live_process", return_value=None), \
                patch("mixhub.hub.lifecycle._pid_exists", return_value=True), \
                patch("mixhub.hub.lifecycle.time.sleep"), \
                patch("mixhub.hub.lifecycle.time.monotonic", side_effect=range(10000)):
            res = self.hub.hibernate(sess, procs, dry=False, keep_working_set=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "still_running")
        self.assertFalse(res["saved"])

    def test_recycled_pid_counts_as_gone(self):
        self.live_claude(**self.RESIDENT)
        sess = self.hub.get("claude", C, force=True)
        procs = [self.process("claude", 123, **self.RESIDENT)]
        self.hub.processes = lambda: []
        other = ("Sun Nov  1 00:00:00 2026", "claude")
        with patch("mixhub.hub.lifecycle.verify_process_identity", return_value=True), \
                patch("mixhub.hub.lifecycle.safe_kill_process", return_value=False), \
                patch("mixhub.hub.lifecycle.inspect_live_process", return_value=other):
            res = self.hub.hibernate(sess, procs, dry=False, keep_working_set=False)
        self.assertTrue(res["ok"])

    def test_marker_removed_when_signal_refused_and_alive(self):
        self.live_claude(**self.RESIDENT)
        sess = self.hub.get("claude", C, force=True)
        procs = [self.process("claude", 123, **self.RESIDENT)]
        marker = os.path.join(self.hub.root, "data", "hibernating", str(sess["id"]))
        with patch("mixhub.hub.lifecycle.verify_process_identity", return_value=True), \
                patch("mixhub.hub.lifecycle.safe_kill_process", return_value=False), \
                patch("mixhub.hub.lifecycle.time.sleep"), \
                patch("mixhub.hub.lifecycle.time.monotonic", side_effect=range(10000)):
            res = self.hub.hibernate(sess, procs, dry=False, keep_working_set=True)
        self.assertEqual(res["reason"], "still_running")
        self.assertFalse(os.path.exists(marker))


if __name__ == "__main__":
    unittest.main()
