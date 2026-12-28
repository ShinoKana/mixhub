#!/usr/bin/env python3
"""`mixhub.tui.hubtui.actions`: Session actions: new session, pin / rename, hibernate / move to Recent, takeover, and quit."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time

from mixhub.core.textwidth import disp_trunc
from mixhub.tmux import commands as _commands
from mixhub.tmux import headers as _headers
from mixhub.tmux import outer as _outer
from mixhub.tmux import pool as _pool
from mixhub.tmux import workspace as _workspace
from mixhub.tmux.commands import _DEEPSEEK_ENV_SOURCE, _deepseek_window_env_args
from mixhub.tmux.headers import _install_hubpool_header_hooks
from mixhub.tmux.new_sessions import _NEW_HUBPOOL_SESSIONS, _make_new_hubpool_session_dict
from mixhub.tmux.outer import current_outer_session_name, current_pool_session_name
from mixhub.tmux.session_state import _clear_hibernating
from mixhub.tmux.pool import (
    focus_external_session,
    takeover_external_session_in_hubpool,
)
from mixhub.tui import diag as _diag
from mixhub.core.launch import AGY_FILTER_MODULE, module_command


class SessionActionsMixin:
    """What the sidebar does to sessions and to the workspace."""

    def _restart_worker_hub(self):
        """A Hub of its own for a worker thread, so a restart pass never races the sidebar's discovery."""
        hub = getattr(self, "hub", None)
        return type(hub)(getattr(hub, "home", None), getattr(hub, "root", None))

    def _maybe_restart_old_sessions(self) -> None:
        """Sidebar, once a minute with `auto_restart_old_sessions`: restart one idle session that runs an older Claude
        Code, in its own pane (`mixhub.hub.cli_restart`), on a worker thread. The selected session waits."""
        from mixhub.hub import cli_restart

        if self.reader_only or getattr(self, "header_only", False) or not cli_restart.auto_enabled():
            return
        worker = getattr(self, "_cli_restart_thread", None)
        if worker is not None and worker.is_alive():
            return
        if not any(cli_restart.version_behind(s) for s in self.sessions if s.get("isLive") and not s.get("_peer")):
            return
        cur = self.current_session()
        excl = {cur["id"]} if cur else set()
        try:
            hub = self._restart_worker_hub()
        except Exception:
            return

        def work():
            try:
                rows = cli_restart.run_pass(hub, exclude_ids=excl, limit=1)
            except Exception:
                return
            for r in rows:
                if r["action"] in ("restarted", "failed"):
                    _diag.log_tui_diag("cli_restart", session_id=str(r["id"]), action=r["action"],
                                       why=str(r.get("why") or ""), to=str(r.get("to") or ""))
            if any(r["action"] == "restarted" for r in rows):
                self._pending_dir_refresh = True

        import threading
        self._cli_restart_thread = threading.Thread(target=work, name="cli-restart", daemon=True)
        self._cli_restart_thread.start()

    def _restart_this_session_now(self) -> None:
        """`--header` Row 1 `↻ Restart to update` click: restart this session now if it is safe, else say why."""
        from mixhub.hub import cli_restart

        s = self.current_session()
        worker = getattr(self, "_cli_restart_thread", None)
        if not s or (worker is not None and worker.is_alive()):
            return
        self._ver_hint_note = ("restarting…", time.monotonic() + 60)
        self._dirty = True
        try:
            hub = self._restart_worker_hub()
        except Exception:
            self._ver_hint_note = ("can't restart here", time.monotonic() + 8)
            return

        def work():
            try:
                rows = cli_restart.run_pass(hub, ids=[s["id"]])
            except Exception as exc:
                rows = [{"action": "failed", "why": type(exc).__name__, "id": s["id"]}]
            r = next((x for x in rows if x.get("id") == s["id"]), None) or {"action": "failed", "why": "not found"}
            _diag.log_tui_diag("cli_restart", session_id=str(s["id"]), action=r["action"], why=str(r.get("why") or ""),
                               asked=True)
            if r["action"] == "restarted":
                # No "restarted" note: the button going away says it. Keep it hidden until the row's version catches up
                self._ver_hint_note = ("", time.monotonic() + 6)
            else:
                self._ver_hint_note = (f"can't restart now: {disp_trunc(cli_restart.plain_reason(r.get('why') or r['action']), 36)}",
                                       time.monotonic() + 10)
            self._dirty = True

        import threading
        self._cli_restart_thread = threading.Thread(target=work, name="cli-restart", daemon=True)
        self._cli_restart_thread.start()

    def toggle_pin_session(self, target_s: dict):
        if target_s.get("_peer"):
            self.open_peer_session(target_s)
            return
        new_pin = not bool(target_s.get("pinned"))
        self.hub.action(target_s["tool"], target_s["id"], "pin", {"pinned": new_pin})
        self.refresh_data(fast_only=True, reorder=True)
        self.status_msg = f"{'Pinned (★)' if new_pin else 'Unpinned'}: {disp_trunc(target_s.get('title', ''), 24)}"

    def focus_external_session(self, s: dict | None = None) -> bool:
        return focus_external_session(s or self.current_session(), app=self)

    def takeover_external_session_in_hubpool(self, s: dict | None = None) -> bool:
        return takeover_external_session_in_hubpool(s or self.current_session(), app=self)

    def _launch_new_agent_session(self, to_tool: str | None = None):
        """Launch a brand-new session in the right pane for the selected primary Agent (`claude` / `codex` / `agy` / `deepseek`)."""
        if self._folder_menu_key(to_tool):
            return
        self._new_session_menu = False
        if str(to_tool or "").startswith("peer-new:"):
            self._launch_peer_new(str(to_tool))
            return
        target = (to_tool or "claude").lower()
        if target == "gemini":
            target = "agy"
        if self._peer_cfg() and self.route_new_to_target(target):
            return
        self._new_target = None
        if target not in ("claude", "agy", "codex", "deepseek", "opencode"):
            self._dirty = True
            return
        cwd = self._new_session_folder()
        self._new_folder = None
        try:
            from mixhub.rules.trust import ensure_workspace_trusted
            ensure_workspace_trusted(cwd, home_dir=getattr(self.hub, "home", None))
        except Exception:
            pass
        if target == "deepseek":
            # CC·DS: Claude Code harness on DeepSeek, key from `~/.config/deepseek/env` / env / settings.json
            from mixhub.providers.deepseek import build_cc_ds_launch_cmd

            inner_cmd = (
                f'export PATH="$HOME/.local/bin:$PATH"; {_DEEPSEEK_ENV_SOURCE}'
                f'{build_cc_ds_launch_cmd(model="deepseek-chat")}'
            )
        else:
            cmd_map = {
                "claude": "claude",
                "agy": shlex.join(module_command(AGY_FILTER_MODULE)),
                "codex": "codex",
                "opencode": "opencode",
            }
            inner_cmd = f'export PATH="$HOME/.local/bin:$PATH"; {cmd_map[target]}'
        suffix = f"new-{int(time.time()) % 100000}"
        new_wname = f"w-{target}-{suffix}"
        launch_cmd = _commands._build_hubpool_cli_wrapper_cmd(target, suffix, new_wname, cwd, inner_cmd)
        self._show_new_hubpool_window(target, suffix, new_wname, cwd, launch_cmd)

    # ---- folder for the next new session (`in ~/smc ▾`); None = today's default, cleared by each launch -----
    def _default_new_folder(self) -> str:
        cur_s = self.current_session()
        cwd = (cur_s.get("cwd") if cur_s else None) or os.getcwd() or os.path.expanduser("~")
        return cwd if os.path.isdir(cwd) else os.path.expanduser("~")

    def _new_session_folder(self) -> str:
        chosen = getattr(self, "_new_folder", None)
        return chosen if chosen and os.path.isdir(chosen) else self._default_new_folder()

    @staticmethod
    def _short_folder(path: str) -> str:
        home = os.path.expanduser("~")
        return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path

    def recent_folders(self, limit: int = 8) -> list[str]:
        """Distinct cwds of known local sessions, most recently used first, then `~`."""
        rows = list((getattr(self.hub, "sessions", None) or {}).values()) + list(self.sessions)
        rows = [s for s in rows if s.get("cwd") and not s.get("_peer")]
        rows.sort(key=lambda s: -float(s.get("updatedAt") or 0))
        home, out = os.path.expanduser("~"), []
        for s in rows:
            c = os.path.normpath(str(s["cwd"]))
            if c != home and c not in out and os.path.isdir(c):
                out.append(c)
                if len(out) >= limit - 1:  # redrawn while the list is open: don't stat thousands of old cwds
                    break
        return out[: max(0, limit - 1)] + [home]

    def _folder_menu_key(self, key) -> bool:
        """Menu keys `folder` (show the list) and `folder:<n>` (pick) are handled here; True if `key` was one."""
        key = str(key or "")
        if key == "folder":
            self._folder_menu = not getattr(self, "_folder_menu", False)
        elif key.startswith("folder:") and key[7:].isdigit():
            folders = self.recent_folders()
            if int(key[7:]) < len(folders):
                self._new_folder = folders[int(key[7:])]
            self._folder_menu = False
        else:
            self._folder_menu = False
            return False
        self._new_session_menu = True  # stays open: the folder is picked for the agent chosen next
        self._dirty = True
        return True

    def _show_new_hubpool_window(self, target: str, suffix: str, new_wname: str, cwd: str, launch_cmd: str | None):
        """List a new `w-<tool>-new-N` window at the top of `Active`, select it and switch the right pane to it.
        `launch_cmd` starts the window; None means it already exists (an agent moved out of the Home shell)."""
        new_s = _make_new_hubpool_session_dict(target, suffix, new_wname, cwd=cwd, created_ts=time.time())
        self._mark_session_seen(new_s)
        _NEW_HUBPOOL_SESSIONS[new_wname] = dict(new_s)
        _pool._record_hubpool_window(new_wname, present=True)
        self._collapsed_sections.discard("active")
        self.sessions = [s for s in self.sessions if s.get("id") != suffix]
        pin_end = 0
        while pin_end < len(self.sessions) and self.sessions[pin_end].get("pinned"):
            pin_end += 1
        self.sessions.insert(pin_end, new_s)
        self.selected_idx = pin_end
        self._ensure_selected_visible()
        self.loaded_key = None
        self._write_active_selection(new_s)
        if os.environ.get("TMUX"):
            outer_sess = current_outer_session_name()
            pool_sess = current_pool_session_name()
            _workspace.ensure_outer_dual_pane_layout(outer_sess, pool_sess)
            self._ensure_hubpool_ready()
            env = dict(os.environ)
            env.pop("TMUX", None)
            local_bin = os.path.expanduser("~/.local/bin")
            cur_path = env.get("PATH", "")
            if local_bin not in cur_path.split(":"):
                env["PATH"] = f"{local_bin}:{cur_path}" if cur_path else local_bin
            if launch_cmd is not None:
                env_args = _deepseek_window_env_args(env) if target == "deepseek" else []
                subprocess.run(
                    ["tmux", "-L", "hubpool", "new-window", "-d", "-t", "pool:", "-n", new_wname, "-c", cwd, *env_args, launch_cmd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
            _headers.ensure_hubpool_window_header(new_wname, target, suffix, env=env)
            subprocess.run(
                ["tmux", "-L", "hubpool", "select-window", "-t", f"{pool_sess}:{new_wname}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            self._active_hubpool_win = new_wname
            _outer.focus_outer_right_pane(outer_sess)
        self._dirty = True


    _NEW_SESSION_BINS = {"claude": "claude", "codex": "codex", "agy": "agy", "opencode": "opencode"}

    def new_session_items(self) -> list[tuple]:
        """`New Session` rows for agents this machine actually uses (CLI on PATH or sessions on disk), in the fixed
        `NEW_SESSION_ITEMS` order."""
        cache = getattr(self, "_new_session_items_cache", None)
        now_mono = time.monotonic()
        loaded = len(getattr(self.hub, "sessions", {}) or {})  # a cache from before the first scan would stick 30 s
        if cache is not None and now_mono - cache[0] < 30.0 and cache[2] == loaded:
            return cache[1]
        used = self._available_agent_tools(default=set())
        self._no_agent_cli = not any(shutil.which(b) for b in self._NEW_SESSION_BINS.values())
        items = []
        for row in self.NEW_SESSION_ITEMS:
            key = row[0]
            if key in used or shutil.which(self._NEW_SESSION_BINS.get(key, key)):
                items.append(row)
        items = items or [self.NEW_SESSION_ITEMS[0]]
        self._new_session_items_cache = (now_mono, items, loaded)
        return items

    def _available_agent_tools(self, default: set[str] | None = None) -> set[str]:
        """Return set of agent tools present on this machine (from hub sessions or default)."""
        tools = {str(s.get("tool") or "").lower() for s in getattr(self.hub, "sessions", {}).values() if s.get("tool")}
        if not tools:
            tools = {str(s.get("tool") or "").lower() for s in self.sessions if s.get("tool")}
        if tools:
            return tools
        return {"claude", "agy", "codex"} if default is None else set(default)

    def _ensure_hubpool_ready(self):
        """Ensure the inner `tmux -L hubpool` server and `reader` window exist."""
        env = dict(os.environ)
        env.pop("TMUX", None)
        has_pool = subprocess.run(
            ["tmux", "-L", "hubpool", "has-session", "-t", "pool"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        ).returncode == 0
        if not has_pool:
            reader_cmd = _commands._reader_cmd()
            subprocess.run(
                ["tmux", "-L", "hubpool", "new-session", "-d", "-s", "pool", "-n", "reader", reader_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            _workspace.configure_tmux_mouse_and_copy("hubpool", env=env, show_status=False)
        if not getattr(self, "_hdr_hooks_installed", False):
            # Pin every `--header` pane to HUB_HDR_ROWS rows across fullscreen / client resizes
            _install_hubpool_header_hooks(env=env)
            self._hdr_hooks_installed = True

    def _release_external_locks_before_takeover(self, s: dict, force_takeover: bool = False) -> tuple[bool, str]:
        """
        Before opening session `s` inside `hubpool` right pane, check if an older external
        CLI process is still holding the conversation lock in another Terminal tab.
        - By default (`force_takeover=False`), NEVER silently kill/hibernate an external Terminal tab!
          Instead, focus that external Terminal tab so we never accidentally kill an open tab or its subagents.
        - Only if `force_takeover=True` AND the session is not working / has no active subagents,
          gracefully terminate the idle external process (`SIGTERM`) so `hubpool` can take over.
        """
        ext_procs = [p for p in s.get("processes", []) if not p.get("resident")]
        if not ext_procs:
            _diag.log_tui_diag(
                "release_external_lock",
                session_id=str(s.get("id", "")),
                tool=str(s.get("tool", "")),
                ext_procs=0,
                force_takeover=bool(force_takeover),
            )
            return True, ""
        # Never terminate an actively working or wait_input external session or one with active subagents
        if (
            s.get("agentState") in ("working", "wait_input", "wait")
            or int(s.get("activeSubagents") or 0) > 0
            or s.get("notFullyIdle")
            or not force_takeover
        ):
            _diag.log_tui_diag(
                "release_external_lock",
                session_id=str(s.get("id", "")),
                tool=str(s.get("tool", "")),
                ext_procs=len(ext_procs),
                force_takeover=bool(force_takeover),
                action="focus_external",
            )
            try:
                self.hub.action(s["tool"], s["id"], "focus", {})
                return False, f"Focused external terminal tab ({s.get('tty','')})"
            except Exception:
                return False, "Session is running in an external terminal tab"
        # Explicit takeover of an idle external process: the one place MixHub stops an agent it did not start
        try:
            res = self.hub.hibernate(s, ext_procs, dry=False, keep_working_set=True)
            # The marker is for MixHub's own on-exit, which this outside process doesn't run.
            _clear_hibernating(s["id"])
            if not (res or {}).get("ok"):
                _diag.log_tui_diag("release_external_lock", session_id=str(s.get("id", "")), action="takeover_refused",
                                   reason=str((res or {}).get("reason", ""))[:80])
                return False, "Could not stop the original session; it was left running"
            pending =set((res or {}).get("pendingPids") or [])
            deadline = time.monotonic() + 5.0
            while pending:
                pending &= {p.get("pid") for p in self.hub.processes()}
                if not pending:
                    break
                if time.monotonic() >= deadline:
                    # Resuming now would put two processes on one transcript
                    return False, "The other terminal's session is still exiting; open it again in a moment"
                time.sleep(0.2)
            time.sleep(0.25)
        except Exception as exc:
            # Never start a second writer when stopping the original did not demonstrably succeed
            _diag.log_tui_diag("release_external_lock", session_id=str(s.get("id", "")), action="takeover_failed", error=str(exc)[:200])
            return False, "Could not stop the original session; it was left running"
        _diag.log_tui_diag(
            "release_external_lock",
            session_id=str(s.get("id", "")),
            tool=str(s.get("tool", "")),
            ext_procs=len(ext_procs),
            force_takeover=bool(force_takeover),
            action="hibernate_and_takeover",
        )
        return True, "Released external lock and resumed in right pane"

    _release_external_session_lock = _release_external_locks_before_takeover


