"""UI-21 to UI-39 · The reply dialog and every private card of a draft (Design spec: replying).

One column of native sections and buttons. The member and the channel are Slack tokens
(`<@U…>`, `<#C…>`): the bot never fetches or keeps a display name. Texts the member wrote and
the text to be sent are `verbatim` sections, split like UI-04, so what the preview shows is what
the post will show. Every message has a fallback text that repeats the blocks (UI-36).
"""

import math
from collections.abc import Mapping, Sequence
from typing import Any, Final

from slack_translator.delivery.views.notices import APP_NAME, not_allowed_message
from slack_translator.delivery.views.ui_04_result import split_sections
from slack_translator.domain.drafts import (
    MAX_INPUT_CHARS,
    Draft,
    EditMetadata,
    Entry,
    InputProblem,
    ReplyTarget,
    encode_button,
    encode_metadata,
    outbound_text,
    target_name,
)
from slack_translator.domain.languages import ConfiguredLanguage
from slack_translator.domain.messages import PrivateMessage
from slack_translator.domain.reply_display import (
    Composer,
    DialogProblem,
    Gone,
    Notice,
    Rejection,
    Status,
)

REPLY_OPEN: Final = "reply_open"
REPLY_MODAL: Final = "reply_modal"
SOURCE_BLOCK: Final = "reply_source"
SOURCE_ACTION: Final = "source_text"
TARGET_BLOCK: Final = "reply_target"
TARGET_ACTION: Final = "target_language"

SEND: Final = "draft_send"
SEND_AGAIN: Final = "draft_send_again"
EDIT_SOURCE: Final = "draft_edit_source"
EDIT_TRANSLATION: Final = "draft_edit_translation"
TRANSLATION_MODAL: Final = "translation_edit"
TRANSLATION_BLOCK: Final = "edit_translation"
TRANSLATION_ACTION: Final = "translation_text"
CANCEL: Final = "draft_cancel"
RETRY: Final = "draft_retry"
VERIFY: Final = "draft_verify"
AUTHORIZE: Final = "draft_authorize"
DRAFT_ACTIONS: Final = (SEND, SEND_AGAIN, EDIT_SOURCE, EDIT_TRANSLATION, CANCEL, RETRY, VERIFY)

STATUS_TEXT: Final[Mapping[Status, str]] = {
    "translating": "Translating your reply…",
    "error": "An error has occurred…",
    "checking": "Checking the meaning of your translation…",
    "sending": "Sending…",
}
STALE_NOTE: Final = "This reply has changed. Review the latest version before sending."
REJECTIONS: Final[Mapping[str, str]] = {
    "not_in_channel": (
        "Slack couldn’t post your reply because you’re no longer in this channel. "
        "Check your channel access."
    ),
    "is_archived": "This channel is archived. Your reply wasn’t sent.",
    "channel_not_found": "Slack couldn’t find this channel. Check that you still have access.",
    "thread_locked": "This thread is locked. Your reply wasn’t sent.",
    "cannot_reply_to_message": "This thread is locked. Your reply wasn’t sent.",
}
OTHER_REJECTION: Final = "Slack rejected this reply. Check the destination before trying again."
NOTICES: Final[Mapping[Notice, str]] = {
    "dialog_not_opened_reply": "The dialog couldn’t open. Choose Reply again.",
    "dialog_not_opened_edit": "The dialog couldn’t open. Choose Edit original again.",
    "dialog_not_opened_translation": "The dialog couldn’t open. Choose Edit translation again.",
    "not_allowed": "",
    "no_languages": "There are no reply languages configured. Ask an app admin to add one.",
}


def reply_button(label_language: str | None, value: str) -> dict[str, Any]:
    """The Reply button on a private translation (UI-04, UI-21)."""
    label = f"Reply in {label_language}" if label_language else "Reply"
    return {
        "type": "button",
        "action_id": REPLY_OPEN,
        "text": {"type": "plain_text", "text": label},
        "value": value,
    }


VERIFY_FAILED: Final = (
    "We couldn’t verify this translation. You can send it as shown or choose Verify translation "
    "to try again."
)
VERIFY_STALE: Final = (
    "The text has changed since the last check. You can send this version or choose Verify "
    "translation to check it."
)


