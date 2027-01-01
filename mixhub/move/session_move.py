"""Moving ONE Claude session to the other machine ("接过来"): small composable commands plus one orchestrator.

    mixhub sleep ID [--json]                     stop it through the normal hibernate path (all its checks)
    mixhub session pack ID > s.tar               transcript + its folder, only when asleep here
    mixhub session unpack [--json] < s.tar       strict, all-or-nothing, never overwrites silently
    mixhub session mark-moved ID --to NAME       the source remembers where it went (`moved_to`)
    mixhub session info ID [--json]              what this machine knows about the session (used by `move`)
    mixhub session probe PATH [--json]           does the folder exist / is it a git repo
    mixhub move ID (--to PEER | --from PEER) [--carry PATH]... [--json] [--dry-run | --ask]

Nothing here commits, pushes, or stops an agent MixHub did not start. Claude only.
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # native Windows: MixHub refuses to run there; keep the module importable
    fcntl = None
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from typing import Callable, Optional

FORMAT = 1
TAR_MAX = 8 * 1024 ** 3
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
ONLY_CLAUDE = "only Claude sessions can be moved for now (Codex has its own Handoff)"
USAGE = ("usage: mixhub sleep ID [--json]\n"
         "       mixhub session pack ID > s.tar           (refuses to write to a terminal)\n"
         "       mixhub session unpack [--json] < s.tar\n"
         "       mixhub session mark-moved ID --to NAME [--host HOST] [--move MOVE_ID] [--incoming|--moving]\n"
         "       mixhub session unmark ID [--move MOVE_ID]\n"
         "       mixhub session info ID [--json]\n"
         "       mixhub session probe PATH [--json]\n"
         "       mixhub move ID (--to PEER | --from PEER) [--carry PATH]... [--json] [--dry-run | --ask]\n")


NOT_GIT_NOTE = ("The session's folder %s is not a git repo: changes it made inside other repos are not carried. "
                "Add --carry <repo> for each.")


class MoveError(RuntimeError):
    pass


def _home() -> str:
    return os.path.expanduser("~")


def _projects(home: Optional[str] = None) -> str:
    return os.path.join(home or _home(), ".claude", "projects")


def local_host() -> str:
    """This machine's name as `mixhub ls` reports it (`hostname`), so the other side's peer cache can match it."""
    from mixhub.hub.util import clean_hostname
    return clean_hostname()


def _hub():
    from mixhub.hub.hub import Hub
    return Hub()


# ---------------------------------------------------------------- moved-away marker

def _moved_dir(state: Optional[str] = None) -> str:
    if state is None:
        from mixhub.core.paths import ensure_state_root
        state = str(ensure_state_root())
    return os.path.join(state, "data", "moved")


def _check_id(sid: str) -> str:
    if not isinstance(sid, str) or not ID_RE.match(sid):
        raise MoveError("not a session id: %r" % (sid,))
    return sid


def mark_moved(sid: str, to: str, state: Optional[str] = None, now: Optional[float] = None,
               to_host: Optional[str] = None, move_id: Optional[str] = None, role: str = "source",
               moving: bool = False, carry: Optional[list] = None) -> dict:
    """Lock this machine's copy. `to` is the machine that owns it now, as the mover named it; `toHost` that machine's
    own host name. `role`: "source" (it moved away from here) or "incoming" (a copy arrived and waits for the
    hand-over). `move` is the id of the move that set the lock: only that move may remove it. `moving`: the move out
    of here is still going (state "moving"); no other move may take this copy over until it is finished. `carry`: the
    --carry paths of that move, kept so finishing it later carries the same repos."""
    _check_id(sid)
    d = _moved_dir(state)
    os.makedirs(d, exist_ok=True)
    rec = {"to": str(to), "at": time.time() if now is None else now, "role": role}
    if to_host:
        rec["toHost"] = str(to_host)
    if move_id:
        rec["move"] = str(move_id)
    if moving:
        rec["state"] = "moving"
    if carry:
        rec["carry"] = [str(c) for c in carry]
    path = os.path.join(d, sid + ".json")
    with open(path + ".guard", "a") as guard:  # one check-then-replace at a time per session
        if fcntl is not None:
            fcntl.flock(guard, fcntl.LOCK_EX)
        cur = moved_to(sid, state)
        if moving and cur and cur.get("state") == "moving" and cur.get("move") != rec.get("move"):
            raise MoveError("already being moved by move %s (to %s); finish that one first" % (cur.get("move"), cur.get("to")))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        os.replace(tmp, path)
    return rec


PROGRESS_FRESH_S = 15


class Progress:
    """`data/moved/<id>.progress` while a move runs here, rewritten every second: the sidebar tells a move that is still
    going (and how far it is) from one that was cut off. `watch(f)`: a file being sent, whose offset the ssh shares."""

    def __init__(self, state: Optional[str] = None):
        self.state, self.path, self.file, self.total = state, "", None, 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def watch(self, f) -> None:
        self.total = os.fstat(f.fileno()).st_size if f else 0
        self.file = f

    def write(self) -> None:
        rec = {"at": time.time(), "pid": os.getpid()}
        f = self.file
        try:
            if f is not None and self.total:
                rec["percent"] = min(99, int(os.lseek(f.fileno(), 0, os.SEEK_CUR) * 100 / self.total))
        except (OSError, ValueError):
            pass
        try:
            with open(self.path + ".tmp", "w", encoding="utf-8") as out:
                json.dump(rec, out)
            os.replace(self.path + ".tmp", self.path)
        except OSError:
            pass

    def _run(self) -> None:
        while not self._stop.is_set():
            self.write()
            self._stop.wait(1)

    def start(self, sid: str) -> None:
        self.path = os.path.join(_moved_dir(self.state), sid + ".progress")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.write()
        self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        if not self.path:
            return
        self._stop.set()
        self._thread.join(3)
        try:
            os.remove(self.path)
        except OSError:
            pass


def progress_of(sid: str, state: Optional[str] = None, now: Optional[float] = None) -> Optional[dict]:
    """The running move's `{at, percent?}`, or None when no move is working on this session right now."""
    try:
        with open(os.path.join(_moved_dir(state), sid + ".progress"), encoding="utf-8") as f:
            d = json.load(f)
        return d if (time.time() if now is None else now) - float(d["at"]) < PROGRESS_FRESH_S else None
    except (OSError, ValueError, KeyError, TypeError, MoveError):
        return None


def moved_to(sid: str, state: Optional[str] = None) -> Optional[dict]:
    """The lock record if this machine's copy is locked, else None. Never raises. Only a missing marker means
    unlocked: an unreadable one counts as locked (`{"to": "?", "error": ...}`)."""
    try:
        path = os.path.join(_moved_dir(state), str(sid) + ".json")
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"to": "?", "error": "unreadable lock: %s" % exc}
    except MoveError:
        return None
    if not isinstance(d, dict) or not d.get("to"):
        return {"to": "?", "error": "unreadable lock"}
    return d


def clear_moved(sid: str, state: Optional[str] = None, move_id: Optional[str] = None) -> bool:
    """Unlock. With `move_id`, only a lock set by that move is removed (a later move's lock stays). True when this
    machine's copy is unlocked afterwards."""
    path = os.path.join(_moved_dir(state), str(sid) + ".json")
    if move_id is not None:
        cur = moved_to(sid, state)
        if cur is None:
            return True
        if cur.get("move") != move_id:
            return False
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return not os.path.exists(path)


# ---------------------------------------------------------------- session facts on this machine

def _is_live(s: dict) -> bool:
    return bool(s.get("isLive") or s.get("processes"))


def _ps_lines() -> list:
    try:
        r = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MoveError("cannot read the process list: %s" % exc) from exc
    if r.returncode != 0 or not r.stdout.strip():
        raise MoveError("cannot read the process list")
    return r.stdout.splitlines()


