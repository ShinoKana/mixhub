#!/usr/bin/env python3
"""`mixhub.tui.hubtui.footer`: Sidebar footer: per-agent quota glyphs and cached cpu / mem metrics."""
from __future__ import annotations

try:
    import curses
except ImportError:  # Windows without windows-curses installed
    curses = None
import os
import time

from mixhub.core.textwidth import disp_trunc, disp_width
from mixhub.hub.hub import Hub
from mixhub.move import peers as _peers
from mixhub.tui import quota as _quota
from mixhub.tui.core.style import P_DIM, P_STAT_LBL, P_USER_BOX, P_WHITE, P_STAT_T1, P_STAT_T2, P_STAT_T3, P_STAT_T4
from mixhub.tui.quota import _QUOTA_SUMMARY_CACHE
from mixhub.tui.web import WEB_LINK_LABEL
from mixhub.tui.widgets.quota_table import _FOOTER_AGENTS, _morandi_quota_pair


PRESSURE_MARK = {1: "", 2: "!", 4: "!!", None: "?"}
_NO_METRICS = {"sysCpuPercent": None, "sysMemoryUsedMB": None, "sysMemoryTotalMB": None, "sysMemoryPercent": None,
               "sysMemoryPressureLevel": None}


def _gib(mib: float, decimals: bool) -> str:
    g = mib / 1024.0
    return f"{g:.1f}" if decimals else f"{int(round(g))}"


def format_mem(used, total, pressure, *, decimals: bool = True, with_total: bool = True) -> str:
    """`39.4/48G`, plus `!` (warn) / `!!` (critical) / `?` (pressure unknown); `--` when the memory itself is unknown."""
    mark = PRESSURE_MARK.get(pressure, "?")
    if used is None or not total:
        return "--" + mark
    if with_total:
        return f"{_gib(used, decimals)}/{int(round(total / 1024.0))}G{mark}"
    return f"{_gib(used, decimals)}G{mark}"


def machine_name_width(names, limit: int) -> int:
    """Columns the machine rows give their names, the same for all of them. Up to 7 come before the memory's decimal and
    total, more only where the longest `121.5/128G!!` still fits; `limit` is the lowest one `machine_cells` gets."""
    room = max(5, min(7, limit - 14), limit - 21)
    return max(1, min(room, max(disp_width(n) for n in names)))


def machine_cells(name: str, st: dict, limit: int, name_w: int) -> list:
    """`(column, text, role)` cells of one machine row: `   Work  18% 39.4/48G`. Name at col 3 (`name_w` wide), CPU
    right-aligned in 4 columns, then the memory; `limit` is the first column the row may not use. `role` is `name`, `dim`,
    `cpu` (text ends in the percent, colored by it) or `mem` (colored by the kernel pressure only). A narrow row drops
    the decimal, then the total; a state with no fresh numbers says only what is going on."""
    cpu_x, mem_x = name_w + 4, name_w + 9
    cells = [(3, disp_trunc(name, name_w), "name")]
    state = st.get("state")
    if state != "ok":
        label = {"connecting": "connecting", "nodata": "no data"}.get(state)
        if label is None:
            age = st.get("age")
            label = state if age is None else f"{state} {_age_short(age)}"
        cells.append((cpu_x, disp_trunc(label, max(1, limit - cpu_x)), "dim"))
        return cells
    cpu = st.get("cpu")
    cells.append((cpu_x, "--%".rjust(4) if cpu is None else f"{cpu}%".rjust(4), "cpu"))
    for decimals, with_total in ((True, True), (False, True), (False, False)):
        mem = format_mem(st.get("used"), st.get("total"), st.get("pressure"), decimals=decimals, with_total=with_total)
        if mem_x + disp_width(mem) <= limit:
            cells.append((mem_x, mem, "mem"))
            break
    return cells


FOOTER_GAPS_MIN_H = 20  # below this the footer drops its blank rows so the session list keeps its room