class SlackDraftPresenter:
    def __init__(
        self,
        languages: Sequence[ConfiguredLanguage],
        read_language: str,
        *,
        verify_button: bool,
        command: str = "/translate",
        posting: bool = True,
    ) -> None:
        self._languages = tuple(languages)
        # B-01: False when posting as a member is not set up (no token store). The preview then
        # has no Send, which could never work, and says why.
        self._posting = posting
        self._command = command  # CFG-25: the installed environment's command name
        self._read_language = read_language
        self._verify_button = verify_button  # CFG-24 only shows or hides it (decision 6)

    # --- UI-23, UI-24, UI-31, UI-32 -----------------------------------------------------------

    def preview(
        self,
        draft: Draft,
        *,
        thread_link: str | None,
        stale_note: bool = False,
        rejection: Rejection | None = None,
        permission_unchecked: bool = False,
    ) -> PrivateMessage:
        """UI-24 compact layout (0.5 · US-14), V1 to V10 of the Design spec.

        Blocks: notices, one context line (where it posts, under whose name, edited), the
        translation as the only full-size text, the original, the verification area, then the
        actions. The card has no heading (Slack shows "Only visible to you"); the fallback keeps
        it and the "Message to send:" label, because plain text has no size to mark the payload.
        """
        card = _Card()
        if draft.state == "failed":
            sentences = ["We couldn’t translate your reply."]
            if draft.failure == "too_long":
                sentences.append("The translation is too long. Shorten your original reply.")
            card.line(" ".join(sentences), plain=True)
            card.small_or_text("preview_original", "Your original", draft.source_text)
            card.actions(
                draft,
                [
                    (RETRY, "Retry translation", True),
                    (EDIT_SOURCE, "Edit original", False),
                    (CANCEL, "Cancel", False),
                ],
            )
            return card.message()

        unknown = draft.state == "unknown"
        if unknown:
            card.line(f"*{_UNKNOWN}*", fallback=_UNKNOWN)
            if draft.entry == "command":
                card.line(f"Check the latest messages in <#{draft.channel}>.")
        else:
            card.fallback_only(
                "Review your message" if draft.entry == "command" else "Review your reply"
            )
        if not self._posting:
            card.line(POSTING_OFF, plain=True, block_id="preview_posting_off")
        if stale_note:
            card.line(STALE_NOTE, plain=True)
        if rejection is not None:
            card.line(_rejection_text(rejection), plain=True)
        if permission_unchecked:
            card.line(_permission_unchecked(draft), plain=True)
        # Send again (UI-31) posts as the member too; only posting off offers nothing to post.
        self._destination(card, draft, thread_link, posts=self._posting or unknown)
        card.outbound(outbound_text(draft))
        card.small_or_text("preview_original", "Your original", draft.source_text)

        if unknown:
            card.actions(draft, [(SEND_AGAIN, "Send again", False), (CANCEL, "Cancel", False)])
            return card.message()
        editable = len(outbound_text(draft)) <= MAX_INPUT_CHARS
        if not editable:
            # Before the verification area, so that its warning stays last before the actions.
            card.line(TOO_LONG_TO_EDIT, plain=True)
        self._verification(card, draft)
        buttons = [(SEND, "Send", True)] if self._posting else []
        if self._verify_button:
            buttons.append((VERIFY, "Verify translation", False))
        if editable:
            buttons.append((EDIT_TRANSLATION, "Edit translation", False))
        buttons += [(EDIT_SOURCE, "Edit original", False), (CANCEL, "Cancel", False)]
        card.actions(draft, buttons)
        return card.message()

    def _verification(self, card: "_Card", draft: Draft) -> None:
        """Decision 6: the result area of UI-24 (block 4). Nothing when never asked for."""
        verification = draft.verification
        if verification is None or not self._verify_button:
            return
        if verification.status == "running":
            card.small(STATUS_TEXT["checking"], "preview_back_translation", plain=True)
        elif verification.status == "fresh" and verification.text is not None:
            language = target_name(
                str(draft.source_language or self._read_language), self._languages
            )
            card.small_or_text(
                "preview_back_translation", f"Back-translation · {language}", verification.text
            )
        elif verification.status == "failed":
            card.line(VERIFY_FAILED, plain=True, block_id="preview_back_translation")
        elif verification.status == "stale":
            card.line(VERIFY_STALE, plain=True, block_id="preview_back_translation")

    def _destination(
        self, card: "_Card", draft: Draft, thread_link: str | None, *, posts: bool
    ) -> None:
        """Block 1: language, destination, best-effort link, sender and edited state."""
        language = target_name(draft.target, self._languages)
        if draft.entry == "command":
            parts = [f"New {language} message", f"<#{draft.channel}>"]
            link_label = "View channel"
        else:
            parts = [f"{language} reply in thread", f"<#{draft.channel}>"]
            link_label = "View thread"
        if thread_link is not None:
            parts.append(f"<{thread_link}|{link_label}>")
        if posts:
            parts.append(POSTS_AS_YOU)
        if draft.edited:
            parts.append("Edited by you")
        card.small(SEPARATOR.join(parts), "preview_destination")

    # --- UI-27, UI-29, UI-30, UI-33 and notices -----------------------------------------------

    def authorize(self, draft: Draft, link: str | None) -> PrivateMessage:
        card = _Card()
        card.line(f"*Authorize posting as <@{draft.owner_id}>*")
        card.line(
            f"Allow {APP_NAME} to post replies you approve under your Slack name. "
            "After authorization, review this reply and choose Send.",
            plain=True,
        )
        return self._authorize_actions(card, draft, link)

    def save_failed(self, draft: Draft, link: str | None) -> PrivateMessage:
        card = _Card()
        card.line(SAVE_FAILED, plain=True)
        message = self._authorize_actions(card, draft, link)
        return PrivateMessage(text=SAVE_FAILED, blocks=message.blocks)

    def _authorize_actions(self, card: "_Card", draft: Draft, link: str | None) -> PrivateMessage:
        buttons: list[dict[str, Any]] = []
        names: list[str] = []
        if link is not None:
            buttons.append(
                {
                    "type": "button",
                    "action_id": AUTHORIZE,
                    "text": {"type": "plain_text", "text": "Authorize"},
                    "url": link,
                    "style": "primary",
                    "value": encode_button(draft.draft_id, draft.version),
                }
            )
            names.append("Authorize")
        buttons.append(_button(CANCEL, "Cancel", draft, primary=False))
        names.append("Cancel")
        card.raw_actions(buttons, names)
        return card.message()

    def status(self, status: Status) -> PrivateMessage:
        return _single(STATUS_TEXT[status])

    def sent(self, draft: Draft, link: str | None) -> PrivateMessage:
        card = _Card()
        card.line("*Sent*", fallback="Sent")
        where = (
            f"in <#{draft.channel}>"
            if draft.entry == "command"
            else f"in the thread in <#{draft.channel}>"
        )
        card.line(f"Posted as <@{draft.owner_id}> {where}.")
        if link is not None:
            label = "View sent message" if draft.entry == "command" else "View sent reply"
            card.line(f"<{link}|{label}>", fallback=label)
        return card.message()

    def gone(self, gone: Gone, *, entry: Entry | None, in_thread: bool) -> PrivateMessage:
        if gone == "sent":
            sentence = (
                "This message has already been sent."
                if entry == "command"
                else "This reply has already been sent."
            )
        elif gone == "cancelled":
            sentence = "This draft was cancelled."
        else:
            # Expiry or a restart forgets the draft and where it started, so one sentence fits
            # a reply and a /translate message alike (UI-33).
            sentence = DRAFT_GONE
        return _single(sentence)

    def command_help(self, targets: Sequence[ReplyTarget]) -> PrivateMessage:
        """UI-34, in reading order. The example uses the first configured language."""
        if not targets:
            return _single(NOTICES["no_languages"])
        sentences = [
            f'Use {self._command} "language" "message".',
            f"Available languages: {', '.join(t.name for t in targets)}.",
            f'Example: {self._command} "{targets[0].name}" "The blue box arrives on Tuesday."',
        ]
        return PrivateMessage(
            text="\n".join(sentences),
            blocks=[
                {"type": "section", "text": {"type": "plain_text", "text": sentence}}
                for sentence in sentences
            ],
        )

    def notice(self, notice: Notice) -> PrivateMessage:
        if notice == "not_allowed":
            return not_allowed_message()
        return _single(NOTICES[notice])

    # --- UI-21, UI-22, UI-25 · the dialog ------------------------------------------------------

    def composer(self, composer: Composer) -> dict[str, Any]:
        blocks: list[dict[str, Any]] = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"New message in <#{composer.channel}>"
                        if composer.top_level
                        else f"Reply in the thread in <#{composer.channel}>"
                    ),
                },
            }
        ]
        if composer.warn_edited:
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "plain_text",
                        "text": "Previewing again will replace your changes to the translation.",
                    },
                }
            )
        source: dict[str, Any] = {
            "type": "plain_text_input",
            "action_id": SOURCE_ACTION,
            "multiline": True,
            "max_length": 3000,
        }
        if composer.source_text is not None:
            source["initial_value"] = composer.source_text
        blocks.append(
            {
                "type": "input",
                "block_id": SOURCE_BLOCK,
                "label": {"type": "plain_text", "text": "Your reply"},
                "element": source,
            }
        )
        options = [_option(t.tag, t.name) for t in composer.targets]
        select: dict[str, Any] = {
            "type": "static_select",
            "action_id": TARGET_ACTION,
            "placeholder": {"type": "plain_text", "text": "Choose a language"},
            "options": options,
        }
        initial = next((o for o in options if o["value"] == composer.selected), None)
        if initial is not None:
            select["initial_option"] = initial
        blocks.append(
            {
                "type": "input",
                "block_id": TARGET_BLOCK,
                "label": {"type": "plain_text", "text": "Translate to"},
                "element": select,
            }
        )
        return {
            "type": "modal",
            "callback_id": REPLY_MODAL,
            "title": {
                "type": "plain_text",
                "text": "Edit original" if composer.edit else "Reply in thread",
            },
            "submit": {"type": "plain_text", "text": "Preview reply"},
            "close": {"type": "plain_text", "text": "Close"},
            "private_metadata": encode_metadata(composer.metadata),
            "blocks": blocks,
        }

    def translation_editor(self, draft: Draft) -> dict[str, Any]:
        """UI-26. The original is read-only context; the field holds the translation as the
        member would read it, so a control sequence REQ-13 made plain shows as typed."""
        language = target_name(draft.target, self._languages)
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Your original*"}},
            *(
                {"type": "section", "text": {"type": "plain_text", "text": chunk}}
                for chunk in split_sections(draft.source_text)
                if chunk.strip()
            ),
            {
                "type": "input",
                "block_id": TRANSLATION_BLOCK,
                "label": {"type": "plain_text", "text": f"Translation in {language}"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": TRANSLATION_ACTION,
                    "multiline": True,
                    "max_length": MAX_INPUT_CHARS,
                    "initial_value": _as_typed(outbound_text(draft)),
                },
            },
        ]
        return {
            "type": "modal",
            "callback_id": TRANSLATION_MODAL,
            "title": {"type": "plain_text", "text": "Edit translation"},
            "submit": {"type": "plain_text", "text": "Save changes"},
            "close": {"type": "plain_text", "text": "Close"},
            "private_metadata": encode_metadata(EditMetadata(draft.draft_id, draft.version)),
            "blocks": blocks,
        }

    def translation_errors(
        self, *, problem: InputProblem | None, dialog: DialogProblem | None = None
    ) -> Mapping[str, str]:
        if dialog == "stale":
            return {TRANSLATION_BLOCK: DRAFT_CHANGED}
        if dialog == "gone":
            return {TRANSLATION_BLOCK: DRAFT_EXPIRED}
        if problem == "blank":
            return {TRANSLATION_BLOCK: "Enter the translation."}
        if problem == "too_long":
            return {TRANSLATION_BLOCK: "Shorten the translation to 3,000 characters or fewer."}
        return {}

    def input_errors(
        self,
        *,
        source: InputProblem | None,
        target_missing: bool,
        dialog: DialogProblem | None = None,
    ) -> Mapping[str, str]:
        errors: dict[str, str] = {}
        if dialog == "stale":
            errors[SOURCE_BLOCK] = DRAFT_CHANGED
            return errors
        if dialog == "gone":
            errors[SOURCE_BLOCK] = DRAFT_EXPIRED
            return errors
        if source == "blank":
            errors[SOURCE_BLOCK] = "Enter your reply."
        elif source == "too_long":
            errors[SOURCE_BLOCK] = "Shorten your reply to 3,000 characters or fewer."
        if target_missing:
            errors[TARGET_BLOCK] = "Choose a language for your reply."
        return errors