def _agent_processes(sid: str) -> list:
    """PIDs of Claude processes whose command line names this session, from `ps` (not the hub's view, which hides
    headless `claude -p` runs). Raises MoveError if the process list can't be read: unknown counts as running."""
    out = []
    me = {os.getpid(), os.getppid()}
    for line in _ps_lines():
        pid_s, _, cmd = line.strip().partition(" ")
        if sid not in cmd or not _is_claude_program(cmd):
            continue
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        if pid not in me:
            out.append(pid)
    return out


def _blind(s: dict) -> bool:
    """MixHub drops the processes of these sessions (headless or scripted runs, subagents, temp folders): whether
    one is running can't be told, so it is never moved."""
    return bool(s.get("consultant") or s.get("automated") or s.get("parentId") or s.get("isSubagent")
                or s.get("isTemp"))


def _is_claude_program(cmd: str) -> bool:
    """The process IS Claude Code: the native `claude` binary, or node/bun running Claude Code's cli.js. Not a shell
    or MixHub process that merely mentions `claude` in its arguments (window wrapper, `--header claude ID`)."""
    toks = cmd.split()
    if not toks:
        return False
    exe = os.path.basename(toks[0])
    if exe == "claude" or "/claude/versions/" in toks[0]:
        return True
    if exe.startswith("node") or exe in ("bun", "deno"):
        return any("claude-code" in t and t.endswith(".js") for t in toks[1:3])
    return False


def _sha(path: str, limit: Optional[int] = None) -> Optional[str]:
    h, left = hashlib.sha256(), limit
    try:
        with open(path, "rb") as f:
            while left is None or left > 0:
                chunk = f.read(1 << 20 if left is None else min(1 << 20, left))
                if not chunk:
                    break
                h.update(chunk)
                if left is not None:
                    left -= len(chunk)
    except OSError:
        return None
    return None if left else h.hexdigest()


def _find(sid: str, hub_factory: Callable = _hub) -> Optional[dict]:
    """The session `sid` names, None if none. A prefix shared by several sessions raises instead of picking one."""
    hub = hub_factory()
    discover = getattr(hub, "discover", None)
    if callable(discover):
        try:
            ids = sorted({str(x.get("id")) for x in discover().values()})
        except Exception:  # noqa: BLE001
            ids = []
        cands = [i for i in ids if i.startswith(str(sid))]
        if str(sid) not in cands and len(cands) > 1:
            raise MoveError("ambiguous prefix %s, candidates: %s" % (sid, ", ".join(cands[:8])))
    try:
        return hub.resolve_session_id(sid)
    except KeyError:
        return None


def _git_root(path: str) -> Optional[str]:
    if not os.path.isdir(path):
        return None
    r = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return r.stdout.strip() or None if r.returncode == 0 else None


