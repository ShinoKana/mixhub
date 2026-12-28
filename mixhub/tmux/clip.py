"""Selected text → the clipboard of the screen the user is looking at.

`mixhub clip`           stdin, from tmux copy-mode (`copy-pipe`)
`mixhub clip --buffer`  the tmux buffer an agent just wrote. An agent that was started over ssh puts a selection only
                        there: it takes itself to be remote and leaves this machine's clipboard alone.
`mixhub clip --in`      stdin, sent by the other machine; never sent on

When the workspace is being looked at over ssh from the other machine (`peers`), the text goes there as well.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time

FRESH_S = 5
MAX_BYTES = 4 * 1024 * 1024
# Connecting anew takes about a second, which is felt on every copy: keep the connection open for the next ones.
SHARED_SSH = ("-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/mixhub-%C", "-o", "ControlPersist=8h",
              "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2")
_AUTO_BUFFER = re.compile(r"buffer\d+")  # scripts that paste into a session name their buffers


def _tmux(sock: str, *args: str, run=subprocess.run) -> bytes:
    try:
        r = run(["tmux", "-L", sock, *args], capture_output=True, timeout=3)
        return r.stdout if r.returncode == 0 else b""
    except (OSError, subprocess.SubprocessError):
        return b""


def fresh_selection(run=subprocess.run, now: float | None = None) -> bytes:
    """The newest unnamed buffer of the agents' tmux server, if it was written just now; else `b""`."""
    now = time.time() if now is None else now
    best = ("", 0)
    for ln in _tmux("hubpool", "list-buffers", "-F", "#{buffer_name} #{buffer_created}", run=run).decode(errors="replace").splitlines():
        name, _, at = ln.rpartition(" ")
        if _AUTO_BUFFER.fullmatch(name) and at.isdigit():
            best = max(best, (name, int(at)), key=lambda b: (b[1], int(b[0][6:] or 0)))
    if not best[0] or now - best[1] > FRESH_S:
        return b""
    return _tmux("hubpool", "save-buffer", "-b", best[0], "-", run=run)


def _latest_client(sock: str, run) -> tuple[int, str]:
    best = (0, 0, "")
    out = _tmux(sock, "list-clients", "-F", "#{client_activity}\t#{client_pid}\t#{client_session}", run=run)
    for ln in out.decode(errors="replace").splitlines():
        at, pid, sess = (ln.split("\t") + ["", ""])[:3]
        if at.isdigit() and pid.isdigit():
            best = max(best, (int(at), int(pid), sess))
    return best[1], best[2]


def viewed_over_ssh(run=subprocess.run) -> bool:
    """Is the client used last on the end of an ssh connection? `view-…` sessions are opened by the other machine;
    for the workspace itself, look at what its outer client runs under."""
    pid, session = _latest_client("hubpool", run)
    if session.startswith("view-"):
        return True
    pid, _ = _latest_client("mixhub", run)
    if not pid:
        return False
    try:
        out = run(["ps", "-axo", "pid=,ppid=,comm="], capture_output=True, timeout=5).stdout.decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return False
    procs = {}
    for ln in out.splitlines():
        p = ln.split(None, 2)
        if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
            procs[int(p[0])] = (int(p[1]), p[2])
    seen = set()
    while pid in procs and pid not in seen:
        seen.add(pid)
        parent, comm = procs[pid]
        if comm.rsplit("/", 1)[-1].startswith(("sshd", "mosh-server")):
            return True
        pid = parent
    return False


def copy_here(text: bytes, run=subprocess.run) -> bool:
    from mixhub.tmux.workspace import clipboard_copy_cmd
    cmd = clipboard_copy_cmd()
    if not cmd:
        return False
    env = {**os.environ, "LC_CTYPE": "UTF-8"} if cmd == "pbcopy" else None  # without it pbcopy garbles non-ASCII over ssh
    try:
        return run(["sh", "-c", cmd], input=text, timeout=5, env=env).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def send_to_viewer(text: bytes, peers: list | None = None, run=subprocess.run) -> bool:
    from mixhub.move import peers as P
    peers = P.load_peers() if peers is None else peers
    if len(peers) != 1 or not viewed_over_ssh(run):  # with several there is no telling which one is looking
        return False
    write = "if [ -x /usr/bin/pbcopy ]; then LC_CTYPE=UTF-8 /usr/bin/pbcopy; else %s; fi" % P.remote("mixhub clip --in")
    ssh, *rest = P.ssh_argv(peers[0], write)
    try:
        return run([ssh, *SHARED_SSH, *rest], input=text, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def main(argv: list) -> int:
    if argv not in ([], ["--buffer"], ["--in"]):
        sys.stderr.write("usage: mixhub clip [--buffer | --in]\n")
        return 2
    text = fresh_selection() if argv == ["--buffer"] else sys.stdin.buffer.read(MAX_BYTES + 1)
    if not text or len(text) > MAX_BYTES:
        return 0
    ok = copy_here(text)
    if argv != ["--in"]:
        send_to_viewer(text)
    return 0 if ok else 1
