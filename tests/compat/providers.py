#!/usr/bin/env python3
"""
Compatibility shim: the provider layer lives in `mixhub.providers`.

`import providers` keeps working for `tui.py`, `rules_sync.py`, tests and external tools; every name
the old single-file module defined is re-exported from its owning module:

  jsonl            tolerant JSONL iteration helpers
  deepseek         DeepSeek key resolution and the CC·DS launch command
  quota            Claude 5h / weekly quota observations and reset inference

Patch the owning module (e.g. `mixhub.providers.deepseek.load_deepseek_api_key`) to affect callers
inside the package; patching an attribute here only affects code that looks it up on this module.
"""
from __future__ import annotations

from mixhub.providers.deepseek import (  # noqa: F401
    _DEEPSEEK_ENV_LINE_RE,
    build_cc_ds_launch_cmd,
    is_deepseek_configured,
    load_deepseek_api_key,
)
from mixhub.providers.quota import (  # noqa: F401
    _claude_file_sig,
    _CLAUDE_LIMIT_HIT_CACHE,
    _CLAUDE_LIMIT_KIND_RE,
    _claude_quota_sources,
    _CLAUDE_USAGE_TAIL_CACHE,
    _quota_epoch,
    _rem_pct_from_fraction,
    _resolve_claude_quota,
    CLAUDE_5H_ALIGN,
    CLAUDE_5H_SECONDS,
    CLAUDE_SAME_WIN_TOL,
    CLAUDE_STATUSLINE_JSON,
    CLAUDE_WK_SECONDS,
    collect_recent_claude_usage_timestamps,
    infer_claude_5h_reset,
    infer_claude_wk_reset,
    latest_claude_limit_hits,
    merge_quota_obs,
    QuotaObs,
    scan_claude_usage_lines,
)
from rules_sync import (  # noqa: F401
    ensure_workspace_trusted,
)


__all__ = [
    "QuotaObs",
    "_claude_quota_sources",
    "_resolve_claude_quota",
    "build_cc_ds_launch_cmd",
    "collect_recent_claude_usage_timestamps",
    "ensure_workspace_trusted",
    "infer_claude_5h_reset",
    "infer_claude_wk_reset",
    "merge_quota_obs",
    "scan_claude_usage_lines",
]
