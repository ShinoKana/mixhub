#!/usr/bin/env python3
"""`mixhub.tui.drafts`: Unsent prompt drafts: extraction from a captured CLI pane and `unsent_drafts.json` storage."""
from __future__ import annotations

import json
import os
import subprocess

from mixhub.core.jsonfile import update_json
from mixhub.tmux.commands import hubpool_win_name
from mixhub.tui import diag as _diag
from mixhub.tui import paths as _paths
from mixhub.tui.composer import read_box

def load_unsent_drafts(path: str | None = None) -> dict[str, str]:
    target = path or _paths.UNSENT_DRAFTS_PATH
    try:
        if os.path.exists(target):
            with open(target, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if v}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def save_unsent_draft(session_id: str, text: str, path: str | None = None) -> None:
    """Remember `text` for the session; empty text forgets what was remembered."""
    cleaned = (text or "").strip()
    if not session_id or (not cleaned and session_id not in load_unsent_drafts(path)):
        return

    def change(drafts: dict) -> None:
        drafts.pop(str(session_id), None)
        if cleaned:
            drafts[str(session_id)] = cleaned

    try:
        update_json(path or _paths.UNSENT_DRAFTS_PATH, change)
    except (OSError, ValueError):
        pass


def forget_unsent_draft(session_id: str, text: str, path: str | None = None) -> None:
    """Forget the draft once `text` is back in its box, unless another window saved a newer one meanwhile."""
    if load_unsent_drafts(path).get(str(session_id)) == text:
        save_unsent_draft(session_id, "", path)


def pop_unsent_draft(session_id: str, path: str | None = None) -> str:
    draft = load_unsent_drafts(path).get(str(session_id), "") if session_id else ""
    if draft:
        save_unsent_draft(session_id, "", path)
    return draft


clear_unsent_draft = pop_unsent_draft


def unsent_text(pane_text: str, last_sent_prompt: str = "") -> str | None:
    """`composer_text`, but when no box is framed on screen, the conversation's copy of the prompt just sent is not a
    draft. In a frame the same words are: recalled with Up, not sent again yet."""
    text, framed = read_box(pane_text)
    return "" if text and not framed and last_sent_prompt and text == last_sent_prompt.strip() else text


def capture_and_save_hubpool_draft(session: dict | None, path: str | None = None) -> str:
    """Capture bottom CLI pane of `pool:{wname}` and persist any unsent prompt text to `unsent_drafts.json`."""
    if not session or not session.get("id"):
        return ""
    wname = hubpool_win_name(session)
    env = dict(os.environ)
    env.pop("TMUX", None)
    try:
        res = subprocess.run(
            ["tmux", "-L", "hubpool", "capture-pane", "-e", "-p", "-t", f"pool:{wname}"],
            capture_output=True,
            text=True,
            env=env,
        )
        raw = res.stdout if isinstance(getattr(res, "stdout", None), str) else ""
        draft = unsent_text(raw, last_sent_prompt=str(session.get("lastPrompt") or ""))
        if draft is None:
            return ""
        save_unsent_draft(session["id"], draft, path=path)  # an empty box also forgets an older draft
        if draft:
            # Length only: enough to trace a draft that reappears in another session, without logging what was typed
            _diag.log_tui_diag("draft_saved", session_id=str(session["id"]), wname=wname, chars=len(draft))
        return draft
    except Exception:
        return ""
