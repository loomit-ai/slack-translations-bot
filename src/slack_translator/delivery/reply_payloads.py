"""Reading the reply flow's Slack payloads into requests (REQ-09, REQ-17).

A field that is missing or has the wrong shape rejects the whole payload with `None`. Nothing is
guessed, and the parsed values never carry text into a log.
"""

import re
from typing import Any, cast

from slack_translator.actions.reply_to_draft import (
    CommandInvocation,
    DialogSubmission,
    DraftAction,
    DraftClick,
    ReplyOpen,
)
from slack_translator.delivery.views.reply_cards import (
    SOURCE_ACTION,
    SOURCE_BLOCK,
    TARGET_ACTION,
    TARGET_BLOCK,
    TRANSLATION_ACTION,
    TRANSLATION_BLOCK,
)
from slack_translator.domain.action_values import ActionValueError, parse
from slack_translator.domain.drafts import DraftValueError, parse_button
from slack_translator.domain.messages import ResponseUrl

_CHANNEL = re.compile(r"^[CG][A-Z0-9]{8,}$")
_TS = re.compile(r"^\d{10}\.\d{6}$")
_ACTIONS: dict[str, DraftAction] = {
    "draft_send": "send",
    "draft_send_again": "send_again",
    "draft_edit_source": "edit_source",
    "draft_edit_translation": "edit_translation",
    "draft_cancel": "cancel",
    "draft_retry": "retry",
    "draft_verify": "verify",
}


def parse_reply_open(body: dict[str, Any], correlation_id: str) -> ReplyOpen | None:
    """The `reply_open` button on a private translation. Its value is SLK-02."""
    raw = _first_action(body).get("value")
    if not isinstance(raw, str):
        return None
    try:
        value = parse(raw)
    except ActionValueError:
        return None
    user = _mapping(body.get("user"))
    user_id = _string(user.get("id"))
    trigger_id = _string(body.get("trigger_id"))
    channel = _channel_of(body)
    if user_id is None or trigger_id is None or channel is None or channel != value.channel:
        return None
    response_url = _string(body.get("response_url"))
    return ReplyOpen(
        correlation_id=correlation_id,
        user_id=user_id,
        team_id=_string(user.get("team_id")),
        trigger_id=trigger_id,
        response_url=ResponseUrl(response_url) if response_url else None,
        value=value,
    )


def parse_submission(body: dict[str, Any], correlation_id: str) -> DialogSubmission | None:
    """`view_submission` of `reply_modal`. The metadata is parsed later, by the action."""
    view = _mapping(body.get("view"))
    user = _mapping(body.get("user"))
    user_id = _string(user.get("id"))
    metadata = view.get("private_metadata")
    values = _mapping(_mapping(view.get("state")).get("values"))
    source = _mapping(_mapping(values.get(SOURCE_BLOCK)).get(SOURCE_ACTION)).get("value")
    selected = _mapping(
        _mapping(_mapping(values.get(TARGET_BLOCK)).get(TARGET_ACTION)).get("selected_option")
    ).get("value")
    if user_id is None or not isinstance(metadata, str):
        return None
    return DialogSubmission(
        correlation_id=correlation_id,
        user_id=user_id,
        team_id=_string(user.get("team_id")),
        metadata=metadata,
        source_text=source if isinstance(source, str) else "",
        target=selected if isinstance(selected, str) else None,
    )


def parse_translation_submission(
    body: dict[str, Any], correlation_id: str
) -> DialogSubmission | None:
    """`view_submission` of `translation_edit` (0.4). The edited text travels as `source_text`;
    there is no language choice in this dialog."""
    view = _mapping(body.get("view"))
    user = _mapping(body.get("user"))
    user_id = _string(user.get("id"))
    metadata = view.get("private_metadata")
    values = _mapping(_mapping(view.get("state")).get("values"))
    text = _mapping(_mapping(values.get(TRANSLATION_BLOCK)).get(TRANSLATION_ACTION)).get("value")
    if user_id is None or not isinstance(metadata, str):
        return None
    return DialogSubmission(
        correlation_id=correlation_id,
        user_id=user_id,
        team_id=_string(user.get("team_id")),
        metadata=metadata,
        source_text=text if isinstance(text, str) else "",
        target=None,
    )


def parse_command(body: dict[str, Any], correlation_id: str) -> CommandInvocation | None:
    """A slash command payload (FLOW-09). The text is the member's reply and is never logged."""
    user_id = _string(body.get("user_id"))
    channel = _string(body.get("channel_id"), _CHANNEL)
    text = body.get("text")
    if user_id is None or channel is None or not isinstance(text, str):
        return None
    response_url = _string(body.get("response_url"))
    return CommandInvocation(
        correlation_id=correlation_id,
        user_id=user_id,
        team_id=_string(body.get("team_id")),
        channel=channel,
        text=text,
        response_url=ResponseUrl(response_url) if response_url else None,
    )


def parse_draft_click(body: dict[str, Any], correlation_id: str) -> DraftClick | None:
    """A click on a draft button. The value is SLK-03: the draft ID and version only."""
    action = _first_action(body)
    kind = _ACTIONS.get(str(action.get("action_id")))
    raw = action.get("value")
    if kind is None or not isinstance(raw, str):
        return None
    try:
        button = parse_button(raw)
    except DraftValueError:
        return None
    user = _mapping(body.get("user"))
    user_id = _string(user.get("id"))
    channel = _channel_of(body)
    if user_id is None or channel is None:
        return None
    response_url = _string(body.get("response_url"))
    container = _mapping(body.get("container"))
    return DraftClick(
        correlation_id=correlation_id,
        action=kind,
        user_id=user_id,
        team_id=_string(user.get("team_id")),
        button=button,
        response_url=ResponseUrl(response_url) if response_url else None,
        trigger_id=_string(body.get("trigger_id")),
        channel=channel,
        card_thread_ts=_string(container.get("thread_ts"), _TS),
    )


def _first_action(body: dict[str, Any]) -> dict[str, Any]:
    actions = body.get("actions")
    if not isinstance(actions, list) or not actions:
        return {}
    return _mapping(cast(list[Any], actions)[0])


def _channel_of(body: dict[str, Any]) -> str | None:
    return _string(_mapping(body.get("channel")).get("id"), _CHANNEL) or _string(
        _mapping(body.get("container")).get("channel_id"), _CHANNEL
    )


def _mapping(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _string(value: object, pattern: re.Pattern[str] | None = None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if pattern is not None and not pattern.match(value):
        return None
    return value
