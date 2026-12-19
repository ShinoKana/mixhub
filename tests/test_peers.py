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
