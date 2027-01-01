"""Carry a git repo's exact working state to another machine without committing or pushing.

source: `plan` (read-only) and `pack` (writes a bundle directory).
target: `have` (read-only: which commits it already has), `apply` (verifies, clones/fast-forwards, applies
patches, extracts untracked files). With `pack --have` the bundle carries every commit the target lacks, so `apply`
never uses the network (the target has no git credentials over ssh).
Never used on the target: reset --hard, clean, commit, push, checkout -- <paths>, force flags; stash only to set
aside a copy proven stale (unchanged since this machine handed it off, see `pack`/`apply`).
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import time
from typing import Callable, Optional

FORMAT = 1
FILES = ("commits.bundle", "staged.patch", "unstaged.patch", "untracked.tar")
SECRET_PATTERNS = (".env", ".env.*", "*.pem", "*.key", "credentials*")
BIG_UNTRACKED = 200 * 1024 * 1024
RO_ENV = {"GIT_OPTIONAL_LOCKS": "0"}
CARRY_RECORD = "mixhub-carry.json"


class CarryError(RuntimeError):
    """A refusal or failure; the message says what, and (after changes began) what state the target is in."""


def _git(root, *args, input=None, env=None, check=True, text=True):
    e = dict(os.environ)
    e.update(RO_ENV)
    e.update(env or {})
    r = subprocess.run(["git", *args], cwd=str(root), input=input, capture_output=True, text=text, env=e)
    if check and r.returncode:
        err = r.stderr if text else r.stderr.decode("utf-8", "replace")
        raise CarryError("git %s failed: %s" % (" ".join(args[:2]), err.strip()))
    return r


def _out(root, *args, **kw) -> str:
    return _git(root, *args, **kw).stdout.strip()


def _sha256_file(path) -> Optional[str]:
    try:
        if os.path.islink(path):
            return hashlib.sha256(b"link:" + os.readlink(path).encode()).hexdigest()
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def normalize_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    u = url.strip()
    m = re.match(r"^(?:[\w.-]+@)?([\w.-]+):(?!//)(.+)$", u)
    if m and not u.startswith("/"):
        host, path = m.group(1), m.group(2)
    else:
        m = re.match(r"^\w+://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+)$", u)
        if m:
            host, path = m.group(1), m.group(2)
        else:
            host, path = "", u
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return (host + "/" + path.lstrip("/")).lower() if host else path


def _toplevel(path) -> str:
    return _out(path, "rev-parse", "--show-toplevel")


def _status(root):
    """Parse `status --porcelain=v1 -z -uall` -> list of (X, Y, path, orig)."""
    raw = _git(root, "status", "--porcelain=v1", "-z", "-uall").stdout
    parts = raw.split("\0")
    items, i = [], 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        x, y, p = e[0], e[1], e[3:]
        orig = None
        if x in "RC" or y in "RC":
            orig = parts[i] if i < len(parts) else None
            i += 1
        items.append((x, y, p, orig))
    return items


def _is_secret(path) -> bool:
    return any(fnmatch.fnmatch(os.path.basename(path), pat) for pat in SECRET_PATTERNS)


def _index_blobs(root) -> dict:
    out = _git(root, "ls-files", "-s", "-z").stdout
    d = {}
    for rec in out.split("\0"):
        if rec:
            meta, _, path = rec.partition("\t")
            d[path] = meta.split()[1]
    return d


def fingerprint(root, exclude=()) -> dict:
    root = _toplevel(root)
    br = _out(root, "symbolic-ref", "-q", "--short", "HEAD", check=False) or None
    head = _out(root, "rev-parse", "HEAD", check=False) or None
    blobs = _index_blobs(root)
    entries = []
    skip = set(exclude or ())
    for x, y, p, orig in _status(root):
        if p in skip:
            continue
        wt = _sha256_file(os.path.join(root, p))
        if x == "?":
            entries.append([p, "untracked", "??", wt])
            continue
        if x not in " !":
            st = x + (":" + orig if orig else "")
            entries.append([p, "staged", st, None if x == "D" else "git:" + blobs.get(p, "")])
        if y not in " !":
            entries.append([p, "unstaged", y, None if y == "D" else wt])
    entries.sort(key=lambda e: (e[0], e[1]))
    return {"branch": br, "head": head, "entries": entries}


def _midop(root) -> Optional[str]:
    for name, label in (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"), ("rebase-apply", "rebase"),
                        ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"), ("BISECT_LOG", "bisect")):
        p = _out(root, "rev-parse", "--git-path", name)
        p = p if os.path.isabs(p) else os.path.join(root, p)
        if os.path.exists(p):
            return label
    return None


def plan(path) -> dict:
    root = _toplevel(path)
    st = _status(root)
    origin = _out(root, "remote", "get-url", "origin", check=False) or None
    br = _out(root, "symbolic-ref", "-q", "--short", "HEAD", check=False) or None
    head = _out(root, "rev-parse", "HEAD", check=False) or None
    up = _out(root, "rev-parse", "-q", "--verify", "@{u}", check=False) or None
    unpushed = int(_out(root, "rev-list", "--count", "HEAD", "--not", "--remotes", check=False) or 0)
    staged = [{"path": p, "status": x + (":" + o if o else "")} for x, y, p, o in st if x not in " ?!"]
    unstaged = [{"path": p, "status": y} for x, y, p, o in st if y not in " ?!"]
    untracked, nested, left_behind = [], [], []
    for x, y, p, o in st:
        if x == "?":
            full = os.path.join(root, p)
            if p.endswith("/") or os.path.isdir(full) and not os.path.islink(full):
                nested.append(p)
                continue
            try:
                size = os.lstat(full).st_size
            except OSError:
                size = 0
            if _is_secret(p):
                left_behind.append(p)
                continue
            untracked.append({"path": p, "size": size})
    warnings = ["left on this machine (secret-looking, not carried): " + p for p in left_behind]
    ignored = _git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z").stdout
    for p in filter(None, ignored.split("\0")):
        if p.endswith("/"):
            continue
        if _is_secret(p):
            warnings.append("ignored secret/config file not carried: " + p)
    if os.path.exists(os.path.join(root, ".gitmodules")) or any(
            r.startswith("160000") for r in _out(root, "ls-files", "-s").splitlines()):
        warnings.append("submodules present: their working state is not carried")
    ga = os.path.join(root, ".gitattributes")
    if os.path.exists(ga) and "filter=lfs" in open(ga, errors="replace").read():
        warnings.append("git-lfs in use: LFS objects are not carried")
    total = sum(u["size"] for u in untracked)
    if total > BIG_UNTRACKED:
        warnings.append("untracked files total %d MB (> 200 MB)" % (total // (1 << 20)))
    for p in nested:
        warnings.append("untracked directory/nested repo not carried: " + p)
    not_carried = []
    for b in _out(root, "for-each-ref", "--format=%(refname:short)", "refs/heads", check=False).splitlines():
        if b == br:
            continue
        n = _out(root, "rev-list", "--count", "refs/heads/" + b, "--not", "--remotes", "HEAD", check=False) or "0"
        if n != "0":
            not_carried.append("branch %s: %s commit(s) not on any remote" % (b, n))
    nst = len(_out(root, "stash", "list", check=False).splitlines())
    if nst:
        not_carried.append("%d stash entr%s" % (nst, "y" if nst == 1 else "ies"))
    return {"format": FORMAT, "root": root, "origin_url": origin, "branch": br, "head": head, "upstream": up,
            "unpushed_commits": unpushed, "staged": staged, "unstaged": unstaged, "untracked": untracked,
            "midop": _midop(root), "warnings": warnings, "left_behind": left_behind, "not_carried": not_carried,
            "fingerprint": fingerprint(root, exclude=left_behind)}


def _sums(dirpath, names):
    return "".join("%s  %s\n" % (_sha256_file(os.path.join(dirpath, n)), n) for n in names)


def have(path) -> dict:
    """Read-only, target side: the tip SHAs of every ref the repo at `path` has (HEAD, branches, remotes, tags)."""
    path = str(path)
    if not os.path.exists(path):
        return {"ok": True, "exists": False, "isRepo": False, "commits": []}
    try:
        top = _toplevel(path) if os.path.isdir(path) else None
    except (CarryError, OSError):
        top = None
    if not top or os.path.realpath(top) != os.path.realpath(path):
        return {"ok": True, "exists": True, "isRepo": False, "commits": []}
    shas = set(_out(top, "for-each-ref", "--format=%(objectname) %(*objectname)", "refs/heads", "refs/remotes",
                    "refs/tags", check=False).split())
    shas.add(_out(top, "rev-parse", "-q", "--verify", "HEAD", check=False))
    return {"ok": True, "exists": True, "isRepo": True, "commits": sorted(s for s in shas if s)}


def pack(path, out_dir, to: Optional[str] = None, have: Optional[list] = None) -> dict:
    """`have` (target's commits, from `have()`): bundle HEAD minus those the source also has; [] = full history.
    None keeps the old behaviour (only commits not on any remote)."""
    root = _toplevel(path)
    op = _midop(root)
    if op:
        raise CarryError("repo is in the middle of a %s; finish or abort it first" % op)
    p = plan(root)
    if not p["head"]:
        raise CarryError("repo has no commits yet")
    out_dir = str(out_dir)
    if os.path.exists(out_dir) and (not os.path.isdir(out_dir) or os.listdir(out_dir)):
        raise CarryError("bundle directory exists and is not empty: " + out_dir)
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    os.chmod(out_dir, 0o700)
    names = []
    known = None
    if have is not None:
        known = sorted({h for h in have if re.fullmatch(r"[0-9a-fA-F]{4,64}", h or "") and _has_commit(root, h)})
        refs = ["HEAD"] + (["refs/heads/" + p["branch"]] if p["branch"] else [])
        if _out(root, "rev-list", "--count", "HEAD", "--not", *known) != "0":
            _git(root, "bundle", "create", os.path.join(out_dir, "commits.bundle"), *refs, "--not", *known)
            names.append("commits.bundle")
    elif _out(root, "rev-list", "--count", "HEAD", "--not", "--remotes") != "0":
        _git(root, "bundle", "create", os.path.join(out_dir, "commits.bundle"), "HEAD", "--not", "--remotes")
        names.append("commits.bundle")
    for fname, args in (("staged.patch", ["diff", "--cached", "--binary"]), ("unstaged.patch", ["diff", "--binary"])):
        data = _git(root, *args, text=False).stdout
        if data:
            with open(os.path.join(out_dir, fname), "wb") as f:
                f.write(data)
            names.append(fname)
    if p["untracked"]:
        with tarfile.open(os.path.join(out_dir, "untracked.tar"), "w") as tf:
            for u in p["untracked"]:
                tf.add(os.path.join(root, u["path"]), arcname=u["path"], recursive=False)
        names.append("untracked.tar")
    if fingerprint(root, exclude=p["left_behind"]) != p["fingerprint"]:
        raise CarryError("source changed while packing; something is still writing")
    meta = dict(p)
    meta["files"] = names
    if known is not None:
        meta["haveMode"] = True          # the bundle carries everything the target lacks: apply never fetches
        meta["bundleFull"] = not known   # full history: a missing target can be cloned from the bundle alone
    meta["roots"] = _out(root, "rev-list", "--max-parents=0", "HEAD").split()
    meta["from"] = socket.gethostname()
    with open(os.path.join(out_dir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)
    with open(os.path.join(out_dir, "SHA256SUMS"), "w") as f:
        f.write(_sums(out_dir, ["meta.json"] + names))
    # Not "sent" yet: until the other machine has it (`mark_sent`), this may be the only copy
    _write_record(root, "sending", {"fingerprint": p["fingerprint"], "left_behind": p["left_behind"], "to": to,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    return meta


def mark_sent(path) -> bool:
    """The other machine applied the last `pack`: from now on an unchanged copy here counts as stale."""
    root = _toplevel(path)
    rec = _read_record(root, "sending")
    if rec:
        _write_record(root, "sent", rec)
    return bool(rec)


def _carry_record(root) -> str:
    return os.path.join(_out(root, "rev-parse", "--absolute-git-dir"), CARRY_RECORD)


def _write_record(root, key, rec):
    """The carry record keeps the copy this repo is `sending`, the last one it `sent`, the last one it `received`."""
    path = _carry_record(root)
    try:
        with open(path) as f:
            data = json.load(f)
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    data[key] = rec
    if key == "sent":
        data.pop("sending", None)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _read_record(root, key) -> Optional[dict]:
    try:
        with open(_carry_record(root)) as f:
            rec = json.load(f).get(key)
        return rec if isinstance(rec, dict) and rec.get("fingerprint") else None
    except (OSError, ValueError, AttributeError, CarryError):
        return None


def _read_sent(root) -> Optional[dict]:
    return _read_record(root, "sent")


def _check_adds(root, meta, skip):
    """Refuse (before touching anything) if a path the patches will create already exists on the target."""
    tracked = set(filter(None, _git(root, "ls-files", "-z").stdout.split("\0")))
    for e in list(meta.get("staged", [])) + list(meta.get("unstaged", [])):
        if e["status"][:1] in "ACR" and e["path"] not in skip and e["path"] not in tracked \
                and os.path.lexists(os.path.join(root, e["path"])):
            raise CarryError("a patch adds %s but it already exists on the target (maybe an ignored local file); "
                             "nothing was touched" % e["path"])


def _verify(bundle_dir) -> dict:
    sums = os.path.join(bundle_dir, "SHA256SUMS")
    if not os.path.exists(sums):
        raise CarryError("bundle has no SHA256SUMS")
    listed = set()
    for line in open(sums):
        h, _, name = line.rstrip("\n").partition("  ")
        if not name or "/" in name or _sha256_file(os.path.join(bundle_dir, name)) != h:
            raise CarryError("checksum mismatch or missing file: %s (bundle damaged or tampered)" % name)
        listed.add(name)
    for n in os.listdir(bundle_dir):
        if n in FILES and n not in listed:
            raise CarryError("unlisted file in bundle: " + n)
    if "meta.json" not in listed:
        raise CarryError("bundle has no meta.json")
    meta = json.load(open(os.path.join(bundle_dir, "meta.json")))
    if meta.get("format") != FORMAT:
        raise CarryError("unsupported bundle format %r" % meta.get("format"))
    return meta


def _default_clone(url, dest):
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    r = subprocess.run(["git", "clone", "-q", url, dest], capture_output=True, text=True)
    if r.returncode:
        raise CarryError("clone failed: " + r.stderr.strip())


def _has_commit(root, sha) -> bool:
    return _git(root, "cat-file", "-e", sha + "^{commit}", check=False).returncode == 0


def _inside(root, path) -> bool:
    """True if `path` resolves (following any existing symlinks) to `root` or below it."""
    r = os.path.realpath(root)
    p = os.path.realpath(path)
    return p == r or p.startswith(r + os.sep)


def _check_tar_paths(tar_path, root):
    """Path-safety check only (no content comparison): refuse unsafe or duplicate member names."""
    links, seen = set(), set()
    with tarfile.open(tar_path) as tf:
        for m in tf.getmembers():
            n = m.name
            if os.path.isabs(n) or ".." in n.split("/") or not (m.isfile() or m.issym()):
                raise CarryError("unsafe path in untracked.tar: " + n)
            if n in seen:
                raise CarryError("duplicate member in untracked.tar: " + n)
            seen.add(n)
            parts = n.split("/")
            if any("/".join(parts[:i]) in links for i in range(1, len(parts))):
                raise CarryError("unsafe path in untracked.tar (goes through a symlink): " + n)
            if m.issym():
                links.add(n)
            dest = os.path.join(root, n)
            if not _inside(root, os.path.dirname(dest)):
                raise CarryError("unsafe path in untracked.tar (leaves the repo): " + n)


def _check_tar(tar_path, root):
    """Return members still to extract; refuse conflicting existing files (call after any stale copy is stashed)."""
    _check_tar_paths(tar_path, root)
    members = []
    with tarfile.open(tar_path) as tf:
        for m in tf.getmembers():
            n = m.name
            dest = os.path.join(root, n)
            if os.path.lexists(dest):
                if m.isfile():
                    h = hashlib.sha256(tf.extractfile(m).read()).hexdigest()
                else:
                    h = hashlib.sha256(b"link:" + m.linkname.encode()).hexdigest()
                if _sha256_file(dest) != h:
                    raise CarryError("untracked file already exists on target with different content: " + n)
                continue
            members.append(m)
    return members


def _state(root) -> str:
    try:
        return "branch=%s head=%s\n%s" % (_out(root, "symbolic-ref", "-q", "--short", "HEAD", check=False) or "(detached)",
                                          _out(root, "rev-parse", "HEAD", check=False),
                                          _out(root, "status", "--short", check=False))
    except Exception:  # noqa: BLE001
        return "(state unavailable)"


def _write_untracked(root, m, tf):
    """Create one untracked file/link exclusively, never following a symlink in the leaf or any parent."""
    parts = m.name.split("/")
    flags_dir = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    fd = os.open(root, flags_dir)
    try:
        for comp in parts[:-1]:
            try:
                os.mkdir(comp, dir_fd=fd)
            except FileExistsError:
                pass
            nfd = os.open(comp, flags_dir, dir_fd=fd)  # ELOOP/ENOTDIR if it is a link or a file
            os.close(fd)
            fd = nfd
        name = parts[-1]
        if m.issym():
            os.symlink(m.linkname, name, dir_fd=fd)
        else:
            ffd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            with os.fdopen(ffd, "wb") as f:
                shutil.copyfileobj(tf.extractfile(m), f)
                os.fchmod(f.fileno(), m.mode & 0o777)
    finally:
        os.close(fd)


def _set_aside_partial(root, host, orig_branch, orig_head, left) -> str:
    """After a failure that began changing the target: stash the half-applied state, go back to where it was."""
    try:
        spec = ["--", "."] + [":(exclude,literal)" + p for p in left] if left else []
        ref = None
        if [s for s in _status(root) if s[2] not in set(left)]:
            _git(root, "stash", "push", "--include-untracked", "-m",
                 "mixhub: partial carry from %s at %s" % (host, time.strftime("%Y-%m-%dT%H:%M:%S%z")), *spec)
            ref = "stash@{0}"
        if [s for s in _status(root) if s[2] not in set(left)]:
            raise CarryError("working tree not clean after stashing")
        if orig_branch:
            _git(root, "checkout", "-q", orig_branch)
        elif orig_head:
            _git(root, "checkout", "-q", "--detach", orig_head)
        return ("partial carry set aside as %s (%s) and the target is back on %s; re-run to retry"
                % (ref, _out(root, "rev-parse", ref), orig_branch or orig_head)) if ref else \
               "nothing was left to set aside; the target is back on %s; re-run to retry" % (orig_branch or orig_head)
    except Exception as exc2:  # noqa: BLE001
        return "could not set the partial state aside (%s)\ntarget state now:\n%s" % (exc2, _state(root))


def _stale_note(stale) -> str:
    if not stale or not stale.get("ref"):
        return ""
    return "\nthe stale copy of this machine was set aside earlier as %s (%s)" % (stale["ref"], stale.get("commit"))


def apply(bundle_dir, target_root, clone_url=None, clone_fn: Optional[Callable] = None) -> dict:
    bundle_dir, target_root = str(bundle_dir), str(target_root)
    meta = _verify(bundle_dir)
    src_fp = meta["fingerprint"]
    files = set(meta.get("files", []))
    head, branch = meta["head"], meta["branch"]
    bpath = os.path.join(bundle_dir, "commits.bundle")
    cloned = False
    left = meta.get("left_behind") or []
    stale = None
    if "untracked.tar" in files:
        _check_tar_paths(os.path.join(bundle_dir, "untracked.tar"), target_root)  # unsafe paths: refuse before cloning anything
    if not os.path.exists(target_root):
        url = clone_url or meta.get("origin_url")
        if not clone_url and meta.get("bundleFull") and "commits.bundle" in files:
            (clone_fn or _default_clone)(bpath, target_root)  # no network: the bundle has the full history
            _git(target_root, "remote", "remove", "origin", check=False)
            if meta.get("origin_url"):
                _git(target_root, "remote", "add", "origin", meta["origin_url"])
        elif meta.get("haveMode") and not clone_url:
            raise CarryError("target missing and the bundle does not carry the full history; re-run so the bundle "
                             "includes it (nothing was touched)")
        elif url:
            (clone_fn or _default_clone)(url, target_root)
        elif "commits.bundle" in files:
            (clone_fn or _default_clone)(bpath, target_root)
            _git(target_root, "remote", "remove", "origin", check=False)  # the bundle file is not a real origin
        else:
            raise CarryError("target missing and the repo has no origin or bundle to clone from")
        cloned = True
    else:
        if _git(target_root, "rev-parse", "--git-dir", check=False).returncode:
            raise CarryError("target exists but is not a git repo: " + target_root)
        if os.path.realpath(_toplevel(target_root)) != os.path.realpath(target_root):
            raise CarryError("target is inside another git repo, not its root: " + target_root)
        op = _midop(target_root)
        if op:
            raise CarryError("target repo is in the middle of a %s; finish or abort it first; nothing was touched" % op)
        want = normalize_url(meta.get("origin_url"))
        have = normalize_url(_out(target_root, "remote", "get-url", "origin", check=False) or None)
        if want and want != have:
            raise CarryError("target origin %r does not match source origin %r" % (have, want))
        if not (want and have) and meta.get("roots"):
            mine = set(_out(target_root, "rev-list", "--max-parents=0", "--all", check=False).split())
            if not mine & set(meta["roots"]):
                raise CarryError("target repo at this path shares no history with the source (different root commit); "
                                 "refusing, nothing was touched")
        dirty = [s for s in _status(target_root) if s[2] not in set(left)]
        if dirty:
            if fingerprint(target_root, exclude=left) == src_fp:
                return {"ok": True, "changed": False, "note": "target already matches"}
            # Safe to set aside (into a stash) only a copy nobody worked on here: unchanged since this machine
            # handed it off, or since it arrived from the other one.
            for key in ("sent", "received"):
                rec = _read_record(target_root, key)
                if rec and fingerprint(target_root, exclude=rec.get("left_behind") or []) == rec["fingerprint"]:
                    stale = dict(rec, how=("sent to %s" % rec.get("to")) if key == "sent"
                                 else "received from %s" % (rec.get("from") or "?"))
                    break
            else:
                raise CarryError("target working tree has uncommitted changes that differ from the source; nothing was touched")
        _check_adds(target_root, meta, {s[2] for s in dirty} if stale else set())
    # ---- fetch commits
    if not _has_commit(target_root, head):
        if "commits.bundle" in files:
            v = _git(target_root, "bundle", "verify", bpath, check=False)
            ok = v.returncode == 0
            if not ok and meta.get("haveMode"):
                miss = re.findall(r"\b[0-9a-f]{40,64}\b", v.stderr + v.stdout)
                raise CarryError("destination lacks commit %s and the bundle doesn't carry it; re-run so the bundle "
                                 "includes it (nothing was touched)" % (miss[0] if miss else "?"))
            if not ok and _out(target_root, "remote", check=False):
                _git(target_root, "fetch", "-q", "origin", check=False)
                ok = _git(target_root, "bundle", "verify", bpath, check=False).returncode == 0
            if not ok:
                raise CarryError("target lacks the commits the bundle builds on, even after fetching origin")
            _git(target_root, "fetch", "-q", bpath, "HEAD")
        elif meta.get("haveMode"):
            raise CarryError("destination lacks commit %s and the bundle doesn't carry it; re-run so the bundle "
                             "includes it (nothing was touched)" % head)
        elif _out(target_root, "remote", check=False):
            _git(target_root, "fetch", "-q", "origin", check=False)
        if not _has_commit(target_root, head):
            raise CarryError("commit %s is not available on the target" % head)
    if not cloned and branch is not None and _git(target_root, "rev-parse", "-q", "--verify", "refs/heads/" + branch,
                                                  check=False).returncode == 0 and \
            _git(target_root, "merge-base", "--is-ancestor", "refs/heads/" + branch, head, check=False).returncode:
        raise CarryError("target branch %r has commits the source doesn't; refusing (nothing changed)" % branch)
    if stale:
        stale_left = stale.get("left_behind") or []
        spec = ["--", "."] + [":(exclude,literal)" + p for p in stale_left] if stale_left else []
        _git(target_root, "stash", "push", "--include-untracked", "-m",
             "mixhub: stale copy %s at %s" % (stale.get("how") or "sent to ?", stale.get("at") or "?"), *spec)
        if [s for s in _status(target_root) if s[2] not in set(stale_left)]:
            raise CarryError("could not set the stale copy aside cleanly\ntarget state now:\n" + _state(target_root))
        stale = dict(stale, ref="stash@{0}", commit=_out(target_root, "rev-parse", "stash@{0}"))
    root = target_root
    orig_branch = _out(root, "symbolic-ref", "-q", "--short", "HEAD", check=False) or None
    orig_head = _out(root, "rev-parse", "HEAD", check=False) or None
    tar_members = []
    if "untracked.tar" in files:
        tar_members = _check_tar(os.path.join(bundle_dir, "untracked.tar"), root)
    # ---- checkout (from here on the target changes)
    done = []
    try:
        if branch is None:
            _git(root, "checkout", "-q", "--no-overwrite-ignore", "--detach", head)
        else:
            exists = _git(root, "rev-parse", "-q", "--verify", "refs/heads/" + branch, check=False).returncode == 0
            if exists:
                if _git(root, "merge-base", "--is-ancestor", "refs/heads/" + branch, head, check=False).returncode:
                    raise CarryError("target branch %r has commits the source doesn't; refusing (nothing changed)" % branch)
                _git(root, "checkout", "-q", "--no-overwrite-ignore", branch)
                _git(root, "merge", "-q", "--no-overwrite-ignore", "--ff-only", head)
            else:
                _git(root, "checkout", "-q", "--no-overwrite-ignore", "-b", branch, head)
                if meta.get("upstream") and _git(root, "rev-parse", "-q", "--verify", "refs/remotes/origin/" + branch,
                                                 check=False).returncode == 0:
                    _git(root, "branch", "-q", "--set-upstream-to=origin/" + branch, branch, check=False)
        done.append("checked out " + (branch or head))
        if "staged.patch" in files:
            _git(root, "apply", "--binary", "--index", os.path.join(bundle_dir, "staged.patch"))
            done.append("staged.patch applied")
        if "unstaged.patch" in files:
            _git(root, "apply", "--binary", os.path.join(bundle_dir, "unstaged.patch"))
            done.append("unstaged.patch applied")
        if tar_members:
            with tarfile.open(os.path.join(bundle_dir, "untracked.tar")) as tf:
                for m in tar_members:
                    _write_untracked(root, m, tf)
            done.append("untracked files extracted")
    except (CarryError, OSError) as exc:
        if isinstance(exc, CarryError) and not done and "nothing changed" in str(exc):
            raise
        aside = _set_aside_partial(root, meta.get("from") or "?", orig_branch, orig_head, left)
        raise CarryError("%s\nsteps done: %s\n%s%s" % (exc, "; ".join(done) or "none", aside, _stale_note(stale))) from exc
    got = fingerprint(root, exclude=left)
    if got != src_fp:
        aside = _set_aside_partial(root, meta.get("from") or "?", orig_branch, orig_head, left)
        raise CarryError("target applied but fingerprint differs from the source\n%s%s" % (aside, _stale_note(stale)))
    _write_record(root, "received", {"fingerprint": got, "left_behind": left, "from": meta.get("from") or "?",
                                     "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    res = {"ok": True, "changed": True, "cloned": cloned, "steps": done}
    if stale:
        res["recoveryStash"] = stale["ref"]
        res["recoveryStashCommit"] = stale["commit"]
    return res


def format_plan(p: dict) -> str:
    n_un = sum(u["size"] for u in p["untracked"])
    lines = [
        "repo: %s" % p["root"],
        "origin: %s" % (p["origin_url"] or "(none)"),
        "branch: %s" % (p["branch"] or "(detached)"),
        "HEAD: %s" % (p["head"] or "(no commits)"),
        "unpushed commits: %d" % p["unpushed_commits"],
        "staged: %d" % len(p["staged"]),
        "unstaged: %d" % len(p["unstaged"]),
        "untracked: %d files, %d KB" % (len(p["untracked"]), n_un // 1024),
    ]
    lines += ["not carried: " + n for n in p.get("not_carried", [])]
    if p.get("midop"):
        lines.append("WARNING: mid-%s; pack would refuse" % p["midop"])
    lines += ["WARNING: " + w for w in p["warnings"]]
    return "\n".join(lines)


STREAM_NAMES = frozenset(("meta.json", "SHA256SUMS") + FILES)
STREAM_MAX = 16 * 1024 ** 3
USAGE = ("usage: mixhub carry plan PATH [--json]\n"
         "       mixhub carry have PATH [--json]                      (read-only; run on the destination)\n"
         "       mixhub carry pack PATH [--to NAME] [--have SHA,SHA,...] > bundle.tar   (refuses to write to a terminal;\n"
         "                 --have: destination's commits from `carry have`; empty = destination has no repo)\n"
         "       mixhub carry apply PATH [--json] < bundle.tar\n"
         "       mixhub carry sent PATH              (run on the source once `apply` worked)\n")


def pack_stream(path, out, to: Optional[str] = None, have: Optional[list] = None) -> dict:
    """Pack into a private temp dir, then write one uncompressed tar of the bundle files to `out` (binary)."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix="mixhub-carry-")  # mkdtemp is 0o700
    try:
        bdir = os.path.join(tmp, "bundle")
        meta = pack(path, bdir, to=to, have=have)
        with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tf:
            for n in ["meta.json"] + list(meta["files"]) + ["SHA256SUMS"]:
                full = os.path.join(bdir, n)
                ti = tarfile.TarInfo(n)
                ti.size = os.path.getsize(full)
                ti.mode = 0o600
                ti.mtime = int(os.path.getmtime(full))
                with open(full, "rb") as f:
                    tf.addfile(ti, f)
        out.flush()
        return meta
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _validate_outer(tar_path):
    """Strict check of the outer tar before anything is extracted; returns member names."""
    try:
        with tarfile.open(tar_path, "r:") as tf:
            members = tf.getmembers()
            names, total = [], 0
            for m in members:
                n = m.name
                if n not in STREAM_NAMES:
                    raise CarryError("unexpected member in carry stream: %r" % n)
                if not m.isreg():
                    raise CarryError("carry stream member is not a regular file: %r" % n)
                if n in names:
                    raise CarryError("duplicate member in carry stream: %r" % n)
                total += m.size
                if total > STREAM_MAX:
                    raise CarryError("carry stream is too large")
                names.append(n)
            for need in ("meta.json", "SHA256SUMS"):
                if need not in names:
                    raise CarryError("carry stream is incomplete: no " + need)
            return names
    except tarfile.TarError as exc:
        raise CarryError("carry stream is not a valid tar (truncated?): %s" % exc) from exc


def _extract_outer(tar_path, names, dest):
    try:
        with tarfile.open(tar_path, "r:") as tf:
            for m in tf.getmembers():
                src = tf.extractfile(m)
                target = os.path.join(dest, m.name)
                with open(target, "wb") as f:
                    got = 0
                    for chunk in iter(lambda: src.read(1 << 20), b""):
                        got += len(chunk)
                        f.write(chunk)
                if got != m.size:
                    raise CarryError("carry stream is truncated: " + m.name)
    except (tarfile.TarError, EOFError) as exc:
        raise CarryError("carry stream is truncated or damaged: %s" % exc) from exc


def apply_stream(path, inp, clone_fn=None) -> dict:
    import tempfile
    tmp = tempfile.mkdtemp(prefix="mixhub-carry-")
    try:
        raw = os.path.join(tmp, "stream.tar")
        with open(raw, "wb") as f:
            shutil.copyfileobj(inp, f, 1 << 20)
        names = _validate_outer(raw)
        bdir = os.path.join(tmp, "bundle")
        os.mkdir(bdir, 0o700)
        _extract_outer(raw, names, bdir)
        os.unlink(raw)
        return apply(bdir, path, clone_fn=clone_fn)  # apply() verifies SHA256SUMS
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _main_pack(args) -> int:
    import sys
    to, paths, i, have_arg = None, [], 0, None
    while i < len(args):
        if args[i] == "--to" and i + 1 < len(args):
            to = args[i + 1]
            i += 2
        elif args[i] == "--have" and i + 1 < len(args):
            have_arg = [h for h in args[i + 1].split(",") if h.strip()]
            i += 2
        elif args[i] == "--have":
            have_arg = []
            i += 1
        elif args[i].startswith("--have="):
            have_arg = [h for h in args[i][7:].split(",") if h.strip()]
            i += 1
        elif args[i].startswith("-"):
            sys.stderr.write(USAGE)
            return 2
        else:
            paths.append(args[i])
            i += 1
    if len(paths) != 1:
        sys.stderr.write(USAGE)
        return 2
    out = sys.stdout.buffer
    if out.isatty():
        sys.stderr.write("mixhub carry pack: refusing to write the bundle to a terminal; "
                         "pipe it (| ssh HOST 'mixhub carry apply PATH') or redirect to a file\n")
        return 2
    try:
        meta = pack_stream(paths[0], out, to=to, have=have_arg)
    except (CarryError, OSError) as exc:
        sys.stderr.write("mixhub carry pack: %s\n" % exc)
        return 1
    for w in meta.get("warnings", []) + ["not carried: " + n for n in meta.get("not_carried", [])]:
        sys.stderr.write("warning: %s\n" % w)
    return 0


def _main_apply(args) -> int:
    import sys
    as_json = "--json" in args
    paths = [a for a in args if a != "--json"]
    if len(paths) != 1 or paths[0].startswith("-"):
        sys.stderr.write(USAGE)
        return 2
    path = os.path.abspath(os.path.expanduser(paths[0]))
    try:
        res = apply_stream(path, sys.stdin.buffer)
    except (CarryError, OSError) as exc:
        sys.stderr.write("mixhub carry apply: %s\n" % exc)
        return 1
    if as_json:
        print(json.dumps(res, indent=1))
    else:
        if not res.get("changed"):
            print("%s: %s" % (path, res.get("note") or "nothing to do"))
        else:
            print("applied to %s%s: %s" % (path, " (cloned)" if res.get("cloned") else "", "; ".join(res.get("steps", []))))
        if res.get("recoveryStash"):
            print("older local copy set aside as %s (%s)" % (res["recoveryStash"], res.get("recoveryStashCommit")))
    return 0


def _main_have(args) -> int:
    import sys
    paths = [a for a in args if a != "--json"]
    if len(paths) != 1 or paths[0].startswith("-"):
        sys.stderr.write(USAGE)
        return 2
    try:
        res = have(os.path.abspath(os.path.expanduser(paths[0])))
    except (CarryError, OSError) as exc:
        sys.stderr.write("mixhub carry have: %s\n" % exc)
        return 1
    print(json.dumps(res))
    return 0


def main(argv) -> int:
    import sys
    if argv and argv[0] == "have":
        return _main_have(argv[1:])
    if argv and argv[0] == "pack":
        return _main_pack(argv[1:])
    if argv and argv[0] == "sent" and len(argv) == 2 and not argv[1].startswith("-"):
        try:
            return 0 if mark_sent(os.path.abspath(os.path.expanduser(argv[1]))) else 1
        except (CarryError, OSError) as exc:
            sys.stderr.write("mixhub carry sent: %s\n" % exc)
            return 1
    if argv and argv[0] == "apply":
        return _main_apply(argv[1:])
    if len(argv) < 2 or argv[0] != "plan" or any(a.startswith("-") and a != "--json" for a in argv[1:]):
        sys.stderr.write(USAGE)
        return 2
    paths = [a for a in argv[1:] if a != "--json"]
    if len(paths) != 1:
        sys.stderr.write(USAGE)
        return 2
    try:
        p = plan(paths[0])
    except (CarryError, OSError) as exc:
        sys.stderr.write("mixhub carry: %s\n" % exc)
        return 1
    print(json.dumps(p, indent=1) if "--json" in argv else format_plan(p))
    return 0
