"""REQ-09, REQ-17 · Reading the reply flow's Slack payloads. Made-up identifiers only."""

from typing import Any

from slack_translator.delivery.reply_payloads import (
    parse_draft_click,
    parse_reply_open,
    parse_submission,
    parse_translation_submission,
)
from slack_translator.domain.action_values import ActionValue, encode
from slack_translator.domain.drafts import encode_button

CHANNEL = "C0123ABCDE"
DRAFT_ID = "q7Hc2mZ4T1yVb0sXw9KdLg"


def block_actions(action_id: str, value: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "block_actions",
        "user": {"id": "U0MEMBER", "team_id": "T0HOME"},
        "channel": {"id": CHANNEL},
        "container": {"type": "message", "channel_id": CHANNEL, "is_ephemeral": True},
        "trigger_id": "13345224609.738474920.8088930838d88f008e0",
        "response_url": "https://hooks.slack.test/actions/r",
        "actions": [{"action_id": action_id, "value": value}],
    }
    body.update(extra)
    return body


def test_reply_open() -> None:
    value = encode(ActionValue(CHANNEL, "1795478400.000100", "1795478000.000050"))
    request = parse_reply_open(block_actions("reply_open", value), "c1")
    assert request is not None
    assert (request.user_id, request.team_id, request.value.thread_root_ts) == (
        "U0MEMBER",
        "T0HOME",
        "1795478000.000050",
    )
    assert str(request.response_url) == "[response-url]"


def test_reply_open_refuses_a_value_for_another_channel_or_a_bad_value() -> None:
    other = encode(ActionValue("C0OTHERCHAN", "1795478400.000100"))
    assert parse_reply_open(block_actions("reply_open", other), "c1") is None
    assert parse_reply_open(block_actions("reply_open", "{}"), "c1") is None
    assert parse_reply_open({"actions": []}, "c1") is None
    no_trigger = block_actions("reply_open", encode(ActionValue(CHANNEL, "1795478400.000100")))
    del no_trigger["trigger_id"]
    assert parse_reply_open(no_trigger, "c1") is None


def test_a_draft_click_carries_only_the_draft_and_version() -> None:
    body = block_actions("draft_send", encode_button(DRAFT_ID, 2))
    body["container"]["thread_ts"] = "1795478000.000050"
    click = parse_draft_click(body, "c1")
    assert click is not None
    assert (click.action, click.button.draft_id, click.button.version) == ("send", DRAFT_ID, 2)
    assert click.card_thread_ts == "1795478000.000050"


def test_a_draft_click_with_a_tampered_value_or_unknown_action_is_refused() -> None:
    assert parse_draft_click(block_actions("draft_send", '{"v":1,"d":"x","n":1}'), "c1") is None
    assert parse_draft_click(block_actions("draft_nope", encode_button(DRAFT_ID, 1)), "c1") is None
    body = block_actions("draft_cancel", encode_button(DRAFT_ID, 1))
    del body["user"]
    assert parse_draft_click(body, "c1") is None


def test_a_dialog_submission() -> None:
    body = {
        "type": "view_submission",
        "user": {"id": "U0MEMBER", "team_id": "T0HOME"},
        "view": {
            "callback_id": "reply_modal",
            "private_metadata": '{"v":1}',
            "state": {
                "values": {
                    "reply_source": {"source_text": {"type": "plain_text_input", "value": "Hi"}},
                    "reply_target": {
                        "target_language": {
                            "type": "static_select",
                            "selected_option": {"value": "ko"},
                        }
                    },
                }
            },
        },
    }
    submission = parse_submission(body, "c1")
    assert submission is not None
    assert (submission.source_text, submission.target, submission.metadata) == (
        "Hi",
        "ko",
        '{"v":1}',
    )


def test_an_empty_dialog_submission_reads_as_blank_and_missing() -> None:
    body = {"user": {"id": "U0MEMBER"}, "view": {"private_metadata": "{}", "state": {}}}
    submission = parse_submission(body, "c1")
    assert submission is not None
    assert (submission.source_text, submission.target) == ("", None)
    assert parse_submission({"view": {}}, "c1") is None


def test_a_translation_edit_submission() -> None:
    body = {
        "type": "view_submission",
        "user": {"id": "U0MEMBER", "team_id": "T0HOME"},
        "view": {
            "callback_id": "translation_edit",
            "private_metadata": '{"v":1}',
            "state": {
                "values": {
                    "edit_translation": {
                        "translation_text": {"type": "plain_text_input", "value": "새 번역"}
                    }
                }
            },
        },
    }
    submission = parse_translation_submission(body, "c1")
    assert submission is not None
    assert (submission.source_text, submission.target) == ("새 번역", None)
    assert parse_translation_submission({"view": {}}, "c1") is None
    empty = parse_translation_submission(
        {"user": {"id": "U1"}, "view": {"private_metadata": ""}}, "c"
    )
    assert empty is not None and empty.source_text == ""


def test_the_edit_translation_button() -> None:
    click = parse_draft_click(
        block_actions("draft_edit_translation", encode_button(DRAFT_ID, 1)), "c"
    )
    assert click is not None and click.action == "edit_translation"


def test_a_slash_command() -> None:
    from slack_translator.delivery.reply_payloads import parse_command

    body = {
        "command": "/translate",
        "text": '"Korean" "hi"',
        "user_id": "U0MEMBER",
        "team_id": "T0HOME",
        "channel_id": CHANNEL,
        "response_url": "https://hooks.slack.test/commands/r",
    }
    invocation = parse_command(body, "c1")
    assert invocation is not None
    assert (invocation.user_id, invocation.channel, invocation.text) == (
        "U0MEMBER",
        CHANNEL,
        '"Korean" "hi"',
    )
    assert parse_command({**body, "channel_id": "D0DIRECTMSG"}, "c1") is None
    assert parse_command({**body, "text": None}, "c1") is None