def probe(path: str) -> dict:
    p = os.path.abspath(os.path.expanduser(path))
    root = _git_root(p)
    code = _git_root(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo this MixHub runs from
    return {"ok": True, "path": p, "exists": os.path.exists(p), "isDir": os.path.isdir(p), "gitRoot": root,
            "host": local_host(), "home": _home(), "runsMixhub": bool(root and root == code)}


PROTOCOL = 4  # bump when the move steps or what they exchange change: both machines must run the same


def info(*a, **kw) -> dict:
    r = _info(*a, **kw)
    r["protocol"] = PROTOCOL
    return r


def _info(sid: str, hub_factory: Callable = _hub, state: Optional[str] = None, prefix_bytes: Optional[int] = None) -> dict:
    try:
        s = _find(sid, hub_factory)
    except MoveError as exc:
        return {"ok": False, "error": str(exc), "host": local_host()}
    if not s:
        try:
            running = _agent_processes(sid) if ID_RE.match(str(sid)) else []
        except MoveError as exc:
            return {"ok": False, "error": str(exc), "host": local_host()}
        if running:
            return {"ok": False, "error": "running (pid %s) but MixHub doesn't list this session here"
                    % ", ".join(map(str, running)), "host": local_host()}
        return {"ok": False, "error": "not found: %s" % sid, "host": local_host(), "movedTo": moved_to(str(sid), state)
                if ID_RE.match(str(sid)) else None}
    procs = s.get("processes") or []
    path = s.get("path") or ""
    try:
        size = os.path.getsize(path) if path else None
    except OSError:
        size = None
    try:
        known = {p.get("pid") for p in procs}
        hidden = [pid for pid in _agent_processes(s["id"]) if pid not in known]
    except MoveError as exc:
        return {"ok": False, "error": str(exc), "host": local_host()}
    res = {"ok": True, "id": s["id"], "tool": s.get("tool"), "cwd": s.get("cwd"), "path": path, "bytes": size,
           "title": s.get("title"), "live": bool(procs or hidden),
           "external": bool(hidden or (procs and any(not p.get("resident") for p in procs))),
           "hiddenPids": hidden, "host": local_host(), "movedTo": moved_to(s["id"], state), "blind": _blind(s),
           "sha256": _sha(path) if path else None}
    if prefix_bytes is not None and path:
        res["prefixSha256"] = _sha(path, int(prefix_bytes))
    return res


# ---------------------------------------------------------------- sleep

def sleep(sid: str, hub_factory: Callable = _hub) -> dict:
    """Stop through exactly the existing hibernate path. ok when it is (now) not running."""
    hub = hub_factory()
    try:
        s = _find(sid, lambda: hub)
    except MoveError as exc:
        return {"ok": False, "reason": "ambiguous", "error": str(exc)}
    if not s:
        return {"ok": False, "reason": "not_found", "error": "not found: %s" % sid}
    procs = s.get("processes") or []
    try:
        hidden = [pid for pid in _agent_processes(s["id"]) if pid not in {p.get("pid") for p in procs}]
    except MoveError as exc:
        return {"ok": False, "reason": "proc_table_unreadable", "error": str(exc), "id": s["id"]}
    if hidden:
        return {"ok": False, "reason": "external", "id": s["id"],
                "error": "running outside MixHub (pid %s); quit it there first" % ", ".join(map(str, hidden))}
    if not procs:
        # Nothing to stop. Don't call the hub: with no process its close path kills the window by name, unconfirmed.
        return {"ok": True, "id": s["id"], "state": "already_stopped"}
    was_live = True
    pid = next((p.get("pid") for p in procs if p.get("resident")), None) or procs[0].get("pid")
    try:
        res = hub.action(s["tool"], s["id"], "hibernate", {"pid": pid})
    except ValueError as exc:
        return {"ok": False, "reason": "external", "error": str(exc), "id": s["id"]}
    if not res.get("ok") and res.get("reason") == "pid_gone":
        was_live = False  # it exited by itself meanwhile; the process list below decides
    elif not res.get("ok"):
        return {"ok": False, "reason": res.get("reason") or "refused",
                "error": res.get("error") or res.get("reason") or "refused", "id": s["id"]}
    try:
        left = _agent_processes(s["id"])
    except MoveError as exc:
        return {"ok": False, "reason": "proc_table_unreadable", "error": str(exc), "id": s["id"]}
    if left:
        return {"ok": False, "reason": "still_running", "id": s["id"],
                "error": "still running after the stop (pid %s)" % ", ".join(map(str, left))}
    return {"ok": True, "id": s["id"], "state": "stopped" if was_live else "already_stopped"}


# ---------------------------------------------------------------- pack

def _members(projects: str, pdir: str, sid: str) -> list:
    """(arcname, full path) for the transcript and everything under its folder, sorted."""
    out = [("%s/%s.jsonl" % (pdir, sid), os.path.join(projects, pdir, sid + ".jsonl"))]
    root = os.path.join(projects, pdir, sid)
    if os.path.isdir(root) and not os.path.islink(root):
        for dp, dns, fns in os.walk(root):
            dns.sort()
            for fn in sorted(fns):
                full = os.path.join(dp, fn)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue  # never follow or ship links
                out.append((os.path.relpath(full, projects).replace(os.sep, "/"), full))
    return out


def pack(sid: str, out, hub_factory: Callable = _hub, home: Optional[str] = None, move_id: Optional[str] = None) -> dict:
    s = _find(sid, hub_factory)
    if not s:
        raise MoveError("not found: %s" % sid)
    if s.get("tool") != "claude":
        raise MoveError(ONLY_CLAUDE)
    if s.get("processes"):
        raise MoveError("session is running on this machine; put it to sleep first (mixhub sleep %s)" % s["id"])
    users = _agent_processes(s["id"])
    if users:
        raise MoveError("session is still in use by pid %s; stop it first" % ", ".join(map(str, users)))
    sid = _check_id(s["id"])
    projects = _projects(home)
    path = s.get("path") or ""
    pdir = os.path.basename(os.path.dirname(path)) if path else ""
    if not pdir or not os.path.isfile(os.path.join(projects, pdir, sid + ".jsonl")):
        raise MoveError("transcript not found under %s" % projects)
    cwd = s.get("cwd") or os.path.expanduser("~")
    members = _members(projects, pdir, sid)
    meta = {"format": FORMAT, "id": sid, "tool": "claude", "cwd": cwd, "projectDir": pdir, "host": local_host(),
            "at": time.time(), "files": len(members)}
    if move_id:
        meta["move"] = str(move_id)
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tf:
        data = json.dumps(meta).encode()
        ti = tarfile.TarInfo("meta.json")
        ti.size, ti.mode, ti.mtime = len(data), 0o600, int(time.time())
        tf.addfile(ti, io.BytesIO(data))
        for arc, full in members:
            st = os.stat(full)
            ti = tarfile.TarInfo(arc)
            ti.size, ti.mode, ti.mtime = st.st_size, 0o600, int(st.st_mtime)
            with open(full, "rb") as f:  # a file that shrinks mid-read would corrupt the tar: addfile raises
                tf.addfile(ti, f)
    out.flush()
    return meta


# ---------------------------------------------------------------- unpack

def _safe_name(n: str) -> bool:
    if not n or n.startswith("/") or "\\" in n or "\0" in n:
        return False
    return all(p not in ("", ".", "..") for p in n.split("/"))


def _validate(tar_path: str):
    """Header-only checks, before a byte is extracted. Returns (meta, [member names])."""
    try:
        with tarfile.open(tar_path, "r:") as tf:
            members = tf.getmembers()
            meta, names, total = None, [], 0
            for m in members:
                if not m.isreg():
                    raise MoveError("refused: %r is not a regular file (links and directories are not accepted)" % m.name)
                if not _safe_name(m.name):
                    raise MoveError("refused: unsafe member name %r" % m.name)
                if m.name in names:
                    raise MoveError("refused: duplicate member %r" % m.name)
                total += m.size
                if total > TAR_MAX:
                    raise MoveError("refused: stream is too large")
                names.append(m.name)
                if m.name == "meta.json":
                    f = tf.extractfile(m)
                    if m.size > 1 << 20:
                        raise MoveError("refused: meta.json too large")
                    try:
                        meta = json.loads(f.read().decode("utf-8"))
                    except ValueError as exc:
                        raise MoveError("refused: meta.json is not valid JSON") from exc
    except (tarfile.TarError, EOFError) as exc:
        raise MoveError("not a valid session stream (truncated?): %s" % exc) from exc
    if not isinstance(meta, dict):
        raise MoveError("refused: stream has no meta.json")
    sid, pdir, cwd = meta.get("id"), meta.get("projectDir"), meta.get("cwd")
    if meta.get("tool") != "claude":
        raise MoveError(ONLY_CLAUDE)
    _check_id(sid)
    if not isinstance(pdir, str) or "/" in pdir or not _safe_name(pdir):
        raise MoveError("refused: bad projectDir in meta.json")
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise MoveError("refused: bad cwd in meta.json")
    main = "%s/%s.jsonl" % (pdir, sid)
    for n in names:
        if n == "meta.json":
            continue
        if n != main and not n.startswith("%s/%s/" % (pdir, sid)):
            raise MoveError("refused: member %r is not part of session %s" % (n, sid))
    if main not in names:
        raise MoveError("refused: stream has no transcript %s" % main)
    files = [n for n in names if n != "meta.json"]
    if isinstance(meta.get("files"), int) and meta["files"] != len(files):
        raise MoveError("refused: stream is incomplete (%d of %d files)" % (len(files), meta["files"]))
    return meta, files


def _same(a: str, b: str) -> bool:
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    return _digest(a) == _digest(b)


def _digest(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def _is_prefix(short: str, long: str) -> bool:
    n = os.path.getsize(short)
    if n > os.path.getsize(long):
        return False
    with open(short, "rb") as a, open(long, "rb") as b:
        left = n
        while left:
            x = a.read(min(1 << 20, left))
            if not x or b.read(len(x)) != x:
                return False
            left -= len(x)
    return True


def unpack(inp, hub_factory: Callable = _hub, home: Optional[str] = None, state: Optional[str] = None) -> dict:
    projects = _projects(home)
    tmp = tempfile.mkdtemp(prefix="mixhub-session-")
    stage = None
    try:
        raw = os.path.join(tmp, "stream.tar")
        with open(raw, "wb") as f:
            shutil.copyfileobj(inp, f, 1 << 20)
        meta, names = _validate(raw)
        sid, pdir, cwd = meta["id"], meta["projectDir"], meta["cwd"]
        if not os.path.isdir(cwd):
            raise MoveError("the session's folder %s does not exist on this machine; create it (or carry the repo "
                            "there) first" % cwd)
        live = _find(sid, hub_factory)
        if (live and live.get("processes")) or _agent_processes(sid):
            raise MoveError("session %s is running on this machine; nothing was written" % sid)
        # extract to staging (not into the real tree), checking sizes
        stage = os.path.join(tmp, "stage")
        os.mkdir(stage, 0o700)
        try:
            with tarfile.open(raw, "r:") as tf:
                for m in tf.getmembers():
                    if m.name == "meta.json":
                        continue
                    target = os.path.join(stage, m.name)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    src = tf.extractfile(m)
                    got = 0
                    with open(target, "wb") as f:
                        for chunk in iter(lambda: src.read(1 << 20), b""):
                            got += len(chunk)
                            f.write(chunk)
                    if got != m.size:
                        raise MoveError("stream is truncated: " + m.name)
        except (tarfile.TarError, EOFError) as exc:
            raise MoveError("stream is truncated or damaged: %s" % exc) from exc
        # decide everything before writing anything
        os.makedirs(projects, exist_ok=True)
        real_projects = os.path.realpath(projects)
        plan = []  # (name, action)
        for n in names:
            dest = os.path.join(projects, n)
            inside = os.path.realpath(os.path.dirname(dest))
            if inside != real_projects and not inside.startswith(real_projects + os.sep):
                raise MoveError("refused: %s resolves outside %s" % (n, projects))
            staged = os.path.join(stage, n)
            parent = os.path.dirname(dest)
            while len(parent) > len(projects):  # a file or link where a folder must go would fail mid-write
                if os.path.islink(parent) or (os.path.lexists(parent) and not os.path.isdir(parent)):
                    raise MoveError("diverged: %s exists here and is not a folder; nothing was written" % parent)
                parent = os.path.dirname(parent)
            if os.path.islink(dest) or (os.path.lexists(dest) and not os.path.isfile(dest)):
                raise MoveError("diverged: %s exists here and is not a plain file; nothing was written" % dest)
            if not os.path.exists(dest):
                plan.append((n, "new", None))
            elif _same(staged, dest):
                plan.append((n, "same", None))
            elif n.endswith(".jsonl") and _is_prefix(dest, staged):
                plan.append((n, "replace", _digest(dest)))
            elif not n.endswith(".jsonl"):
                # side files (title, tool output) aren't histories: the incoming one wins, the old one is kept
                plan.append((n, "replace", _digest(dest)))
            else:
                raise MoveError("diverged: %s differs from the incoming copy and is not a shorter earlier part of it "
                                "(the session was continued on both machines); nothing was written" % dest)
        # The copy belongs to the sender until `move` hands it over (`session unmark` here): lock it before writing.
        cur = moved_to(sid, state)
        if cur and cur.get("state") == "moving" and cur.get("move") != meta.get("move"):
            raise MoveError("this machine is moving it to %s right now (move %s); finish or undo that move first; "
                            "nothing was written" % (cur.get("to"), cur.get("move")))
        sender = str(meta.get("host") or "the other machine")
        mark_moved(sid, sender, state, to_host=meta.get("host"), move_id=meta.get("move"), role="incoming")
        written, skipped = [], []
        backups = None
        for n, act, *checked in plan:
            if act == "same":
                skipped.append(n)
                continue
            dest = os.path.join(projects, n)
            if act == "replace":
                if _digest(dest) != checked[0]:
                    raise MoveError("%s changed while it was being copied (is the session running here?); "
                                    "stopped, earlier files of this copy may be written" % dest)
                # keep what is replaced, outside the projects folder (Claude Code doesn't list it there)
                backups = backups or os.path.join(_moved_dir(state), "..", "move-backups", sid,
                                                  time.strftime("%Y%m%d-%H%M%S"))
                keep = os.path.join(backups, n)
                os.makedirs(os.path.dirname(keep), exist_ok=True)
                shutil.copy2(dest, keep)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            fd, part = tempfile.mkstemp(prefix="." + os.path.basename(dest) + ".", suffix=".mixhub-part",
                                        dir=os.path.dirname(dest))
            try:
                with os.fdopen(fd, "wb") as f, open(os.path.join(stage, n), "rb") as src:
                    shutil.copyfileobj(src, f)
                os.replace(part, dest)
            except BaseException:
                try:
                    os.unlink(part)
                except OSError:
                    pass
                raise
            written.append(n)
        res = {"ok": True, "id": sid, "cwd": cwd, "written": written, "skipped": skipped,
               "state": "unchanged" if not written else "unpacked"}
        if backups:
            res["backups"] = os.path.normpath(backups)
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- orchestrator

class Result:
    def __init__(self, rc: int, out: str = "", err: str = ""):
        self.rc, self.out, self.err = rc, out, err


def local_runner(args: list, stdin=None, stdout=None) -> Result:
    """Run `mixhub ARGS` on this machine. stdout: a binary file object to stream into, else captured text."""
    exe = shutil.which("mixhub")
    argv = [exe, *args] if exe else [sys.executable, "-m", "mixhub", *args]
    r = subprocess.run(argv, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                       stdout=stdout if stdout is not None else subprocess.PIPE, stderr=subprocess.PIPE)
    return Result(r.returncode, "" if stdout is not None else r.stdout.decode(errors="replace"),
                  r.stderr.decode(errors="replace"))


def ssh_runner(peer: dict) -> Callable:
    from mixhub.move import peers as P

    def run(args: list, stdin=None, stdout=None) -> Result:
        argv = P.ssh_argv(peer, P.remote(shlex.join(["mixhub", *args])))
        r = subprocess.run(argv, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                           stdout=stdout if stdout is not None else subprocess.PIPE, stderr=subprocess.PIPE)
        return Result(r.returncode, "" if stdout is not None else r.stdout.decode(errors="replace"),
                      r.stderr.decode(errors="replace"))
    return run


def _json_of(res: Result):
    try:
        return json.loads(res.out)
    except ValueError:
        pass
    # `carry plan --json` is indented; fall back to the last top-level object
    i = (res.out or "").find("{")
    if i >= 0:
        try:
            return json.loads(res.out[i:])
        except ValueError:
            return None
    return None


def _why(res: Result, data) -> str:
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])
    lines = [l for l in (res.err or "").strip().splitlines() if l.strip()]
    return lines[-1] if lines else "exit %d" % res.rc


