"""Restarting sessions that run an older Claude Code: when it is allowed, and what the in-place restart does."""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mixhub.hub import cli_restart as R  # noqa: E402

SID = "abcdef12-3456-7890-abcd-ef1234567890"
WNAME = f"w-claude-{SID[:12]}"


class FakeRun:
    """`subprocess.run` stand-in for `tmux -L hubpool ...`: answers list-windows / list-panes / capture-pane."""

    def __init__(self, viewed=(), pane_text="❯ \n", dead_after_kill=True):
        self.calls = []
        self.viewed = set(viewed)
        self.pane_text = pane_text
        self.dead = False
        self.respawn_fails = False
        self.dead_after_kill = dead_after_kill

    def __call__(self, argv, **kw):
        self.calls.append(argv[3:])
        sub = argv[3]
        out = ""
        if sub == "list-windows":
            out = "".join(f"1\t1\t{w}\n" for w in self.viewed) + f"0\t1\tdetached-view\n1\t0\t{WNAME}\n"
        elif sub == "list-panes":
            out = f"%5\t0\tpython -m mixhub.tui --header claude {SID}\n%6\t{int(self.dead)}\tzsh -c claude --resume {SID}; exec python -m mixhub.tui --on-exit claude\n"
        elif sub == "capture-pane":
            out = self.pane_text
        elif sub == "respawn-pane":
            self.dead = self.respawn_fails
        return mock.Mock(returncode=0, stdout=out)


def session(**kw):
    return {"id": SID, "tool": "claude", "title": "t", "cliVersion": "2.1.351", "cwd": "/tmp",
            "updatedAt": time.time() - 600,
            "processes": [{"pid": 4242, "tty": "ttys001", "resident": True, "boot_id": "b", "start_time": "Mon Dec 21 10:00:00 2026"}],
            **kw}


class FakeHub:
    def __init__(self, refusal=None, sessions=()):
        self.refusal = refusal
        self._sessions = list(sessions)
        self.scanned = 1
        self.home = "/tmp"

    def hibernate_refusal(self, s, processes, proc_table=None):
        return self.refusal

    def discover(self, force=False):
        return {f"claude:{s['id']}": s for s in self._sessions}


@mock.patch("mixhub.hub.cli_restart.installed_claude_version", return_value="2.1.354")
class CheckTest(unittest.TestCase):
    def test_idle_offscreen_old_session_may_restart(self, _inst):
        self.assertIsNone(R.check(FakeHub(), session(), run=FakeRun()))

    def test_up_to_date_or_other_agents_are_left_alone(self, _inst):
        self.assertEqual(R.check(FakeHub(), session(cliVersion="2.1.354"), run=FakeRun()), "up to date")
        self.assertEqual(R.check(FakeHub(), session(tool="codex"), run=FakeRun()), "up to date")

    def test_waits_while_on_screen_unless_asked(self, _inst):
        run = FakeRun(viewed={WNAME})
        self.assertEqual(R.check(FakeHub(), session(), run=run), "on screen")
        self.assertIsNone(R.check(FakeHub(), session(), run=run, asked=True))

    def test_waits_right_after_activity_unless_asked(self, _inst):
        s = session(updatedAt=time.time() - 10)
        self.assertEqual(R.check(FakeHub(), s, run=FakeRun()), "active just now")
        self.assertIsNone(R.check(FakeHub(), s, run=FakeRun(), asked=True))

    def test_sleep_blockers_hold_it_even_when_asked(self, _inst):
        # e.g. a server the agent started is a child process: a restart would stop it
        hub = FakeHub(refusal="busy: child_proc:2886:node server.js")
        self.assertEqual(R.check(hub, session(), run=FakeRun(), asked=True), "busy: child_proc:2886:node server.js")

    def test_outside_mixhub_is_refused(self, _inst):
        self.assertEqual(R.check(FakeHub(refusal="not_mixhub_window"), session(), run=FakeRun()),
                         "not running in a MixHub window")

    def test_unsent_prompt_text_waits(self, _inst):
        run = FakeRun(pane_text="────\n❯ half a sentence\n────\n")
        self.assertEqual(R.check(FakeHub(), session(), run=run, asked=True), "unsent text in its prompt")


