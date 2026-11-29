# pyright: basic
"""SLK-05 · The reply flow's listeners: Reply, the reply dialog and the draft buttons.

Buttons acknowledge first (REQ-01). The dialog submission is the one exception Slack itself
makes: its acknowledgement carries the field errors, so the checks and the validation run inside
Slack's 3 seconds and nothing slow happens before it (FLOW-04 step 3).
"""

import asyncio
import re
import uuid
from typing import Any, Final

from slack_bolt.async_app import AsyncAck, AsyncApp

from slack_translator.actions.reply_to_draft import Accepted, Invalid, ReplyToDraft
from slack_translator.delivery.listeners.context import ListenerContext
from slack_translator.delivery.reply_payloads import (
    parse_command,
    parse_draft_click,
    parse_reply_open,
    parse_submission,
    parse_translation_submission,
)
from slack_translator.delivery.views.reply_cards import (
    AUTHORIZE,
    DRAFT_ACTIONS,
    REPLY_MODAL,
    REPLY_OPEN,
    TRANSLATION_MODAL,
)
from slack_translator.domain.call_context import correlation_scope

# The checks and validation must leave room inside Slack's 3 seconds for the answer itself.
SUBMIT_LIMIT: Final = 2.5
DRAFT_BUTTONS: Final = re.compile("^(" + "|".join(DRAFT_ACTIONS) + ")$")
NAMES: Final = (REPLY_OPEN, REPLY_MODAL, TRANSLATION_MODAL, "draft_*", AUTHORIZE)


def register(
    app: AsyncApp, context: ListenerContext, reply: ReplyToDraft, command: str = "/translate"
) -> None:
    @app.command(command)
    async def translate_command(ack: AsyncAck, body: dict[str, Any]) -> None:
        # FLOW-09: an empty acknowledgement, so Slack shows nothing; the preview follows.
        started = context.clock.now()
        await ack()
        context.telemetry.ack_observed(kind="action", seconds=context.clock.now() - started)
        invocation = parse_command(body, correlation_id=uuid.uuid4().hex)
        if invocation is None:
            context.telemetry.internal_error(exception_type="InvalidPayload", correlation_id=None)
            return
        with correlation_scope(invocation.correlation_id):
            await context.registry.run(reply.command(invocation))

    @app.action(REPLY_OPEN)
    async def reply_open(ack: AsyncAck, body: dict[str, Any]) -> None:
        started = context.clock.now()
        await ack()
        context.telemetry.ack_observed(kind="action", seconds=context.clock.now() - started)
        request = parse_reply_open(body, correlation_id=uuid.uuid4().hex)
        if request is None:
            context.telemetry.internal_error(exception_type="InvalidPayload", correlation_id=None)
            return
        with correlation_scope(request.correlation_id):
            await context.registry.run(reply.open_reply(request))

    @app.view(REPLY_MODAL)
    async def reply_modal(ack: AsyncAck, body: dict[str, Any]) -> None:
        submission = parse_submission(body, correlation_id=uuid.uuid4().hex)
        if submission is None:
            await ack()
            context.telemetry.internal_error(exception_type="InvalidPayload", correlation_id=None)
            return
        with correlation_scope(submission.correlation_id):
            try:
                async with asyncio.timeout(SUBMIT_LIMIT):
                    result = await reply.submit(submission)
            except TimeoutError:
                await ack()
                return
            if isinstance(result, Invalid):
                await ack(response_action="errors", errors=result.errors)
                return
            await ack()
            if isinstance(result, Accepted):
                await context.registry.run(
                    reply.prepare(result.draft_id, result.version, first=result.first)
                )

    @app.view(TRANSLATION_MODAL)
    async def translation_edit(ack: AsyncAck, body: dict[str, Any]) -> None:
        submission = parse_translation_submission(body, correlation_id=uuid.uuid4().hex)
        if submission is None:
            await ack()
            context.telemetry.internal_error(exception_type="InvalidPayload", correlation_id=None)
            return
        with correlation_scope(submission.correlation_id):
            try:
                async with asyncio.timeout(SUBMIT_LIMIT):
                    result = await reply.submit_translation(submission)
            except TimeoutError:
                await ack()
                return
            if isinstance(result, Invalid):
                await ack(response_action="errors", errors=result.errors)
                return
            await ack()
            if isinstance(result, Accepted):
                await context.registry.run(reply.show_edited(result.draft_id, result.version))

    @app.action(DRAFT_BUTTONS)
    async def draft_button(ack: AsyncAck, body: dict[str, Any]) -> None:
        started = context.clock.now()
        await ack()
        context.telemetry.ack_observed(kind="action", seconds=context.clock.now() - started)
        click = parse_draft_click(body, correlation_id=uuid.uuid4().hex)
        if click is None:
            context.telemetry.internal_error(exception_type="InvalidPayload", correlation_id=None)
            return
        with correlation_scope(click.correlation_id):
            await context.registry.run(reply.click(click))

    @app.action(AUTHORIZE)
    async def draft_authorize(ack: AsyncAck) -> None:
        # A link button: the browser does the work. Slack still sends the click (SLK-05).
        await ack()