_UNKNOWN: Final = "It may have been sent, check the thread."
DRAFT_CHANGED: Final = "This draft changed. Close this dialog and review the latest version."
DRAFT_EXPIRED: Final = "This draft has expired. Close this dialog and start again."
DRAFT_GONE: Final = (
    "This draft has expired. If you already chose Send, check the conversation for your message "
    "before starting a new draft."
)
TOO_LONG_TO_EDIT: Final = "To change this translation, shorten your original reply."
# B-01, Designer's 0.5 wording: the "Message to send" label it pointed to is gone from the card.
POSTING_OFF: Final = (
    "Sending from this preview is turned off. To post your message, copy the translation below "
    "and send it yourself in the conversation shown."
)
# Who posts, on the UI-24 context line. One constant, in case Federico prefers the member's name.
POSTS_AS_YOU: Final = "posts as you"
SEPARATOR: Final = " · "
# UI-24 compact layout: an original or back-translation with no line break and at most this many
# characters (after trimming) is a small context line; a longer one keeps its labelled block.
# About two lines of context text in a desktop thread pane; tune after the UX-R05 live check.
SHORT_TEXT_CHARS: Final = 150
# Slack's limit for one text object, in a context element as in a section.
TEXT_OBJECT_LIMIT: Final = 3000
PERMISSION_UNCHECKED: Final = (
    "We couldn’t check your permission to post. Wait a moment, then choose Send on your preview."
)
PERMISSION_UNCHECKED_AGAIN: Final = (
    "We couldn’t check your permission to post. Check the thread first. If your reply is "
    "missing, choose Send again."
)
PERMISSION_UNCHECKED_AGAIN_TOP: Final = (
    "We couldn’t check your permission to post. Check the channel first. If your message is "
    "missing, choose Send again."
)
SAVE_FAILED: Final = (
    "We couldn’t save your authorization. Your message is still a draft. "
    "Choose Authorize to try again or Cancel to discard it."
)


