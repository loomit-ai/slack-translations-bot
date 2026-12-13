# pyright: basic
"""FLOW-12 to FLOW-14 · The Home tab's listeners (21.18): the tab opening, the row menu, Add
language and the two dialogs.

Buttons and menus acknowledge first (REQ-01). The Add dialog's submission is answered inside
Slack's 3 seconds from memory and cached facts only (D-2); the Remove dialog closes at once.
Every save and every publish happens after the acknowledgement, in the background.
"""

import asyncio
import uuid
from typing import Any, Final

from slack_bolt.async_app import AsyncAck, AsyncApp

from slack_translator.actions.change_languages import AddAccepted, AddRejected, ChangeLanguages
from slack_translator.delivery.listeners.context import ListenerContext
from slack_translator.delivery.views.home_tab import (
    ADD_BUTTON,
    ADD_DIALOG,
    PICK_ACTION,
    PICK_BLOCK,
    REMOVE_DIALOG,
    ROLE_ACTION,
    ROLE_BLOCK,
    ROW_MENU,
)
from slack_translator.domain.call_context import correlation_scope
from slack_translator.domain.home_tab import parse_code, parse_role, parse_row_value
from slack_translator.domain.language_settings import ChangeRequest

OPENED: Final = "app_home_opened"
NAMES: Final = (OPENED, ROW_MENU, ADD_BUTTON, ADD_DIALOG, REMOVE_DIALOG)
# The checks must leave room inside Slack's 3 seconds for the answer itself.
SUBMIT_LIMIT: Final = 2.5


def register(app: AsyncApp, context: ListenerContext, settings: ChangeLanguages) -> None:
    @app.event(OPENED)
    async def app_home_opened(event: dict[str, Any]) -> None:
        # Bolt acknowledges events before it runs the listener. Only the Home tab is ours.
        user = _user_of_event(event)
        if event.get("tab") != "home" or user is None:
            return
        correlation_id = uuid.uuid4().hex
        with correlation_scope(correlation_id):
            await context.registry.run(settings.show(user, correlation_id=correlation_id))

    @app.action(ROW_MENU)
    async def settings_row(ack: AsyncAck, body: dict[str, Any]) -> None:
        started = context.clock.now()
        await ack()
        context.telemetry.ack_observed(kind="action", seconds=context.clock.now() - started)
        correlation_id = uuid.uuid4().hex
        user = _user_of(body)
        request = parse_row_value(_selected_value(body))
        if user is None or request is None:
            # REQ-19: anything but SLK-06 is ignored without output, and counted.
            context.telemetry.internal_error(
                exception_type="InvalidPayload", correlation_id=correlation_id
            )
            return
        with correlation_scope(correlation_id):
            if request.action == "remove":
                trigger = body.get("trigger_id")
                if not isinstance(trigger, str):
                    context.telemetry.internal_error(
                        exception_type="InvalidPayload", correlation_id=correlation_id
                    )
                    return
                # The dialog must open while the trigger ID is valid: not as background work.
                await settings.open_remove(
                    user, request.code, trigger, correlation_id=correlation_id
                )
                return
            await context.registry.run(
                settings.change(user, request, correlation_id=correlation_id)
            )

    @app.action(ADD_BUTTON)
    async def settings_add(ack: AsyncAck, body: dict[str, Any]) -> None:
        started = context.clock.now()
        await ack()
        context.telemetry.ack_observed(kind="action", seconds=context.clock.now() - started)
        correlation_id = uuid.uuid4().hex
        user = _user_of(body)
        trigger = body.get("trigger_id")
        if user is None or not isinstance(trigger, str):
            context.telemetry.internal_error(
                exception_type="InvalidPayload", correlation_id=correlation_id
            )
            return
        with correlation_scope(correlation_id):
            await settings.open_add(user, trigger, correlation_id=correlation_id)

    @app.view(ADD_DIALOG)
    async def language_add(ack: AsyncAck, body: dict[str, Any]) -> None:
        correlation_id = uuid.uuid4().hex
        user = _user_of(body)
        if user is None:
            await ack()
            context.telemetry.internal_error(
                exception_type="InvalidPayload", correlation_id=correlation_id
            )
            return
        code, role = _add_fields(body)
        with correlation_scope(correlation_id):
            try:
                async with asyncio.timeout(SUBMIT_LIMIT):
                    result = await settings.check_add(
                        user, code, role, correlation_id=correlation_id
                    )
            except TimeoutError:
                # The lookup was slow: close the dialog and let the background path decide. Its
                # fresh admin check and the store's rules still apply, and a notice follows.
                parsed_code, parsed_role = parse_code(code), parse_role(role)
                result = (
                    AddAccepted(ChangeRequest(action="add", code=parsed_code, role=parsed_role))
                    if parsed_code is not None and parsed_role is not None
                    else None
                )
            if isinstance(result, AddRejected):
                await ack(response_action="errors", errors=result.errors)
                return
            await ack()
            if isinstance(result, AddAccepted):
                await context.registry.run(
                    settings.change(user, result.request, correlation_id=correlation_id)
                )

    @app.view(REMOVE_DIALOG)
    async def language_remove(ack: AsyncAck, body: dict[str, Any]) -> None:
        # No inputs, so no errors: it always closes at once (UI-46).
        await ack()
        correlation_id = uuid.uuid4().hex
        user = _user_of(body)
        code = parse_code((body.get("view") or {}).get("private_metadata"))
        if user is None or code is None:
            context.telemetry.internal_error(
                exception_type="InvalidPayload", correlation_id=correlation_id
            )
            return
        with correlation_scope(correlation_id):
            await context.registry.run(
                settings.change(
                    user, ChangeRequest(action="remove", code=code), correlation_id=correlation_id
                )
            )


def _user_of(body: dict[str, Any]) -> str | None:
    user = (body.get("user") or {}).get("id")
    return user if isinstance(user, str) and user else None


def _user_of_event(event: dict[str, Any]) -> str | None:
    user = event.get("user")
    return user if isinstance(user, str) and user else None


def _selected_value(body: dict[str, Any]) -> object:
    actions = body.get("actions") or []
    if not actions or not isinstance(actions[0], dict):
        return None
    return (actions[0].get("selected_option") or {}).get("value")


def _add_fields(body: dict[str, Any]) -> tuple[object, object]:
    values = ((body.get("view") or {}).get("state") or {}).get("values") or {}
    pick = ((values.get(PICK_BLOCK) or {}).get(PICK_ACTION) or {}).get("selected_option") or {}
    role = ((values.get(ROLE_BLOCK) or {}).get(ROLE_ACTION) or {}).get("selected_option") or {}
    return pick.get("value"), role.get("value")
