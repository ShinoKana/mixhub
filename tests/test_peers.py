import json
import subprocess
from types import SimpleNamespace

from mixhub.move import peers as P

PEER = {"name": "Remote", "ssh": "remote"}


def _run_ok(argv, **kw):
    assert argv[0] == "ssh" and "BatchMode=yes" in argv and argv[-2] == "remote"
    return SimpleNamespace(returncode=0, stdout=json.dumps({"format": 1, "host": "Remote", "sessions": [{"id": "x"}]}), stderr="")


def test_fetch_ok():
    r = P.fetch(PEER, run=_run_ok)
    assert r["ok"] and r["host"] == "Remote" and r["sessions"] == [{"id": "x"}]


def test_fetch_failures_never_raise():
    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("ssh", 1)
    assert P.fetch(PEER, run=timeout)["error"] == "timeout"
    bad = lambda *a, **k: SimpleNamespace(returncode=255, stdout="", stderr="ssh: connect to host remote: Operation timed out")
    assert "timed out" in P.fetch(PEER, run=bad)["error"]
    garbage = lambda *a, **k: SimpleNamespace(returncode=0, stdout="Usage: mixhub ...", stderr="")
    assert not P.fetch(PEER, run=garbage)["ok"]
    old = lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps({"format": 99, "sessions": []}), stderr="")
    assert not P.fetch(PEER, run=old)["ok"]


def test_cache_keeps_last_good_list_and_marks_stale(tmp_path):
    d = str(tmp_path)
    P.write_cache("Remote", {"ok": True, "sessions": [{"id": "x"}], "fetchedAt": 1000.0}, cache_dir=d)
    assert not P.read_cached("Remote", cache_dir=d, now=1010.0)["stale"]
    P.write_cache("Remote", {"ok": False, "error": "timeout", "fetchedAt": 1100.0}, cache_dir=d)
    c = P.read_cached("Remote", cache_dir=d, now=1100.0)
    assert c["sessions"] == [{"id": "x"}] and c["stale"] and c["error"] == "timeout"


def test_read_cached_missing(tmp_path):
    c = P.read_cached("Nope", cache_dir=str(tmp_path))
    assert c["stale"] and c["sessions"] == []


def test_poller_survives_fetch_exceptions(tmp_path):
    def boom(_p):
        raise RuntimeError("x")
    P.PeerPoller(peers=[PEER], fetch_fn=boom, cache_dir=str(tmp_path)).poll_once()


def test_load_peers_filters_bad_entries():
    assert P.load_peers({"peers": [{"name": "Remote", "ssh": "remote"}, {"name": ""}, "x"]}) == [PEER]
    assert P.load_peers({}) == []


def test_window_command_pauses_on_ssh_failure_and_not_on_success():
    import subprocess as sp
    fail = P.window_command(["sh", "-c", "exit 7"], "Remote")
    r = sp.run(["sh", "-c", fail], input="\n", capture_output=True, text=True, timeout=10)
    assert "Could not open this on Remote (ssh exit 7)" in r.stdout
    ok = P.window_command(["true"], "Remote")
    r = sp.run(["sh", "-c", ok], input="", capture_output=True, text=True, timeout=10)
    assert r.stdout == ""


def test_window_command_reconnects_after_a_dropped_connection(tmp_path):
    import subprocess as sp
    n = tmp_path / "n"
    drops_twice = "echo x >> %s; [ $(wc -l < %s) -ge 3 ] || exit 255" % (n, n)
    cmd = P.window_command(["sh", "-c", drops_twice], "Remote", reconnect=True, retry_s=1)
    r = sp.run(["sh", "-c", "sleep 8 | (%s)" % cmd], capture_output=True, text=True, timeout=20)
    assert n.read_text().count("x") == 3  # two drops, then a normal exit closes the window
    assert "Lost the connection to Remote" in r.stdout
    assert "Press Enter to close" not in r.stdout
    assert "\x1b[?1003l" in r.stdout  # mouse reports off: they were printed as text over the message


def test_window_command_enter_stops_reconnecting():
    import subprocess as sp
    cmd = P.window_command(["sh", "-c", "exit 255"], "Remote", reconnect=True, retry_s=5)
    # bash, like the login shell tmux runs it in: dash (`sh` on Debian/Ubuntu) has no `read -t`
    r = sp.run(["bash", "-c", cmd], input="\n", capture_output=True, text=True, timeout=4)
    assert r.stdout.count("Lost the connection") == 1