class _Card:
    """Blocks and the matching fallback lines, built in reading order (UI-36)."""

    def __init__(self) -> None:
        self._blocks: list[dict[str, Any]] = []
        self._fallback: list[str] = []

    def line(
        self,
        text: str,
        *,
        plain: bool = False,
        block_id: str | None = None,
        fallback: str | None = None,
    ) -> None:
        block: dict[str, Any] = {
            "type": "section",
            "text": {"type": "plain_text" if plain else "mrkdwn", "text": text},
        }
        if block_id is not None:
            block["block_id"] = block_id
        self._blocks.append(block)
        self._fallback.append(fallback if fallback is not None else text)

    def fallback_only(self, text: str) -> None:
        """A line only the fallback carries: the heading the card no longer shows (UI-36)."""
        self._fallback.append(text)

    def small(self, text: str, block_id: str, *, plain: bool = False) -> None:
        """A context line in small text. Over Slack's text limit it falls back to an ordinary
        section, so nothing is ever cut."""
        if len(text) > TEXT_OBJECT_LIMIT:
            self.line(text, plain=plain, block_id=block_id)
            return
        element: dict[str, Any] = {"type": "plain_text" if plain else "mrkdwn", "text": text}
        self._blocks.append({"type": "context", "block_id": block_id, "elements": [element]})
        self._fallback.append(text)

    def small_or_text(self, block_id: str, label: str, body: str) -> None:
        """A member's text or a back-translation: `{label}: {text}` in one small `verbatim`
        context line when short, else a labelled block of `verbatim` sections."""
        trimmed = body.strip()
        if "\n" in trimmed or len(trimmed) > SHORT_TEXT_CHARS:
            self._labelled(block_id, label, body)
            return
        line = f"{label}: {trimmed}"
        self._blocks.append(
            {
                "type": "context",
                "block_id": block_id,
                "elements": [{"type": "mrkdwn", "text": line, "verbatim": True}],
            }
        )
        self._fallback.append(line)

    def _labelled(self, block_id: str, label: str, body: str) -> None:
        self._blocks.append(
            {
                "type": "section",
                "block_id": block_id,
                "text": {"type": "mrkdwn", "text": f"*{label}*"},
            }
        )
        self._blocks.extend(_verbatim_sections(body))
        self._fallback.append(f"{label}:\n{body}")

    def outbound(self, body: str) -> None:
        """Block 2: only the text that will be posted (decision 7), with no label. The first
        section carries `preview_outbound`; a long text continues in further sections."""
        sections = _verbatim_sections(body)
        if sections:
            sections[0] = {"block_id": "preview_outbound", **sections[0]}
        self._blocks.extend(sections)
        self._fallback.append(f"Message to send:\n{body}")

    def actions(self, draft: Draft, buttons: list[tuple[str, str, bool]]) -> None:
        self.raw_actions(
            [_button(action, label, draft, primary=primary) for action, label, primary in buttons],
            [label for _, label, _ in buttons],
        )

    def raw_actions(self, elements: list[dict[str, Any]], names: list[str]) -> None:
        self._blocks.append(
            {"type": "actions", "block_id": "preview_actions", "elements": elements}
        )
        self._fallback.append(" · ".join(names))

    def message(self) -> PrivateMessage:
        return PrivateMessage(text="\n".join(self._fallback), blocks=self._blocks)


