"""The reply flow's Slack payloads as Slack sends them (0.3). Made-up identifiers and text only.

    reply_open_payload(response_url=...)            the Reply button on a private translation
    reply_submission(metadata, text=..., target=...) the reply dialog's view_submission
    translation_submission(metadata, text=...)       the Edit translation dialog's submission
    command_payload(text, response_url=...)          `/translate "language" "message"`
    draft_click_payload(action, draft_id, version, response_url=...)  any draft button

`metadata` is the `private_metadata` the app put on the dialog: read it from the recorded
`views.open` call, e.g. `slack.calls_of("views.open")[0].payload["view"]["private_metadata"]`.
"""

from typing import Any

from slack_translator.domain.action_values import ActionValue, encode
from slack_translator.domain.drafts import encode_button
from slack_translator.domain.languages import LanguageCode
from tests.support.payloads import CHANNEL, HOME, MEMBER, THREAD_ROOT, TS


def reply_open_payload(
    *,
    response_url: str,
    channel: str = CHANNEL,
    ts: str = TS,
    thread_root: str | None = THREAD_ROOT,
    language: str | None = "ko",
    user: str = MEMBER,
) -> dict[str, Any]:
    value = encode(
        ActionValue(channel, ts, thread_root, LanguageCode(language) if language else None)
    )
    return {
        "type": "block_actions",
        "team": {"id": HOME},
        "user": {"id": user, "team_id": HOME},
        "channel": {"id": channel},
        "container": {"type": "message", "channel_id": channel, "is_ephemeral": True},
        "trigger_id": "13345224609.738474920.8088930838d88f008e0",
        "response_url": response_url,
        "actions": [{"action_id": "reply_open", "type": "button", "value": value}],
    }


def reply_submission(
    metadata: str, *, text: str, target: str = "ko", user: str = MEMBER
) -> dict[str, Any]:
    return {
        "type": "view_submission",
        "team": {"id": HOME},
        "user": {"id": user, "team_id": HOME},
        "view": {
            "id": "V0123",
            "type": "modal",
            "callback_id": "reply_modal",
            "private_metadata": metadata,
            "state": {
                "values": {
                    "reply_source": {"source_text": {"type": "plain_text_input", "value": text}},
                    "reply_target": {
                        "target_language": {
                            "type": "static_select",
                            "selected_option": {"value": target},
                        }
                    },
                }
            },
        },
    }


def translation_submission(metadata: str, *, text: str, user: str = MEMBER) -> dict[str, Any]:
    """The Edit translation dialog's view_submission (0.4)."""
    return {
        "type": "view_submission",
        "team": {"id": HOME},
        "user": {"id": user, "team_id": HOME},
        "view": {
            "id": "V0124",
            "type": "modal",
            "callback_id": "translation_edit",
            "private_metadata": metadata,
            "state": {
                "values": {
                    "edit_translation": {
                        "translation_text": {"type": "plain_text_input", "value": text}
                    }
                }
            },
        },
    }


def command_payload(
    text: str,
    *,
    response_url: str,
    command: str = "/translate",
    channel: str = CHANNEL,
    user: str = MEMBER,
) -> dict[str, Any]:
    """A slash command as Slack sends it (FLOW-09)."""
    return {
        "command": command,
        "text": text,
        "team_id": HOME,
        "user_id": user,
        "user_name": "ana",
        "channel_id": channel,
        "channel_name": "support",
        "response_url": response_url,
        "trigger_id": "13345224609.738474920.8088930838d88f008e2",
    }


def draft_click_payload(
    action: str,
    draft_id: str,
    version: int,
    *,
    response_url: str,
    user: str = MEMBER,
    channel: str = CHANNEL,
    card_thread_ts: str | None = THREAD_ROOT,
) -> dict[str, Any]:
    """`action` is the action ID: draft_send, draft_send_again, draft_verify, draft_cancel,
    draft_retry, draft_edit_source or draft_authorize."""
    container: dict[str, Any] = {"type": "message", "channel_id": channel, "is_ephemeral": True}
    if card_thread_ts is not None:
        container["thread_ts"] = card_thread_ts
    return {
        "type": "block_actions",
        "team": {"id": HOME},
        "user": {"id": user, "team_id": HOME},
        "channel": {"id": channel},
        "container": container,
        "trigger_id": "13345224609.738474920.8088930838d88f008e1",
        "response_url": response_url,
        "actions": [
            {"action_id": action, "type": "button", "value": encode_button(draft_id, version)}
        ],
    }
