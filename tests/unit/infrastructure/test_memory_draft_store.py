"""ADR-009 · The in-memory draft store: versions, the claim, verification and lifetime."""

from tests.support.fake_ports import FakeClock
from tests.unit.domain.test_drafts import draft

from slack_translator.domain.drafts import Verification
from slack_translator.domain.messages import ResponseUrl
from slack_translator.infrastructure.memory_draft_store import MemoryDraftStore

TTL = 1800.0
OWNER = "U0MEMBER"


def store(clock: FakeClock | None = None, **limits: int) -> tuple[MemoryDraftStore, FakeClock]:
    clock = clock or FakeClock()
    return MemoryDraftStore(clock.now, TTL, **limits), clock


def make(draft_id: str = "A" * 22, **changes: object):  # type: ignore[no-untyped-def]
    return draft(draft_id=draft_id, **changes)


def test_a_double_click_claims_once() -> None:
    s, _ = store()
    s.create(make())

    first = s.claim("A" * 22, OWNER, 1, "ready")
    second = s.claim("A" * 22, OWNER, 1, "ready")

    assert not isinstance(first, str) and first.state == "sending"
    assert second == "busy"


def test_claim_refusals() -> None:
    s, _ = store()
    s.create(make())
    assert s.claim("A" * 22, "U0OTHER", 1, "ready") == "not_owner"
    assert s.claim("A" * 22, OWNER, 2, "ready") == "stale"
    assert s.claim("A" * 22, OWNER, 1, "unknown") == "not_ready"
    assert s.claim("B" * 22, OWNER, 1, "ready") == "missing"


def test_send_again_claims_only_from_unknown() -> None:
    s, _ = store()
    s.create(make())
    s.claim("A" * 22, OWNER, 1, "ready")
    s.release("A" * 22, "unknown")

    assert s.claim("A" * 22, OWNER, 1, "ready") == "not_ready"
    claimed = s.claim("A" * 22, OWNER, 1, "unknown")
    assert not isinstance(claimed, str) and claimed.state == "sending"


def test_a_change_raises_the_version_and_makes_old_buttons_stale() -> None:
    s, _ = store()
    s.create(make(verification=Verification(1, "fresh", "back")))

    changed = s.begin_change("A" * 22, OWNER, 1, source_text="New words", target="ru")

    assert not isinstance(changed, str)
    assert (changed.version, changed.state, changed.source_text, changed.target) == (
        2,
        "preparing",
        "New words",
        "ru",
    )
    assert changed.translated_text is None and changed.source_language is None
    assert changed.verification == Verification(1, "stale", None)
    assert s.claim("A" * 22, OWNER, 1, "ready") == "stale"
    assert s.begin_change("A" * 22, OWNER, 2) == "busy"


def test_a_late_result_for_an_older_version_is_dropped() -> None:
    s, _ = store()
    s.create(make(state="preparing", translated_text=None))
    s.complete("A" * 22, 1, state="failed", translated_text=None, edited=False, failure="error")
    s.begin_change("A" * 22, OWNER, 1)

    assert not s.complete("A" * 22, 1, state="ready", translated_text="old", edited=False)
    assert s.complete(
        "A" * 22, 2, state="ready", translated_text="new", edited=False, source_language=None
    )
    current = s.get("A" * 22)
    assert not isinstance(current, str) and current is not None
    assert (current.state, current.translated_text, current.failure) == ("ready", "new", None)


def test_verification_runs_beside_a_ready_draft_and_never_blocks_send() -> None:
    s, _ = store()
    s.create(make())

    running = s.begin_verification("A" * 22, OWNER, 1)
    assert not isinstance(running, str) and running.state == "ready"
    assert s.begin_verification("A" * 22, OWNER, 1) == "busy"

    claimed = s.claim("A" * 22, OWNER, 1, "ready")
    assert not isinstance(claimed, str)
    assert not s.complete_verification("A" * 22, 1, "late")


def test_a_verification_result_applies_to_its_own_version_only() -> None:
    s, _ = store()
    s.create(make())
    s.begin_verification("A" * 22, OWNER, 1)

    assert s.complete_verification("A" * 22, 1, None)
    current = s.get("A" * 22)
    assert not isinstance(current, str) and current is not None
    assert current.verification == Verification(1, "failed", None)

    again = s.begin_verification("A" * 22, OWNER, 1)
    assert not isinstance(again, str) and again.verification is not None
    assert again.verification.warning() == "failed"
    assert s.complete_verification("A" * 22, 1, "The blue box arrives.")
    current = s.get("A" * 22)
    assert not isinstance(current, str) and current is not None
    assert current.verification == Verification(1, "fresh", "The blue box arrives.")


