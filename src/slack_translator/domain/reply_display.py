"""What a member is shown while replying (Design spec: replying, UI-21 to UI-39).

`actions/` asks for a card by meaning; `delivery/views` owns the wording and the Block Kit layout
(ADR-003). Nothing here carries Slack wording.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from slack_translator.domain.drafts import (
    DialogMetadata,
    Draft,
    Entry,
    InputProblem,
    ReplyTarget,
)
from slack_translator.domain.messages import PrivateMessage

Status = Literal["translating", "error", "checking", "sending"]
Gone = Literal["sent", "cancelled", "expired"]
Notice = Literal[
    "dialog_not_opened_reply",
    "dialog_not_opened_edit",
    "dialog_not_opened_translation",
    "not_allowed",
    "no_languages",
]
DialogProblem = Literal["stale", "gone"]


@dataclass(frozen=True, slots=True)
class Rejection:
    """UI-32: why Slack said no, kept with the preview until the next action."""

    slack_error: str
    retry_after: float | None = None


@dataclass(frozen=True, slots=True)
class Composer:
    """UI-21 and UI-25: the reply dialog, new or for Edit original."""

    metadata: DialogMetadata
    channel: str
    targets: Sequence[ReplyTarget]
    selected: str | None
    source_text: str | None = None
    edit: bool = False
    warn_edited: bool = False
    top_level: bool = False  # a /translate draft: a new message, not a thread reply


class DraftPresenter(Protocol):
    def preview(
        self,
        draft: Draft,
        *,
        thread_link: str | None,
        stale_note: bool = False,
        rejection: Rejection | None = None,
        permission_unchecked: bool = False,
    ) -> PrivateMessage:
        """The card for the draft's current state: UI-24 when `ready`, with the verification
        area of decision 6, UI-23 when `failed`, UI-31 when `unknown`. `stale_note` adds UI-29's
        note; `rejection` UI-32's sentence; `permission_unchecked` UI-29's notice when the
        token store could not be read, worded for Send or for Send again."""
        ...

    def authorize(self, draft: Draft, link: str | None) -> PrivateMessage:
        """UI-27. Without a link only Cancel is offered."""
        ...

    def save_failed(self, draft: Draft, link: str | None) -> PrivateMessage:
        """UI-28: the token could not be stored; Authorize again with a fresh link, or Cancel."""
        ...

    def status(self, status: Status) -> PrivateMessage: ...

    def sent(self, draft: Draft, link: str | None) -> PrivateMessage:
        """UI-30."""
        ...

    def gone(self, gone: Gone, *, entry: Entry | None, in_thread: bool) -> PrivateMessage:
        """UI-33."""
        ...

    def notice(self, notice: Notice) -> PrivateMessage: ...

    def command_help(self, targets: Sequence[ReplyTarget]) -> PrivateMessage:
        """UI-34: how to use the command, with the current customer languages."""
        ...

    def composer(self, composer: Composer) -> dict[str, Any]:
        """The modal view (UI-21, UI-25)."""
        ...

    def translation_editor(self, draft: Draft) -> dict[str, Any]:
        """UI-26: the Edit translation dialog for the draft's current version (0.4)."""
        ...

    def translation_errors(
        self, *, problem: InputProblem | None, dialog: DialogProblem | None = None
    ) -> Mapping[str, str]:
        """UI-22 and UI-33's inline errors for the Edit translation dialog."""
        ...

    def input_errors(
        self,
        *,
        source: InputProblem | None,
        target_missing: bool,
        dialog: DialogProblem | None = None,
    ) -> Mapping[str, str]:
        """UI-22 and UI-33's inline errors, keyed by the input block they belong to."""
        ...
