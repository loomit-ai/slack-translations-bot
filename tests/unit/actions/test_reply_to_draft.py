"""FLOW-04, FLOW-05, FLOW-07, FLOW-10 and 20.6 · The reply flow with in-process fakes.

Made-up identifiers and text only. Slack is a recording responder; the poster is scripted and
checks that every post matches a claim (FF-10).
"""

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from tests.support.fake_ports import (
    FakeClock,
    FakeUserTokenStore,
    RecordingTelemetry,
    ScriptedClassifier,
    ScriptedTranslator,
)

from slack_translator.actions.reply_to_draft import (
    Accepted,
    CommandInvocation,
    DialogSubmission,
    DraftClick,
    Ignored,
    Invalid,
    ReplyOpen,
    ReplyPolicy,
    ReplyToDraft,
)
from slack_translator.delivery.views.reply_cards import SlackDraftPresenter
from slack_translator.domain.action_values import ActionValue
from slack_translator.domain.detection import Detection
from slack_translator.domain.drafts import (
    Draft,
    DraftButton,
    EditMetadata,
    NewReplyMetadata,
    encode_metadata,
)
from slack_translator.domain.errors import (
    ModelError,
    ModelErrorCategory,
    ResponseUrlUnusable,
    SlackDeliveryError,
)
from slack_translator.domain.languages import LanguageCode, parse_language_seed
from slack_translator.domain.messages import PrivateMessage, ResponseUrl, UserFacts
from slack_translator.domain.posting import (
    AuthInvalid,
    Posted,
    PostOutcome,
    Rejected,
    Unknown,
)
from slack_translator.domain.tokens import UserToken
from slack_translator.infrastructure.memory_draft_store import MemoryDraftStore

CHANNEL = "C0123ABCDE"
ROOT = "1795478000.000050"
SOURCE = "1795478400.000100"
MEMBER = "U0MEMBER"
OTHER = "U0OTHER"
HOME = "T0HOME"
DRAFT_ID = "q7Hc2mZ4T1yVb0sXw9KdLg"
LANGUAGES = parse_language_seed("en:team,es:team,ru:customer,ko:customer,zh:customer")
CLICK_URL = ResponseUrl("https://hooks.slack.test/actions/click")
MEMBER_FACTS = UserFacts(HOME, False, False, False, "x3mads.com")


@dataclass
class Shown:
    route: str
    text: str
    thread_ts: str | None = None
    mode: str | None = None
    blocks: Any = None


class RecordingResponder:
    def __init__(self) -> None:
        self.shown: list[Shown] = []
        self.modals: list[dict[str, Any]] = []
        self.fail_ephemeral = False
        self.fail_url = False
        self.fail_modal = False

    async def ephemeral(
        self, channel: str, user: str, message: PrivateMessage, thread_ts: str | None = None
    ) -> None:
        if self.fail_ephemeral:
            raise SlackDeliveryError("channel_not_found")
        self.shown.append(Shown("ephemeral", message.text, thread_ts, None, message.blocks))

    async def via_response_url(
        self, url: ResponseUrl, message: PrivateMessage, mode: str, thread_ts: str | None = None
    ) -> None:
        if self.fail_url:
            raise ResponseUrlUnusable
        self.shown.append(Shown("url", message.text, thread_ts, mode, message.blocks))

    async def open_modal(self, trigger_id: str, view: dict[str, object]) -> None:
        if self.fail_modal:
            raise SlackDeliveryError("expired_trigger_id")
        self.modals.append(view)

    def routes(self) -> list[tuple[str, str | None]]:
        return [(s.route, s.mode) for s in self.shown]


class Directory:
    def __init__(self) -> None:
        self.facts: dict[str, UserFacts | None] = {MEMBER: MEMBER_FACTS, OTHER: MEMBER_FACTS}

    async def user_facts(self, user_id: str) -> UserFacts | None:
        return self.facts.get(user_id)

    def is_cached(self, user_id: str) -> bool:
        return False

    async def channel_members(self, channel_id: str) -> list[str]:
        return []


class Served:
    def __init__(self) -> None:
        self.served = {CHANNEL}

    async def is_served(self, channel_id: str) -> bool:
        return channel_id in self.served

    def is_remembered(self, channel_id: str) -> bool:
        return True

    def note_event_from(self, channel_id: str) -> None: ...

    def forget(self, channel_id: str) -> None: ...


@dataclass
class ScriptedPoster:
    """FF-10: every post must be of a claimed draft, and one claim gives at most one post."""

    store: MemoryDraftStore
    outcomes: list[PostOutcome] = field(default_factory=list)
    posts: list[Draft] = field(default_factory=list)

    async def post(self, token: UserToken, claimed: Draft) -> PostOutcome:
        assert claimed.state == "sending"
        current = self.store.get(claimed.draft_id)
        assert isinstance(current, Draft) and current.state == "sending"
        assert current.version == claimed.version
        self.posts.append(claimed)
        return self.outcomes.pop(0) if self.outcomes else Posted("1795478999.000200")


class Links:
    async def permalink(self, channel: str, ts: str) -> str | None:
        return f"https://x3m.example.test/archives/{channel}/p{ts.replace('.', '')}"


class AuthLinks:
    def link_for(self, user_id: str, draft_id: str) -> str:
        return f"https://slack.com/oauth/v2/authorize?state=for-{user_id}"


class Home:
    team_id: str | None = HOME


@dataclass
class Rig:
    action: ReplyToDraft
    store: MemoryDraftStore
    responder: RecordingResponder
    poster: ScriptedPoster
    tokens: FakeUserTokenStore
    translator: ScriptedTranslator
    verifier: ScriptedTranslator
    classifier: ScriptedClassifier
    telemetry: RecordingTelemetry
    clock: FakeClock
    directory: Directory
    served: Served