@mock.patch("mixhub.hub.cli_restart.installed_claude_version", return_value="2.1.354")
class RestartTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.join(self.tmp.name, "data")
        patches = [
            mock.patch("mixhub.core.paths.DATA_DIR", self.data),
            mock.patch("mixhub.tui.paths.HIBERNATING_MARKER_DIR", os.path.join(self.data, "hibernating")),
            mock.patch("mixhub.hub.cli_restart.verify_process_identity", return_value=True),
            mock.patch("mixhub.hub.shell.resume_cwd", return_value=self.tmp.name),
            mock.patch("mixhub.rules.trust.ensure_workspace_trusted"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.killed = []
        p = mock.patch("mixhub.hub.cli_restart.safe_kill_process", side_effect=lambda ident, sig, **kw: self.killed.append((ident.pid, sig)))
        p.start()
        self.addCleanup(p.stop)

    def test_restart_respawns_the_same_pane_after_the_old_process_is_gone(self, _inst):
        run = FakeRun()
        markers = []
        orig_open = open

        def gone(pid):
            # the marker that keeps on-exit from treating the stop as `/exit` exists before the signal
            markers.append(os.path.isfile(os.path.join(self.data, "hibernating", SID)))
            run.dead = True
            return None

        with mock.patch("mixhub.hub.cli_restart.inspect_live_process", side_effect=gone), \
                mock.patch("mixhub.hub.cli_restart.os.kill", side_effect=ProcessLookupError):
            hub = FakeHub()
            res = R.restart_in_place(hub, session(), run=run, sleep=lambda _s: None)
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["from"], res["to"]), ("2.1.351", "2.1.354"))
        self.assertEqual(self.killed, [(4242, R.signal.SIGTERM)])
        self.assertEqual(markers[:1], [True])
        subs = [c for c in run.calls if c[0] in ("set-option", "respawn-pane")]
        self.assertEqual(subs[0], ["set-option", "-p", "-t", "%6", "remain-on-exit", "on"])
        resp = next(c for c in subs if c[0] == "respawn-pane")
        self.assertEqual(resp[:5], ["respawn-pane", "-k", "-t", "%6", "-c"])
        self.assertIn(f"claude --resume {SID}", resp[-1])
        self.assertIn("--on-exit", resp[-1])
        self.assertEqual(subs[-1], ["set-option", "-p", "-u", "-t", "%6", "remain-on-exit"])
        # never selects or kills a window: the view does not move
        self.assertFalse(any(c[0] in ("select-window", "kill-window", "new-window") for c in run.calls))
        self.assertFalse(os.path.exists(os.path.join(self.data, "hibernating", SID)))
        self.assertEqual(os.listdir(os.path.join(self.data, "cli_restart")), [])
        self.assertEqual(hub.scanned, 0)

    def test_a_restart_that_leaves_a_dead_pane_is_not_a_success(self, _inst):
        run = FakeRun()
        run.respawn_fails = True

        def gone(pid):
            run.dead = True
            return None

        with mock.patch("mixhub.hub.cli_restart.inspect_live_process", side_effect=gone), \
                mock.patch("mixhub.hub.cli_restart.os.kill", side_effect=ProcessLookupError):
            res = R.restart_in_place(FakeHub(), session(), run=run, sleep=lambda _s: None)
        self.assertFalse(res["ok"])
        self.assertEqual(R.plain_reason(res["reason"]), "it did not start again; click the session to resume it")

    def test_a_process_that_will_not_stop_is_left_running(self, _inst):
        run = FakeRun()
        with mock.patch("mixhub.hub.cli_restart.inspect_live_process", return_value=("Mon Dec 21 10:00:00 2026", "claude")), \
                mock.patch("mixhub.hub.cli_restart.time.monotonic", side_effect=[0.0, 0.0, 100.0, 100.0, 100.0, 200.0, 200.0]):
            res = R.restart_in_place(FakeHub(), session(), run=run, sleep=lambda _s: None)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "still running")
        self.assertFalse(any(c[0] == "respawn-pane" for c in run.calls))
        self.assertIn(["set-option", "-p", "-u", "-t", "%6", "remain-on-exit"], run.calls)
        self.assertFalse(os.path.exists(os.path.join(self.data, "hibernating", SID)))

    def test_one_restart_at_a_time_per_session(self, _inst):
        os.makedirs(os.path.join(self.data, "cli_restart"))
        Path(self.data, "cli_restart", SID + ".lock").touch()
        res = R.restart_in_place(FakeHub(), session(), run=FakeRun(), sleep=lambda _s: None)
        self.assertEqual(res["reason"], "already restarting")