def _changes(plan: dict) -> int:
    return (plan.get("unpushed_commits") or 0) + len(plan.get("staged") or []) + len(plan.get("unstaged") or []) \
        + len(plan.get("untracked") or [])


def move(sid: str, src: dict, dst: dict, dry_run: bool = False, dst_name_for_marker: Optional[str] = None,
         carry: Optional[list] = None, wake: bool = True, progress: Optional["Progress"] = None) -> dict:
    """src/dst: {"name", "run"}; run(args, stdin=None, stdout=None) -> Result runs `mixhub ARGS` on that machine.
    carry: extra paths inside other git repos to carry along with the session (the cwd's repo is always carried).
    wake=False leaves a session that wasn't running asleep on the destination too, instead of opening it there.
    Returns {ok, steps:[{step, ok, ...}], state, error?}. Stops at the first failure, saying what state things are in."""
    S, D = src["name"], dst["name"]
    steps: list = []
    out = {"ok": False, "id": sid, "from": S, "to": D, "dryRun": dry_run, "steps": steps}

    def fail(step, why, state):
        steps.append({"step": step, "ok": False, "error": why})
        out.update(error="%s: %s" % (step, why), state=state)
        return out

    def call(m, args, **kw):
        res = m["run"](args, **kw)
        return res, _json_of(res)

    def same_on_both(root, splan) -> bool:
        """The repo MixHub runs from on D is never carried into; it may be left alone when it already matches."""
        res, dplan = call(dst, ["carry", "plan", root, "--json"])
        if res.rc != 0 or not isinstance(dplan, dict) or not (splan or {}).get("head"):
            return False
        clean = lambda p: not (p.get("staged") or p.get("unstaged") or p.get("untracked") or p.get("midop"))
        return (splan["head"], splan.get("branch")) == (dplan.get("head"), dplan.get("branch")) \
            and clean(splan) and clean(dplan)

    # a. pre-flight -----------------------------------------------------------
    res, inf = call(src, ["session", "info", sid, "--json"])
    if res.rc != 0 or not isinstance(inf, dict) or not inf.get("ok"):
        return fail("preflight", "cannot read the session on %s: %s" % (S, _why(res, inf)), "nothing changed")
    full, cwd = inf["id"], inf.get("cwd") or os.path.expanduser("~")
    out["id"] = full
    if inf.get("tool") != "claude":
        return fail("preflight", ONLY_CLAUDE, "nothing changed")
    if inf.get("external"):
        return fail("preflight", "it is running in a normal terminal on %s, outside MixHub; quit it there first" % S,
                    "nothing changed")
    if inf.get("blind"):
        return fail("preflight", "this is a headless, scripted or temporary session on %s: MixHub can't tell whether it "
                    "is running, so it doesn't move it" % S, "nothing changed")
    res, dinf = call(dst, ["session", "info", full, "--json", "--prefix-bytes", str(inf.get("bytes") or 0)])
    if res.rc not in (0, 1) or not isinstance(dinf, dict):
        return fail("preflight", "cannot reach %s: %s" % (D, _why(res, dinf)), "nothing changed")
    if inf.get("protocol") != PROTOCOL or dinf.get("protocol") != PROTOCOL:
        return fail("preflight", "MixHub differs between the machines (move protocol %s on %s, %s on %s, %s here); "
                    "update it on both first" % (inf.get("protocol"), S, dinf.get("protocol"), D, PROTOCOL),
                    "nothing changed")
    if not dinf.get("ok") and not str(dinf.get("error", "")).startswith("not found"):
        return fail("preflight", "cannot check the session on %s: %s" % (D, _why(res, dinf)), "nothing changed")
    d_live = bool(dinf.get("ok") and dinf.get("live"))
    skip_copy = False
    if dinf.get("ok") and dinf.get("blind"):
        return fail("preflight", "on %s this is a headless, scripted or temporary session: MixHub can't tell whether "
                    "it is running there, so it doesn't move it" % D, "nothing changed")
    if dinf.get("ok") and dinf.get("external"):
        return fail("preflight", "it is running on %s outside MixHub (a normal terminal or a background run); quit it "
                    "there first" % D, "nothing changed")
    if d_live:
        if inf.get("live"):
            return fail("preflight", "it is running on both %s and %s; stop one of them first" % (S, D), "nothing changed")
        if not inf.get("sha256") or dinf.get("prefixSha256") != inf.get("sha256"):
            return fail("preflight", "it is already running on %s with a different history than on %s; nothing was "
                        "changed" % (D, S), "nothing changed")
        skip_copy = True  # already running over there and continuing this history: just finish the hand-over
    elif dinf.get("ok") and dinf.get("sha256") and inf.get("sha256"):
        # D has a copy: it must be an earlier part of S's history, checked before anything (the repo first) changes.
        sb, db = int(inf.get("bytes") or 0), int(dinf.get("bytes") or 0)
        if dinf.get("prefixSha256") == inf["sha256"] and db > sb:
            if dinf.get("movedTo"):  # locked there, yet written to after it moved away: someone must look
                return fail("preflight", "the copy on %s is longer than the one on %s although it is locked there "
                            "(something wrote to it after it moved away); check both copies before moving it"
                            % (D, S), "nothing changed")
            return fail("preflight", "%s has a newer copy of this session (it was continued there); open it there"
                        % D, "nothing changed")
        if dinf.get("prefixSha256") != inf["sha256"]:
            res, sx = call(src, ["session", "info", full, "--json", "--prefix-bytes", str(db)])
            if res.rc != 0 or not isinstance(sx, dict) or sx.get("prefixSha256") != dinf["sha256"]:
                return fail("preflight", "the session was continued on both %s and %s (their histories differ); "
                            "nothing was changed" % (S, D), "nothing changed")
    res, sp = call(src, ["session", "probe", cwd, "--json"])
    if res.rc != 0 or not isinstance(sp, dict):
        return fail("preflight", "cannot inspect %s on %s: %s" % (cwd, S, _why(res, sp)), "nothing changed")
    # carry works on the whole repo: a session opened in ~/smc/tools carries ~/smc
    repo = sp.get("gitRoot") or None
    git = bool(repo)
    cplan = None
    if git:
        res, cplan = call(src, ["carry", "plan", repo, "--json"])
        if res.rc != 0 or not isinstance(cplan, dict):
            return fail("preflight", "carry plan failed on %s: %s" % (S, _why(res, cplan)), "nothing changed")
        if cplan.get("midop"):
            return fail("preflight", "the repo is in the middle of a %s on %s; finish or abort it first" % (cplan["midop"], S),
                        "nothing changed")
    # finishing an interrupted move (e.g. the sidebar's "Finish move") has no --carry flags: reuse the ones it started with
    lk = inf.get("movedTo") or {}
    if lk.get("state") == "moving" and lk.get("role") != "incoming" and isinstance(lk.get("carry"), list):
        carry = list(carry or []) + [c for c in lk["carry"] if c not in (carry or []) and isinstance(c, str)]
    # extra repos named with --carry: each resolves to its git root on the source, goes through the same checks
    extras, seen = [], {repo} if repo else set()
    for xpath in carry or []:
        res, xp = call(src, ["session", "probe", xpath, "--json"])
        if res.rc != 0 or not isinstance(xp, dict):
            return fail("preflight", "cannot inspect %s on %s: %s" % (xpath, S, _why(res, xp)), "nothing changed")
        root = xp.get("gitRoot") or None
        if not root:
            return fail("preflight", "--carry %s is not inside a git repo on %s" % (xpath, S), "nothing changed")
        if root in seen:
            continue
        seen.add(root)
        res, xplan = call(src, ["carry", "plan", root, "--json"])
        if res.rc != 0 or not isinstance(xplan, dict):
            return fail("preflight", "carry plan failed for %s on %s: %s" % (root, S, _why(res, xplan)), "nothing changed")
        if xplan.get("midop"):
            return fail("preflight", "the repo %s is in the middle of a %s on %s; finish or abort it first"
                        % (root, xplan["midop"], S), "nothing changed")
        res, xd = call(dst, ["session", "probe", root, "--json"])
        if res.rc != 0 or not isinstance(xd, dict):
            return fail("preflight", "cannot reach %s: %s" % (D, _why(res, xd)), "nothing changed")
        if xd.get("runsMixhub"):
            if same_on_both(root, xplan):
                continue  # the same commit, unchanged on both sides: nothing to carry
            return fail("preflight", "%s is the repo MixHub itself runs from on %s; carrying into it would replace the "
                        "running code" % (root, D), "nothing changed")
        has = bool(xd.get("isDir"))
        if not has and not (xplan.get("origin_url") or xplan.get("head")):
            return fail("preflight", "the repo %s does not exist on %s and cannot be cloned there" % (root, D),
                        "nothing changed")
        extras.append({"repo": root, "plan": xplan, "cloneOnDestination": not has})
    res, dp = call(dst, ["session", "probe", cwd, "--json"])
    if res.rc != 0 or not isinstance(dp, dict):
        return fail("preflight", "cannot reach %s: %s" % (D, _why(res, dp)), "nothing changed")
    # paths are used as-is on both machines: a folder under this home has no matching place under another home
    s_home, d_home = sp.get("home"), dp.get("home")
    if s_home and d_home and s_home != d_home:
        under = lambda p: p == s_home or p.startswith(s_home.rstrip("/") + "/")
        if any(under(p) for p in [cwd, repo, *[x["repo"] for x in extras]] if p):
            return fail("preflight", "the home folders differ (%s on %s, %s on %s), so its folders have no matching path "
                        "there" % (s_home, S, d_home, D), "nothing changed")
    d_has_dir = bool(dp.get("isDir"))
    dr = dp
    if git and repo != cwd:
        res, dr = call(dst, ["session", "probe", repo, "--json"])
        if res.rc != 0 or not isinstance(dr, dict):
            return fail("preflight", "cannot reach %s: %s" % (D, _why(res, dr)), "nothing changed")
    same = False
    if git and dr.get("runsMixhub"):
        if not same_on_both(repo, cplan):
            return fail("preflight", "%s is the repo MixHub itself runs from on %s; carrying into it would replace the "
                        "running code" % (repo, D), "nothing changed")
        same = True  # the same commit, unchanged on both sides: nothing to carry
    d_has_repo = bool(dr.get("isDir"))
    if not d_has_dir and not (git and (cplan.get("origin_url") or cplan.get("head"))):
        return fail("preflight", "the folder %s does not exist on %s and is not a git repo that can be cloned there" % (cwd, D),
                    "nothing changed")
    do_carry = git and not skip_copy and not same
    asleep = not wake and not inf.get("live") and not skip_copy
    pre = {"step": "preflight", "ok": True, "tool": "claude", "cwd": cwd, "title": inf.get("title"), "repo": repo, "willStop": bool(inf.get("live")),
           "carry": do_carry, "cloneOnDestination": git and not d_has_repo, "alreadyLiveOnDestination": d_live,
           "opensOn": D, "staysAsleep": asleep, "warnings": (cplan or {}).get("warnings", []) + ["not carried: " + n for n in (cplan or {}).get("not_carried", [])]}
    if cplan:
        pre.update(unpushed=cplan.get("unpushed_commits"), staged=len(cplan.get("staged") or []),
                   unstaged=len(cplan.get("unstaged") or []), untracked=len(cplan.get("untracked") or []))
    if extras:
        pre["extraRepos"] = []
        for x in extras:
            xp_ = x["plan"]
            pre["extraRepos"].append({
                "repo": x["repo"], "carry": not skip_copy, "cloneOnDestination": x["cloneOnDestination"],
                "unpushed": xp_.get("unpushed_commits"), "staged": len(xp_.get("staged") or []),
                "unstaged": len(xp_.get("unstaged") or []), "untracked": len(xp_.get("untracked") or []),
                "warnings": xp_.get("warnings", []) + ["not carried: " + n for n in xp_.get("not_carried", [])]})
    pre["cwdNotGit"] = not git
    pre["carryGiven"] = bool(carry)
    steps.append(pre)
    if dry_run:
        out.update(ok=True, state="dry run: nothing was changed")
        return out

    # Hand-over rule: at any moment at most one machine has the session unlocked, and only that one may run it.
    # The source locks first; the destination's copy stays locked from unpack until the hand-over; the source is
    # unlocked again only when the destination answers that it isn't running it.
    d_host = str(dp.get("host") or "") if isinstance(dp, dict) else ""
    lock = inf.get("movedTo")
    if lock:
        same_dest = lock.get("to") in (D, dst_name_for_marker) or (d_host and lock.get("toHost") == d_host)
        if lock.get("role") == "incoming":
            return fail("preflight", "a move of this session into %s has not finished (its copy here is still "
                        "locked); finish or undo that move first" % S, "nothing changed")
        if lock.get("error") or not same_dest:
            return fail("preflight", "on %s this session is locked as moved to %s; move it from there"
                        % (S, lock.get("to")), "nothing changed")
        if lock.get("state") != "moving":
            # Already moved there earlier and finished: nothing to copy or unlock, just open it on D.
            res, op = call(dst, ["open", full, "--detached", "--json"])
            if res.rc != 0 or not isinstance(op, dict) or not op.get("ok"):
                return fail("open", "it was already moved to %s, but opening it there failed: %s" % (D, _why(res, op)),
                            "nothing changed by this move; if it is being moved right now, check where it is with "
                            "`mixhub session info %s` on both machines" % full)
            steps.append({"step": "open", "ok": True, "state": op.get("state"), "window": op.get("window")})
            out.update(ok=True, state="running on %s" % D)
            return out
    dlock = dinf.get("movedTo") if isinstance(dinf, dict) else None
    if dlock and dlock.get("state") == "moving":
        return fail("preflight", "%s is moving this session to %s right now (move %s); wait for it or finish it first"
                    % (D, dlock.get("to"), dlock.get("move")), "nothing changed")

    # What each repo's copy on D already has: the bundle then carries every commit D lacks, so D never fetches
    # (over ssh it has no credentials for private repos).
    todo = ([repo] if do_carry else []) + ([x["repo"] for x in extras] if not skip_copy else [])
    have = {}
    for r in todo:
        res, hv = call(dst, ["carry", "have", r, "--json"])
        if res.rc != 0 or not isinstance(hv, dict) or not hv.get("ok"):
            return fail("preflight", "cannot check the repo %s on %s: %s" % (r, D, _why(res, hv)), "nothing changed")
        if hv.get("exists") and not hv.get("isRepo"):
            return fail("preflight", "on %s, %s exists but is not the root of a git repo; move or rename it there first"
                        % (D, r), "nothing changed")
        have[r] = [c for c in (hv.get("commits") or []) if isinstance(c, str)] if hv.get("isRepo") else []

    def unlock_source(state, handed=False):
        """`handed`: D was told to unlock its copy, though its answer may be lost."""
        r, di = call(dst, ["session", "info", full, "--json"])
        answered = r.rc in (0, 1) and isinstance(di, dict)
        idle = answered and ((di.get("ok") and not di.get("live") and di.get("movedTo"))
                             or (not di.get("ok") and str(di.get("error", "")).startswith("not found")))
        if handed and answered and not di.get("live") and not di.get("movedTo"):
            return ("%s; %s has it unlocked already, so it stays locked on %s. Re-run the move to finish it, or to keep it "
                    "on %s: on %s run `mixhub session mark-moved %s --to %s --incoming` (lock it there) and only then "
                    "`mixhub session unmark %s` on %s" % (state, D, S, S, D, full, S, full, S))
        if not idle:
            return ("%s; it stays locked on %s because %s did not confirm it isn't running it there: check %s, then "
                    "run `mixhub session unmark %s` on %s" % (state, S, D, D, full, S))
        ur, _ = call(src, ["session", "unmark", full, "--move", mid])
        if ur.rc != 0:
            return "%s; could not unlock it on %s: run `mixhub session unmark %s` there" % (state, S, full)
        return "%s; unlocked on %s again, nothing moved" % (state, S)

    other = progress_of(full) if progress else None
    if other and other.get("pid") != os.getpid():  # it holds the lock: a second try would undo it when it fails
        return fail("preflight", "another move of this session is running right now; wait for it", "nothing changed")

    # b. lock S -------------------------------------------------------------------------
    # only this move may remove the locks it sets; finishing an interrupted move keeps its id
    mid = lk.get("move") if lk.get("state") == "moving" and lk.get("role") != "incoming" and lk.get("move") else uuid.uuid4().hex[:12]
    out["move"] = mid
    mark = ["session", "mark-moved", full, "--to", dst_name_for_marker or D, "--move", mid, "--moving"] + \
        (["--host", d_host] if d_host else []) + \
        [a for x in carry or [] for a in ("--carry", x)]
    res, mk = call(src, mark)
    if res.rc != 0:
        return fail("lock", "could not lock it on %s: %s" % (S, _why(res, mk)), "nothing changed")
    steps.append({"step": "lock", "ok": True})
    if progress:
        progress.start(full)

    # c. stop on S ----------------------------------------------------------------------
    res, sl = call(src, ["sleep", full, "--json"])
    if res.rc != 0 or not isinstance(sl, dict) or not sl.get("ok"):
        return fail("sleep", "%s: not stopped (%s)" % (S, _why(res, sl)), unlock_source("not stopped on %s" % S))
    steps.append({"step": "sleep", "ok": True, "state": sl.get("state")})
    stopped = "stopped on %s" % S

    # d. repo state (the cwd's repo, then each --carry repo) ----------------------------
    carried_repos: list = []
    for r in todo:
        which = "" if len(todo) == 1 else " " + r
        prior = "" if not carried_repos else ", already carried to %s: %s" % (D, ", ".join(carried_repos))
        with tempfile.TemporaryFile() as bundle:
            res = src["run"](["carry", "pack", r, "--to", D, "--have", ",".join(have[r])], stdout=bundle)
            if res.rc != 0:
                return fail("carry", "pack%s on %s failed: %s" % (which, S, _why(res, None)),
                            unlock_source(stopped + prior + ", nothing copied" + (" for" + which if which else "")))
            bundle.seek(0)
            res, ap = call(dst, ["carry", "apply", r, "--json"], stdin=bundle)
        if res.rc != 0:
            return fail("carry", "apply%s on %s failed: %s" % (which, D, _why(res, ap)),
                        unlock_source(stopped + prior + ", repo%s not carried (the repo on %s is as carry left it)" % (which, D)))
        call(src, ["carry", "sent", r])  # best effort: without it a later move back refuses instead of setting aside
        carried_repos.append(r)
        steps.append({"step": "carry", "ok": True, "repo": r, "changed": (ap or {}).get("changed"), "note": (ap or {}).get("note"),
                      "setAside": (ap or {}).get("recoveryStashCommit")})
    if not todo:
        steps.append({"step": "carry", "ok": True, "skipped": True})
    carried = "repo state is on %s" % D if todo else "nothing to carry"

    # e. transcript (arrives locked on D) ----------------------------------------------
    if skip_copy:
        steps.append({"step": "transcript", "ok": True, "skipped": True, "note": "already running on %s" % D})
    else:
        with tempfile.TemporaryFile() as tar:
            res = src["run"](["session", "pack", full, "--move", mid], stdout=tar)
            if res.rc != 0:
                return fail("transcript", "pack on %s failed: %s" % (S, _why(res, None)),
                            unlock_source("%s; %s; transcript not copied" % (stopped, carried)))
            tar.seek(0)
            if progress:
                progress.watch(tar)
            res, up = call(dst, ["session", "unpack", "--json"], stdin=tar)
            if progress:
                progress.watch(None)
        if res.rc != 0 or not isinstance(up, dict) or not up.get("ok"):
            return fail("transcript", "unpack on %s refused: %s" % (D, _why(res, up)),
                        unlock_source("%s; %s; transcript not copied" % (stopped, carried)))
        steps.append({"step": "transcript", "ok": True, "state": up.get("state"), "written": len(up.get("written") or [])})

    # f. hand over: unlock D --------------------------------------------------------------
    res, um = call(dst, ["session", "unmark", full, "--move", mid])
    if res.rc != 0:
        return fail("handover", "could not unlock it on %s: %s" % (D, _why(res, um)),
                    unlock_source("%s; copied to %s but not handed over" % (stopped, D), handed=True))
    steps.append({"step": "handover", "ok": True})

    # g. open on D ---------------------------------------------------------------------------
    res, op = (Result(0), {"ok": True, "state": "asleep"}) if asleep else call(dst, ["open", full, "--detached", "--json"])
    if res.rc != 0 or not isinstance(op, dict) or not op.get("ok"):
        if not (isinstance(op, dict) and op.get("ok") is False):
            # No answer (ssh dropped, timeout): D may be running it. Keep S locked rather than risk two copies.
            return fail("open", "no answer from %s while opening it: %s" % (D, _why(res, op)),
                        "%s; copied to %s and unlocked there, which may or may not be running it; it stays locked on %s "
                        "so it can't run twice. Re-run the move to finish it, or to keep it on %s: on %s run "
                        "`mixhub session mark-moved %s --to %s --incoming` (lock it there) and only then "
                        "`mixhub session unmark %s` on %s" % (stopped, D, S, S, D, full, S, full, S))
        # D answered that it did not start: lock D's copy again, then give it back to S.
        back = ["session", "mark-moved", full, "--to", str(inf.get("host") or S), "--move", mid, "--incoming"] + \
            (["--host", str(inf["host"])] if inf.get("host") else [])
        rr, _ = call(dst, back)
        state = "%s; copied to %s but it did not start there" % (stopped, D)
        if rr.rc != 0:
            state += ("; it could not be locked again on %s, so it stays unlocked there and locked on %s: open it on "
                      "%s, or lock it there (`mixhub session mark-moved %s --to %s --incoming`) before unlocking %s"
                      % (D, S, D, full, S, S))
        else:
            state = unlock_source(state)
        return fail("open", "could not open it on %s: %s" % (D, _why(res, op)), state)
    if not asleep:
        steps.append({"step": "open", "ok": True, "state": op.get("state"), "window": op.get("window")})
    # h. the move is finished: S stays locked, but no longer "moving", so it can be brought back
    res, _ = call(src, [x for x in mark if x != "--moving"])
    out.update(ok=True, state="%s on %s" % ("asleep" if asleep else "running", D))
    if res.rc != 0:
        out["note"] = ("running on %s; %s still marks the move as in progress, so bringing it back is refused until "
                       "you run `mixhub session mark-moved %s --to %s --move %s` on %s" % (D, S, full, D, mid, S))
    return out