def rig(*, tokens: bool = True, verify_button: bool = True) -> Rig:
    clock = FakeClock()
    store = MemoryDraftStore(clock.now, 1800)
    responder = RecordingResponder()
    poster = ScriptedPoster(store)
    token_store = FakeUserTokenStore()
    if tokens:
        token_store.tokens[MEMBER] = UserToken("xoxp-member")
    translator = ScriptedTranslator("파란 상자는 화요일에 도착합니다.")
    verifier = ScriptedTranslator("The blue box arrives on Tuesday.")
    classifier = ScriptedClassifier(Detection(LanguageCode("en"), 0.95))
    telemetry = RecordingTelemetry()
    directory = Directory()
    served = Served()
    ids = iter([DRAFT_ID, "B" * 22, "C" * 22])
    action = ReplyToDraft(
        policy=ReplyPolicy(
            allowlist=(CHANNEL,),
            languages=LANGUAGES,
            read_language=LanguageCode("en"),
            member_email_domains=frozenset({"x3mads.com"}),
            translator_timeout=5,
            min_confidence=0.7,
            classifier_timeout=1,
        ),
        home=Home(),
        directory=directory,
        served=served,
        responder=responder,
        store=store,
        tokens=token_store,
        poster=poster,
        permalinks=Links(),
        classifier=classifier,
        reply_translator=translator,
        verify_translator=verifier,
        presenter=SlackDraftPresenter(LANGUAGES, "en", verify_button=verify_button),
        telemetry=telemetry,
        clock=clock,
        links=AuthLinks(),
        new_id=lambda: next(ids),
        uniform=lambda low, high: low,
    )
    return Rig(
        action, store, responder, poster, token_store, translator, verifier, classifier,
        telemetry, clock, directory, served,
    )  # fmt: skip


def submission(
    *,
    in_thread: bool = True,
    text: str = "The blue box arrives on Tuesday.",
    target: str | None = "ko",
    user: str = MEMBER,
    metadata: str | None = None,
) -> DialogSubmission:
    if metadata is None:
        metadata = encode_metadata(
            NewReplyMetadata(CHANNEL, ROOT if in_thread else SOURCE, SOURCE, in_thread)
        )
    return DialogSubmission("c1", user, HOME, metadata, text, target)


def click(
    action: str,
    version: int = 1,
    *,
    user: str = MEMBER,
    draft_id: str = DRAFT_ID,
    card_thread_ts: str | None = None,
) -> DraftClick:
    return DraftClick(
        correlation_id="c2",
        action=action,  # type: ignore[arg-type]
        user_id=user,
        team_id=HOME,
        button=DraftButton(draft_id, version),
        response_url=CLICK_URL,
        trigger_id="trigger-1",
        channel=CHANNEL,
        card_thread_ts=card_thread_ts,
    )


async def previewed(r: Rig, *, in_thread: bool = True) -> Draft:
    result = await r.action.submit(submission(in_thread=in_thread))
    assert isinstance(result, Accepted)
    await r.action.prepare(result.draft_id, result.version, first=result.first)
    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft)
    return current


def last_card(r: Rig) -> Shown:
    """The last card shown, not counting removals."""
    return [s for s in r.responder.shown if s.mode != "delete"][-1]


# --- FLOW-04 -------------------------------------------------------------------------------


async def test_reply_opens_the_dialog_with_the_answered_language_preselected() -> None:
    r = rig()
    value = ActionValue(CHANNEL, SOURCE, ROOT, LanguageCode("zh"), "Hant")

    await r.action.open_reply(ReplyOpen("c0", MEMBER, HOME, "trigger-0", CLICK_URL, value))

    (view,) = r.responder.modals
    assert view["callback_id"] == "reply_modal"
    metadata = json.loads(view["private_metadata"])
    assert (metadata["c"], metadata["tr"], metadata["ts"], metadata["pt"]) == (
        CHANNEL,
        ROOT,
        SOURCE,
        True,
    )
    select = view["blocks"][-1]["element"]
    assert select["initial_option"]["value"] == "zh-Hant"
    assert [o["value"] for o in select["options"]] == ["ru", "ko", "zh-Hant"]


async def test_an_outsider_gets_no_dialog_and_is_counted() -> None:
    r = rig()
    r.directory.facts[MEMBER] = UserFacts(HOME, False, False, False, "gmail.com")
    value = ActionValue(CHANNEL, SOURCE)

    await r.action.open_reply(ReplyOpen("c0", MEMBER, HOME, "t", CLICK_URL, value))

    assert r.responder.modals == [] and r.responder.shown == []
    assert r.telemetry.named("request_refused")[0].fields["reason"] == "email_domain"


async def test_a_dialog_slack_refuses_gets_the_private_notice_in_the_thread() -> None:
    r = rig()
    r.responder.fail_modal = True

    await r.action.open_reply(
        ReplyOpen("c0", MEMBER, HOME, "t", CLICK_URL, ActionValue(CHANNEL, SOURCE, ROOT))
    )

    assert r.responder.shown[0].text == "The dialog couldn’t open. Choose Reply again."
    assert r.responder.shown[0].thread_ts == ROOT


async def test_the_first_preview_is_private_in_the_thread_and_shows_exactly_what_is_sent() -> None:
    r = rig()

    current = await previewed(r)

    assert current.state == "ready" and current.source_language == "en"
    (shown,) = r.responder.shown
    assert (shown.route, shown.thread_ts) == ("ephemeral", ROOT)
    assert "Message to send · Korean\n파란 상자는 화요일에 도착합니다." in shown.text
    assert "Send · Verify translation · Edit translation · Edit original · Cancel" in shown.text
    assert r.translator.calls[0].target_language == "ko"
    assert r.translator.calls[0].source_language_hint == "en"
    assert r.verifier.calls == []
    assert r.telemetry.named("reply_previewed")[0].fields["outcome"] == "ready"