def test_window_command_never_repeats_a_new_session():
    import subprocess as sp
    r = sp.run(["sh", "-c", P.window_command(["sh", "-c", "exit 255"], "Remote")], input="\n", capture_output=True, text=True, timeout=4)
    assert "Could not open this on Remote (ssh exit 255)" in r.stdout


def test_a_short_network_stall_does_not_drop_ssh():
    o = dict(x.split("=") for x in P.SSH_OPTS if "=" in x)
    assert int(o["ServerAliveInterval"]) * int(o["ServerAliveCountMax"]) >= 45


def test_cache_keeps_host_and_hostname_fresh_and_stale(tmp_path):
    d = str(tmp_path)
    ok = lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(
        {"format": 1, "host": "Remote", "hostname": "remote.local", "sessions": [{"id": "x"}]}), stderr="")
    r = P.fetch(PEER, run=ok)
    assert r["hostname"] == "remote.local"
    P.write_cache("Remote", r, cache_dir=d)
    c = P.read_cached("Remote", cache_dir=d)
    assert c["host"] == "Remote" and c["hostname"] == "remote.local"
    P.write_cache("Remote", {"ok": False, "error": "timeout", "fetchedAt": r["fetchedAt"] + 100}, cache_dir=d)
    c = P.read_cached("Remote", cache_dir=d, now=r["fetchedAt"] + 100)
    assert c["stale"] and c["host"] == "Remote" and c["hostname"] == "remote.local"


def test_remote_command_uses_the_peers_login_shell_not_zsh(tmp_path):
    # a Linux peer may have only bash: sshd hands the string to the login shell, which runs "$SHELL" -lc
    import os
    import shutil
    import subprocess
    from mixhub.move import peers as P
    assert "zsh" not in P.REMOTE_LS and "zsh" not in P.remote("mixhub attach x")
    (tmp_path / "mixhub").write_text("#!/bin/sh\necho \"ran $*\"\n")
    (tmp_path / "mixhub").chmod(0o755)
    env = {**os.environ, "SHELL": shutil.which("sh"), "PATH": "%s:%s" % (tmp_path, os.environ["PATH"])}
    r = subprocess.run(["sh", "-c", P.remote("mixhub ls --json")], capture_output=True, text=True, env=env)
    assert r.stdout.strip() == "ran ls --json"


# ---- machine status (CPU / memory) ---------------------------------------------------------------------------------

def _ok(t, ticks, **sys_kw):
    system = {"cpuTicks": ticks, "bootSec": 1000, "memoryUsedMiB": 40000.0, "memoryTotalMiB": 49152.0, "pressure": 1, **sys_kw}
    return {"ok": True, "host": "Remote", "hostname": "mini", "sessions": [], "fetchedAt": t, "system": system}


def test_fetch_keeps_and_validates_system():
    good = {"cpuTicks": [1, 2, 3, 0], "bootSec": 5, "memoryUsedMiB": 100.5, "memoryTotalMiB": 200, "pressure": 4}
    run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps({"format": 1, "sessions": [], "system": good}), stderr="")
    assert P.fetch(PEER, run=run)["system"] == good
    bad = {"cpuTicks": [1, 2, 3], "bootSec": "x", "memoryUsedMiB": -1, "memoryTotalMiB": 200, "pressure": 3}
    run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps({"format": 1, "sessions": [{"id": "x"}], "system": bad}), stderr="")
    r = P.fetch(PEER, run=run)
    assert r["ok"] and r["sessions"] == [{"id": "x"}] and "system" not in r  # damaged metrics dropped, sessions kept