# ---------------------------------------------------------------- CLI

def _emit(res: dict, as_json: bool, text: str = "") -> None:
    if as_json:
        json.dump(res, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    elif res.get("ok"):
        print(text)
    else:
        sys.stderr.write("mixhub: %s\n" % res.get("error"))


def _opt(argv: list, name: str) -> Optional[str]:
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def _opts(argv: list, name: str) -> list:
    """Every value of a repeatable `name VALUE` option, in order."""
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == name]


def _positional(argv: list, value_flags=()) -> list:
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
        elif a in value_flags:
            skip = True
        elif not a.startswith("--"):
            out.append(a)
    return out


def _bad_option(argv: list, cmd: str, allowed: tuple, value_flags=()) -> bool:
    """An option this command doesn't take: say so and refuse, so a flag like --dry-run is never silently ignored."""
    skip = False
    for a in argv:
        if skip:
            skip = False
        elif a in value_flags:
            skip = True
        elif a.startswith("--") and a not in allowed:
            sys.stderr.write("mixhub %s: unknown option %s\n" % (cmd, a))
            return True
    return False


def main_sleep(argv, hub_factory: Callable = _hub) -> int:
    if _bad_option(argv, "sleep", ("--json",)):
        return 2
    pos = _positional(argv)
    if len(pos) != 1:
        sys.stderr.write(USAGE)
        return 2
    res = sleep(pos[0], hub_factory)
    _emit(res, "--json" in argv, "%s: %s" % (res.get("id"), res.get("state")))
    return 0 if res["ok"] else 1