async def test_outside_a_thread_the_first_preview_has_no_thread() -> None:
    r = rig()
    await previewed(r, in_thread=False)
    assert r.responder.shown[0].thread_ts is None


async def test_an_unsure_language_is_no_hint() -> None:
    r = rig()
    r.classifier.result = Detection(LanguageCode("en"), 0.4)
    current = await previewed(r)
    assert current.source_language is None
    assert r.translator.calls[0].source_language_hint is None


@pytest.mark.parametrize(
    ("text", "target", "errors"),
    [
        ("  ", "ko", {"reply_source": "Enter your reply."}),
        ("x" * 3001, "ko", {"reply_source": "Shorten your reply to 3,000 characters or fewer."}),
        ("Hi", None, {"reply_target": "Choose a language for your reply."}),
        ("Hi", "en", {"reply_target": "Choose a language for your reply."}),
    ],
)
async def test_invalid_input_stays_in_the_dialog(
    text: str, target: str | None, errors: dict[str, str]
) -> None:
    r = rig()
    assert await r.action.submit(submission(text=text, target=target)) == Invalid(errors)
    assert r.store.open_count() == 0


async def test_tampered_metadata_or_an_outsider_closes_the_dialog_silently() -> None:
    r = rig()
    assert await r.action.submit(submission(metadata='{"v":1,"c":"X"}')) == Ignored()
    r.directory.facts[MEMBER] = None
    assert await r.action.submit(submission()) == Ignored()
    assert r.store.open_count() == 0


async def test_a_reply_into_an_unserved_channel_is_refused() -> None:
    r = rig()
    r.served.served.clear()
    assert await r.action.submit(submission()) == Ignored()


async def test_a_mention_the_model_adds_is_plain_in_preview_and_post() -> None:
    r = rig()
    r.translator.script = ["<!channel> 파란 상자"]

    await previewed(r)
    await r.action.click(click("send"))

    assert "<!channel>" not in r.responder.shown[0].text
    assert r.poster.posts[0].translated_text == "&lt;!channel&gt; 파란 상자"


async def test_a_failed_translation_keeps_the_members_words_and_offers_retry() -> None:
    r = rig()
    r.translator.script = [ModelError(ModelErrorCategory.TIMEOUT, "translate")]

    current = await previewed(r)

    assert current.state == "failed"
    assert len(r.translator.calls) == 2
    text = r.responder.shown[0].text
    assert text.startswith("We couldn’t translate your reply.")
    assert "The blue box arrives on Tuesday." in text
    assert "Retry translation · Edit original · Cancel" in text


async def test_a_translation_over_12000_characters_is_a_failure() -> None:
    r = rig()
    r.translator.script = ["가" * 12_001]
    current = await previewed(r)
    assert current.state == "failed" and current.failure == "too_long"
    assert "The translation is too long." in r.responder.shown[0].text


async def test_retry_in_a_thread_removes_the_card_and_posts_the_result_new() -> None:
    r = rig()
    r.translator.script = [
        ModelError(ModelErrorCategory.REJECTED, "translate"),
        "파란 상자",
    ]
    await previewed(r)
    r.responder.shown.clear()

    await r.action.click(click("retry"))

    assert r.responder.routes() == [("url", "delete"), ("ephemeral", None)]
    assert r.responder.shown[1].thread_ts == ROOT
    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft) and (current.state, current.version) == ("ready", 2)


async def test_retry_outside_a_thread_shows_the_status_then_replaces_with_the_result() -> None:
    r = rig()
    r.translator.script = [ModelError(ModelErrorCategory.REJECTED, "translate"), "x"]
    await previewed(r, in_thread=False)
    r.responder.shown.clear()

    await r.action.click(click("retry"))

    assert r.responder.routes() == [("url", "replace"), ("url", "replace")]
    assert r.responder.shown[0].text == "Translating your reply…"


async def test_edit_original_reopens_the_dialog_and_a_new_version_is_previewed() -> None:
    r = rig()
    await previewed(r)

    await r.action.click(click("edit_source"))
    (view,) = r.responder.modals
    assert view["title"]["text"] == "Edit original"
    assert json.loads(view["private_metadata"]) == {"v": 1, "d": DRAFT_ID, "n": 1}

    edit = encode_metadata(EditMetadata(DRAFT_ID, 1))
    result = await r.action.submit(submission(metadata=edit, text="New words", target="ru"))
    assert result == Accepted(DRAFT_ID, 2, first=False)
    await r.action.prepare(DRAFT_ID, 2, first=False)

    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft)
    assert (current.version, current.target, current.source_text) == (2, "ru", "New words")
    assert "Message to send · Russian" in last_card(r).text


async def test_an_edit_of_an_older_version_is_an_inline_error() -> None:
    r = rig()
    await previewed(r)
    edit = encode_metadata(EditMetadata(DRAFT_ID, 1))
    await r.action.submit(submission(metadata=edit, text="One"))

    assert await r.action.submit(submission(metadata=edit, text="Two")) == Invalid(
        {"reply_source": "This draft changed. Close this dialog and review the latest version."}
    )


async def test_an_edit_by_someone_else_is_ignored_and_counted() -> None:
    r = rig()
    await previewed(r)
    edit = encode_metadata(EditMetadata(DRAFT_ID, 1))
    assert await r.action.submit(submission(metadata=edit, user=OTHER)) == Ignored()
    assert r.telemetry.named("request_refused")[-1].fields["reason"] == "not_owner"


# --- FLOW-07 -------------------------------------------------------------------------------