def _age_short(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 90 else f"{round(s / 60)}m" if s < 5400 else f"{round(s / 3600)}h"


class FooterMixin:
    """Draws the sidebar's bottom quota and system-metrics rows."""

    def _get_cached_system_metrics(self, now_mono: float) -> dict:
        """Cached local CPU / Memory Used / Pressure (`None` for anything that could not be read)."""
        cached_ts = getattr(self, "_sys_metrics_ts", 0.0)
        if now_mono - cached_ts < 2.5 and hasattr(self, "_sys_metrics_val"):
            return self._sys_metrics_val
        try:
            m = Hub.get_system_resource_metrics(now_mono)
        except Exception:
            m = dict(_NO_METRICS)
        self._sys_metrics_ts = now_mono
        self._sys_metrics_val = m
        return m

    def _local_machine_status(self, now_mono: float) -> dict:
        m = self._get_cached_system_metrics(now_mono)
        return {"state": "ok", "cpu": m.get("sysCpuPercent"), "used": m.get("sysMemoryUsedMB"),
                "total": m.get("sysMemoryTotalMB"), "pressure": m.get("sysMemoryPressureLevel")}

    def _footer_peer_machine(self):
        """`(name, status)` of the one peer shown in the footer (the default target, else the first), or `None`."""
        cfg = self._peer_cfg()
        if not cfg:
            return None
        default = self._default_peer_name()
        peer = next((p for p in cfg if p["name"] == default), cfg[0])
        cached = getattr(self, "_peer_cached", {}).get(peer["name"]) or {"ok": False, "error": "not polled yet"}
        return peer["name"], _peers.machine_status(cached)

    @staticmethod
    def _cpu_attr(cpu_pct):
        if cpu_pct is None:
            return curses.color_pair(P_DIM)
        return curses.color_pair(P_STAT_T1 if cpu_pct < 40 else P_STAT_T2 if cpu_pct < 65 else P_STAT_T3 if cpu_pct < 85 else P_STAT_T4)

    @staticmethod
    def _mem_attr(pressure):
        """Memory is colored by the kernel's pressure alone, however full it is; unknown pressure is dim."""
        return curses.color_pair({1: P_STAT_T1, 2: P_STAT_T3, 4: P_STAT_T4}.get(pressure, P_DIM))

    def _draw_machine_row(self, y: int, name: str, st: dict, left_w: int, names: tuple, *, toggle: str | None = None,
                          web: bool = False, hx: int = -1, hy: int = -1) -> None:
        """One machine row (the peer or this one, `names` are both); this one also carries the quota
        toggle and the `↗ web` link."""
        web_x = left_w - 2 - disp_width(WEB_LINK_LABEL)
        name_w = machine_name_width(names, web_x - 1)
        limit = web_x - 1 if web else left_w - 1
        try:
            if toggle:
                hov = hy == y and 0 <= hx <= 2
                self.stdscr.addstr(y, 1, toggle, (curses.color_pair(P_WHITE) | curses.A_BOLD) if hov else curses.color_pair(P_DIM))
            for col, text, role in machine_cells(name, st, limit, name_w):
                if role == "cpu":
                    attr = self._cpu_attr(st.get("cpu"))
                elif role == "mem":
                    attr = self._mem_attr(st.get("pressure"))
                elif role == "name":
                    attr = curses.color_pair(P_STAT_LBL)
                else:
                    attr = curses.color_pair(P_DIM)
                self.stdscr.addstr(y, col, text, attr)
            if web and web_x >= 14:
                if hy == y and (web_x - 1) <= hx <= (left_w - 2):
                    self.stdscr.addstr(y, web_x - 1, f" {WEB_LINK_LABEL} ", curses.color_pair(P_USER_BOX) | curses.A_BOLD)
                else:
                    self.stdscr.addstr(y, web_x, WEB_LINK_LABEL, curses.color_pair(P_STAT_LBL))
                self._web_link_hit = (y, web_x - 1, left_w - 2)
        except curses.error:
            pass

    def _footer_height(self, h: int) -> int:
        """Rows under the session list in the full-height sidebar, top to bottom: a blank row, the quota rows, a blank
        row, the machine rows. The quota count is the last one drawn, so collapsing the quota never moves the list."""
        machines = 2 if self._peer_cfg() else 1
        quota = getattr(self, "_footer_quota_n", None)  # counted at the top of each frame (`draw`)
        if quota is None:
            quota = self._footer_quota_n = len(self._footer_quota_active())
        gaps = (2 if quota else 1) if h >= FOOTER_GAPS_MIN_H else 0
        return machines + quota + gaps

    def _legacy_stats(self, now_mono: float):
        """Single-machine `cpu` / `mem` figures: `(cpu_text, mem_text, cpu_label_attr, cpu_attr, mem_label_attr, mem_attr)`."""
        m = self._get_cached_system_metrics(now_mono)
        cpu = m.get("sysCpuPercent")
        pct = m.get("sysMemoryPercent")
        lbl = curses.color_pair(P_STAT_LBL)
        return (f"{cpu}%" if cpu is not None else "--%", f"{pct}%" if pct is not None else "--", lbl,
                self._cpu_attr(cpu), lbl, self._mem_attr(m.get("sysMemoryPressureLevel")))

    def _footer_quota_active(self) -> list:
        """The agents that get a quota row: `(key, label, glyph, pair, x, item, known)` for each one whose quota is known."""
        q_home = getattr(self.hub, "home", None)
        q_env_sl = os.environ.get("MIXHUB_STATUSLINE_JSON", "")
        q_cache_ts = float(_QUOTA_SUMMARY_CACHE.get("ts") or 0.0)
        if type(_quota.get_cli_quota_metrics).__name__ == "function":
            now_m = time.monotonic()
            q_cache = getattr(self, "_footer_quota_cache", None)
            if (
                q_cache is not None
                and q_cache_ts > 0.0
                and q_cache[0] == (q_home, q_env_sl, q_cache_ts)
                and (now_m - q_cache[1]) < 0.25
            ):
                q_items = q_cache[2]
            else:
                q_items = _quota.get_cli_quota_metrics(home_dir=q_home)
                self._footer_quota_cache = ((q_home, q_env_sl, float(_QUOTA_SUMMARY_CACHE.get("ts") or 0.0)), now_m, q_items)
        else:
            q_items = _quota.get_cli_quota_metrics(home_dir=q_home)
        by_key = {str(it.get("key")): it for it in q_items}
        active = []
        for key, label, glyph, pair, x in self._footer_agents():
            it = by_key.get(key) or {}
            r5, rwk = it.get("rem_5h"), it.get("rem_wk")
            known = [p for p in (r5, rwk) if p is not None]
            if known:
                active.append((key, label, glyph, pair, x, it, known))
        return active

    def _draw_footer_quota(self, h: int, left_w: int) -> None:
        """
        Render bottom sidebar quota as a clean number table displaying Used % (`0..100%`, matching
        `claude.ai/settings/usage`, `gemini.google.com/usage`, and bottom `cpu`/`mem`) with 4-tier
        Morandi colored percentages (`P_STAT_T1..T4`: lower used % = sage green, higher used % = coral red)
        and brand-colored `claude` / `codex` / `gemini` labels:
          `  claude    ·          94% 10/28`
          `  codex    67% 04:21   21% 10/31`
          `  gemini   26% 02:29   38% 10/25`
        """
        active = self._footer_quota_active()
        if not active:
            return
        # with a peer configured the machine rows take the line above `Local`; the quota moves up into the reserved space
        shift = 1 if self._peer_cfg() else 0
        if h >= 16:
            start_y = h - 1 - shift - (1 if h >= FOOTER_GAPS_MIN_H else 0) - len(active)
            for idx, (_, label, _, pair, _, it, _) in enumerate(active):
                ry = start_y + idx
                r5, rwk = it.get("rem_5h"), it.get("rem_wk")
                t5 = str(it.get("reset_5h") or "")
                twk = str(it.get("reset_wk") or "")
                u5 = max(0, min(100, 100 - int(r5))) if r5 is not None else None
                uwk = max(0, min(100, 100 - int(rwk))) if rwk is not None else None
                has_u5 = u5 is not None and (u5 > 0 or (bool(t5) and bool(it.get("started_5h"))))
                has_uwk = uwk is not None and (uwk > 0 or (bool(twk) and bool(it.get("started_wk"))))
                p5_s = f"{u5:>3d}%" if has_u5 else "  · "
                pw_s = f"{uwk:>3d}%" if has_uwk else "  · "
                p5_pair = _morandi_quota_pair(r5) if has_u5 else P_DIM
                pw_pair = _morandi_quota_pair(rwk) if has_uwk else P_DIM
                try:
                    self.stdscr.addstr(ry, 2, label, curses.color_pair(pair))
                    self.stdscr.addstr(ry, 9, p5_s, curses.color_pair(p5_pair))
                    if has_u5 and t5 and 14 + len(t5) < left_w:
                        self.stdscr.addstr(ry, 14, t5, curses.color_pair(P_DIM))
                    if 23 < left_w:
                        self.stdscr.addstr(ry, 20, pw_s, curses.color_pair(pw_pair))
                    if has_uwk and twk and 25 + len(twk) < left_w:
                        self.stdscr.addstr(ry, 25, twk, curses.color_pair(P_DIM))
                except curses.error:
                    pass
            return
        for _, label, _, pair, x, it, known in active:
            eff_rem = min(int(p) for p in known)
            eff_used = max(0, min(100, 100 - eff_rem))
            val_s = f"{eff_used}%"
            try:
                self.stdscr.addstr(h - 2 - shift, x, label[:2], curses.color_pair(pair))
                self.stdscr.addstr(h - 2 - shift, x + 3, val_s, curses.color_pair(_morandi_quota_pair(eff_rem)))
            except curses.error:
                pass

    @staticmethod
    def _morandi_stat_attrs(cpu_pct, mem_mb=0.0, total_mem_mb=0.0, pressure_level=None) -> tuple[int, int, int, int]:
        """`(cpu_lbl_attr, cpu_val_attr, mem_lbl_attr, mem_val_attr)`, no bold. Labels stay dim gray; the CPU value moves
        across the four tiers; the memory value follows the kernel pressure only (`mem_mb` / `total_mem_mb` are not
        read: a full but unpressured machine is not red)."""
        lbl = curses.color_pair(P_STAT_LBL)
        return lbl, FooterMixin._cpu_attr(cpu_pct), lbl, FooterMixin._mem_attr(pressure_level)

    def _footer_agents(self) -> list[tuple]:
        """Quota footer rows only for agents that have sessions on this machine (running or not); headless script
        runs and subagents do not count, so an agent only ever driven by scripts gets no row."""
        sessions = list(getattr(self.hub, "sessions", {}).values()) + list(self.sessions or [])
        present = {str(s.get("tool") or "").lower() for s in sessions
                   if not (s.get("automated") or s.get("isTemp") or s.get("isSubagent"))}
        tool_of = {"cc": "claude", "cx": "codex", "agy": "agy"}
        return [row for row in _FOOTER_AGENTS if tool_of.get(row[0], row[0]) in present]
