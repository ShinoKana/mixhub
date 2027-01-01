"""git_carry: carry a repo's exact working state to another machine without commit/push."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from mixhub.move import git_carry as gc


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for k, v in (("NAME", "T"), ("EMAIL", "t@example.com")):
        monkeypatch.setenv("GIT_AUTHOR_" + k, v)
        monkeypatch.setenv("GIT_COMMITTER_" + k, v)


def g(cwd, *args, check=True):
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


def write(root, rel, data):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())


def commit(root, msg="c"):
    g(root, "add", "-A")
    g(root, "commit", "-qm", msg)


@pytest.fixture
def world(tmp_path):
    origin = tmp_path / "origin.git"
    g(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    g(tmp_path, "clone", "-q", str(origin), str(seed))
    g(seed, "checkout", "-q", "-b", "main")
    for n in ("a", "b", "c", "old", "ren_src"):
        write(seed, n + ".txt", n * 50 + "\n")
    write(seed, "bin.dat", bytes(range(256)))
    commit(seed, "init")
    g(seed, "push", "-q", "origin", "main")
    source = tmp_path / "src" / "repo"
    source.parent.mkdir()
    g(tmp_path, "clone", "-q", str(origin), str(source))
    return tmp_path, origin, source


def dirty_source(source):
    write(source, "a.txt", "local commit\n")
    commit(source, "unpushed")
    write(source, "b.txt", "staged change\n")
    write(source, "new.txt", "staged new\n")
    g(source, "add", "b.txt", "new.txt")
    g(source, "mv", "ren_src.txt", "ren_dst.txt")
    write(source, "c.txt", "unstaged change\n")
    os.remove(source / "old.txt")
    write(source, "bin.dat", bytes(range(255, -1, -1)))
    write(source, "u.txt", "untracked\n")
    write(source, "dir/u2.bin", b"\x00\x01\xff" * 100)


def pack_apply(tmp_path, source, target, **kw):
    out = tmp_path / "bundle"
    gc.pack(source, out)
    return gc.apply(out, target, **kw), out


def test_full_roundtrip_missing_target(world):
    tmp, origin, source = world
    dirty_source(source)
    target = tmp / "dst" / "repo"
    res, _ = pack_apply(tmp, source, target)
    assert res["ok"]
    assert gc.fingerprint(target) == gc.fingerprint(source)
    assert g(target, "log", "-1", "--format=%s") == "unpushed"
    assert (target / "ren_dst.txt").exists() and not (target / "old.txt").exists()
    assert g(target, "rev-parse", "HEAD") == g(source, "rev-parse", "HEAD")


def test_target_behind_fast_forwards(world):
    tmp, origin, source = world
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    dirty_source(source)
    res, _ = pack_apply(tmp, source, target)
    assert res["ok"]
    assert gc.fingerprint(target) == gc.fingerprint(source)


def test_target_missing_prereqs_fetches_origin(world):
    tmp, origin, source = world
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    write(source, "pushed.txt", "p\n")
    commit(source, "pushed")
    g(source, "push", "-q", "origin", "main")
    dirty_source(source)
    res, _ = pack_apply(tmp, source, target)
    assert res["ok"]
    assert gc.fingerprint(target) == gc.fingerprint(source)


def test_dirty_target_refused_untouched(world):
    tmp, origin, source = world
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    write(target, "a.txt", "target's own edit\n")
    write(target, "mine.txt", "x\n")
    before = gc.fingerprint(target)
    dirty_source(source)
    with pytest.raises(gc.CarryError):
        pack_apply(tmp, source, target)
    assert gc.fingerprint(target) == before


def test_diverged_target_branch_refused(world):
    tmp, origin, source = world
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    write(target, "own.txt", "own\n")
    commit(target, "target only")
    before = gc.fingerprint(target)
    dirty_source(source)
    with pytest.raises(gc.CarryError):
        pack_apply(tmp, source, target)
    assert gc.fingerprint(target) == before


def test_reapply_is_idempotent(world):
    tmp, origin, source = world
    dirty_source(source)
    target = tmp / "dst" / "repo"
    res, out = pack_apply(tmp, source, target)
    before = gc.fingerprint(target)
    res2 = gc.apply(out, target)
    assert res2["ok"]
    assert gc.fingerprint(target) == before


def test_no_remote_repo(tmp_path):
    src = tmp_path / "s"
    src.mkdir()
    g(src, "init", "-q", "-b", "main")
    write(src, "a.txt", "a\n")
    commit(src, "one")
    write(src, "a.txt", "a2\n")
    commit(src, "two")
    write(src, "a.txt", "a3\n")
    write(src, "u.txt", "u\n")
    target = tmp_path / "t"
    out = tmp_path / "b"
    gc.pack(src, out)
    assert gc.apply(out, target)["ok"]
    assert gc.fingerprint(target) == gc.fingerprint(src)
    assert g(target, "log", "--format=%s").splitlines() == ["two", "one"]


def test_ignored_env_warns_not_bundled(world):
    tmp, origin, source = world
    write(source, ".gitignore", ".env\n")
    commit(source, "ignore")
    write(source, ".env", "SECRET=1\n")
    p = gc.plan(source)
    assert any(".env" in w for w in p["warnings"])
    out = tmp / "bundle"
    gc.pack(source, out)
    target = tmp / "dst" / "repo"
    gc.apply(out, target)
    assert not (target / ".env").exists()


def test_tampered_bundle_refused(world):
    tmp, origin, source = world
    dirty_source(source)
    out = tmp / "bundle"
    gc.pack(source, out)
    with open(out / "unstaged.patch", "ab") as f:
        f.write(b"\n# tamper\n")
    target = tmp / "dst" / "repo"
    with pytest.raises(gc.CarryError):
        gc.apply(out, target)
    assert not target.exists()


def test_mid_rebase_pack_refused(world):
    tmp, origin, source = world
    g(source, "checkout", "-q", "-b", "x")
    write(source, "a.txt", "x\n")
    commit(source, "x")
    g(source, "checkout", "-q", "main")
    write(source, "a.txt", "main\n")
    commit(source, "m")
    g(source, "checkout", "-q", "x")
    g(source, "rebase", "main", check=False)
    assert (source / ".git" / "rebase-merge").exists() or (source / ".git" / "rebase-apply").exists()
    with pytest.raises(gc.CarryError):
        gc.pack(source, tmp / "bundle")


def test_plan_fields_and_cli(world, capsys):
    tmp, origin, source = world
    dirty_source(source)
    p = gc.plan(source)
    assert p["branch"] == "main" and p["unpushed_commits"] == 1
    assert {"staged", "unstaged", "untracked", "warnings", "fingerprint", "origin_url", "head"} <= set(p)
    from mixhub.cli.main import main
    import sys
    sys.argv = ["mixhub", "carry", "plan", str(source)]
    assert main() == 0
    assert "unpushed" in capsys.readouterr().out
    sys.argv = ["mixhub", "carry", "plan", str(source), "--json"]
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["branch"] == "main"


def test_url_normalize():
    n = gc.normalize_url
    assert n("git@github.com:U/r.git") == n("https://github.com/u/r")


def test_untracked_tar_cannot_write_through_a_symlink(world):
    # A crafted tar: symlink `esc` -> outside dir, then `esc/pwn.txt`. Nothing may land outside the target.
    import io
    import tarfile
    tmp_path, origin, source = world
    write(source, "u.txt", "untracked\n")
    out = tmp_path / "bundle"
    gc.pack(source, out)
    outside = tmp_path / "outside"
    outside.mkdir()
    with tarfile.open(out / "untracked.tar", "w") as tf:
        link = tarfile.TarInfo("esc")
        link.type = tarfile.SYMTYPE
        link.linkname = str(outside)
        tf.addfile(link)
        data = b"pwn\n"
        f = tarfile.TarInfo("esc/pwn.txt")
        f.size = len(data)
        tf.addfile(f, io.BytesIO(data))
    (out / "SHA256SUMS").write_text(gc._sums(str(out), [l.split("  ", 1)[1].strip() for l in (out / "SHA256SUMS").read_text().splitlines()]))
    with pytest.raises(gc.CarryError):
        gc.apply(out, tmp_path / "dst" / "repo")
    assert not (outside / "pwn.txt").exists()
    assert not (tmp_path / "dst" / "repo").exists()


# ---- hardening (fable round 2) ----

def _ignore_commit(source):
    write(source, ".gitignore", "node_modules/\n.env\nlocal.cfg\n")
    commit(source, "ignore")
    g(source, "push", "-q", "origin", "main")


def test_round_trip_back_to_original_machine(world):
    tmp, origin, source = world
    _ignore_commit(source)
    write(source, "node_modules/pkg/i.js", "x\n")
    write(source, ".env", "SECRET=1\n")
    dirty_source(source)
    target = tmp / "dst" / "repo"
    gc.pack(source, tmp / "b1", to="remote")
    assert gc.apply(tmp / "b1", target)["ok"]
    assert gc.mark_sent(source)
    # work on the other machine: edit, delete a carried untracked file, add a new untracked one
    write(target, "c.txt", "edited on remote\n")
    os.remove(target / "u.txt")
    write(target, "remote_new.txt", "n\n")
    gc.pack(target, tmp / "b2", to="macbook")
    res = gc.apply(tmp / "b2", source)
    assert res["ok"] and res["recoveryStash"]
    assert gc.fingerprint(source) == gc.fingerprint(target)
    assert (source / "c.txt").read_text() == "edited on remote\n"
    assert not (source / "u.txt").exists() and (source / "remote_new.txt").exists()
    assert (source / "node_modules/pkg/i.js").exists() and (source / ".env").read_text() == "SECRET=1\n"
    msg = g(source, "stash", "list")
    assert "stale copy sent to remote" in msg
    assert g(source, "show", "stash@{0}^3:u.txt") == "untracked"  # old copy (untracked part) is in the stash
    assert g(source, "show", "stash@{0}:c.txt") == "unstaged change" or "unstaged change" in g(source, "diff", "stash@{0}^1", "stash@{0}")


def test_changes_whose_transfer_failed_are_never_set_aside(world):
    tmp, origin, source = world
    target = tmp / "dst" / "repo"
    gc.pack(source, tmp / "b0", to="remote")
    gc.apply(tmp / "b0", target)
    dirty_source(source)
    gc.pack(source, tmp / "b1", to="remote")  # never arrives: this is still the only copy
    write(target, "other.txt", "another session's work\n")
    gc.pack(target, tmp / "b2", to="laptop")
    before = gc.fingerprint(source)
    with pytest.raises(gc.CarryError, match="nothing was touched"):
        gc.apply(tmp / "b2", source)
    assert gc.fingerprint(source) == before and g(source, "stash", "list") == ""


def test_round_trip_refused_if_copy_changed_after_sending(world):
    tmp, origin, source = world
    dirty_source(source)
    target = tmp / "dst" / "repo"
    gc.pack(source, tmp / "b1", to="remote")
    gc.apply(tmp / "b1", target)
    assert gc.mark_sent(source)
    write(target, "c.txt", "remote\n")
    gc.pack(target, tmp / "b2", to="macbook")
    write(source, "c.txt", "edited again on the source after sending\n")
    before = gc.fingerprint(source)
    with pytest.raises(gc.CarryError):
        gc.apply(tmp / "b2", source)
    assert gc.fingerprint(source) == before
    assert g(source, "stash", "list") == ""


def test_no_overwrite_of_ignored_file_on_target(world):
    tmp, origin, source = world
    _ignore_commit(source)
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    write(target, "local.cfg", "TARGET PRIVATE\n")
    write(source, "local.cfg", "source version\n")
    g(source, "add", "--force", "local.cfg")
    g(source, "commit", "-qm", "track local.cfg")
    gc.pack(source, tmp / "b")
    with pytest.raises(gc.CarryError):
        gc.apply(tmp / "b", target)
    assert (target / "local.cfg").read_text() == "TARGET PRIVATE\n"


def test_added_path_exists_on_target_refused_before_any_change(world):
    tmp, origin, source = world
    _ignore_commit(source)
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    write(target, "local.cfg", "TARGET PRIVATE\n")
    write(source, "extra.txt", "e\n")
    commit(source, "unpushed so checkout would change target")
    write(source, "local.cfg", "staged new\n")
    g(source, "add", "--force", "local.cfg")
    gc.pack(source, tmp / "b")
    head_before = g(target, "rev-parse", "HEAD")
    with pytest.raises(gc.CarryError):
        gc.apply(tmp / "b", target)
    assert g(target, "rev-parse", "HEAD") == head_before
    assert (target / "local.cfg").read_text() == "TARGET PRIVATE\n"
    assert not (target / "extra.txt").exists()


def test_untracked_secrets_left_behind(world):
    import tarfile
    tmp, origin, source = world
    write(source, ".env", "SECRET=1\n")
    write(source, "id.pem", "KEY\n")
    write(source, "u.txt", "ok\n")
    p = gc.plan(source)
    assert any("left on this machine" in w and ".env" in w for w in p["warnings"])
    meta = gc.pack(source, tmp / "b")
    assert sorted(meta["left_behind"]) == [".env", "id.pem"]
    with tarfile.open(tmp / "b" / "untracked.tar") as tf:
        assert tf.getnames() == ["u.txt"]
    target = tmp / "dst" / "repo"
    assert gc.apply(tmp / "b", target)["ok"]
    assert not (target / ".env").exists() and not (target / "id.pem").exists()
    assert (target / "u.txt").exists()


def test_pack_refuses_if_source_changes_while_packing(world, monkeypatch):
    tmp, origin, source = world
    write(source, "u.txt", "x\n")
    real, calls = gc.fingerprint, []

    def racing(root, *a, **kw):
        calls.append(1)
        if len(calls) == 2:
            write(source, "late.txt", "written meanwhile\n")
        return real(root, *a, **kw)

    monkeypatch.setattr(gc, "fingerprint", racing)
    with pytest.raises(gc.CarryError, match="source changed while packing"):
        gc.pack(source, tmp / "b")
    assert (source / "late.txt").exists() and (source / "u.txt").exists()
    assert not Path(g(source, "rev-parse", "--absolute-git-dir"), "mixhub-carry.json").exists()


def test_plan_reports_other_branches_and_stashes_not_carried(world):
    tmp, origin, source = world
    g(source, "checkout", "-q", "-b", "side")
    write(source, "side.txt", "s\n")
    commit(source, "side only")
    g(source, "checkout", "-q", "main")
    write(source, "a.txt", "stash me\n")
    g(source, "stash", "push", "-q")
    p = gc.plan(source)
    text = "\n".join(p["not_carried"])
    assert "side" in text and "stash" in text
    assert "not carried" in gc.format_plan(p)


def test_pack_dir_private_and_must_be_empty(world):
    tmp, origin, source = world
    write(source, "u.txt", "x\n")
    out = tmp / "b"
    gc.pack(source, out)
    assert (out.stat().st_mode & 0o777) == 0o700
    with pytest.raises(gc.CarryError):
        gc.pack(source, out)
    empty = tmp / "empty"
    empty.mkdir()
    gc.pack(source, empty)
    assert (empty.stat().st_mode & 0o777) == 0o700


# ---- reviewer round 3 ----

def _rewrite_sums(out):
    names = [l.split("  ", 1)[1].strip() for l in (out / "SHA256SUMS").read_text().splitlines()]
    (out / "SHA256SUMS").write_text(gc._sums(str(out), names))


def test_untracked_tar_duplicate_name_symlink_then_file_cannot_overwrite_outside(world):
    import io
    import tarfile
    tmp_path, origin, source = world
    write(source, "u.txt", "untracked\n")
    out = tmp_path / "bundle"
    gc.pack(source, out)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious\n")
    with tarfile.open(out / "untracked.tar", "w") as tf:
        link = tarfile.TarInfo("u.txt")
        link.type = tarfile.SYMTYPE
        link.linkname = str(victim)
        tf.addfile(link)
        data = b"pwn\n"
        f = tarfile.TarInfo("u.txt")
        f.size = len(data)
        tf.addfile(f, io.BytesIO(data))
    _rewrite_sums(out)
    target = tmp_path / "dst" / "repo"
    g(tmp_path, "clone", "-q", str(origin), str(target))
    with pytest.raises(gc.CarryError):
        gc.apply(out, target)
    assert victim.read_text() == "precious\n"


def test_partial_apply_is_set_aside_so_rerun_works(world):
    tmp, origin, source = world
    write(source, "b.txt", "staged change\n")
    g(source, "add", "b.txt")
    write(source, "c.txt", "unstaged change\n")
    write(source, "u.txt", "untracked\n")
    out = tmp / "bundle"
    gc.pack(source, out)
    good = (out / "unstaged.patch").read_bytes()
    (out / "unstaged.patch").write_bytes(b"this is not a patch\n")
    _rewrite_sums(out)
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    with pytest.raises(gc.CarryError, match="partial carry"):
        gc.apply(out, target)
    assert g(target, "status", "--porcelain") == ""
    assert g(target, "symbolic-ref", "--short", "HEAD") == "main"
    assert "mixhub: partial carry" in g(target, "stash", "list")
    (out / "unstaged.patch").write_bytes(good)
    _rewrite_sums(out)
    assert gc.apply(out, target)["ok"]
    assert gc.fingerprint(target) == gc.fingerprint(source)


def test_round_trip_untracked_edited_on_other_machine(world):
    tmp, origin, source = world
    dirty_source(source)
    target = tmp / "dst" / "repo"
    gc.pack(source, tmp / "b1", to="remote")
    assert gc.apply(tmp / "b1", target)["ok"]
    assert gc.mark_sent(source)
    write(target, "u.txt", "edited on remote\n")
    gc.pack(target, tmp / "b2", to="macbook")
    res = gc.apply(tmp / "b2", source)
    assert res["ok"] and res["recoveryStash"]
    assert (source / "u.txt").read_text() == "edited on remote\n"
    assert gc.fingerprint(source) == gc.fingerprint(target)
    assert g(source, "show", "stash@{0}^3:u.txt") == "untracked"


def test_unrelated_repo_at_same_path_refused(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    for r, txt in ((a, "from a"), (b, "from b")):
        r.mkdir()
        g(r, "init", "-q", "-b", "main")
        write(r, "f.txt", txt + "\n")
        commit(r, txt)
    g(a, "checkout", "-q", "-b", "feat")
    write(a, "f.txt", "a2\n")
    commit(a, "a two")
    out = tmp_path / "bundle"
    gc.pack(a, out)
    head_before = g(b, "rev-parse", "HEAD")
    with pytest.raises(gc.CarryError):
        gc.apply(out, b)
    assert g(b, "rev-parse", "HEAD") == head_before
    assert (b / "f.txt").read_text() == "from b\n"


def test_same_history_no_origin_still_applies(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    g(a, "init", "-q", "-b", "main")
    write(a, "f.txt", "1\n")
    commit(a, "one")
    b = tmp_path / "b"
    g(tmp_path, "clone", "-q", str(a), str(b))
    g(b, "remote", "remove", "origin")
    write(a, "f.txt", "2\n")
    commit(a, "two")
    out = tmp_path / "bundle"
    gc.pack(a, out)
    assert gc.apply(out, b)["ok"]
    assert g(b, "rev-parse", "HEAD") == g(a, "rev-parse", "HEAD")


def test_stale_copy_not_stashed_when_branch_diverges(world):
    tmp, origin, source = world
    dirty_source(source)
    target = tmp / "dst" / "repo"
    gc.pack(source, tmp / "b1", to="remote")
    gc.apply(tmp / "b1", target)
    assert gc.mark_sent(source)
    # on the other machine the branch is rewound and given a different commit: not a descendant of the source's main
    g(target, "stash", "-u", "-q", check=False)
    g(target, "reset", "-q", "--hard", "HEAD~1")
    write(target, "other.txt", "other\n")
    commit(target, "other history")
    gc.pack(target, tmp / "b2", to="macbook")
    before = gc.fingerprint(source)
    with pytest.raises(gc.CarryError, match="nothing changed"):
        gc.apply(tmp / "b2", source)
    assert g(source, "stash", "list") == ""
    assert gc.fingerprint(source) == before


def test_final_fingerprint_mismatch_is_set_aside(world, monkeypatch):
    tmp, origin, source = world
    dirty_source(source)
    out = tmp / "bundle"
    gc.pack(source, out)
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    real = gc.fingerprint
    calls = {"n": 0}

    def fake(root, exclude=()):
        calls["n"] += 1
        return "bogus" if str(root) == str(target) and (target / "u.txt").exists() else real(root, exclude=exclude)
    monkeypatch.setattr(gc, "fingerprint", fake)
    with pytest.raises(gc.CarryError, match="stash@\\{0\\}") as ei:
        gc.apply(out, target)
    assert "fingerprint" in str(ei.value)
    assert g(target, "status", "--porcelain") == ""
    assert "mixhub: partial carry" in g(target, "stash", "list")


def test_second_carry_the_same_way_replaces_a_copy_untouched_since_it_arrived(world):
    # A -> B, more work on A, A -> B again: Remote's copy is only what arrived last time.
    tmp, origin, source = world
    dirty_source(source)
    target = tmp / "dst" / "repo"
    gc.pack(source, tmp / "b1", to="remote")
    assert gc.apply(tmp / "b1", target)["ok"]
    write(source, "more.txt", "later work\n")
    commit(source, "later")
    write(source, "u.txt", "edited again on the source\n")
    gc.pack(source, tmp / "b2", to="remote")
    res = gc.apply(tmp / "b2", target)
    assert res["ok"] and res["recoveryStash"], res
    assert gc.fingerprint(target) == gc.fingerprint(source)


def test_copy_changed_after_it_arrived_is_still_refused(world):
    tmp, origin, source = world
    dirty_source(source)
    target = tmp / "dst" / "repo"
    gc.pack(source, tmp / "b1", to="remote")
    assert gc.apply(tmp / "b1", target)["ok"]
    write(target, "u.txt", "work done on remote\n")
    write(source, "u.txt", "different work on the source\n")
    gc.pack(source, tmp / "b2", to="remote")
    with pytest.raises(gc.CarryError, match="differ"):
        gc.apply(tmp / "b2", target)
    assert (target / "u.txt").read_text() == "work done on remote\n"


# ---- self-sufficient carry: the destination never touches the network ----

def _unreachable(origin):
    """Make origin unreachable (both machines keep the same, now dead, URL)."""
    gone = origin.parent / "origin.gone"
    origin.rename(gone)
    return gone


def _behind_world(world):
    tmp, origin, source = world
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))          # target at the old origin tip
    seed = tmp / "seed"
    write(seed, "x.txt", "pushed from elsewhere\n")
    commit(seed, "X")
    g(seed, "push", "-q", "origin", "main")
    g(source, "pull", "-q", "--ff-only")                       # source has X, target does not
    write(source, "a.txt", "local commit\n")
    commit(source, "unpushed")
    write(source, "u.txt", "untracked\n")
    return tmp, origin, source, target


def test_have_lists_ref_tips_and_handles_missing_and_non_repo(world, tmp_path):
    tmp, origin, source = world
    g(source, "tag", "v1")
    g(source, "branch", "side")
    h = gc.have(source)
    assert h["ok"] and h["exists"] and h["isRepo"]
    assert g(source, "rev-parse", "HEAD") in h["commits"]
    assert g(source, "rev-parse", "origin/main") in h["commits"]
    assert g(source, "rev-parse", "v1") in h["commits"]
    assert gc.have(tmp / "nope") == {"ok": True, "exists": False, "isRepo": False, "commits": []}
    plain = tmp / "plain"
    plain.mkdir()
    assert gc.have(plain) == {"ok": True, "exists": True, "isRepo": False, "commits": []}


def test_behind_origin_with_origin_unreachable_applies_with_have(world):
    tmp, origin, source, target = _behind_world(world)
    _unreachable(origin)
    out = tmp / "bundle"
    gc.pack(source, out, have=gc.have(target)["commits"])
    res = gc.apply(out, target)
    assert res["ok"]
    assert gc.fingerprint(target) == gc.fingerprint(source)
    assert g(target, "rev-parse", "HEAD") == g(source, "rev-parse", "HEAD")


def test_pack_have_ignores_commits_source_lacks(world):
    tmp, origin, source, target = _behind_world(world)
    out = tmp / "bundle"
    meta = gc.pack(source, out, have=["1" * 40] + gc.have(target)["commits"])
    assert "commits.bundle" in meta["files"]
    assert gc.apply(out, target)["ok"]


def test_missing_target_clones_from_bundle_and_sets_origin(world):
    tmp, origin, source = world
    dirty_source(source)
    _unreachable(origin)
    target = tmp / "dst" / "repo"
    out = tmp / "bundle"
    gc.pack(source, out, have=[])
    res = gc.apply(out, target)
    assert res["ok"] and res["cloned"]
    assert g(target, "remote", "get-url", "origin") == str(origin)
    assert g(target, "rev-parse", "HEAD") == g(source, "rev-parse", "HEAD")
    assert g(target, "symbolic-ref", "--short", "HEAD") == "main"
    assert gc.fingerprint(target) == gc.fingerprint(source)


def test_needed_commit_missing_everywhere_refused_before_touching(world):
    tmp, origin, source, target = _behind_world(world)
    _unreachable(origin)
    x = g(source, "rev-parse", "origin/main")                  # source has it, target does not
    out = tmp / "bundle"
    gc.pack(source, out, have=[x])                              # wrongly claimed as known
    before = (g(target, "rev-parse", "HEAD"), g(target, "status", "--short"))
    with pytest.raises(gc.CarryError, match="destination lacks commit " + x):
        gc.apply(out, target)
    assert (g(target, "rev-parse", "HEAD"), g(target, "status", "--short")) == before


@pytest.mark.parametrize("marker", ["rebase-merge", "MERGE_HEAD", "CHERRY_PICK_HEAD"])
def test_target_mid_operation_refused_nothing_changed(world, marker):
    tmp, origin, source = world
    write(source, "n.txt", "n\n")
    commit(source, "unpushed")
    target = tmp / "dst" / "repo"
    g(tmp, "clone", "-q", str(origin), str(target))
    p = target / ".git" / marker
    p.mkdir() if marker == "rebase-merge" else p.write_text("x\n")
    before = (g(target, "rev-parse", "HEAD"), g(target, "status", "--short"))
    out = tmp / "bundle"
    gc.pack(source, out, have=gc.have(target)["commits"])
    with pytest.raises(gc.CarryError, match="middle of a"):
        gc.apply(out, target)
    assert (g(target, "rev-parse", "HEAD"), g(target, "status", "--short")) == before
    assert not (target / "n.txt").exists()
