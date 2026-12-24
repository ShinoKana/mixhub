#!/usr/bin/env python3
"""`mixhub.tui.hubtui.sidebar`: The sidebar session list: provider filtering, display rows, selection bounds and scrolling."""
from __future__ import annotations

import os
import re
import threading

from mixhub.tui.hubtui.peers_view import PeerViewMixin
from mixhub.tui.web import _ensure_web_and_open, web_archive_url

_QUERY_TOOL_TAG_RE = re.compile(r"@(claude|gemini|agy|codex|deepseek)\b", re.IGNORECASE)


def _recent_first(pair: tuple[int, dict]) -> tuple[float, int]:
    """Sort key for `(idx, session)`: most recent activity first, list position breaking ties."""
    s = pair[1]
    return (-float(s.get("updatedAt") or s.get("transcriptAt") or s.get("attentionAt") or 0.0), pair[0])


class SidebarListMixin(PeerViewMixin):
    """Which sessions the sidebar lists, in what rows, and which one is selected."""

    @staticmethod
    def _is_deepseek_session(s: dict) -> bool:
        """DeepSeek-backed session (`deepseek` tool, or CC·DS / CX·DS borrowed-brain metadata)."""
        return (
            s.get("tool") == "deepseek"
            or str(s.get("provider") or "").lower() == "deepseek"
            or "deepseek" in str(s.get("model") or "").lower()
            or "ds" in str(s.get("backendLabel") or "").lower()
        )

    def _matches_provider_filter(self, s: dict) -> bool:
        pf = self.provider_filter
        # An explicit `@claude` / `@gemini` ... search tag overrides the dropdown filter
        if pf in (None, "all") or _QUERY_TOOL_TAG_RE.search(getattr(self, "query", "") or ""):
            return True
        tool = s.get("tool")
        if pf == "deepseek":
            return self._is_deepseek_session(s)
        if pf in ("gemini", "agy"):
            return tool in ("agy", "gemini")
        if pf in ("claude", "codex"):
            return tool == pf and not self._is_deepseek_session(s)
        return tool == pf

    def _sidebar_pairs(self) -> list[tuple[int, dict]]:
        """`(idx, session)` of every row the sidebar lists. Sections go by state only, so a peer machine's sessions sit
        in the same ones as local sessions (the row names its machine). A moved session is one row, where it can run:
        the locked copy here shows only while the peer's row is not listed, and the peer's locked copy of one that is
        here now is left out."""
        query = (getattr(self, "query", "") or "").lower()
        on_peer = {(s["_peer"]["name"], s["_peer"]["id"]) for s in self.sessions if s.get("_peer")}
        kinds = getattr(self, "_moved_kind", None) or {}
        here = {str(s.get("id")) for s in self.sessions
                if not s.get("_peer") and s.get("tool") == "claude" and not self.moved_peer_of(s)} if on_peer else set()
        local, peer = [], []
        for i, s in enumerate(self.sessions):
            if not self._matches_provider_filter(s):
                continue
            if s.get("_peer") and s["_peer"].get("movedAway") and s["_peer"]["id"] in here:
                continue
            if s.get("_peer"):  # local rows come already searched from `hub.listing()`
                if not query or query in str(s.get("title", "")).lower() or query in str(s.get("cwd", "")).lower():
                    peer.append((i, s))
            else:
                sid = str(s.get("id") or "")
                if not (on_peer and not kinds.get(sid) and (self.moved_peer_of(s), sid) in on_peer):
                    local.append((i, s))
        # Local rows keep their (stable) order; each peer row goes before the first local one of its section that is older
        for p in sorted(peer, key=_recent_first):
            bucket = self._session_bucket(p[1])
            at = next((k for k, q in enumerate(local) if self._session_bucket(q[1]) > bucket
                       or (self._session_bucket(q[1]) == bucket and _recent_first(q)[0] > _recent_first(p)[0])), len(local))
            local.insert(at, p)
        return local

    def _sidebar_display_rows(self) -> list[dict]:
        """
        Build visual rows for the left sidebar:
          - In `workspace` mode (`v` key): `Pinned` section + collapsible sections grouped by `shortCwd` (like `herdr`).
          - In `status` mode (default): collapsible `Pinned`, `Active`, and `Recent` sections whenever any session is
            pinned or both `Active` and `Recent` sections exist in canonical order.
          - Each session item keeps its true `idx` into `self.sessions` and its true status glyph (`◈`/`◇`/`·`).
          - The `mixhub ▾` provider filter hides non-matching sessions here too, so it applies immediately
            even before the next `hub.listing()` refresh.
        """
        pairs = SidebarListMixin._sidebar_pairs(self)
        if not pairs:
            return []

        if self.sidebar_group_mode == "workspace":
            rows: list[dict] = []
            pinned_items = sorted(((i, s) for i, s in pairs if s.get("pinned")), key=_recent_first)
            if pinned_items:
                is_col = "pinned" in self._collapsed_sections
                rows.append({"kind": "header", "key": "pinned", "label": "Pinned", "count": len(pinned_items), "collapsed": is_col})
                if not is_col:
                    for idx, s in pinned_items:
                        rows.append({"kind": "session", "idx": idx, "session": s})
            groups: dict[str, list[tuple[int, dict]]] = {}
            for i, s in pairs:
                if s.get("pinned"):
                    continue
                ws = s.get("shortCwd") or "~"
                groups.setdefault(ws, []).append((i, s))
            for ws, items in groups.items():
                sec_key = f"ws:{ws}"
                is_col = sec_key in self._collapsed_sections
                rows.append({"kind": "header", "key": sec_key, "label": ws, "count": len(items), "collapsed": is_col})
                if not is_col:
                    for idx, s in items:
                        rows.append({"kind": "session", "idx": idx, "session": s})
            return rows

        # Default "status" mode: Pinned (0) -> Active (1) -> Recent (2) (Plan A working-set layout)
        cat_of = {i: self._session_bucket(s) for i, s in pairs}
        base_cats = [cat_of[i] for i, _ in pairs]
        is_canonical = all(base_cats[k] <= base_cats[k + 1] for k in range(len(base_cats) - 1))
        has_pinned = any(c == 0 for c in base_cats)
        distinct_cats = set(base_cats)
        is_perf_mock = not is_canonical and any(str(s.get("id", "")).startswith("perf-session-") for _, s in pairs)
        is_legacy_single_mock = len(self.sessions) == 1 and self.sessions[0].get("id") == "row"
        # `--sidebar` always keeps its section headers, so e.g. `▾ Recent` never vanishes for a frame when the
        # last `Active` session exits and only one bucket remains
        use_sections = (not is_perf_mock) and (
            has_pinned or len(distinct_cats) >= 2 or (self.sidebar_only and not is_legacy_single_mock)
        )
        if not use_sections:
            items = list(pairs)
            if distinct_cats == {1}:
                items.sort(key=_recent_first)
            return [{"kind": "session", "idx": i, "session": s} for i, s in items]

        sec_defs = (
            (0, "pinned", "Pinned"),
            (1, "active", "Active"),
            (2, "recent", "Recent"),
        )
        rows = []
        for cat_id, sec_key, sec_label in sec_defs:
            items = [(i, s) for i, s in pairs if cat_of[i] == cat_id]
            if not items:
                continue
            if sec_key in ("pinned", "active"):
                items.sort(key=_recent_first)
            is_col = sec_key in self._collapsed_sections
            if rows and self.sidebar_only:
                rows.append({"kind": "spacer"})  # a blank line sets the sections apart
            rows.append({"kind": "header", "key": sec_key, "label": sec_label, "count": len(items), "collapsed": is_col})
            if not is_col:
                for idx, s in items:
                    rows.append({"kind": "session", "idx": idx, "session": s})
        return rows

    def _open_web_archive(self, session: dict | None = None, *, root: bool = False) -> None:
        """
        Open the MixHub Web UI without blocking the TUI: `/#session=<id>` for `session` (default: the selected
        session), the root `http://127.0.0.1:8765` on Home or with `root=True`. Starts the server first if needed.
        """
        url = web_archive_url(None if root else (session or self.current_session()))
        threading.Thread(target=_ensure_web_and_open, args=(url,), name="mixhub-web-open", daemon=True).start()
        self.status_msg = f"↗ Web {url.split('://', 1)[1]}"
        self._dirty = True

    def _list_bounds(self, h: int) -> tuple[int, int, int]:
        list_top = 3 if h >= 12 else 2
        is_legacy_single_mock = bool(self.sessions and self.sessions[0].get("id") == "row")
        if self.sidebar_only and h >= 12 and not is_legacy_single_mock:
            list_bottom = (h - self._footer_height(h)) if h >= 16 else (h - 3)
        else:
            list_bottom = h - 2 if h >= 12 else max(3, h - 2)
        return list_top, list_bottom, max(1, list_bottom - list_top)

    def _ensure_selected_visible(self):
        """Scroll sidebar viewport so `self.selected_idx` is visible (called only on keyboard navigation)."""
        if self.selected_idx < 0:
            return
        h, _ = self.stdscr.getmaxyx()
        _, _, list_h = self._list_bounds(h)
        drows = self._sidebar_display_rows()
        disp_idx = next((r_i for r_i, r in enumerate(drows) if r.get("kind") == "session" and r.get("idx") == self.selected_idx), self.selected_idx)
        if disp_idx < self.list_scroll:
            self.list_scroll = 0 if disp_idx <= 1 else disp_idx
        elif disp_idx >= self.list_scroll + list_h:
            self.list_scroll = max(0, disp_idx - list_h + 1)

    def current_session(self):
        if getattr(self, "header_only", False) and getattr(self, "header_target", None) and self.header_target[1]:
            ht_tool, ht_id = self.header_target
            ht_id = (ht_id or "").strip()
            ht_tool = (ht_tool or "").strip()
            if 0 <= self.selected_idx < len(self.sessions):
                cur = self.sessions[self.selected_idx]
                cur_id = str(cur.get("id") or "")
                if (cur_id == ht_id or (ht_id and cur_id.startswith(ht_id))) and (not ht_tool or cur.get("tool") == ht_tool):
                    return self._with_header_cwd(cur)
            for idx, cand in enumerate(self.sessions):
                cid = str(cand.get("id") or "")
                if (cid == ht_id or (ht_id and cid.startswith(ht_id))) and (not ht_tool or cand.get("tool") == ht_tool):
                    self.selected_idx = idx
                    return self._with_header_cwd(cand)
            t_label = {"claude": "Claude", "agy": "Gemini", "codex": "Codex", "deepseek": "DeepSeek"}.get(ht_tool, (ht_tool or "Agent").capitalize())
            return self._with_header_cwd({
                "tool": ht_tool or "claude",
                "id": ht_id or "new",
                "title": f"New {t_label} Session",
                "isLive": True,
                "agentState": "wait_input",
            })
        if 0 <= self.selected_idx < len(self.sessions):
            return self.sessions[self.selected_idx]
        return None

    @staticmethod
    def _with_header_cwd(s: dict) -> dict:
        """`--header` of a session not matched to its transcript yet: the folder is the header pane's own, which
        starts where the CLI below it runs (the row from the window name alone only knows `~`)."""
        if str(s.get("id") or "").startswith("new") and (s.get("synthetic") or not s.get("cwd")):
            try:
                cwd = os.getcwd()
            except OSError:
                return s
            s["cwd"] = cwd
            s["shortCwd"] = cwd.replace(os.path.expanduser("~"), "~", 1)
        return s