async def test_send_in_a_thread_posts_once_and_confirms_privately() -> None:
    r = rig()
    await previewed(r)
    r.responder.shown.clear()

    await r.action.click(click("send"))

    (post,) = r.poster.posts
    assert (post.channel, post.thread_ts, post.translated_text) == (
        CHANNEL,
        ROOT,
        "파란 상자는 화요일에 도착합니다.",
    )
    assert r.responder.routes() == [("url", "delete"), ("ephemeral", None)]
    assert r.responder.shown[1].text.startswith("Sent\nPosted as <@U0MEMBER> in the thread")
    assert r.store.get(DRAFT_ID) == "sent"
    sent = r.telemetry.named("reply_send")[0].fields
    assert (sent["outcome"], sent["user_id"], sent["verification"]) == ("posted", MEMBER, "none")


async def test_send_outside_a_thread_shows_sending_then_sent_in_place() -> None:
    r = rig()
    await previewed(r, in_thread=False)
    r.responder.shown.clear()

    await r.action.click(click("send"))

    assert r.responder.routes() == [("url", "replace"), ("url", "replace")]
    assert r.responder.shown[0].text == "Sending…"


async def test_a_second_click_after_sending_posts_nothing() -> None:
    r = rig()
    await previewed(r)
    await r.action.click(click("send"))
    r.responder.shown.clear()

    await r.action.click(click("send", card_thread_ts=ROOT))

    assert len(r.poster.posts) == 1
    assert r.responder.shown[0].text == "This reply has already been sent."


async def test_an_old_button_shows_the_current_preview_and_posts_nothing() -> None:
    r = rig()
    await previewed(r)
    r.store.begin_change(DRAFT_ID, MEMBER, 1)
    r.store.complete(DRAFT_ID, 2, state="ready", translated_text="새 번역", edited=False)
    r.responder.shown.clear()

    await r.action.click(click("send", version=1))

    assert r.poster.posts == []
    assert "This reply has changed. Review the latest version before sending." in (
        r.responder.shown[0].text
    )
    assert r.telemetry.named("reply_send")[0].fields["outcome"] == "stale"


async def test_someone_elses_click_gets_nothing_and_is_counted() -> None:
    r = rig()
    await previewed(r)
    r.responder.shown.clear()

    for action in ("send", "cancel", "verify", "edit_source", "retry"):
        await r.action.click(click(action, user=OTHER))

    assert r.responder.shown == [] and r.responder.modals == [] and r.poster.posts == []
    assert {e.fields["reason"] for e in r.telemetry.named("request_refused")} == {"not_owner"}


async def test_no_stored_token_offers_authorization_and_keeps_the_draft() -> None:
    r = rig(tokens=False)
    await previewed(r)
    r.responder.shown.clear()

    await r.action.click(click("send"))

    assert r.poster.posts == []
    assert r.responder.routes() == [("ephemeral", None), ("url", "delete")]
    text = r.responder.shown[0].text
    assert text.startswith("*Authorize posting as <@U0MEMBER>*")
    button = r.responder.shown[0].blocks[-1]["elements"][0]
    assert button["url"].startswith("https://slack.com/oauth/v2/authorize")
    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft) and current.state == "ready"


async def test_without_authorization_settings_the_card_says_why_there_is_no_authorize() -> None:
    """B-01: TOKENS_URI set, the OAuth settings not. The card must not be a silent dead end."""
    r = rig(tokens=False)
    r.action._links = None  # type: ignore[assignment]  # SLACK_CLIENT_ID and the rest unset
    await previewed(r)
    r.responder.shown.clear()

    await r.action.click(click("send"))

    card = r.responder.shown[0]
    assert "Authorizing isn’t set up for loomit Translator" in card.text
    assert [e["action_id"] for e in card.blocks[-1]["elements"]] == ["draft_cancel"]
    assert r.telemetry.named("reply_send")[0].fields["outcome"] == "auth_required"


async def test_after_authorization_the_preview_comes_back_and_nothing_is_posted() -> None:
    r = rig(tokens=False)
    await previewed(r)
    await r.action.click(click("send"))
    r.responder.shown.clear()

    assert await r.action.after_authorization(DRAFT_ID) is True

    assert r.poster.posts == []
    assert r.responder.routes() == [("ephemeral", None), ("url", "delete")]
    assert r.responder.shown[0].text.startswith("Review your reply")


async def test_after_authorization_of_a_gone_draft_shows_nothing() -> None:
    r = rig()
    assert await r.action.after_authorization(DRAFT_ID) is False
    assert r.responder.shown == []


async def test_a_token_store_that_is_down_keeps_a_usable_preview_with_the_notice() -> None:
    r = rig()
    r.tokens.fail_get = True
    await previewed(r, in_thread=False)
    r.responder.shown.clear()

    await r.action.click(click("send"))

    assert r.poster.posts == []
    assert r.responder.routes() == [("url", "replace")]
    card = r.responder.shown[0]
    assert (
        "We couldn’t check your permission to post. Wait a moment, then choose Send on your "
        "preview."
    ) in card.text
    assert card.blocks[-1]["elements"][0]["action_id"] == "draft_send"
    assert r.telemetry.named("reply_send")[0].fields["outcome"] == "store_error"


async def test_a_token_store_that_is_down_on_send_again_never_claims_it_was_not_sent() -> None:
    r = rig()
    r.poster.outcomes = [Unknown()]
    await previewed(r)
    await r.action.click(click("send"))
    r.tokens.fail_get = True

    await r.action.click(click("send_again"))

    card = last_card(r)
    assert card.text.startswith("It may have been sent, check the thread.")
    assert (
        "We couldn’t check your permission to post. Check the thread first. If your reply is "
        "missing, choose Send again."
    ) in card.text
    assert "wasn’t sent" not in card.text
    assert card.blocks[-1]["elements"][0]["action_id"] == "draft_send_again"
    assert len(r.poster.posts) == 1


