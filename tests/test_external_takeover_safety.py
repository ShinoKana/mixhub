"""MixHub never stops an agent started elsewhere unless the user picks the explicit "stop original and move here"."""
import os
from types import SimpleNamespace
from unittest import mock

from mixhub.tmux import pool as _pool
from mixhub.tui.hubtui.actions import SessionActionsMixin
from mixhub.tui.hubtui.layout import PaneLayoutMixin
from mixhub.tui.hubtui.selection_sync import SelectionSyncMixin

OUTSIDE = {"pid": 7, "tty": "ttys001", "resident": False, "boot_id": "bt:1", "start_time": "Sat Oct 31 00:00:00 2026"}


def _ext(tool="claude"):
    return {"id": "s1", "tool": tool, "isLive": True, "processes": [OUTSIDE], "agentState": "done_idle", "cwd": "/"}


def test_double_click_on_external_session_never_forces_takeover():
    app = mock.MagicMock()
    s = _ext()
    app.current_session.return_value = s
    with mock.patch.dict(os.environ, {"TMUX": "/tmp/x,1,0"}), \
            mock.patch("mixhub.tui.hubtui.selection_sync._pool.activate_session_in_hubpool", return_value=True) as act:
        SelectionSyncMixin._on_sidebar_selection_changed(app, activate_live=True)
    assert act.called
    assert act.call_args.kwargs["force_takeover"] is False


def test_unforced_activation_of_idle_external_session_only_focuses_it():
    app = SimpleNamespace(hub=mock.MagicMock(home="/nonexistent"))
    ok, _ = SessionActionsMixin._release_external_locks_before_takeover(app, _ext(), force_takeover=False)
    assert not ok
    app.hub.hibernate.assert_not_called()
    app.hub.action.assert_called_once_with("claude", "s1", "focus", {})


def test_external_idle_preview_does_not_default_to_the_takeover_button():
    app = SimpleNamespace()
    specs = PaneLayoutMixin._sync_preview_focus(app, _ext(), "C", True)
    assert specs[app._preview_focus_idx][1] != "move_here"


def test_exception_while_stopping_original_refuses_resume():
    app = SimpleNamespace(hub=mock.MagicMock(home="/nonexistent"))
    app.hub.hibernate.side_effect = RuntimeError("kill failed")
    with mock.patch("mixhub.tui.hubtui.actions._clear_hibernating"), \
            mock.patch("mixhub.tui.hubtui.actions.time.sleep"):
        ok, _ = SessionActionsMixin._release_external_locks_before_takeover(app, _ext(), force_takeover=True)
    assert not ok


def test_codex_writer_lock_is_never_unlinked(tmp_path):
    lock_dir = tmp_path / ".codex" / "thread-writer-locks"
    lock_dir.mkdir(parents=True)
    lock = lock_dir / "s1.lock"
    lock.write_text("")
    daemon = {"id": "s1", "tool": "codex", "isLive": True, "processes": [], "agentState": "done_idle"}
    app = SimpleNamespace(hub=mock.MagicMock(home=str(tmp_path)))
    SessionActionsMixin._release_external_locks_before_takeover(app, daemon, force_takeover=False)
    assert lock.exists()
    assert not hasattr(_pool, "_unlink_stale_codex_lock_file")


def test_hibernate_refusal_while_stopping_original_refuses_resume():
    # hibernate() now reports refusals as ok=False instead of raising; takeover must honor that too
    app = SimpleNamespace(hub=mock.MagicMock(home="/nonexistent"))
    app.hub.hibernate.return_value = {"ok": False, "reason": "identity_changed", "saved": False, "pendingPids": []}
    app.hub.processes.return_value = []
    with mock.patch("mixhub.tui.hubtui.actions._clear_hibernating"), \
            mock.patch("mixhub.tui.hubtui.actions.time.sleep"):
        ok, _ = SessionActionsMixin._release_external_locks_before_takeover(app, _ext(), force_takeover=True)
    assert not ok