def main_session(argv) -> int:
    if not argv:
        sys.stderr.write(USAGE)
        return 2
    sub, rest = argv[0], argv[1:]
    as_json = "--json" in rest
    try:
        if sub == "pack":
            pos = _positional(rest, ("--move",))
            if len(pos) != 1:
                sys.stderr.write(USAGE)
                return 2
            if sys.stdout.isatty():
                sys.stderr.write("mixhub session pack: refusing to write to a terminal; redirect or pipe it\n")
                return 2
            pack(pos[0], sys.stdout.buffer, move_id=_opt(rest, "--move"))
            return 0
        if sub == "unpack":
            if sys.stdin.isatty():
                sys.stderr.write("mixhub session unpack: reads the stream on stdin (pipe or redirect it)\n")
                return 2
            res = unpack(sys.stdin.buffer)
            _emit(res, as_json, "%s: %s (%d written, %d identical)" % (res["id"], res["state"], len(res["written"]), len(res["skipped"])))
            return 0
        if sub == "mark-moved":
            pos, to = _positional(rest, ("--to", "--host", "--move", "--carry")), _opt(rest, "--to")
            if len(pos) != 1 or not to:
                sys.stderr.write(USAGE)
                return 2
            rec = mark_moved(pos[0], to, to_host=_opt(rest, "--host"), move_id=_opt(rest, "--move"),
                             role="incoming" if "--incoming" in rest else "source", moving="--moving" in rest,
                             carry=_opts(rest, "--carry"))
            _emit({"ok": True, **rec}, as_json, "%s moved to %s" % (pos[0], to))
            return 0
        if sub == "unmark":
            pos = _positional(rest, ("--move",))
            if len(pos) != 1:
                sys.stderr.write(USAGE)
                return 2
            _check_id(pos[0])
            if not clear_moved(pos[0], move_id=_opt(rest, "--move")):
                cur = moved_to(pos[0]) or {}
                _emit({"ok": False, "id": pos[0], "error": "not unlocked: the lock belongs to another move (%s) or "
                       "could not be removed" % cur.get("move")}, as_json, "")
                return 1
            _emit({"ok": True, "id": pos[0]}, as_json, "%s: unlocked here" % pos[0])
            return 0
        if sub == "info":
            pos = _positional(rest, ("--prefix-bytes",))
            if len(pos) != 1:
                sys.stderr.write(USAGE)
                return 2
            pb = _opt(rest, "--prefix-bytes")
            res = info(pos[0], prefix_bytes=int(pb) if pb and pb.isdigit() else None)
            _emit(res, as_json, "%s %s %s" % (res.get("id"), "live" if res.get("live") else "asleep", res.get("cwd")))
            return 0 if res["ok"] else 1
        if sub == "probe":
            pos = _positional(rest)
            if len(pos) != 1:
                sys.stderr.write(USAGE)
                return 2
            res = probe(pos[0])
            _emit(res, as_json, "%s exists=%s git=%s" % (res["path"], res["exists"], bool(res["gitRoot"])))
            return 0
    except (MoveError, OSError) as exc:
        if as_json and sub == "unpack":
            _emit({"ok": False, "error": str(exc)}, True)
        else:
            sys.stderr.write("mixhub session %s: %s\n" % (sub, exc))
        return 1
    sys.stderr.write(USAGE)
    return 2