async def test_no_token_store_at_all_is_posting_disabled_not_a_store_error() -> None:
    """B-01: with TOKENS_URI unset nothing can ever be posted; that is not a storage failure."""
    r = rig()
    r.action._tokens = None  # type: ignore[assignment]  # TOKENS_URI unset
    await previewed(r)
    await r.action.click(click("send"))
    assert r.poster.posts == []
    (send,) = r.telemetry.named("reply_send")
    assert send.fields["outcome"] == "posting_disabled"
    assert send.fields["detail"] is None
    assert [e.fields.get("outcome") for e in r.telemetry.named("trace")].count("store_error") == 0


async def test_a_store_error_on_send_logs_the_stores_detail() -> None:
    r = rig()
    r.tokens.fail_get = True
    await previewed(r)
    await r.action.click(click("send"))
    (send,) = r.telemetry.named("reply_send")
    assert send.fields["outcome"] == "store_error"
    assert send.fields["detail"] == r.tokens.failure_detail


async def test_a_rejected_post_returns_to_review_with_the_reason() -> None:
    r = rig()
    r.poster.outcomes = [Rejected("not_in_channel")]
    await previewed(r)
    r.responder.shown.clear()

    await r.action.click(click("send"))

    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft) and current.state == "ready"
    assert "you’re no longer in this channel" in last_card(r).text
    assert r.telemetry.named("reply_send")[0].fields["slack_error"] == "not_in_channel"


async def test_a_rate_limit_names_the_wait() -> None:
    r = rig()
    r.poster.outcomes = [Rejected("ratelimited", 7)]
    await previewed(r)
    await r.action.click(click("send"))
    assert "Slack is busy. Wait 7 seconds" in last_card(r).text


async def test_a_refused_token_is_deleted_and_authorization_offered_again() -> None:
    r = rig()
    r.poster.outcomes = [AuthInvalid("token_revoked")]
    await previewed(r)

    await r.action.click(click("send"))

    assert MEMBER not in r.tokens.tokens
    changed = r.telemetry.named("token_changed")[0].fields
    assert changed == {"outcome": "deleted", "reason": "refused_on_send", "user_id": MEMBER}
    assert last_card(r).text.startswith("*Authorize posting as")


async def test_an_unclear_outcome_is_never_retried_and_send_again_needs_the_member() -> None:
    r = rig()
    r.poster.outcomes = [Unknown()]
    await previewed(r)

    await r.action.click(click("send"))

    assert len(r.poster.posts) == 1
    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft) and current.state == "unknown"
    card = last_card(r)
    assert card.text.startswith("It may have been sent, check the thread.")
    again = card.blocks[-1]["elements"][0]
    assert again["action_id"] == "draft_send_again"
    assert again["confirm"]["title"]["text"] == "Send again?"

    await r.action.click(click("send"))
    assert len(r.poster.posts) == 1

    await r.action.click(click("send_again"))
    assert len(r.poster.posts) == 2
    assert r.store.get(DRAFT_ID) == "sent"


async def test_cancel_removes_the_preview_and_a_later_click_says_so() -> None:
    r = rig()
    await previewed(r, in_thread=False)
    r.responder.shown.clear()

    await r.action.click(click("cancel"))
    await r.action.click(click("send"))

    assert r.responder.routes() == [("url", "delete"), ("url", "replace")]
    assert r.responder.shown[1].text == "This draft was cancelled."
    assert r.poster.posts == []


async def test_a_click_after_a_restart_says_the_draft_expired() -> None:
    r = rig()
    await r.action.click(click("send", card_thread_ts=ROOT))
    assert r.responder.shown[0].text == (
        "This draft has expired. If you already chose Send, check the conversation for your "
        "message before starting a new draft."
    )
    assert r.responder.shown[0].thread_ts == ROOT


async def test_a_channel_the_bot_left_gets_the_unavailable_notice() -> None:
    r = rig()
    await previewed(r)
    r.served.served.clear()
    await r.action.click(click("send"))
    assert r.poster.posts == []
    assert last_card(r).text == "loomit Translator is unavailable in this channel."


# --- FLOW-10 -------------------------------------------------------------------------------


async def test_verify_makes_one_call_into_the_members_language_and_send_still_works() -> None:
    r = rig()
    await previewed(r)
    r.responder.shown.clear()

    await r.action.click(click("verify"))

    (call,) = r.verifier.calls
    assert (call.text, call.target_language, call.source_language_hint) == (
        "파란 상자는 화요일에 도착합니다.",
        "en",
        "ko",
    )
    assert r.responder.routes() == [("ephemeral", None), ("url", "delete")]
    shown = r.responder.shown[0].text
    assert "Back-translation · English\nThe blue box arrives on Tuesday." in shown
    assert "Send · Verify translation" in shown
    assert r.telemetry.named("reply_verified")[0].fields["outcome"] == "shown"

    await r.action.click(click("send"))
    assert r.telemetry.named("reply_send")[0].fields["verification"] == "fresh"


async def test_verify_outside_a_thread_shows_checking_on_the_card_with_send() -> None:
    r = rig()
    await previewed(r, in_thread=False)
    r.responder.shown.clear()

    await r.action.click(click("verify"))

    assert r.responder.routes() == [("url", "replace"), ("url", "replace")]
    assert "Checking the meaning of your translation…" in r.responder.shown[0].text
    assert "Send ·" in r.responder.shown[0].text


