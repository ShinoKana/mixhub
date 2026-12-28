"""Opening a session in one view must not move another view: `new-window` without `-d` makes the new window current in
the session named by `-t pool:`, which may be on another screen."""
import re
from pathlib import Path

TUI = Path(__file__).resolve().parents[1] / "mixhub" / "tui" / "hubtui"


def test_windows_made_in_the_shared_pool_are_opened_in_the_background():
    calls = [(p.name, m.group(0)) for p in TUI.glob("*.py")
             for m in re.finditer(r'"new-window",[^\n]*"pool:"', p.read_text(encoding="utf-8"))]
    assert calls
    assert [c for c in calls if '"-d"' not in c[1]] == []
