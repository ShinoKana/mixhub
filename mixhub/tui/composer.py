"""What is typed in an agent CLI's input box, read from a `tmux capture-pane -e` capture of its pane."""
from __future__ import annotations

import re

_ESC_RE = re.compile(r"\x1b(?:\[([0-9;:?]*)([A-Za-z])|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)")
_PLACEHOLDERS = (
    "type your message",
    "press enter",
    "for shortcuts",
    "? for help",
    "send a message",
    "ask anything",
    "enter a prompt",
)
# agy's mode hint (`Auto mode: ... (shift+tab to cycle)`) sits in an empty box, in a color the dim rule misses
_CHROME_RE = re.compile(r"\? for shortcuts|esc to dismiss|press up to edit|context left|for shortcuts|auto mode on"
                        r"|shift\+tab to cycle", re.I)
# The same hints as a whole one-line box; a line that only starts like one is typed text
_HINT_RE = re.compile(r"(?:(?:\? )?for shortcuts|esc to dismiss|press up to edit(?: queued messages)?|\d+% context left"
                      r"|auto mode\b.*shift\+tab to cycle\)?|" + "|".join(map(re.escape, _PLACEHOLDERS)) + r")\s*[.…]*", re.I)
_RULE_RE = re.compile(r"^[╭╰]?───")
_PROMPT_RE = re.compile(r"^[>❯›](?:\s+(.*))?$", re.S)
# Claude Code's shell mode has `!` for its prompt sign. Read only inside a frame, where no other text stands first.
_SHELL_RE = re.compile(r"^!(?:\s|$)")
_GRAYS = {"238", "239", "240", "241", "242", "243", "244", "245", "246"}


def _style(params: str, dim: bool, gray: bool) -> tuple[bool, bool]:
    """`(dim, gray)` after one SGR sequence."""
    codes = (params or "0").split(";")
    i = 0
    while i < len(codes):
        code = codes[i].split(":")[0] or "0"
        if code == "0":
            dim = gray = False
        elif code == "2":
            dim = True
        elif code == "22":
            dim = False
        elif code == "90":
            gray = True
        elif code in ("38", "48", "58"):
            kind = codes[i + 1] if ":" not in codes[i] and i + 1 < len(codes) else ""
            if code == "38":
                gray = kind == "5" and i + 2 < len(codes) and codes[i + 2] in _GRAYS
            i += {"5": 2, "2": 4}.get(kind, 0)  # the color numbers are not attributes
        elif code == "39" or (code.isdigit() and (30 <= int(code) <= 37 or 91 <= int(code) <= 97)):
            gray = False
        i += 1
    return dim, gray


def typed_text(pane_text: str) -> str:
    """The capture without colors and without the cells drawn dim or gray: the CLIs draw their prompt suggestion that
    way in the input box, where it reads like typed text once the colors are gone. Rules are kept in any color."""
    out = []
    dim = gray = False
    for line in pane_text.split("\n"):
        pos = 0
        kept = []

        def keep(text: str) -> None:
            if not (dim or gray) or "───" in text:
                kept.append(text)

        for m in _ESC_RE.finditer(line):
            keep(line[pos:m.start()])
            pos = m.end()
            if m.group(2) == "m":
                dim, gray = _style(m.group(1), dim, gray)
        keep(line[pos:])
        gray = False  # agy resets its rule's color only on the next line
        out.append("".join(kept).rstrip())
    return "\n".join(out)


def _unboxed(line: str) -> str:
    return line.strip().strip("│┃").strip()


def composer_text(pane_text: str) -> str | None:
    """The unsent text in the input box, all of its lines; `""` when the box is empty and `None` when there is no box
    to be seen (still starting, covered, or taller than the pane), which callers must not take for empty."""
    return read_box(pane_text)[0]


def read_box(pane_text: str) -> tuple[str | None, bool]:
    """`(composer_text, framed)`. Without a frame it is the last prompt on screen, which may be one already sent."""
    lines = typed_text(pane_text).split("\n")
    rules = [i for i, line in enumerate(lines) if _RULE_RE.match(line)]
    framed = lines[rules[-2] + 1:rules[-1]] if len(rules) >= 2 else []
    if framed and _SHELL_RE.match(_unboxed(framed[0])):  # the sign stays in the text: nothing may be pasted there, even with nothing typed yet
        head = _unboxed(framed[0])[1:].strip()
        return "\n".join(["!" + head, *(_unboxed(line) for line in framed[1:])]).strip(), True
    prompts = [i for i, line in enumerate(framed) if _PROMPT_RE.match(_unboxed(line))]
    in_frame = bool(prompts)
    if prompts:
        first, rest = framed[prompts[0]], framed[prompts[0] + 1:]
    else:  # no frame around the box: it is the last prompt on screen, up to the first line that isn't indented
        prompts = [i for i, line in enumerate(lines) if _PROMPT_RE.match(_unboxed(line))]
        if not prompts:
            return None, False
        first, rest = lines[prompts[-1]], []
        for line in lines[prompts[-1] + 1:]:
            if not line[:1].isspace() or _RULE_RE.match(line.strip()) or _CHROME_RE.search(line):
                break
            rest.append(line)
    head = (_PROMPT_RE.match(_unboxed(first)).group(1) or "").strip()
    text = "\n".join([head, *(_unboxed(line) for line in rest)]).strip()
    if "\n" not in text and _HINT_RE.fullmatch(text):
        return "", in_frame
    return text, in_frame