@mock.patch("mixhub.hub.cli_restart.installed_claude_version", return_value="2.1.354")
class PassTest(unittest.TestCase):
    def test_dry_run_lists_without_touching_and_respects_limit(self, _inst):
        a, b = session(), session(id="bbbbbbbb-0000", updatedAt=time.time() - 900)
        hub = FakeHub(sessions=[a, b, session(id="cccc", cliVersion="2.1.354")])
        with mock.patch("mixhub.hub.cli_restart.restart_in_place") as rip:
            rows = R.run_pass(hub, dry_run=True, limit=1, run=FakeRun())
        rip.assert_not_called()
        self.assertEqual([r["action"] for r in rows], ["would restart", "wait"])
        self.assertEqual(rows[1]["why"], "next pass")

    def test_excluded_ids_wait(self, _inst):
        hub = FakeHub(sessions=[session()])
        rows = R.run_pass(hub, exclude_ids={SID}, dry_run=True, run=FakeRun())
        self.assertEqual((rows[0]["action"], rows[0]["why"]), ("wait", "excluded"))

    def test_auto_is_off_unless_set(self, _inst):
        self.assertFalse(R.auto_enabled({}))
        self.assertFalse(R.auto_enabled({"auto_restart_old_sessions": "yes"}))
        self.assertTrue(R.auto_enabled({"auto_restart_old_sessions": True}))


