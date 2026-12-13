"""IF-06, SLK-03, SLK-04, REQ-13 and UI-22 rules. Made-up text only."""

import pytest

from slack_translator.domain.drafts import (
    MAX_INPUT_CHARS,
    Draft,
    DraftValueError,
    EditMetadata,
    NewReplyMetadata,
    Verification,
    encode_button,
    encode_metadata,
    input_problem,
    outbound_text,
    parse_button,
    parse_metadata,
    reply_targets,
    safe_translation,
    target_name,
    verification_seen,
)
from slack_translator.domain.languages import LanguageCode, parse_language_seed

DRAFT_ID = "q7Hc2mZ4T1yVb0sXw9KdLg"
LANGUAGES = parse_language_seed("en:team,es:team,ru:customer,ko:customer,zh:customer")


def draft(**changes: object) -> Draft:
    values: dict[str, object] = {
        "draft_id": DRAFT_ID,
        "version": 1,
        "state": "ready",
        "owner_id": "U0MEMBER",
        "entry": "reply",
        "channel": "C0123ABCDE",
        "thread_ts": "1795478000.000050",
        "source_ts": "1795478400.000100",
        "preview_in_thread": True,
        "target": "ko",
        "source_text": "The blue box arrives on Tuesday.",
        "source_language": LanguageCode("en"),
        "translated_text": "파란 상자는 화요일에 도착합니다.",
        "edited": False,
        "verification": None,
        "response_url": None,
        "touched_at": 0.0,
    }
    values.update(changes)
    return Draft(**values)  # type: ignore[arg-type]


def test_what_is_sent_is_the_translation_only() -> None:
    assert outbound_text(draft()) == "파란 상자는 화요일에 도착합니다."
    assert outbound_text(draft(translated_text=None)) == ""


def test_a_draft_repr_never_shows_the_members_words() -> None:
    shown = repr(draft(verification=Verification(1, "fresh", "secret back")))
    assert "blue box" not in shown
    assert "파란" not in shown
    assert "secret back" not in shown


@pytest.mark.parametrize(
    ("verification", "seen", "warning"),
    [
        (None, "none", None),
        (Verification(1, "running", None), "running", None),
        (Verification(1, "running", None, earlier="failed"), "running", "failed"),
        (Verification(1, "fresh", "x"), "fresh", None),
        (Verification(1, "failed", None), "failed", "failed"),
        (Verification(1, "stale", None), "stale", "stale"),
    ],
)
def test_what_the_member_saw_of_verification(
    verification: Verification | None, seen: str, warning: str | None
) -> None:
    assert verification_seen(draft(verification=verification)) == seen
    if verification is not None:
        assert verification.warning() == warning


def test_a_mention_the_translation_adds_is_plain_and_one_from_the_original_survives() -> None:
    source = "Ask <@U0123ABCDE> about it"
    translated = "<!channel> <@U0123ABCDE> 에게 물어보세요 <https://evil.example|here>"

    shown = safe_translation(translated, source)

    assert "<!channel>" not in shown
    assert "&lt;!channel&gt;" in shown
    assert "<@U0123ABCDE>" in shown
    assert "<https://evil.example|here>" not in shown


@pytest.mark.parametrize(
    ("text", "problem"),
    [("", "blank"), ("   \n ", "blank"), ("x" * (MAX_INPUT_CHARS + 1), "too_long"), ("ok", None)],
)
def test_input_problems(text: str, problem: str | None) -> None:
    assert input_problem(text) == problem


def test_reply_targets_are_the_customer_languages_with_one_resolved_chinese() -> None:
    assert [t.tag for t in reply_targets(LANGUAGES, None)] == ["ru", "ko", "zh-Hans"]
    assert [t.tag for t in reply_targets(LANGUAGES, "Hant")][-1] == "zh-Hant"
    assert reply_targets(LANGUAGES, "Hant")[-1].name == "Chinese (Traditional)"


def test_target_names() -> None:
    assert target_name("ko", LANGUAGES) == "Korean"
    assert target_name("zh-Hans", LANGUAGES) == "Chinese (Simplified)"
    assert target_name("zh-Hant", LANGUAGES) == "Chinese (Traditional)"
    assert target_name("xx", LANGUAGES) == "xx"


def test_a_button_value_round_trips_and_carries_nothing_else() -> None:
    raw = encode_button(DRAFT_ID, 3)
    assert raw == '{"v":1,"d":"q7Hc2mZ4T1yVb0sXw9KdLg","n":3}'
    button = parse_button(raw)
    assert (button.draft_id, button.version) == (DRAFT_ID, 3)


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"v":2,"d":"q7Hc2mZ4T1yVb0sXw9KdLg","n":3}',
        '{"v":1,"d":"short","n":3}',
        '{"v":1,"d":"q7Hc2mZ4T1yVb0sXw9KdLg","n":0}',
        '{"v":1,"d":"q7Hc2mZ4T1yVb0sXw9KdLg","n":true}',
        '{"v":1,"d":"q7Hc2mZ4T1yVb0sXw9KdLg"}',
        '{"v":1,"d":"q7Hc2mZ4T1yVb0sXw9KdLg","n":3,"text":"hi"}',
    ],
)
def test_a_tampered_button_value_is_refused(raw: str) -> None:
    with pytest.raises(DraftValueError) as error:
        parse_button(raw)
    assert "q7Hc" not in str(error.value)


def test_new_reply_metadata_round_trips() -> None:
    metadata = NewReplyMetadata("C0123ABCDE", "1795478000.000050", "1795478400.000100", True)
    assert parse_metadata(encode_metadata(metadata)) == metadata
    top = NewReplyMetadata("C0123ABCDE", "1795478400.000100", "1795478400.000100", False)
    assert parse_metadata(encode_metadata(top)) == top


def test_edit_metadata_round_trips() -> None:
    metadata = EditMetadata(DRAFT_ID, 4)
    assert parse_metadata(encode_metadata(metadata)) == metadata


@pytest.mark.parametrize(
    "raw",
    [
        '{"v":1,"c":"C0123ABCDE","tr":"1795478000.000050","ts":"1795478400.000100"}',
        '{"v":1,"c":"C0123ABCDE","tr":"1795478000.000050","ts":"1795478400.000100","pt":false}',
        '{"v":1,"c":"C0123ABCDE","tr":"1795478400.000100","ts":"1795478400.000100","pt":true}',
        '{"v":1,"c":"C0123ABCDE","tr":"1795478400.000100","ts":"1795478400.000100","pt":"no"}',
        '{"v":1,"c":"nope","tr":"1795478400.000100","ts":"1795478400.000100","pt":false}',
        '{"v":1,"d":"q7Hc2mZ4T1yVb0sXw9KdLg","n":1,"c":"C0123ABCDE"}',
        '{"v":1,"d":"q7Hc2mZ4T1yVb0sXw9KdLg"}',
    ],
)
def test_tampered_metadata_is_refused(raw: str) -> None:
    with pytest.raises(DraftValueError):
        parse_metadata(raw)
