"""Reading the unsent text out of an agent's input box."""
import json

import pytest

from mixhub.tui.composer import composer_text
from mixhub.tui.drafts import load_unsent_drafts, save_unsent_draft, unsent_text

RULE = "─" * 40


def box(*lines, above="old output"):
    first, *rest = lines
    return "\n".join([above, RULE, f"❯ {first}", *(f"  {ln}" if ln else "" for ln in rest), RULE, "  Opus", "  ? for shortcuts"])


@pytest.mark.parametrize("n", [1, 2, 6, 8, 12, 40])
def test_a_draft_of_any_length_is_read_whole(n):
    lines = [f"line {i}" for i in range(n)]
    assert composer_text(box(*lines)) == "\n".join(lines)


def test_blank_lines_quotes_and_hint_words_inside_a_draft_are_kept():
    lines = ["please check", "", "> quoted", "press enter to go on"]
    assert composer_text(box(*lines)) == "\n".join(lines)


def test_empty_box_under_an_earlier_prompt_is_empty():
    assert composer_text(box("", above="❯ an earlier prompt\n⏺ its answer")) == ""


def test_no_box_in_sight_is_unknown_not_empty():
    assert composer_text("") is None
    assert composer_text("starting…\n") is None


def test_suggestions_are_not_typed_text():
    assert composer_text(box("\x1b[2mTry \"edit <file>\"\x1b[0m")) == ""
    assert composer_text(box("\x1b[38;5;244mAsk anything\x1b[39m")) == ""
    assert composer_text(box("\x1b[38;2;2;90;2mtyped in color\x1b[0m")) == "typed in color"


def test_hint_words_in_a_one_line_draft_are_kept():
    for text in ("why does Press Enter fail here?", "how much context left do we have"):
        assert composer_text(box(text)) == text
    assert composer_text(box("Auto mode: on (shift+tab to cycle)")) == ""
    assert composer_text(box("Type your message")) == ""


@pytest.mark.parametrize("text", ["send a message to Bob", "esc to dismiss does nothing", "press up to edit the last one",
                                  "for shortcuts see the README", "ask anything about it", "40% context left is enough",
                                  "auto mode (shift+tab to cycle) is broken"])
def test_a_draft_that_starts_like_a_hint_is_kept(text):
    assert composer_text(box(text)) == text


@pytest.mark.parametrize("hint", ["? for shortcuts", "Ask anything...", "Send a message…", "12% context left",
                                  "Press up to edit queued messages", "esc to dismiss"])
def test_a_box_holding_only_a_hint_is_empty(hint):
    assert composer_text(box(hint)) == ""


def shell_box(typed):
    return "\n".join(["❯ continue", "⏺ done", RULE, typed, RULE, "  Opus", "  ! for shell mode"])


def test_shell_mode_is_never_an_empty_box():
    # Claude Code draws `!` in place of its prompt sign; a message pasted there would run as a command
    assert unsent_text(shell_box("!\xa0ls -l"), "continue") == "!ls -l"
    assert unsent_text(shell_box("! \x1b[2mTry \"fix errors\"\x1b[0m"), "continue") == "!"


def test_the_last_prompt_recalled_into_the_box_is_unsent_text():
    assert unsent_text(box("continue"), "continue") == "continue"
    # no box on screen: that line is the conversation's copy of what was sent
    assert unsent_text("❯ continue\n⏺ working on it", "continue") == ""


def test_saving_an_empty_draft_forgets_the_old_one(tmp_path):
    path = str(tmp_path / "drafts.json")
    save_unsent_draft("a", "one\ntwo", path)
    save_unsent_draft("b", "other", path)
    save_unsent_draft("a", "", path)
    assert load_unsent_drafts(path) == {"b": "other"}
    assert json.load(open(path)) == {"b": "other"}
