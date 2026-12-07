"""FLOW-09, UI-34 · Reading `/translate "language" "message"`. Made-up text only."""

import pytest

from slack_translator.domain.command import CommandRequest, parse_command, resolve_target
from slack_translator.domain.languages import parse_language_seed

LANGUAGES = parse_language_seed("en:team,es:team,ru:customer,ko:customer,vi:customer,zh:customer")


@pytest.mark.parametrize(
    "raw",
    [
        '"Korean" "The blue box arrives on Tuesday."',
        "“Korean” “The blue box arrives on Tuesday.”",
        "„Korean“ „The blue box arrives on Tuesday.“",
        "«Korean» «The blue box arrives on Tuesday.»",
        '  "Korean"   "The blue box arrives on Tuesday."  ',
    ],
)
def test_straight_and_typographic_quotes(raw: str) -> None:
    assert parse_command(raw, LANGUAGES) == CommandRequest("ko", "The blue box arrives on Tuesday.")


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("Korean", "ko"),
        ("korean", "ko"),
        ("ko", "ko"),
        ("KO", "ko"),
        ("coreano", "ko"),
        ("Ruso", "ru"),
        ("vietnamita", "vi"),
        ("Vietnamese", "vi"),
        ("Chinese", "zh-Hans"),
        ("chino", "zh-Hans"),
        ("zh", "zh-Hans"),
        ("Chinese Traditional", "zh-Hant"),
        ("chinese  (traditional)", "zh-Hant"),
        ("Traditional Chinese", "zh-Hant"),
        ("chino tradicional", "zh-Hant"),
        ("zh-Hant", "zh-Hant"),
        ("Chinese Simplified", "zh-Hans"),
    ],
)
def test_a_language_by_english_name_spanish_name_or_code(name: str, target: str) -> None:
    assert resolve_target(name, LANGUAGES) == target


def test_accents_do_not_matter_in_spanish_names() -> None:
    languages = parse_language_seed("en:team,fr:customer")
    assert resolve_target("Francés", languages) == "fr"
    assert resolve_target("frances", languages) == "fr"


@pytest.mark.parametrize("name", ["English", "inglés", "Spanish", "Japanese", "Klingon", ""])
def test_a_team_or_unconfigured_language_is_not_a_target(name: str) -> None:
    assert resolve_target(name, LANGUAGES) is None


def test_chinese_forms_need_chinese_configured() -> None:
    languages = parse_language_seed("en:team,ko:customer")
    assert resolve_target("Chinese Traditional", languages) is None


def test_the_message_runs_to_the_last_quote() -> None:
    parsed = parse_command('"Korean" "She said "hello" to me"', LANGUAGES)
    assert parsed == CommandRequest("ko", 'She said "hello" to me')


def test_the_message_keeps_its_line_breaks_and_mentions() -> None:
    parsed = parse_command('"ko" "Ask <@U0123ABCDE|ana>\nabout it"', LANGUAGES)
    assert parsed == CommandRequest("ko", "Ask <@U0123ABCDE|ana>\nabout it")


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("", "syntax"),
        ("Korean hello", "syntax"),
        ('"Korean"', "syntax"),
        ('"Korean" hello', "syntax"),
        ('"Korean""hello"', "syntax"),
        ('"Korean" "hello', "syntax"),
        ('"" "hello"', "syntax"),
        ('"Klingon" "hello"', "language"),
        ('"Korean" "   "', "blank"),
        ('"Korean" ""', "blank"),
        ('"Korean" "' + "x" * 3001 + '"', "too_long"),
    ],
)
def test_anything_else_is_a_problem(raw: str, problem: str) -> None:
    assert parse_command(raw, LANGUAGES) == problem


def test_3000_characters_are_accepted() -> None:
    parsed = parse_command('"Korean" "' + "x" * 3000 + '"', LANGUAGES)
    assert isinstance(parsed, CommandRequest)
