"""ADR-009 · `DraftStore` in the memory of one process (pending decision 12: drafts in memory).

Every method is synchronous and has no `await`, so in one asyncio process a check and the change
it allows happen together: that is what makes `claim` post once for a double click. A shared
store would be a second adapter with compare-and-set on `version` and `state` (IF-06).

Lifetime (20.3): a draft expires `ttl` after the owner's last action. At most 5 drafts per owner
and 500 in all; beyond that the least recently touched one goes. A finished draft is remembered
as its outcome only, without any text, until it would have expired. `sweep` removes expired
text; the app calls it at least once a minute, and every method sweeps too.
"""

import dataclasses
from collections.abc import Callable
from typing import Final, Literal

from slack_translator.domain.drafts import (
    Draft,
    DraftRefusal,
    DraftState,
    Entry,
    FailureReason,
    Finished,
    Verification,
)
from slack_translator.domain.languages import LanguageCode
from slack_translator.domain.messages import ResponseUrl

MAX_PER_OWNER: Final = 5
MAX_TOTAL: Final = 500
_BUSY: Final = ("preparing", "sending")
_CANCELLABLE: Final = ("preparing", "ready", "failed", "unknown")


class MemoryDraftStore:
    def __init__(
        self,
        now: Callable[[], float],
        ttl: float,
        *,
        max_per_owner: int = MAX_PER_OWNER,
        max_total: int = MAX_TOTAL,
    ) -> None:
        self._now = now
        self._ttl = ttl
        self._max_per_owner = max_per_owner
        self._max_total = max_total
        self._drafts: dict[str, Draft] = {}
        self._finished: dict[str, tuple[Finished, float, str, Entry]] = {}

    def create(self, draft: Draft) -> None:
        self.sweep()
        stored = dataclasses.replace(draft, touched_at=self._now())
        owned = [d for d in self._drafts.values() if d.owner_id == draft.owner_id]
        if len(owned) >= self._max_per_owner:
            self._evict(owned)
        if len(self._drafts) >= self._max_total:
            self._evict(list(self._drafts.values()))
        self._drafts[stored.draft_id] = stored

    def get(self, draft_id: str) -> Draft | Finished | None:
        self.sweep()
        draft = self._drafts.get(draft_id)
        if draft is not None:
            return dataclasses.replace(draft)
        finished = self._finished.get(draft_id)
        return finished[0] if finished is not None else None

    def owner_of(self, draft_id: str) -> str | None:
        """Whose draft this is or was, while the store remembers it (REQ-15 on finished drafts)."""
        self.sweep()
        draft = self._drafts.get(draft_id)
        if draft is not None:
            return draft.owner_id
        finished = self._finished.get(draft_id)
        return finished[2] if finished is not None else None

    def entry_of(self, draft_id: str) -> Entry | None:
        self.sweep()
        draft = self._drafts.get(draft_id)
        if draft is not None:
            return draft.entry
        finished = self._finished.get(draft_id)
        return finished[3] if finished is not None else None

    def begin_change(
        self,
        draft_id: str,
        owner_id: str,
        version: int,
        *,
        source_text: str | None = None,
        target: str | None = None,
    ) -> Draft | DraftRefusal:
        draft = self._owned(draft_id, owner_id)
        if isinstance(draft, str):
            return draft
        if draft.version != version:
            return "stale"
        if draft.state in _BUSY:
            return "busy"
        if source_text is not None:
            draft.source_text = source_text
            draft.source_language = None
            draft.translated_text = None
            draft.edited = False
        if target is not None:
            draft.target = target
        if draft.verification is not None:
            # Fresh only for the version it was asked for; the text of a stale one is not kept.
            draft.verification = Verification(draft.version, "stale", None)
        draft.version += 1
        draft.state = "preparing"
        draft.failure = None
        draft.touched_at = self._now()
        return dataclasses.replace(draft)

    def complete(
        self,
        draft_id: str,
        version: int,
        *,
        state: DraftState,
        translated_text: str | None,
        edited: bool,
        failure: FailureReason | None = None,
        source_language: LanguageCode | None = None,
    ) -> bool:
        self.sweep()
        draft = self._drafts.get(draft_id)
        if draft is None or draft.version != version or draft.state != "preparing":
            return False
        draft.state = state
        draft.translated_text = translated_text
        draft.edited = edited
        draft.failure = failure
        if source_language is not None:
            draft.source_language = source_language
        return True

    def begin_verification(
        self, draft_id: str, owner_id: str, version: int
    ) -> Draft | DraftRefusal:
        draft = self._owned(draft_id, owner_id)
        if isinstance(draft, str):
            return draft
        if draft.version != version:
            return "stale"
        if draft.state != "ready":
            return "busy" if draft.state in _BUSY else "not_ready"
        earlier = draft.verification
        if earlier is not None and earlier.status == "running" and earlier.version == version:
            return "busy"
        warning = earlier.warning() if earlier is not None else None
        draft.verification = Verification(version, "running", None, earlier=warning)
        draft.touched_at = self._now()
        return dataclasses.replace(draft)

    def complete_verification(self, draft_id: str, version: int, text: str | None) -> bool:
        self.sweep()
        draft = self._drafts.get(draft_id)
        if (
            draft is None
            or draft.state != "ready"
            or draft.version != version
            or draft.verification is None
            or draft.verification.status != "running"
            or draft.verification.version != version
        ):
            return False
        draft.verification = (
            Verification(version, "fresh", text)
            if text is not None
            else Verification(version, "failed", None)
        )
        return True

    def claim(
        self,
        draft_id: str,
        owner_id: str,
        version: int,
        from_state: Literal["ready", "unknown"],
    ) -> Draft | DraftRefusal:
        draft = self._owned(draft_id, owner_id)
        if isinstance(draft, str):
            return draft
        if draft.version != version:
            return "stale"
        if draft.state in _BUSY:
            return "busy"
        if draft.state != from_state:
            return "not_ready"
        draft.state = "sending"
        draft.touched_at = self._now()
        return dataclasses.replace(draft)

    def release(self, draft_id: str, to_state: Literal["ready", "unknown"]) -> None:
        draft = self._drafts.get(draft_id)
        if draft is not None and draft.state == "sending":
            draft.state = to_state

    def finish(self, draft_id: str, outcome: Finished) -> None:
        draft = self._drafts.pop(draft_id, None)
        if draft is None:
            return
        self._finished[draft_id] = (
            outcome,
            draft.touched_at + self._ttl,
            draft.owner_id,
            draft.entry,
        )

    def cancel(self, draft_id: str, owner_id: str) -> Finished | DraftRefusal:
        draft = self._owned(draft_id, owner_id)
        if isinstance(draft, str):
            return draft
        if draft.state not in _CANCELLABLE:
            return "busy"
        self.finish(draft_id, "cancelled")
        return "cancelled"

    def note_response_url(self, draft_id: str, url: ResponseUrl) -> None:
        draft = self._drafts.get(draft_id)
        if draft is not None:
            draft.response_url = url
            draft.touched_at = self._now()

    def open_count(self) -> int:
        self.sweep()
        return len(self._drafts)

    def sweep(self) -> None:
        """Drop expired drafts and expired outcomes. A draft being sent is never dropped: the
        post is bounded (10 seconds) and its outcome must find the draft."""
        now = self._now()
        for draft_id in [
            key
            for key, draft in self._drafts.items()
            if draft.state != "sending" and now - draft.touched_at >= self._ttl
        ]:
            del self._drafts[draft_id]
        for draft_id in [
            key for key, (_, until, _owner, _entry) in self._finished.items() if now >= until
        ]:
            del self._finished[draft_id]

    def _owned(self, draft_id: str, owner_id: str) -> Draft | DraftRefusal:
        self.sweep()
        draft = self._drafts.get(draft_id)
        if draft is None:
            finished = self._finished.get(draft_id)
            if finished is None:
                return "missing"
            return finished[0] if finished[2] == owner_id else "not_owner"
        if draft.owner_id != owner_id:
            return "not_owner"
        return draft

    def _evict(self, candidates: list[Draft]) -> None:
        idle = [draft for draft in candidates if draft.state != "sending"]
        if idle:
            oldest = min(idle, key=lambda draft: draft.touched_at)
            del self._drafts[oldest.draft_id]