def format_move(res: dict) -> str:
    lines = []
    for s in res["steps"]:
        if s["step"] == "preflight" and s.get("ok"):
            lines.append("plan: %s -> %s" % (res["from"], res["to"]))
            lines.append("  will stop: %s" % ("the running session on %s" % res["from"] if s.get("willStop") else "nothing (already asleep)"))
            if s.get("carry"):
                lines.append("  repo %s: carry %s unpushed commit(s), %s staged, %s unstaged, %s untracked%s" % (
                    s["cwd"], s.get("unpushed"), s.get("staged"), s.get("unstaged"), s.get("untracked"),
                    " (cloned on %s)" % res["to"] if s.get("cloneOnDestination") else ""))
            else:
                lines.append("  repo: nothing to carry")
            lines += ["  warning: " + w for w in s.get("warnings", [])]
            for x in s.get("extraRepos", []):
                lines.append("  repo %s: carry %s unpushed commit(s), %s staged, %s unstaged, %s untracked%s" % (
                    x["repo"], x.get("unpushed"), x.get("staged"), x.get("unstaged"), x.get("untracked"),
                    " (cloned on %s)" % res["to"] if x.get("cloneOnDestination") else ""))
                lines += ["  warning (%s): %s" % (x["repo"], w) for w in x.get("warnings", [])]
            if s.get("cwdNotGit") and not s.get("carryGiven"):
                lines.append("  " + NOT_GIT_NOTE % s["cwd"])
            lines.append("  %s on %s" % ("stays asleep" if s.get("staysAsleep") else "opens", s["opensOn"]))
        else:
            lines.append("%s %s%s" % ("ok  " if s.get("ok") else "FAIL", s["step"], ": " + s["error"] if s.get("error") else ""))
            if s.get("setAside"):
                lines.append("  an older copy of the changes in %s on %s was set aside; get it back there with `git stash apply %s`"
                             % (s["repo"], res["to"], s["setAside"]))
    lines.append(("done: " if res["ok"] else "stopped: ") + (res.get("state") or ""))
    return "\n".join(lines)


