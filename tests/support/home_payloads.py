"""The Home tab's Slack payloads as Slack sends them (0.5). Made-up identifiers only.

home_opened(user)                          `app_home_opened` on the Home tab
row_click(op, code, user=...)              a row menu option (SLK-06 value)
add_click(user=...)                        the Add language button
add_submission(code, role, user=...)       the Add language dialog's view_submission
remove_submission(code, user=...)          the Remove language dialog's view_submission
"""

from typing import Any, Literal

from slack_translator.domain.home_tab import encode_row_value
from slack_translator.domain.languages import LanguageCode
from tests.support.payloads import HOME, MEMBER

TRIGGER = "13345224609.738474920.8088930838d88f008e0"


def home_opened(
    user: str = MEMBER, *, tab: str = "home", event_id: str = "Ev0HOME0001"
) -> dict[str, Any]:
    return {
        "token": "unused",
        "team_id": HOME,
        "api_app_id": "A0APP",
        "type": "event_callback",
        "event_id": event_id,
        "event_time": 1795478400,
        "event": {
            "type": "app_home_opened",
            "user": user,
            "channel": "D0HOME0001",
            "tab": tab,
            "event_ts": "1795478400.000100",
        },
    }


def _block_action(user: str, action: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "team": {"id": HOME},
        "user": {"id": user, "team_id": HOME},
        "container": {"type": "view", "view_id": "V0HOME"},
        "view": {"id": "V0HOME", "type": "home"},
        "trigger_id": TRIGGER,
        "actions": [action],
    }


def row_click(
    op: Literal["to_team", "to_customer", "remove"],
    code: str,
    *,
    user: str = MEMBER,
    value: str | None = None,
) -> dict[str, Any]:
    raw = value if value is not None else encode_row_value(op, LanguageCode(code))
    return _block_action(
        user,
        {
            "action_id": "settings_row",
            "block_id": f"language_row_{code}",
            "type": "overflow",
            "selected_option": {"text": {"type": "plain_text", "text": op}, "value": raw},
        },
    )


def add_click(*, user: str = MEMBER) -> dict[str, Any]:
    return _block_action(
        user, {"action_id": "settings_add", "block_id": "settings_add", "type": "button"}
    )


def _submission(user: str, callback_id: str, metadata: str, values: dict[str, Any]) -> dict:
    return {
        "type": "view_submission",
        "team": {"id": HOME},
        "user": {"id": user, "team_id": HOME},
        "view": {
            "id": "V0DIALOG",
            "type": "modal",
            "callback_id": callback_id,
            "private_metadata": metadata,
            "state": {"values": values},
        },
    }


def add_submission(code: str, role: str = "customer", *, user: str = MEMBER) -> dict[str, Any]:
    return _submission(
        user,
        "language_add",
        "",
        {
            "language_pick": {
                "language": {"type": "static_select", "selected_option": {"value": code}}
            },
            "language_role": {
                "role": {"type": "radio_buttons", "selected_option": {"value": role}}
            },
        },
    )


def remove_submission(code: str, *, user: str = MEMBER) -> dict[str, Any]:
    return _submission(user, "language_remove", code, {})
