"""Selected text reaches the clipboard of the screen being looked at (mixhub/tmux/clip.py)."""
import subprocess
from types import SimpleNamespace

from mixhub.tmux import clip

PEER = {"name": "Remote", "ssh": "remote"}
PS = "1 0 launchd\n10 1 sshd-session\n11 10 -zsh\n12 11 tmux\n20 1 Terminal\n21 20 -zsh\n22 21 tmux\n"


def runner(buffers="", inner="", outer="", sent=None, text=b"picked"):
    def run(argv, **kw):
        out = b""
        if argv[0] == "ssh":
            sent.append((argv, kw["input"]))
        elif argv[0] == "ps":
            out = PS.encode()
        elif "list-buffers" in argv:
            out = buffers.encode()
        elif "save-buffer" in argv:
            out = argv[argv.index("-b") + 1].encode() + b":" + text
        elif "list-clients" in argv:
            out = (inner if argv[2] == "hubpool" else outer).encode()
        return SimpleNamespace(returncode=0, stdout=out)
    return run


def test_only_a_fresh_unnamed_buffer_counts():
    assert clip.fresh_selection(runner("buffer9 100\nbuffer10 100\nbuffer3 90\n"), now=102) == b"buffer10:picked"
    assert clip.fresh_selection(runner("buffer9 100\n"), now=120) == b""
    assert clip.fresh_selection(runner("tg-paste 100\nbuffer1 50\n"), now=101) == b""  # a script pasting into a session
    assert clip.fresh_selection(runner(""), now=1) == b""


def test_who_is_looking():
    assert clip.viewed_over_ssh(runner(inner="5\t99\tview-ab12\n4\t22\tpool\n"))
    assert not clip.viewed_over_ssh(runner(inner="3\t99\tview-ab12\n4\t22\tpool\n", outer="4\t22\thub\n"))
    assert clip.viewed_over_ssh(runner(inner="4\t50\tpool\n", outer="4\t12\thub\n3\t22\thub-2\n"))
    assert not clip.viewed_over_ssh(runner())


def test_mosh_counts_as_the_other_machine():
    base = runner(inner="4\t50\tpool\n", outer="4\t12\thub\n")

    def run(argv, **kw):
        r = base(argv, **kw)
        if argv[0] == "ps":
            r.stdout = r.stdout.replace(b"sshd-session", b"mosh-server").replace(b"sshd", b"mosh-server")
        return r
    assert clip.viewed_over_ssh(run)


def test_text_goes_to_the_other_machine_only_when_it_is_looking():
    sent = []
    text = "選んだ text".encode()
    assert clip.send_to_viewer(text, [PEER], runner(inner="4\t50\tpool\n", outer="4\t12\thub\n", sent=sent))
    assert sent[0][1] == text and "mixhub clip --in" in sent[0][0][-1]
    assert not clip.send_to_viewer(text, [PEER], runner(inner="4\t50\tpool\n", outer="4\t22\thub\n", sent=sent))
    assert not clip.send_to_viewer(text, [], runner(inner="4\t9\tview-1\n", sent=sent))
    assert not clip.send_to_viewer(text, [PEER, {"name": "Third", "ssh": "third"}], runner(inner="4\t9\tview-1\n", sent=sent))
    assert len(sent) == 1


def test_copies_in_a_row_share_one_connection():
    sent = []
    clip.send_to_viewer(b"text", [PEER], runner(inner="4\t9\tview-1\n", sent=sent))
    argv = sent[0][0]
    assert "ControlMaster=auto" in argv and any(a.startswith("ControlPersist=") for a in argv)
    # a Mac on the other side writes its clipboard itself: starting MixHub there for it takes longer than the copy
    assert "then LC_CTYPE=UTF-8 /usr/bin/pbcopy; else" in argv[-1]
    # ssh takes the first value of an option: a link that died has to be noticed soon, not after a minute
    assert next(a for a in argv if a.startswith("ServerAliveInterval=")) == "ServerAliveInterval=5"


def test_the_agents_server_hooks_buffers_an_agent_writes():
    from mixhub.tmux.workspace import configure_tmux_mouse_and_copy
    from unittest import mock
    for sock, want in (("hubpool", 2), (None, 0)):
        with mock.patch("mixhub.tmux.workspace.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="")) as run:
            configure_tmux_mouse_and_copy(sock, env={})
        hooks = [c.args[0] for c in run.call_args_list if "set-hook" in c.args[0]]
        assert len(hooks) == want
        assert all(h[-1].startswith("run-shell -b ") and "clip --buffer" in h[-1] for h in hooks)