async def test_a_failed_verification_is_not_retried_and_send_stays_one_click() -> None:
    r = rig()
    r.verifier.script = [ModelError(ModelErrorCategory.TIMEOUT, "translate")]
    await previewed(r)

    await r.action.click(click("verify"))

    assert len(r.verifier.calls) == 1
    card = last_card(r)
    assert "We couldn’t verify this translation." in card.text
    send = card.blocks[-1]["elements"][0]
    assert send["action_id"] == "draft_send" and "confirm" not in send  # UI-29


async def test_a_verification_that_ends_after_send_is_dropped() -> None:
    r = rig()
    await previewed(r)

    async def send_meanwhile() -> None:
        r.verifier.on_call = None
        await r.action.click(click("send"))

    r.verifier.on_call = send_meanwhile
    await r.action.click(click("verify"))

    assert r.telemetry.named("reply_verified")[0].fields["outcome"] == "dropped"
    assert len(r.poster.posts) == 1


async def test_verify_from_an_older_version_makes_no_call() -> None:
    r = rig()
    await previewed(r)
    r.store.begin_change(DRAFT_ID, MEMBER, 1)
    r.store.complete(DRAFT_ID, 2, state="ready", translated_text="새", edited=False)
    await r.action.click(click("verify", version=1))
    assert r.verifier.calls == []


async def test_the_verify_button_is_hidden_when_back_translation_is_off() -> None:
    r = rig(verify_button=False)
    await previewed(r)
    assert "Verify translation" not in r.responder.shown[0].text
    assert "Send · Edit translation · Edit original · Cancel" in r.responder.shown[0].text


async def test_an_edit_makes_an_earlier_verification_stale() -> None:
    r = rig()
    await previewed(r)
    await r.action.click(click("verify"))
    edit = encode_metadata(EditMetadata(DRAFT_ID, 1))
    await r.action.submit(submission(metadata=edit, text="New words"))
    await r.action.prepare(DRAFT_ID, 2, first=False)

    assert len(r.verifier.calls) == 1
    card = last_card(r)
    assert "The text has changed since the last check." in card.text
    assert "The blue box arrives on Tuesday." not in card.text.split("Your original")[1]
    assert "You can send this version or choose Verify translation to check it." in card.text
    send = card.blocks[-1]["elements"][0]
    assert send["action_id"] == "draft_send" and "confirm" not in send


# --- 20.6 fallbacks ------------------------------------------------------------------------


async def test_in_a_thread_a_failed_ephemeral_falls_back_to_the_address_as_new() -> None:
    r = rig()
    await previewed(r)
    r.responder.shown.clear()
    r.responder.fail_ephemeral = True

    await r.action.click(click("send"))

    assert r.responder.routes() == [("url", "delete"), ("url", "new")]
    assert r.responder.shown[1].thread_ts == ROOT


async def test_outside_a_thread_a_spent_address_falls_back_to_ephemeral() -> None:
    r = rig()
    await previewed(r, in_thread=False)
    r.responder.shown.clear()
    r.responder.fail_url = True

    await r.action.click(click("send"))

    assert r.responder.routes() == [("ephemeral", None)]
    assert r.responder.shown[0].text.startswith("Sent")


async def test_a_failed_token_save_offers_a_fresh_authorize_and_cancel() -> None:
    r = rig(tokens=False)
    await previewed(r)
    await r.action.click(click("send"))
    r.responder.shown.clear()

    await r.action.after_save_failure(DRAFT_ID)

    card = r.responder.shown[0]
    assert card.text == (
        "We couldn’t save your authorization. Your message is still a draft. "
        "Choose Authorize to try again or Cancel to discard it."
    )
    assert card.blocks[0]["text"]["type"] == "plain_text"
    authorize, cancel = card.blocks[-1]["elements"]
    assert (authorize["action_id"], cancel["action_id"]) == ("draft_authorize", "draft_cancel")
    assert authorize["url"].startswith("https://slack.com/oauth/v2/authorize")
    assert r.responder.routes() == [("ephemeral", None), ("url", "delete")]
    assert r.poster.posts == []


async def test_a_failed_token_save_for_a_gone_draft_shows_nothing() -> None:
    r = rig()
    await r.action.after_save_failure(DRAFT_ID)
    assert r.responder.shown == []


async def test_a_dialog_that_cannot_open_outside_a_thread_leaves_the_preview_in_place() -> None:
    r = rig()
    await previewed(r, in_thread=False)
    r.responder.shown.clear()
    r.responder.fail_modal = True

    await r.action.click(click("edit_source"))

    assert r.responder.routes() == [("ephemeral", None)]
    assert r.responder.shown[0].text == "The dialog couldn’t open. Choose Edit original again."


async def test_the_open_drafts_gauge_is_reported_on_create_send_and_cancel() -> None:
    r = rig()
    await previewed(r)
    await r.action.click(click("send"))
    result = await r.action.submit(submission())
    assert isinstance(result, Accepted)
    await r.action.click(click("cancel", draft_id=result.draft_id))

    counts = [e.fields["count"] for e in r.telemetry.named("drafts_open")]
    assert counts == [1, 0, 1, 0]


# --- FLOW-08 · Edit the translation (0.4) --------------------------------------------------


def translation_edit(text: str, version: int = 1, user: str = MEMBER) -> DialogSubmission:
    metadata = encode_metadata(EditMetadata(DRAFT_ID, version))
    return DialogSubmission("c3", user, HOME, metadata, text, None)


async def test_edit_translation_opens_the_dialog_with_the_original_and_the_translation() -> None:
    r = rig()
    await previewed(r)
    card = r.responder.shown[0]
    assert "Send · Verify translation · Edit translation · Edit original · Cancel" in card.text

    await r.action.click(click("edit_translation"))

    (view,) = r.responder.modals
    assert (view["callback_id"], view["title"]["text"], view["submit"]["text"]) == (
        "translation_edit",
        "Edit translation",
        "Save changes",
    )
    assert json.loads(view["private_metadata"]) == {"v": 1, "d": DRAFT_ID, "n": 1}
    field = view["blocks"][-1]
    assert field["block_id"] == "edit_translation"
    assert field["label"]["text"] == "Translation in Korean"
    assert field["element"]["initial_value"] == "파란 상자는 화요일에 도착합니다."
    assert view["blocks"][1]["text"]["text"] == "The blue box arrives on Tuesday."