def test_verification_refusals() -> None:
    s, _ = store()
    s.create(make(state="failed"))
    assert s.begin_verification("A" * 22, OWNER, 1) == "not_ready"
    assert s.begin_verification("A" * 22, OWNER, 2) == "stale"
    assert s.begin_verification("A" * 22, "U0OTHER", 1) == "not_owner"
    s.begin_change("A" * 22, OWNER, 1)
    assert s.begin_verification("A" * 22, OWNER, 2) == "busy"
    assert not s.complete_verification("A" * 22, 2, "x")


def test_a_finished_draft_keeps_only_its_outcome_and_owner() -> None:
    s, clock = store()
    s.create(make())
    s.finish("A" * 22, "sent")

    assert s.get("A" * 22) == "sent"
    assert s.owner_of("A" * 22) == OWNER
    assert s.cancel("A" * 22, OWNER) == "sent"
    assert s.cancel("A" * 22, "U0OTHER") == "not_owner"
    assert s.open_count() == 0

    clock.advance(TTL)
    assert s.get("A" * 22) is None
    assert s.owner_of("A" * 22) is None


def test_cancel() -> None:
    s, _ = store()
    s.create(make())
    s.create(make("B" * 22))
    s.claim("B" * 22, OWNER, 1, "ready")

    assert s.cancel("A" * 22, OWNER) == "cancelled"
    assert s.get("A" * 22) == "cancelled"
    assert s.cancel("B" * 22, OWNER) == "busy"
    assert s.cancel("C" * 22, OWNER) == "missing"


def test_a_draft_expires_after_the_owners_last_action_but_not_while_sending() -> None:
    s, clock = store()
    s.create(make())
    s.create(make("B" * 22))
    clock.advance(TTL - 1)
    s.note_response_url("A" * 22, ResponseUrl("https://hooks.slack.test/r"))
    s.claim("B" * 22, OWNER, 1, "ready")
    clock.advance(TTL - 1)

    assert s.get("A" * 22) is not None
    assert s.get("B" * 22) is not None
    clock.advance(2)
    assert s.get("A" * 22) is None
    assert s.get("B" * 22) is not None
    s.release("B" * 22, "ready")
    assert s.get("B" * 22) is None


def test_at_most_five_drafts_per_member_and_the_oldest_goes() -> None:
    s, clock = store()
    for index in range(6):
        s.create(make(chr(ord("A") + index) * 22))
        clock.advance(1)

    assert s.get("A" * 22) is None
    assert s.get("F" * 22) is not None
    assert s.open_count() == 5


def test_the_total_limit_expires_the_least_recently_touched() -> None:
    s, clock = store(max_total=2)
    s.create(make("A" * 22, owner_id="U1"))
    clock.advance(1)
    s.create(make("B" * 22, owner_id="U2"))
    clock.advance(1)
    s.create(make("C" * 22, owner_id="U3"))

    assert s.get("A" * 22) is None
    assert s.open_count() == 2


def test_get_returns_a_copy() -> None:
    s, _ = store()
    s.create(make())
    copy = s.get("A" * 22)
    assert not isinstance(copy, str) and copy is not None
    copy.state = "sending"
    again = s.get("A" * 22)
    assert not isinstance(again, str) and again is not None and again.state == "ready"


def test_release_and_finish_of_an_unknown_draft_do_nothing() -> None:
    s, _ = store()
    s.release("A" * 22, "ready")
    s.finish("A" * 22, "sent")
    s.note_response_url("A" * 22, ResponseUrl("https://hooks.slack.test/r"))
    assert s.get("A" * 22) is None


def test_the_entry_is_remembered_with_the_outcome() -> None:
    s, clock = store()
    s.create(make(entry="command"))
    assert s.entry_of("A" * 22) == "command"
    s.finish("A" * 22, "sent")
    assert s.entry_of("A" * 22) == "command"
    clock.advance(TTL)
    assert s.entry_of("A" * 22) is None