def format_plan(res: dict) -> str:
    """The dry-run plan in plain English, for `--ask`."""
    p = next((x for x in res["steps"] if x["step"] == "preflight" and x.get("ok")), {})
    S, D = res["from"], res["to"]
    title = (p.get("title") or "").strip()
    lines = ["Move %s from %s to %s" % ('"%s"' % title if title else "this session (%s)" % str(res["id"])[:8], S, D),
             "  folder: %s" % p.get("cwd")]
    lines.append("  will stop it on %s" % S if p.get("willStop") else "  it is not running on %s right now" % S)
    if p.get("carry"):
        lines.append("  repo changes to carry: %s unpushed commit(s), %s staged, %s unstaged, %s untracked%s" % (
            p.get("unpushed") or 0, p.get("staged") or 0, p.get("unstaged") or 0, p.get("untracked") or 0,
            " (the repo is cloned on %s first)" % D if p.get("cloneOnDestination") else ""))
    else:
        lines.append("  no repo changes to carry")
    lines += ["  warning: " + w for w in p.get("warnings", [])]
    for x in p.get("extraRepos", []):
        lines.append("  also carrying repo %s: %s unpushed commit(s), %s staged, %s unstaged, %s untracked%s" % (
            x["repo"], x.get("unpushed") or 0, x.get("staged") or 0, x.get("unstaged") or 0, x.get("untracked") or 0,
            " (cloned on %s first)" % D if x.get("cloneOnDestination") else ""))
        lines += ["  warning (%s): %s" % (x["repo"], w) for w in x.get("warnings", [])]
    if p.get("cwdNotGit") and not p.get("carryGiven"):
        lines.append("  " + NOT_GIT_NOTE % p.get("cwd"))
    lines.append("  opens on %s" % D)
    return "\n".join(lines)


def _tmux_default(args: list, pool: bool = False):
    argv = ["tmux", *(["-L", "hubpool"] if pool else []), *args]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return r.returncode, (r.stdout or "").strip()


def _after_move(res: dict, to_peer: bool, peer: dict, sid: str, tmux=_tmux_default, execvp=os.execvp) -> int:
    """Success hand-over for `--ask`: land the user on the session where it runs now."""
    from mixhub.move import peers as P
    if not to_peer:  # destination is this machine: show its pool window, this window then closes by itself
        win = next((s.get("window") for s in res["steps"] if s["step"] == "open" and s.get("window")), None)
        if win:
            tmux(["select-window", "-t", "%s:%s" % (os.environ.get("HUB_POOL_SESSION") or "pool", win)], pool=True)
        return 0
    from mixhub.tui.hubtui.peers_view import peer_window_name
    wname = peer_window_name(peer["name"], "claude", sid)
    rc, out = tmux(["display", "-p", "#{socket_path}|#{session_name}|#{window_id}"]) if os.environ.get("TMUX") else (1, "")
    sock, _, rest = out.partition("|")
    pool_sess, _, wid = rest.partition("|")
    if rc == 0 and os.path.basename(sock) == "hubpool" and wid:
        _, names = tmux(["list-windows", "-t", pool_sess, "-F", "#{window_name}"])
        if wname in names.splitlines():
            tmux(["select-window", "-t", "%s:%s" % (pool_sess, wname)])
            return 0
        tmux(["rename-window", "-t", wid, wname])
    argv = P.ssh_argv(peer, P.remote("mixhub attach %s" % shlex.quote(sid)), tty=True)
    execvp(argv[0], argv)
    return 0


def _ask(sid, peer, to_peer, runners, input_fn, tmux, execvp, here, there, carry=None) -> int:
    src, dst = (here, there) if to_peer else (there, here)
    plan = move(sid, src, dst, dry_run=True, carry=carry)
    if not plan["ok"]:
        print("Cannot move it: %s" % plan.get("error"))
        print("Nothing was changed.")
        _wait(input_fn, "Press Enter to close.")
        return 0
    print(format_plan(plan))
    try:
        input_fn("Press Enter to move it, Ctrl-C to cancel. ")
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled. Nothing was changed.")
        return 0
    print("Moving...")
    with Progress() as progress:
        res = move(plan["id"], src, dst, carry=carry, progress=progress)
    print(format_move({**res, "steps": [x for x in res["steps"] if x["step"] != "preflight"]}))
    if res["ok"]:
        return _after_move(res, to_peer, peer, plan["id"], tmux, execvp)
    print("\nIt did not finish: %s" % res.get("error"))
    print("State: %s" % res.get("state"))
    _wait(input_fn, "Press Enter to close.")
    return 0  # the message was shown and acknowledged; the window may close quietly


def _wait(input_fn, prompt: str) -> None:
    try:
        input_fn(prompt + " ")
    except (EOFError, KeyboardInterrupt):
        pass


def main_move(argv, runners: Optional[Callable] = None, input_fn: Callable = input, tmux: Callable = _tmux_default,
              execvp: Callable = os.execvp) -> int:
    """runners(peer) -> (here, there), each {"name", "run"}; default: this machine and ssh to the peer."""
    if _bad_option(argv, "move", ("--to", "--from", "--carry", "--json", "--dry-run", "--ask"), ("--to", "--from", "--carry")):
        return 2
    if "--dry-run" in argv and "--ask" in argv:
        sys.stderr.write("mixhub move: --dry-run and --ask cannot be combined\n")
        return 2
    pos = _positional(argv, ("--to", "--from", "--carry"))
    to, frm = _opt(argv, "--to"), _opt(argv, "--from")
    carry = _opts(argv, "--carry")
    if argv.count("--carry") != len(carry):  # a trailing --carry with no PATH
        sys.stderr.write(USAGE)
        return 2
    if len(pos) != 1 or bool(to) == bool(frm):
        sys.stderr.write(USAGE)
        return 2
    from mixhub.move import peers as P
    name = to or frm
    peer = next((p for p in P.load_peers() if p["name"].lower() == name.lower()), None)
    if not peer:
        sys.stderr.write("mixhub move: no peer named %r in Preferences (\"peers\")\n" % name)
        return 2
    if runners:
        here, there = runners(peer)
    else:
        here = {"name": local_host(), "run": local_runner}
        there = {"name": peer["name"], "run": ssh_runner(peer)}
    if "--ask" in argv:
        return _ask(pos[0], peer, bool(to), runners, input_fn, tmux, execvp, here, there, carry)
    src, dst = (here, there) if to else (there, here)
    with Progress() as progress:
        res = move(pos[0], src, dst, dry_run="--dry-run" in argv, carry=carry, wake=False, progress=progress)
    if "--json" in argv:
        json.dump(res, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    else:
        (sys.stdout if res["ok"] else sys.stderr).write(format_move(res) + "\n")
    return 0 if res["ok"] else 1