def test_peer_cpu_first_read_unknown_second_read_is_computed_without_loadavg(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(os, "getloadavg", lambda: (_ for _ in ()).throw(AssertionError("load average used")))
    d = str(tmp_path)
    P.write_cache("Remote", _ok(1000.0, [100, 50, 850, 0]), cache_dir=d)
    c = P.read_cached("Remote", cache_dir=d, now=1001.0)
    assert c["cpuPercent"] is None and P.machine_status(c, 1001.0)["cpu"] is None  # `--%`
    P.write_cache("Remote", _ok(1010.0, [200, 100, 1000, 0]), cache_dir=d)  # +100 user +50 system +150 idle -> 50 %
    c = P.read_cached("Remote", cache_dir=d, now=1011.0)
    assert c["cpuPercent"] == 50
    st = P.machine_status(c, 1011.0)
    assert (st["state"], st["cpu"], st["used"], st["total"], st["pressure"]) == ("ok", 50, 40000.0, 49152.0, 1)


def test_peer_cpu_unknown_after_reboot_counter_regress_zero_delta_or_long_gap(tmp_path):
    d = str(tmp_path)
    for second, t in ((_ok(1010.0, [200, 100, 1000, 0], bootSec=2000), 1010.0),   # rebooted
                      (_ok(1010.0, [90, 100, 1000, 0]), 1010.0),                  # a counter went back
                      (_ok(1010.0, [100, 50, 850, 0]), 1010.0),                   # nothing elapsed
                      (_ok(1100.0, [200, 100, 1000, 0]), 1100.0)):                # 100 s apart
        P.write_cache("Remote", _ok(1000.0, [100, 50, 850, 0]), cache_dir=d)
        P.write_cache("Remote", second, cache_dir=d)
        assert P.read_cached("Remote", cache_dir=d, now=t)["cpuPercent"] is None


def test_peer_with_no_sessions_still_keeps_its_last_good_snapshot_and_numbers(tmp_path):
    d = str(tmp_path)
    P.write_cache("Remote", _ok(1000.0, [100, 50, 850, 0]), cache_dir=d)  # no sessions at all
    P.write_cache("Remote", {"ok": False, "error": "timeout", "fetchedAt": 1020.0}, cache_dir=d)
    c = P.read_cached("Remote", cache_dir=d, now=1020.0)
    assert c["lastGoodAt"] == 1000.0 and c["system"]["memoryTotalMiB"] == 49152.0
    assert P.machine_status(c, 1020.0)["state"] == "retry"
    assert P.machine_status(P.read_cached("Remote", cache_dir=d, now=1060.0), 1060.0)["state"] == "offline"


def test_a_good_answer_without_system_clears_the_old_figures(tmp_path):
    d = str(tmp_path)
    P.write_cache("Remote", _ok(1000.0, [100, 50, 850, 0]), cache_dir=d)
    P.write_cache("Remote", {"ok": True, "host": "Remote", "sessions": [], "fetchedAt": 1010.0}, cache_dir=d)
    c = P.read_cached("Remote", cache_dir=d, now=1011.0)
    assert "system" not in c and c.get("cpuPercent") is None
    assert P.machine_status(c, 1011.0)["state"] == "nodata"


def test_machine_status_states(tmp_path):
    d = str(tmp_path)
    assert P.machine_status(P.read_cached("Remote", cache_dir=d), 5.0)["state"] == "connecting"
    P.write_cache("Remote", {"ok": False, "error": "ssh: refused", "fetchedAt": 1.0}, cache_dir=d)
    assert P.machine_status(P.read_cached("Remote", cache_dir=d, now=2.0), 2.0)["state"] == "offline"
    P.write_cache("Remote", _ok(1000.0, [1, 1, 1, 0]), cache_dir=d)
    assert P.machine_status(P.read_cached("Remote", cache_dir=d, now=1052.0), 1052.0)["state"] == "stale"  # poller stopped


def test_web_machines_summary_has_display_fields_only(tmp_path, monkeypatch):
    from unittest import mock
    from mixhub.web.handler import machines_summary
    d = str(tmp_path)
    P.write_cache("Remote", _ok(1000.0, [1, 1, 1, 0]), cache_dir=d)
    real = P.read_cached
    monkeypatch.setattr(P, "read_cached", lambda name, **kw: real(name, cache_dir=d, now=1005.0))
    monkeypatch.setattr(P, "time", SimpleNamespace(time=lambda: 1005.0))
    monkeypatch.setattr(P, "load_peers", lambda prefs=None: [PEER])
    hub = mock.MagicMock()
    hub.get_system_resource_metrics.return_value = {"sysCpuPercent": 32, "sysMemoryUsedMB": 100.0, "sysMemoryTotalMB": 200.0, "sysMemoryPressureLevel": 2}
    got = machines_summary(hub)
    assert [m["name"] for m in got] == ["Remote", "Local"] and got[1]["local"] is True
    assert got[0]["status"] == "ok" and got[0]["memoryTotalMiB"] == 49152.0 and got[0]["cpuPercent"] is None
    assert "ssh" not in json.dumps(got) and "cpuTicks" not in json.dumps(got) and "sessions" not in json.dumps(got)
    assert got[1]["pressure"] == 2
