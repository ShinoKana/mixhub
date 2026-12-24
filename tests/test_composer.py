"""Reading the unsent text out of an agent's input box."""
import json

import pytest

from mixhub.tui.composer import composer_text
from mixhub.tui.drafts import load_unsent_drafts, save_unsent_draft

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


def test_saving_an_empty_draft_forgets_the_old_one(tmp_path):
    path = str(tmp_path / "drafts.json")
    save_unsent_draft("a", "one\ntwo", path)
    save_unsent_draft("b", "other", path)
    save_unsent_draft("a", "", path)
    assert load_unsent_drafts(path) == {"b": "other"}
    assert json.load(open(path)) == {"b": "other"}