async def test_a_saved_edit_is_sent_exactly_as_typed_with_no_model_call() -> None:
    r = rig()
    await previewed(r)
    await r.action.click(click("edit_translation"))
    calls = len(r.translator.calls)
    r.responder.shown.clear()

    result = await r.action.submit_translation(translation_edit("파란 상자는 수요일에 와요."))
    assert result == Accepted(DRAFT_ID, 2, first=False, prepared=True)
    await r.action.show_edited(DRAFT_ID, 2)

    assert len(r.translator.calls) == calls and r.verifier.calls == []
    card = last_card(r)
    assert "Message to send · Korean · Edited by you\n파란 상자는 수요일에 와요." in card.text
    assert r.responder.routes() == [("ephemeral", None), ("url", "delete")]

    await r.action.click(click("send", version=2))
    assert r.poster.posts[0].translated_text == "파란 상자는 수요일에 와요."
    assert r.telemetry.named("reply_send")[0].fields["edited"] is True


async def test_an_old_send_after_an_edit_refreshes_and_posts_nothing() -> None:
    r = rig()
    await previewed(r)
    await r.action.submit_translation(translation_edit("새 번역"))
    r.responder.shown.clear()

    await r.action.click(click("send", version=1))

    assert r.poster.posts == []
    assert "This reply has changed. Review the latest version before sending." in (
        last_card(r).text
    )


async def test_a_mention_typed_into_the_translation_is_posted_as_plain_characters() -> None:
    r = rig()
    await previewed(r)

    await r.action.submit_translation(translation_edit("<!here> 파란 상자 <https://x.test|여기>"))
    await r.action.click(click("send", version=2))

    posted = r.poster.posts[0].translated_text or ""
    assert "<!here>" not in posted and "&lt;!here&gt;" in posted
    assert "<https://x.test|여기>" not in posted


async def test_a_mention_from_the_original_stays_active_in_an_edit() -> None:
    r = rig()
    r.translator.script = ["<@U0123ABCDE> 확인해 주세요"]
    result = await r.action.submit(submission(text="Ask <@U0123ABCDE> please"))
    assert isinstance(result, Accepted)
    await r.action.prepare(DRAFT_ID, 1, first=True)

    await r.action.submit_translation(translation_edit("<@U0123ABCDE> 님 확인 부탁해요"))

    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft)
    assert current.translated_text == "<@U0123ABCDE> 님 확인 부탁해요"


async def test_a_plain_mention_shows_as_typed_in_the_edit_field() -> None:
    r = rig()
    r.translator.script = ["<!channel> 파란 상자"]
    await previewed(r)

    await r.action.click(click("edit_translation"))

    assert r.responder.modals[0]["blocks"][-1]["element"]["initial_value"] == "<!channel> 파란 상자"


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("   ", "Enter the translation."),
        ("가" * 3001, "Shorten the translation to 3,000 characters or fewer."),
    ],
)
async def test_an_invalid_edit_stays_in_the_dialog(text: str, error: str) -> None:
    r = rig()
    await previewed(r)
    assert await r.action.submit_translation(translation_edit(text)) == Invalid(
        {"edit_translation": error}
    )
    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft) and current.version == 1


async def test_an_edit_of_an_older_or_gone_draft_is_an_inline_error() -> None:
    r = rig()
    await previewed(r)
    await r.action.submit_translation(translation_edit("하나"))

    assert await r.action.submit_translation(translation_edit("둘")) == Invalid(
        {"edit_translation": "This draft changed. Close this dialog and review the latest version."}
    )
    r.store.finish(DRAFT_ID, "cancelled")
    assert await r.action.submit_translation(translation_edit("셋", version=2)) == Invalid(
        {"edit_translation": "This draft has expired. Close this dialog and start again."}
    )


async def test_someone_elses_edit_is_ignored() -> None:
    r = rig()
    await previewed(r)
    assert await r.action.submit_translation(translation_edit("남의 것", user=OTHER)) == Ignored()
    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft) and current.version == 1


async def test_reply_metadata_on_the_translation_dialog_is_ignored() -> None:
    r = rig()
    tampered = DialogSubmission("c", MEMBER, HOME, submission().metadata, "x", None)
    assert await r.action.submit_translation(tampered) == Ignored()


async def test_a_translation_over_3000_characters_has_no_edit_button_and_a_hint() -> None:
    r = rig()
    r.translator.script = ["가" * 3001]
    await previewed(r)

    card = r.responder.shown[0]
    assert "To change this translation, shorten your original reply." in card.text
    actions = [e["action_id"] for e in card.blocks[-1]["elements"]]
    assert "draft_edit_translation" not in actions and "draft_edit_source" in actions

    await r.action.click(click("edit_translation"))
    assert r.responder.modals == []


async def test_an_edit_makes_a_verification_stale_and_starts_no_check() -> None:
    r = rig()
    await previewed(r)
    await r.action.click(click("verify"))

    await r.action.submit_translation(translation_edit("새 번역"))
    await r.action.show_edited(DRAFT_ID, 2)

    assert len(r.verifier.calls) == 1
    card = last_card(r)
    assert "The text has changed since the last check." in card.text
    assert "Back-translation" not in card.text


