"""State files written by several MixHub processes at once: nothing lost, nothing half-written."""
import json
import os
import subprocess
import sys

import pytest

from mixhub.core.jsonfile import update_json


def test_two_processes_saving_pins_keep_every_pin(tmp_path):
    code = ("import sys\nfrom mixhub.hub.hub import Hub\nh = Hub(home=sys.argv[1])\nh.state_path = sys.argv[2]\n"
            "for i in range(40): h.save(f'claude:{sys.argv[3]}-{i}', {'pinned': True})\n")
    state = tmp_path / "hub_state.json"
    env = dict(os.environ, MIXHUB_HOME=str(tmp_path / "root"))
    procs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), str(state), who], env=env)
             for who in ("sidebar", "web")]
    assert [p.wait(60) for p in procs] == [0, 0]
    assert len(json.loads(state.read_text())["sessions"]) == 80
    assert state.stat().st_mode & 0o777 == 0o600


def test_a_malformed_file_is_left_alone(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{broken")
    with pytest.raises(ValueError):
        update_json(str(path), lambda v: v.update(a=1))
    assert path.read_text() == "{broken"
    assert [p.name for p in tmp_path.iterdir() if ".tmp." in p.name] == []
