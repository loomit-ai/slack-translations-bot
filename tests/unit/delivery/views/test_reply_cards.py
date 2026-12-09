"""UI-24 compact layout (0.5 · US-14): variants V1 to V10 of Design spec: replying.

Each test checks the built blocks and the fallback text against the design note.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest

from slack_translator.delivery.views.reply_cards import (
    POSTING_OFF,
    POSTS_AS_YOU,
    SHORT_TEXT_CHARS,
    TOO_LONG_TO_EDIT,
    VERIFY_FAILED,
    VERIFY_STALE,
    SlackDraftPresenter,
)
from slack_translator.domain.drafts import Draft, Verification
from slack_translator.domain.languages import LanguageCode, parse_language_seed
from slack_translator.domain.reply_display import Rejection

LANGUAGES = parse_language_seed("en:team,es:team,ko:customer,zh:customer")
LINK = "https://x3m.slack.test/archives/C0PAPER/p1"
KOREAN = "파란 상자는 화요일에 도착합니다."
ORIGINAL = "The blue box arrives on Tuesday."
ACTIONS = [
    "draft_send",
    "draft_verify",
    "draft_edit_translation",
    "draft_edit_source",
    "draft_cancel",
]
ACTION_NAMES = "Send · Verify translation · Edit translation · Edit original · Cancel"


def draft(**changes: Any) -> Draft:
    base = Draft(
        draft_id="d1",
        version=1,
        state="ready",
        owner_id="U0MEMBER",
        entry="reply",
        channel="C0PAPER",
        thread_ts="1.0",
        source_ts="1.0",
        preview_in_thread=False,
        target="ko",
        source_text=ORIGINAL,
        source_language=LanguageCode("en"),
        translated_text=KOREAN,
        edited=False,
        verification=None,
        response_url=None,
        touched_at=0.0,
    )
    return replace(base, **changes)


def presenter(*, verify: bool = True, posting: bool = True) -> SlackDraftPresenter:
    return SlackDraftPresenter(LANGUAGES, "en", verify_button=verify, posting=posting)


def blocks(message: Any) -> Sequence[Mapping[str, Any]]:
    return list(message.blocks)


def by_id(message: Any, block_id: str) -> Mapping[str, Any]:
    return next(b for b in blocks(message) if b.get("block_id") == block_id)


def context(block: Mapping[str, Any]) -> str:
    assert block["type"] == "context"
    (element,) = block["elements"]
    return str(element["text"])


def action_ids(message: Any) -> list[str]:
    return [e["action_id"] for e in blocks(message)[-1]["elements"]]


def visible_text(block: Mapping[str, Any]) -> str:
    if block["type"] == "context":
        return context(block)
    if block["type"] == "section":
        return str(block["text"]["text"])
    return " · ".join(e["text"]["text"] for e in block["elements"])


# --- V1 · short reply in a thread ------------------------------------------------------------


def test_v1_short_reply_is_context_translation_original_then_actions() -> None:
    message = presenter().preview(draft(), thread_link=LINK)

    assert [b["type"] for b in blocks(message)] == ["context", "section", "context", "actions"]
    assert [b.get("block_id") for b in blocks(message)] == [
        "preview_destination",
        "preview_outbound",
        "preview_original",
        "preview_actions",
    ]
    assert context(blocks(message)[0]) == (
        f"Korean reply in thread · <#C0PAPER> · <{LINK}|View thread> · posts as you"
    )
    outbound = blocks(message)[1]
    assert outbound["text"] == {"type": "mrkdwn", "text": KOREAN, "verbatim": True}
    original = blocks(message)[2]
    assert original["elements"] == [
        {"type": "mrkdwn", "text": f"Your original: {ORIGINAL}", "verbatim": True}
    ]
    assert action_ids(message) == ACTIONS
    assert blocks(message)[-1]["elements"][0]["style"] == "primary"


def test_v1_fallback_follows_the_template() -> None:
    message = presenter().preview(draft(), thread_link=LINK)

    assert message.text == "\n".join(
        [
            "Review your reply",
            f"Korean reply in thread · <#C0PAPER> · <{LINK}|View thread> · posts as you",
            "Message to send:",
            KOREAN,
            f"Your original: {ORIGINAL}",
            ACTION_NAMES,
        ]
    )


def test_the_card_has_no_heading_no_self_mention_and_no_retired_sender_block() -> None:
    message = presenter().preview(draft(), thread_link=LINK)

    shown = " ".join(visible_text(b) for b in blocks(message))
    assert "Review your reply" not in shown
    assert "<@U0MEMBER>" not in shown
    assert "<@U0MEMBER>" not in message.text
    assert "Message to send" not in shown
    assert all(b.get("block_id") != "preview_sender" for b in blocks(message))


def test_the_sender_wording_comes_from_one_constant() -> None:
    assert POSTS_AS_YOU == "posts as you"
    line = context(by_id(presenter().preview(draft(), thread_link=LINK), "preview_destination"))
    assert line.endswith(f" · {POSTS_AS_YOU}")


def test_without_a_link_the_channel_and_sender_stay() -> None:
    message = presenter().preview(draft(), thread_link=None)

    line = context(by_id(message, "preview_destination"))
    assert line == "Korean reply in thread · <#C0PAPER> · posts as you"
    assert line in message.text


# --- V2 · long or multi-line reply -----------------------------------------------------------


def test_v2_multiline_original_keeps_a_labelled_block_after_the_translation() -> None:
    source = "The blue box arrives on Tuesday.\nThe red box arrives next week."
    translation = "파란 상자는 화요일에 도착합니다.\n빨간 상자는 다음 주에 도착합니다."
    message = presenter().preview(
        draft(source_text=source, translated_text=translation), thread_link=LINK
    )

    kinds = [(b["type"], b.get("block_id")) for b in blocks(message)]
    assert kinds == [
        ("context", "preview_destination"),
        ("section", "preview_outbound"),
        ("section", "preview_original"),
        ("section", None),
        ("actions", "preview_actions"),
    ]
    assert blocks(message)[1]["text"]["text"] == translation
    assert blocks(message)[2]["text"] == {"type": "mrkdwn", "text": "*Your original*"}
    assert blocks(message)[3]["text"] == {"type": "mrkdwn", "text": source, "verbatim": True}
    assert f"Message to send:\n{translation}\nYour original:\n{source}\n{ACTION_NAMES}" in (
        message.text
    )


@pytest.mark.parametrize(
    ("length", "small"), [(SHORT_TEXT_CHARS, True), (SHORT_TEXT_CHARS + 1, False)]
)
def test_the_original_is_short_up_to_the_threshold_after_trimming(length: int, small: bool) -> None:
    source = "  " + "a" * length + "\n  "
    message = presenter().preview(draft(source_text=source), thread_link=LINK)

    assert (by_id(message, "preview_original")["type"] == "context") is small


def test_a_long_translation_is_shown_whole_across_sections_without_edit() -> None:
    translation = ("가나다라 " * 1500).strip()  # 7,499 characters
    message = presenter().preview(draft(translated_text=translation), thread_link=LINK)

    ids = [b.get("block_id") for b in blocks(message)]
    outbound = list(blocks(message)[ids.index("preview_outbound") : ids.index("preview_original")])
    assert len(outbound) > 1
    assert "".join(b["text"]["text"] for b in outbound) == translation
    assert outbound[0]["block_id"] == "preview_outbound"
    assert all("block_id" not in b for b in outbound[1:])
    assert all(len(b["text"]["text"]) <= 3000 for b in outbound)
    assert "draft_edit_translation" not in action_ids(message)
    assert f"Message to send:\n{translation}\n" in message.text


def test_too_long_to_edit_comes_before_the_verification_warning() -> None:
    translation = "가" * 3001
    message = presenter().preview(
        draft(translated_text=translation, verification=Verification(1, "failed", None)),
        thread_link=LINK,
    )

    texts = [visible_text(b) for b in blocks(message)]
    assert texts[-3:] == [
        TOO_LONG_TO_EDIT,
        VERIFY_FAILED,
        "Send · Verify translation · Edit original · Cancel",
    ]
    assert message.text.endswith(
        f"{TOO_LONG_TO_EDIT}\n{VERIFY_FAILED}\nSend · Verify translation · Edit original · Cancel"
    )


# --- V3 · Chinese with script ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "name"), [("zh-Hans", "Chinese (Simplified)"), ("zh-Hant", "Chinese (Traditional)")]
)
def test_v3_chinese_names_the_script(target: str, name: str) -> None:
    message = presenter().preview(
        draft(target=target, translated_text="蓝色的盒子星期二到。"), thread_link=LINK
    )

    line = f"{name} reply in thread · <#C0PAPER> · <{LINK}|View thread> · posts as you"
    assert context(by_id(message, "preview_destination")) == line
    assert message.text.splitlines()[1] == line


# --- V4 · edited -----------------------------------------------------------------------------


def test_v4_edited_sits_on_the_context_line_outside_the_payload() -> None:
    edited = "파란 상자는 화요일 오전에 도착합니다."
    message = presenter().preview(draft(translated_text=edited, edited=True), thread_link=LINK)

    assert context(by_id(message, "preview_destination")).endswith(
        " · posts as you · Edited by you"
    )
    assert by_id(message, "preview_outbound")["text"]["text"] == edited
    assert f"posts as you · Edited by you\nMessage to send:\n{edited}\n" in message.text


def test_v4_edit_after_a_check_shows_the_stale_warning_after_the_original() -> None:
    message = presenter().preview(
        draft(edited=True, version=2, verification=Verification(1, "stale", None)),
        thread_link=LINK,
    )

    ids = [b.get("block_id") for b in blocks(message)]
    assert ids[-3:] == ["preview_original", "preview_back_translation", "preview_actions"]
    assert by_id(message, "preview_back_translation")["text"] == {
        "type": "plain_text",
        "text": VERIFY_STALE,
    }
    assert message.text.endswith(f"{VERIFY_STALE}\n{ACTION_NAMES}")


# --- V5 · verified and running ---------------------------------------------------------------


def test_v5_short_back_translation_is_context_next_to_the_original() -> None:
    result = "The blue box will arrive on Tuesday."
    message = presenter().preview(
        draft(verification=Verification(1, "fresh", result)), thread_link=LINK
    )

    ids = [b.get("block_id") for b in blocks(message)]
    assert ids == [
        "preview_destination",
        "preview_outbound",
        "preview_original",
        "preview_back_translation",
        "preview_actions",
    ]
    block = by_id(message, "preview_back_translation")
    assert block["elements"] == [
        {"type": "mrkdwn", "text": f"Back-translation · English: {result}", "verbatim": True}
    ]
    assert message.text.endswith(f"Back-translation · English: {result}\n{ACTION_NAMES}")


def test_v5_long_back_translation_uses_a_labelled_block() -> None:
    result = "The blue box will arrive on Tuesday.\nThe red one next week."
    message = presenter().preview(
        draft(verification=Verification(1, "fresh", result)), thread_link=LINK
    )

    block = by_id(message, "preview_back_translation")
    assert block["type"] == "section"
    assert block["text"]["text"] == "*Back-translation · English*"
    assert f"Back-translation · English:\n{result}\n{ACTION_NAMES}" in message.text


def test_v5_running_shows_a_small_status_and_send_keeps_working() -> None:
    message = presenter().preview(
        draft(verification=Verification(1, "running", None)), thread_link=LINK
    )

    block = by_id(message, "preview_back_translation")
    assert block["elements"] == [
        {"type": "plain_text", "text": "Checking the meaning of your translation…"}
    ]
    assert action_ids(message)[0] == "draft_send"


# --- V6 · verification warning ---------------------------------------------------------------


def test_v6_failed_check_is_a_full_size_warning_last_before_the_actions() -> None:
    message = presenter().preview(
        draft(verification=Verification(1, "failed", None)), thread_link=LINK
    )

    warning = blocks(message)[-2]
    assert warning == {
        "type": "section",
        "block_id": "preview_back_translation",
        "text": {"type": "plain_text", "text": VERIFY_FAILED},
    }
    assert message.text.endswith(f"Your original: {ORIGINAL}\n{VERIFY_FAILED}\n{ACTION_NAMES}")


# --- V7 · top-level /translate ---------------------------------------------------------------


def test_v7_top_level_message_names_the_channel_and_its_own_heading() -> None:
    message = presenter().preview(
        draft(entry="command", thread_ts=None, source_ts=None), thread_link=LINK
    )

    line = f"New Korean message · <#C0PAPER> · <{LINK}|View channel> · posts as you"
    assert context(by_id(message, "preview_destination")) == line
    assert message.text.startswith(f"Review your message\n{line}\nMessage to send:\n{KOREAN}\n")
    assert blocks(message)[0]["block_id"] == "preview_destination"


# --- V8 · it may have been sent --------------------------------------------------------------


def test_v8_unknown_delivery_heading_then_v1_without_verification() -> None:
    message = presenter().preview(
        draft(state="unknown", verification=Verification(1, "fresh", "x")), thread_link=LINK
    )

    texts = [visible_text(b) for b in blocks(message)]
    assert texts == [
        "*It may have been sent, check the thread.*",
        f"Korean reply in thread · <#C0PAPER> · <{LINK}|View thread> · posts as you",
        KOREAN,
        f"Your original: {ORIGINAL}",
        "Send again · Cancel",
    ]
    assert action_ids(message) == ["draft_send_again", "draft_cancel"]
    assert message.text == "\n".join(
        [
            "It may have been sent, check the thread.",
            f"Korean reply in thread · <#C0PAPER> · <{LINK}|View thread> · posts as you",
            "Message to send:",
            KOREAN,
            f"Your original: {ORIGINAL}",
            "Send again · Cancel",
        ]
    )


def test_v8_top_level_adds_the_channel_check_and_a_permission_notice() -> None:
    message = presenter().preview(
        draft(state="unknown", entry="command", thread_ts=None, source_ts=None),
        thread_link=None,
        permission_unchecked=True,
    )

    texts = [visible_text(b) for b in blocks(message)]
    assert texts[:4] == [
        "*It may have been sent, check the thread.*",
        "Check the latest messages in <#C0PAPER>.",
        "We couldn’t check your permission to post. Check the channel first. If your message "
        "is missing, choose Send again.",
        "New Korean message · <#C0PAPER> · posts as you",
    ]


# --- V9 · failed translation -----------------------------------------------------------------


def test_v9_failed_translation_has_no_context_line_or_outbound() -> None:
    message = presenter().preview(draft(state="failed", translated_text=None), thread_link=LINK)

    texts = [visible_text(b) for b in blocks(message)]
    assert texts == [
        "We couldn’t translate your reply.",
        f"Your original: {ORIGINAL}",
        "Retry translation · Edit original · Cancel",
    ]
    assert by_id(message, "preview_original")["type"] == "context"
    assert message.text == "\n".join(texts)


def test_v9_too_long_and_a_long_original() -> None:
    source = "line one\nline two"
    message = presenter().preview(
        draft(state="failed", failure="too_long", translated_text=None, source_text=source),
        thread_link=LINK,
    )

    assert visible_text(blocks(message)[0]) == (
        "We couldn’t translate your reply. The translation is too long. "
        "Shorten your original reply."
    )
    assert by_id(message, "preview_original")["text"]["text"] == "*Your original*"
    assert f"Your original:\n{source}\nRetry translation" in message.text


# --- V10 · posting turned off ----------------------------------------------------------------


def test_v10_posting_off_notice_first_no_sender_and_no_send() -> None:
    message = presenter(posting=False).preview(draft(), thread_link=LINK)

    assert POSTING_OFF == (
        "Sending from this preview is turned off. To post your message, copy the translation "
        "below and send it yourself in the conversation shown."
    )
    texts = [visible_text(b) for b in blocks(message)]
    assert texts == [
        POSTING_OFF,
        f"Korean reply in thread · <#C0PAPER> · <{LINK}|View thread>",
        KOREAN,
        f"Your original: {ORIGINAL}",
        "Verify translation · Edit translation · Edit original · Cancel",
    ]
    assert blocks(message)[0]["text"]["type"] == "plain_text"
    assert blocks(message)[0]["block_id"] == "preview_posting_off"
    assert POSTS_AS_YOU not in message.text
    assert message.text == "\n".join(
        [
            "Review your reply",
            POSTING_OFF,
            f"Korean reply in thread · <#C0PAPER> · <{LINK}|View thread>",
            "Message to send:",
            KOREAN,
            f"Your original: {ORIGINAL}",
            "Verify translation · Edit translation · Edit original · Cancel",
        ]
    )


# --- Notices, verification off and Slack limits ----------------------------------------------


def test_notices_come_first_in_the_designed_order() -> None:
    message = presenter(posting=False).preview(
        draft(),
        thread_link=LINK,
        stale_note=True,
        rejection=Rejection("is_archived"),
        permission_unchecked=True,
    )

    texts = [visible_text(b) for b in blocks(message)][:4]
    assert texts == [
        POSTING_OFF,
        "This reply has changed. Review the latest version before sending.",
        "This channel is archived. Your reply wasn’t sent.",
        "We couldn’t check your permission to post. Wait a moment, then choose Send on your "
        "preview.",
    ]
    assert message.text.splitlines()[1:5] == texts


def test_verification_off_leaves_out_the_button_and_the_result_area() -> None:
    message = presenter(verify=False).preview(
        draft(verification=Verification(1, "fresh", "x")), thread_link=LINK
    )

    assert "draft_verify" not in action_ids(message)
    assert all(b.get("block_id") != "preview_back_translation" for b in blocks(message))
    assert "Back-translation" not in message.text


def test_a_context_line_over_slacks_text_limit_falls_back_to_a_section() -> None:
    link = "https://x3m.slack.test/" + "a" * 3000
    message = presenter().preview(draft(), thread_link=link)

    block = by_id(message, "preview_destination")
    assert block["type"] == "section"
    assert block["text"]["text"].endswith(" · posts as you")


def test_every_context_text_stays_within_slacks_limits() -> None:
    message = presenter().preview(
        draft(
            source_text="a" * SHORT_TEXT_CHARS,
            verification=Verification(1, "fresh", "b" * SHORT_TEXT_CHARS),
        ),
        thread_link=LINK,
    )

    for block in blocks(message):
        if block["type"] == "context":
            assert 1 <= len(block["elements"]) <= 10
            assert all(1 <= len(e["text"]) <= 3000 for e in block["elements"])