def _button(action_id: str, label: str, draft: Draft, *, primary: bool) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button",
        "action_id": action_id,
        "text": {"type": "plain_text", "text": label},
        "value": encode_button(draft.draft_id, draft.version),
    }
    if primary:
        button["style"] = "primary"
    if action_id == SEND_AGAIN:
        in_thread = draft.entry != "command"
        body = (
            "Check the thread first. If your reply is already there, sending again will post "
            "it twice."
            if in_thread
            else "Check the channel first. If your message is already there, sending again "
            "will post it twice."
        )
        button["confirm"] = {
            "title": {"type": "plain_text", "text": "Send again?"},
            "text": {"type": "plain_text", "text": body},
            "confirm": {"type": "plain_text", "text": "Send again"},
            "deny": {"type": "plain_text", "text": "Go back"},
        }
    return button


def _verbatim_sections(body: str) -> list[dict[str, Any]]:
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": chunk, "verbatim": True}}
        for chunk in split_sections(body)
        if chunk.strip()
    ]


def _option(value: str, name: str) -> dict[str, Any]:
    return {"text": {"type": "plain_text", "text": name}, "value": value}


def _single(sentence: str) -> PrivateMessage:
    return PrivateMessage(
        text=sentence,
        blocks=[{"type": "section", "text": {"type": "plain_text", "text": sentence}}],
    )


def _permission_unchecked(draft: Draft) -> str:
    """UI-29 and UI-31: the token store could not be read. After an unclear send the reply may
    already be there, so the sentence never claims it was not sent."""
    if draft.state != "unknown":
        return PERMISSION_UNCHECKED
    if draft.entry == "command":
        return PERMISSION_UNCHECKED_AGAIN_TOP
    return PERMISSION_UNCHECKED_AGAIN


def _as_typed(text: str) -> str:
    """The stored translation shows a control sequence REQ-13 made plain as `&lt;…&gt;`. In the
    edit field the member sees `<…>`; saving runs REQ-13 again, so it stays plain."""
    return text.replace("&lt;", "<").replace("&gt;", ">")


def _rejection_text(rejection: Rejection) -> str:
    if rejection.slack_error == "ratelimited":
        seconds = math.ceil(rejection.retry_after) if rejection.retry_after else 30
        unit = "second" if seconds == 1 else "seconds"
        return f"Slack is busy. Wait {seconds} {unit}, then choose Send on your preview."
    return REJECTIONS.get(rejection.slack_error, OTHER_REJECTION)
