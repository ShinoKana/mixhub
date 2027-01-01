"""Session lifecycle: hibernate, close, idle GC of resident processes, and storage slimming."""
from __future__ import annotations

import os
import signal
import subprocess
import time

from mixhub.hub.shell import _DEFAULT_RUN, run
from mixhub.hub.util import read_json
from mixhub.proc.guard import inspect_live_process, safe_kill_process, verify_process_identity


def _pid_exists(pid) -> bool:
    """False only when the kernel says there is no such process; any doubt counts as still there."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, TypeError):
        return True
    return True
from mixhub.proc.identity import ProcessIdentity, parse_lstart_epoch
from mixhub.proc.tree import parse_ps_snapshot


class LifecycleMixin:
    """Hibernate / close / idle GC / storage slimming."""

    _REFUSALS = {
        "not_mixhub_window": "This session does not run in a MixHub window; quit it in its own terminal",
        "proc_table_unreadable": "Could not read the process table, so nothing was put to sleep",
        "identity_changed": "A process is no longer the one MixHub started; nothing was stopped",
        "kill_window_failed": "Could not close the session's tmux window; nothing was recorded",
        "pid_gone": "That process is gone (the session may have been resumed); nothing was put to sleep",
        "unsent text in its prompt": "There is text typed but not sent in this session; send it or clear it first",
        "still_running": "The process did not exit; the session was not put to sleep",
    }

    @classmethod
    def _refusal(cls, reason, dry, **extra):
        text = cls._REFUSALS.get(reason, reason)
        return {"ok": False, "dry_run": dry, "saved": False, "reason": reason, "error": text, "pendingPids": [], **extra}

    def _fresh_proc_table(self):
        """The current process table (`pid -> info`), or None if it can't be read."""
        try:
            if "processes" not in self.__dict__ or run is not _DEFAULT_RUN:
                table = parse_ps_snapshot(run(["ps", "-axo", "pid,ppid,tty,rss,etime,lstart,command"]))
                if table:
                    self._last_proc_table = table
                return table or None
            return getattr(self, "_last_proc_table", None)  # processes stubbed out (tests)
        except Exception:
            return None

    def hibernate_refusal(self, session, processes, proc_table=None):
        """The one pre-flight check for every sleep path (auto-sleep, or one session by hand): `None` if the session may
        be put to sleep, else a reason. Same rules as auto-sleep: MixHub's own windows only, a readable process table,
        no `sleep_blockers` (working/waiting, subagents, open tool calls, background tasks, user processes), and no text
        typed but not sent."""
        if not processes or not all(p.get("resident") for p in processes):
            return "not_mixhub_window"
        table = proc_table or self._fresh_proc_table()
        if not table:
            return "proc_table_unreadable"
        blockers = self.sleep_blockers(session, proc_table=table)
        if blockers:
            return "busy: " + ", ".join(blockers[:3])
        typed = self._typed_not_sent(session)
        if typed is None:
            return "its prompt can't be read"
        if typed:
            return "unsent text in its prompt"
        return None

    def _typed_not_sent(self, session) -> str | None:
        """What stands typed but not sent in the session's prompt: stopping the CLI would lose it. `""` if none, `None`
        if the prompt can't be read."""
        if "processes" in self.__dict__:  # processes stubbed out (tests): no window to look at
            return ""
        from mixhub.hub import cli_restart

        panes = cli_restart.panes_by_tty(session.get("processes") or [], subprocess.run)
        if not panes:
            return None
        for _, pane, dead in panes:
            text = "" if dead else cli_restart.unsent_text(pane, session, subprocess.run)
            if text != "":
                return text
        return ""

    def _windows_of(self, session, processes) -> list[str]:
        """tmux targets of the windows to close with the session: those its processes run in. Without a process, the one
        named after it, unless another session runs there now (`/clear` starts a new one under the old name)."""
        from mixhub.hub import cli_restart
        from mixhub.tmux.commands import hubpool_win_name

        name = hubpool_win_name(session)
        found = [w for w, _, _ in cli_restart.panes_by_tty(processes, subprocess.run)]
        if processes:
            return [f"pool:{w}" for w in dict.fromkeys(found)] or [f"pool:{name}"]
        out = cli_restart._tmux(["list-panes", "-s", "-t", "pool", "-F", "#{window_id}\t#{window_name}"], subprocess.run)
        named = {r.split("\t")[0] for r in out.splitlines() if r.partition("\t")[2] == name}
        taken = {w for w, _, _ in cli_restart.panes_by_tty(self.processes(), subprocess.run)} if named else set()
        return [f"pool:{w}" for w in sorted(named - taken)]

    def hibernate(self, session, processes, dry, keep_working_set=False):
        plan_procs = []
        for p in processes:
            pp = {"pid": p["pid"], "tty": p["tty"]}
            if p.get("boot_id"):
                pp["boot_id"] = p["boot_id"]
            if p.get("start_time"):
                pp["start_time"] = p["start_time"]
            plan_procs.append(pp)
        plan = {"cwd": session["cwd"], "tty": processes[0]["tty"], "lastPid": processes[0]["pid"], "hibernatedAt": time.time(),
                "processes": plan_procs,
                # True = Hub auto-hibernated on the user's behalf (stays in Active); False = user closed it (Recent).
                "hibernatedByHub": bool(keep_working_set)}
        # A dry run is entirely side-effect free, including persistent state.
        if dry:
            return {"ok": True, "dry_run": True, "saved": False, "state": plan, "signals": ["SIGTERM", "SIGINT if still running after 1.5s"], "pendingPids": []}

        # 1. Re-verify every process identity before touching anything: a recycled PID must not be signalled, and
        #    its window must not be closed.
        ident_by_pid = {}
        for p in processes:
            ident = p.get("identity")
            if not isinstance(ident, ProcessIdentity) and p.get("boot_id") and p.get("start_time"):
                ident = ProcessIdentity(boot_id=str(p["boot_id"]), pid=int(p["pid"]), start_time=str(p["start_time"]))
            if not isinstance(ident, ProcessIdentity) or not verify_process_identity(ident):
                return self._refusal("identity_changed", dry)
            ident_by_pid[p["pid"]] = ident

        # 2. The marker must exist before the CLI exits, so its on-exit keeps the session in Active.
        marker = os.path.join(self.root, "data", "hibernating", str(session["id"]))
        marker_written = False
        if keep_working_set:
            try:
                os.makedirs(os.path.dirname(marker), exist_ok=True)
                with open(marker, "w", encoding="utf-8") as hf:
                    hf.write(str(time.time()))
                marker_written = True
            except OSError:
                pass

        def fail(reason, **extra):
            if marker_written:
                try:
                    os.remove(marker)
                except OSError:
                    pass
            return self._refusal(reason, dry, **extra)

        # 3. Close the tmux window; a failure other than "already gone" aborts before anything is recorded.
        if "processes" not in self.__dict__:
            for target in self._windows_of(session, processes):
                try:
                    r = subprocess.run(["tmux", "-L", "hubpool", "kill-window", "-t", target], capture_output=True, text=True)
                except (OSError, subprocess.SubprocessError):
                    return fail("kill_window_failed")
                err = str(getattr(r, "stderr", "") or "").lower()
                if getattr(r, "returncode", 0) != 0 and not any(m in err for m in ("can't find", "no server running", "no such file")):
                    return fail("kill_window_failed")

        # 4. Stop the processes, then confirm they are gone.
        # `safe_kill_process` is False for a refused signal, an exited process and an error alike, so its result says
        # nothing about whether the process is gone: wait on every pid and confirm absence by identity.
        remaining = []
        for p in processes:
            safe_kill_process(ident_by_pid[p["pid"]], signal.SIGTERM, kill_fn=os.kill)
            remaining.append(p["pid"])

        def same_start(a, b):
            ea, eb = parse_lstart_epoch(str(a).split()), parse_lstart_epoch(str(b).split())
            return ea == eb if ea is not None and eb is not None else str(a) == str(b)

        def still_alive(pid):
            ident = ident_by_pid[pid]
            for q in self.processes():
                if q["pid"] == pid and (not q.get("start_time") or same_start(q["start_time"], ident.start_time)):
                    return True
            live = inspect_live_process(pid)
            if live is not None:
                return same_start(live[0], ident.start_time)
            # `ps` found nothing or timed out: only the kernel's "no such process" counts as gone
            return _pid_exists(pid)

        def wait_gone(pids):
            deadline = time.monotonic() + 1.5
            while pids and time.monotonic() < deadline:
                pids = [pid for pid in pids if still_alive(pid)]
                if pids:
                    time.sleep(0.1)
            return pids

        remaining = wait_gone(remaining)
        for pid in remaining:
            safe_kill_process(ident_by_pid[pid], signal.SIGINT, kill_fn=os.kill)
        remaining = wait_gone(remaining)
        if remaining:
            return fail("still_running", pendingPids=remaining)

        # 5. Only now is the session recorded as asleep.
        if not keep_working_set:
            self._remove_from_working_set(session["tool"], session["id"])
        self.save(session["tool"] + ":" + session["id"], plan)
        self.scanned = 0
        return {"ok": True, "dry_run": False, "saved": True, "state": plan, "signals": ["SIGTERM", "SIGINT if still running after 1.5s"], "pendingPids": []}

    def close_session(self, tool: str, sid: str, dry_run: bool = False) -> dict:
        """Explicitly close a session from Hub's Active working set (`✕` / `Sleep / Idle`), moving it to `Recent` (`·`)."""
        s = self.get(tool, sid, force=True)
        # Only processes in MixHub's own windows; an agent the user started elsewhere keeps running.
        processes = [p for p in s.get("processes") or [] if p.get("resident")]
        if processes:
            # `hibernate` drops it from the working set once the stop is confirmed.
            res = self.hibernate(s, processes, dry=dry_run, keep_working_set=False)
            res["removedFromWorkingSet"] = bool(res.get("ok"))
            return res
        if not dry_run:
            self._remove_from_working_set(tool, sid)
        if not dry_run:
            self.save(f"{tool}:{sid}", {"cwd": s.get("cwd") or self.home, "hibernatedAt": time.time(), "hibernatedByHub": False})
            if "processes" not in self.__dict__:
                for target in self._windows_of({**s, "tool": tool, "id": sid}, []):
                    subprocess.run(["tmux", "-L", "hubpool", "kill-window", "-t", target],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.scanned = 0
        return {"ok": True, "dry_run": dry_run, "saved": not dry_run, "removedFromWorkingSet": True}

    @staticmethod
    def auto_sleep_seconds() -> float | None:
        """Idle time before a resident session is put to sleep: Preferences `auto_sleep_hours` (a positive number),
        `None` (never) by default. Memory pressure doesn't shorten it: a 16 GB Mac sits at the "warn" level most of
        the day, which used to cut 12 h to 6 h and stopped sessions their user still meant to come back to."""
        from mixhub.core.prefs import load_preferences

        hours = load_preferences().get("auto_sleep_hours")
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0:
            return None
        return float(hours) * 3600.0

    def gc_idle_resident(self, max_idle_sec: float | None = None, dry_run: bool = False, exclude_ids: set[str] | None = None) -> list[dict]:
        """
        Put idle `hubpool` resident processes (`resident=True`) to sleep after `max_idle_sec` (default
        `auto_sleep_seconds()`, off unless the user set `auto_sleep_hours`) while preserving their entry in
        `active_working_set.json` (`keep_working_set=True`), so the session stays in `Active` and resumes on click.
        Only touches sessions whose `agentState` is empty or `done_idle` and `sleep_blockers` is empty;
        never touches `working` / `wait_input`, `activeSubagents > 0`, `notFullyIdle`, unread replies,
        in-flight transcript tasks/timers, or sessions with non-auxiliary child processes.
        """
        effective_idle = self.auto_sleep_seconds() if max_idle_sec is None else float(max_idle_sec)
        if effective_idle is None:
            return []
        now = time.time()
        excl = set(exclude_ids or ())
        results = []
        seen_data = read_json(os.path.join(self.root, "data", "seen.json"), {})
        if not isinstance(seen_data, dict):
            seen_data = {}
        proc_table_loaded = False
        proc_table: dict | None = None
        proc_table_failed = False

        for s in list(self.discover(False).values()):
            if s["id"] in excl or f"{s['tool']}:{s['id']}" in excl:
                continue
            if not s.get("resident"):
                continue
            if s.get("agentState") in ("working", "wait_input") or int(s.get("activeSubagents") or 0) > 0 or s.get("notFullyIdle"):
                continue
            if s.get("agentState") not in (None, "", "done_idle"):
                continue
            if seen_data:
                skey = f"{s['tool']}:{s['id']}"
                raw_attn = s.get("attentionAt")
                base_ts = float(raw_attn) if raw_attn is not None else float(s.get("updatedAt") or 0.0)
                attn_at = max(base_ts, float((seen_data.get("attn") or {}).get(skey, 0.0)))
                seen_at = float((seen_data.get("seen") or {}).get(skey, 0.0))
                baseline = max(float(seen_data.get("bootstrapAt", 0.0)), seen_at)
                if attn_at > baseline + 0.5:
                    continue  # unread reply: keep resident so the user can see it instantly
            res_procs = [p for p in s.get("processes", []) if p.get("resident")]
            if not res_procs:
                continue
            last_act = max(float(s.get("updatedAt") or 0.0), float(s.get("transcriptAt") or 0.0), float(s.get("lockMtime") or 0.0))
            if last_act > 0 and (now - last_act) >= effective_idle:
                if not proc_table_loaded:
                    proc_table_loaded = True
                    try:
                        if "processes" not in self.__dict__ or run is not _DEFAULT_RUN:
                            raw_ps = run(["ps", "-axo", "pid,ppid,tty,rss,etime,lstart,command"])
                            proc_table = parse_ps_snapshot(raw_ps)
                            if not proc_table:
                                proc_table_failed = True
                            else:
                                self._last_proc_table = proc_table
                        else:
                            proc_table = getattr(self, "_last_proc_table", None)
                            if proc_table is None:
                                proc_table_failed = True
                    except Exception:
                        proc_table_failed = True
                if proc_table_failed:
                    continue
                try:
                    if self.hibernate_refusal(s, res_procs, proc_table=proc_table):
                        continue
                    r = self.hibernate(s, res_procs, dry=dry_run, keep_working_set=True)
                    results.append({"tool": s["tool"], "id": s["id"], **r})
                except Exception:
                    continue
        return results