async def test_edit_original_after_a_manual_edit_warns_and_regenerates() -> None:
    r = rig()
    await previewed(r)
    await r.action.submit_translation(translation_edit("내가 고친 번역"))

    await r.action.click(click("edit_source", version=2))
    view = r.responder.modals[-1]
    assert view["blocks"][1]["text"]["text"] == (
        "Previewing again will replace your changes to the translation."
    )

    result = await r.action.submit(
        submission(metadata=encode_metadata(EditMetadata(DRAFT_ID, 2)), text="New words")
    )
    assert isinstance(result, Accepted)
    await r.action.prepare(DRAFT_ID, 3, first=False)
    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft) and current.edited is False
    assert "Edited by you" not in last_card(r).text


async def test_a_translation_dialog_that_cannot_open_keeps_the_preview() -> None:
    r = rig()
    await previewed(r)
    r.responder.fail_modal = True
    r.responder.shown.clear()

    await r.action.click(click("edit_translation"))

    assert r.responder.routes() == [("ephemeral", None)]
    assert r.responder.shown[0].text == "The dialog couldn’t open. Choose Edit translation again."


# --- FLOW-09 · /translate (0.4) ------------------------------------------------------------


def command(text: str, *, user: str = MEMBER, channel: str = CHANNEL) -> CommandInvocation:
    return CommandInvocation(
        "c4", user, HOME, channel, text, ResponseUrl("https://hooks.slack.test/commands/r")
    )


async def test_the_command_previews_a_new_top_level_message_through_its_address() -> None:
    r = rig()

    await r.action.command(command('"coreano" "The blue box arrives on Tuesday."'))

    current = r.store.get(DRAFT_ID)
    assert isinstance(current, Draft)
    assert (current.entry, current.thread_ts, current.preview_in_thread, current.target) == (
        "command",
        None,
        False,
        "ko",
    )
    (shown,) = r.responder.shown
    assert (shown.route, shown.mode, shown.thread_ts) == ("url", "new", None)
    assert shown.text.startswith("Review your message\nNew message in <#C0123ABCDE>")
    assert "Send · Verify translation · Edit translation · Edit original · Cancel" in shown.text
    assert r.poster.posts == []


async def test_send_from_the_command_posts_at_the_top_level_once() -> None:
    r = rig()
    await r.action.command(command('"Korean" "The blue box arrives on Tuesday."'))
    r.responder.shown.clear()

    await r.action.click(click("send"))

    (post,) = r.poster.posts
    assert (post.channel, post.thread_ts) == (CHANNEL, None)
    assert last_card(r).text.startswith("Sent\nPosted as <@U0MEMBER> in <#C0123ABCDE>.")
    assert "View sent message" in last_card(r).text
    assert r.telemetry.named("reply_send")[0].fields["entry"] == "command"


@pytest.mark.parametrize("text", ["", "Korean hello", '"Klingon" "hello"', '"Korean" "  "'])
async def test_anything_that_does_not_parse_gets_the_usage_help(text: str) -> None:
    r = rig()

    await r.action.command(command(text))

    (shown,) = r.responder.shown
    assert shown.text == (
        'Use /translate "language" "message".\n'
        "Available languages: Russian, Korean, Chinese (Simplified).\n"
        'Example: /translate "Russian" "The blue box arrives on Tuesday."'
    )
    assert (shown.route, shown.mode) == ("url", "new")
    assert r.store.open_count() == 0 and r.translator.calls == []


async def test_the_command_in_an_unserved_channel_gets_ui_09() -> None:
    r = rig()
    r.served.served.clear()

    await r.action.command(command('"Korean" "hello"'))

    assert r.responder.shown[0].text == "loomit Translator is unavailable in this channel."
    assert r.translator.calls == []
    refused = r.telemetry.named("request_refused")[0].fields
    assert (refused["reason"], refused["entry"]) == ("channel", "command")


async def test_an_outsider_running_the_command_gets_nothing() -> None:
    r = rig()
    r.directory.facts[MEMBER] = UserFacts(HOME, False, False, False, "gmail.com")

    await r.action.command(command('"Korean" "hello"'))

    assert r.responder.shown == [] and r.translator.calls == []


async def test_a_command_draft_can_be_edited_then_cancelled() -> None:
    r = rig()
    await r.action.command(command('"Korean" "Hello there"'))

    await r.action.click(click("edit_source"))
    assert r.responder.modals[0]["blocks"][0]["text"]["text"] == "New message in <#C0123ABCDE>"

    await r.action.click(click("cancel"))
    assert r.store.get(DRAFT_ID) == "cancelled"
    assert r.poster.posts == []


async def test_the_help_names_the_installed_command() -> None:
    r = rig()
    r.action._presenter = SlackDraftPresenter(  # type: ignore[attr-defined]
        LANGUAGES, "en", verify_button=True, command="/translate-dev"
    )
    await r.action.command(command("nonsense"))
    assert r.responder.shown[0].text.startswith('Use /translate-dev "language" "message".')


async def test_a_click_on_a_sent_command_draft_says_message_not_reply() -> None:
    r = rig()
    await r.action.command(command('"Korean" "Hello there"'))
    await r.action.click(click("send"))
    r.responder.shown.clear()

    await r.action.click(click("send"))

    assert r.responder.shown[0].text == "This message has already been sent."


async def test_a_cancelled_command_draft_and_an_expired_one_use_the_known_and_neutral_notices() -> (
    None
):
    r = rig()
    await r.action.command(command('"Korean" "Hello there"'))
    await r.action.click(click("cancel"))
    r.responder.shown.clear()

    await r.action.click(click("send"))
    assert last_card(r).text == "This draft was cancelled."

    r.clock.advance(1800)
    await r.action.click(click("send"))
    assert last_card(r).text.startswith("This draft has expired. If you already chose Send, check")
    assert r.poster.posts == []