class ClaudeHelperProcessesTest(unittest.TestCase):
    """Claude Code keeps a `git fsmonitor--daemon` (inside an `sh` watchdog that exits with its parent) under each
    session it runs in a repo. It is the CLI's own helper: it must not keep a session from sleeping or restarting."""
    GIT = "/Library/Developer/CommandLineTools/usr/bin/git -c protocol.ext.allow=never -c core.alternateRefsCommand=f() { git --git-dir=\"$1\" for-each-ref --format='%(objectname)'; }; f -c submodule.recurse=false -c log.showSignature=false -c format.pretty=medium -c mailmap.blob= -c gc.auto=0 -c maintenance.auto=false -c diff.autoRefreshIndex=false -c hook.applypatch-msg.enabled=false -c hook.pre-applypatch.enabled=false -c hook.post-applypatch.enabled=false -c hook.pre-commit.enabled=false -c hook.pre-merge-commit.enabled=false -c hook.prepare-commit-msg.enabled=false -c hook.commit-msg.enabled=false -c hook.post-commit.enabled=false -c hook.pre-rebase.enabled=false -c hook.post-checkout.enabled=false -c hook.post-merge.enabled=false -c hook.pre-push.enabled=false -c hook.pre-receive.enabled=false -c hook.update.enabled=false -c hook.proc-receive.enabled=false -c hook.post-receive.enabled=false -c hook.post-update.enabled=false -c hook.reference-transaction.enabled=false -c hook.push-to-checkout.enabled=false -c hook.pre-auto-gc.enabled=false -c hook.post-rewrite.enabled=false -c hook.sendemail-validate.enabled=false -c hook.fsmonitor-watchman.enabled=false -c hook.p4-changelist.enabled=false -c hook.p4-prepare-changelist.enabled=false -c hook.p4-post-changelist.enabled=false -c hook.p4-pre-submit.enabled=false -c hook.post-index-change.enabled=false --literal-pathspecs -c core.hooksPath=/dev/null -c core.fsmonitor= -c core.askPass= -c core.quotePath=false -c core.safecrlf=false fsmonitor--daemon run"
    WATCHDOG = "/bin/sh -c exec 3<&0; \"$@\" & watcher=$!; (read -r _ <&3; kill 0) & stopper=$!; wait $watcher; kill $stopper sh /usr/bin/git -c protocol.ext.allow=never -c core.alternateRefsCommand=f() { git --git-dir=\"$1\" for-each-ref --format='%(objectname)'; }; f -c submodule.recurse=false -c log.showSignature=false -c format.pretty=medium -c mailmap.blob= -c gc.auto=0 -c maintenance.auto=false -c diff.autoRefreshIndex=false -c hook.applypatch-msg.enabled=false -c hook.pre-applypatch.enabled=false -c hook.post-applypatch.enabled=false -c hook.pre-commit.enabled=false -c hook.pre-merge-commit.enabled=false -c hook.prepare-commit-msg.enabled=false -c hook.commit-msg.enabled=false -c hook.post-commit.enabled=false -c hook.pre-rebase.enabled=false -c hook.post-checkout.enabled=false -c hook.post-merge.enabled=false -c hook.pre-push.enabled=false -c hook.pre-receive.enabled=false -c hook.update.enabled=false -c hook.proc-receive.enabled=false -c hook.post-receive.enabled=false -c hook.post-update.enabled=false -c hook.reference-transaction.enabled=false -c hook.push-to-checkout.enabled=false -c hook.pre-auto-gc.enabled=false -c hook.post-rewrite.enabled=false -c hook.sendemail-validate.enabled=false -c hook.fsmonitor-watchman.enabled=false -c hook.p4-changelist.enabled=false -c hook.p4-prepare-changelist.enabled=false -c hook.p4-post-changelist.enabled=false -c hook.p4-pre-submit.enabled=false -c hook.post-index-change.enabled=false --literal-pathspecs -c core.hooksPath=/dev/null -c core.fsmonitor= -c core.askPass= -c core.quotePath=false -c core.safecrlf=false fsmonitor--daemon run"

    def test_fsmonitor_and_its_watchdog_are_not_tasks(self):
        from mixhub.hub.sleep_blockers import SleepBlockersMixin
        aux = SleepBlockersMixin._is_aux_single_process
        self.assertTrue(aux(self.GIT, True))
        self.assertTrue(aux(self.WATCHDOG, False))

    def test_other_git_and_shell_children_still_block(self):
        from mixhub.hub.sleep_blockers import SleepBlockersMixin
        aux = SleepBlockersMixin._is_aux_single_process
        self.assertFalse(aux("/usr/bin/git clone https://example.com/repo.git", True))
        self.assertFalse(aux("/usr/bin/git fetch --all", True))
        self.assertFalse(aux('/bin/sh -c exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & stopper=$!; wait $watcher; kill $stopper sh python3 server.py', False))
        self.assertFalse(aux("/bin/sh -c sleep 600 fsmonitor--daemon run", False))


class PlainReasonTest(unittest.TestCase):
    def test_refusals_read_as_plain_words(self):
        self.assertEqual(R.plain_reason("busy: agent_state:working, tail_status:ball_in_model"), "it is working")
        self.assertEqual(R.plain_reason("busy: child_proc:2886:node server.js"), "a program it started is running")
        self.assertEqual(R.plain_reason("busy: claude_bg_bash, child_proc:1:x"), "a background command is running")
        self.assertEqual(R.plain_reason("busy: active_schedule_cron"), "a schedule is set in it")
        self.assertEqual(R.plain_reason("unsent text in its prompt"), "text typed but not sent")


if __name__ == "__main__":
    unittest.main()
