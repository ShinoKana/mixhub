"""mixhub carry pack | apply over real pipes."""
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from mixhub.move import git_carry as gc
from tests.test_git_carry import g, write, commit, world, dirty_source, _git_env  # noqa: F401

REPO = str(Path(__file__).resolve().parent.parent)


def mixhub(*args, input=None, cwd=None, stdout=subprocess.PIPE):
    env = dict(os.environ, PYTHONPATH=REPO)
    return subprocess.run([sys.executable, "-m", "mixhub", *args], input=input, stdout=stdout,
                          stderr=subprocess.PIPE, env=env, cwd=cwd)


def make_tar(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for ti, data in members:
            tf.addfile(ti, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def reg(name, data=b"x"):
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    return ti, data


def test_round_trip_through_pipes(world):
    tmp, origin, source = world
    dirty_source(source)
    p = mixhub("carry", "pack", str(source), "--to", "remote")
    assert p.returncode == 0, p.stderr
    target = tmp / "dst" / "repo"
    a = mixhub("carry", "apply", str(target), "--json", input=p.stdout)
    assert a.returncode == 0, a.stderr
    import json
    assert json.loads(a.stdout)["ok"] is True
    assert gc.fingerprint(target)["entries"] == gc.fingerprint(source)["entries"]


def test_pack_refuses_tty(world):
    tmp, origin, source = world
    pty = pytest.importorskip("pty")
    m, s = pty.openpty()
    try:
        env = dict(os.environ, PYTHONPATH=REPO)
        r = subprocess.run([sys.executable, "-m", "mixhub", "carry", "pack", str(source)], stdout=s,
                           stderr=subprocess.PIPE, env=env)
    finally:
        os.close(m)
        os.close(s)
    assert r.returncode != 0
    assert b"terminal" in r.stderr


@pytest.mark.parametrize("bad", ["symlink", "dotdot", "name", "dir", "abs"])
def test_malicious_outer_tar_refused(world, bad):
    tmp, origin, source = world
    target = tmp / "victim"
    if bad == "symlink":
        ti = tarfile.TarInfo("meta.json")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/etc/passwd"
        data = make_tar([(ti, None)])
    elif bad == "dotdot":
        data = make_tar([reg("../x")])
    elif bad == "abs":
        data = make_tar([reg("/tmp/x")])
    elif bad == "dir":
        ti = tarfile.TarInfo("meta.json")
        ti.type = tarfile.DIRTYPE
        data = make_tar([(ti, None)])
    else:
        data = make_tar([reg("meta.json", b"{}"), reg("SHA256SUMS", b""), reg("evil.sh")])
    r = mixhub("carry", "apply", str(target), input=data)
    assert r.returncode != 0 and r.stderr
    assert not target.exists()
    assert not (tmp / "x").exists()


def test_truncated_stream_refused(world):
    tmp, origin, source = world
    dirty_source(source)
    p = mixhub("carry", "pack", str(source))
    assert p.returncode == 0
    for cut in (len(p.stdout) // 2, len(p.stdout) - 3000):
        target = tmp / ("t%d" % cut)
        r = mixhub("carry", "apply", str(target), input=p.stdout[:cut])
        assert r.returncode != 0 and r.stderr
        assert not target.exists()
    r = mixhub("carry", "apply", str(tmp / "empty"), input=b"")
    assert r.returncode != 0


def test_have_and_pack_have_through_pipes(world):
    import json
    tmp, origin, source = world
    write(source, "n.txt", "n\n")
    commit(source, "unpushed")
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    h = mixhub("carry", "have", str(target), "--json")
    assert h.returncode == 0, h.stderr
    info = json.loads(h.stdout)
    assert info["ok"] and info["exists"] and info["isRepo"] and info["commits"]
    gone = mixhub("carry", "have", str(tmp / "nope"), "--json")
    assert json.loads(gone.stdout)["exists"] is False
    origin.rename(tmp / "origin.gone")
    p = mixhub("carry", "pack", str(source), "--to", "remote", "--have", ",".join(info["commits"]))
    assert p.returncode == 0, p.stderr
    a = mixhub("carry", "apply", str(target), "--json", input=p.stdout)
    assert a.returncode == 0, a.stderr
    assert g(target, "rev-parse", "HEAD") == g(source, "rev-parse", "HEAD")
    # destination has no repo at all: --have "" -> full history, clone from the bundle
    p2 = mixhub("carry", "pack", str(source), "--have", "")
    assert p2.returncode == 0, p2.stderr
    t2 = tmp / "dst2" / "repo"
    a2 = mixhub("carry", "apply", str(t2), "--json", input=p2.stdout)
    assert a2.returncode == 0, a2.stderr
    assert g(t2, "remote", "get-url", "origin") == str(origin)
