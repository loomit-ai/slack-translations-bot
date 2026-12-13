"""UI-41 to UI-50 · the Home tab and its dialogs, word for word, and FF-14's block budget."""

from datetime import UTC, datetime
from typing import Any

import pytest

from slack_translator.delivery.views.home_tab import (
    MAX_HOME_BLOCKS,
    SlackSettingsPresenter,
    add_error_text,
    home_blocks,
    notice_text,
)
from slack_translator.domain.home_tab import HomeTab, Notice, NoticeKind
from slack_translator.domain.language_settings import (
    ChangeRequest,
    LanguageList,
    SettingsChange,
    SettingsState,
)
from slack_translator.domain.languages import (
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
)

EN = LanguageCode("en")
AT = datetime(2026, 12, 9, 14, 5, tzinfo=UTC)
OK = SettingsState("stored", "ok")
present = SlackSettingsPresenter()


def listed(*pairs: tuple[str, str], history: tuple[SettingsChange, ...] = ()) -> LanguageList:
    languages = tuple(
        ConfiguredLanguage(
            LanguageCode(code), SUPPORTED_LANGUAGES[code], "team" if role == "team" else "customer"
        )
        for code, role in pairs
    )
    return LanguageList(languages=languages, updated_by=None, updated_at=None, history=history)


SEED = listed(
    ("en", "team"), ("es", "team"), ("ko", "customer"), ("ru", "customer"), ("vi", "customer"),
    ("zh", "customer"),
)  # fmt: skip


def tab(
    languages: LanguageList = SEED,
    *,
    admin: bool = True,
    state: SettingsState = OK,
    notice: Notice | None = None,
) -> list[dict[str, Any]]:
    return home_blocks(HomeTab(languages, state, admin, EN, notice))


def block(blocks: list[dict[str, Any]], block_id: str) -> dict[str, Any] | None:
    return next((b for b in blocks if b.get("block_id") == block_id), None)


def text(blocks: list[dict[str, Any]], block_id: str) -> str | None:
    found = block(blocks, block_id)
    if found is None:
        return None
    if found["type"] == "context":
        return found["elements"][0]["text"]
    return found["text"]["text"]


def ids(blocks: list[dict[str, Any]]) -> list[str]:
    return [b.get("block_id", b["type"]) for b in blocks]


class TestAdminView:
    def test_the_order_of_ui_41(self) -> None:
        assert ids(tab()) == [
            "settings_heading", "settings_intro", "divider", "settings_team_heading",
            "language_row_en", "language_row_es", "settings_customer_heading",
            "language_row_zh", "language_row_ko", "language_row_ru", "language_row_vi",
            "divider", "settings_add", "settings_last_change",
        ]  # fmt: skip

    def test_the_words(self) -> None:
        blocks = tab()
        assert blocks[0] == {
            "type": "header",
            "block_id": "settings_heading",
            "text": {"type": "plain_text", "text": "Language settings"},
        }
        assert text(blocks, "settings_intro") == (
            "loomit Translator recognizes these languages in the channels it serves. Messages in "
            "a customer language get a private translation offer for X3M members."
        )
        assert text(blocks, "settings_team_heading") == "*Team languages* · no translation offer"
        assert text(blocks, "settings_customer_heading") == (
            "*Customer languages* · translation offer"
        )
        assert text(blocks, "language_row_en") == (
            "*English* (en)\nTranslations are shown in English. This language can't be changed."
        )
        assert text(blocks, "language_row_zh") == (
            "*Chinese* (zh)\nSimplified and Traditional characters"
        )
        assert text(blocks, "language_row_ko") == "*Korean* (ko)"
        assert text(blocks, "settings_last_change") == (
            "No changes yet. These are the languages set at first start."
        )
        add = block(blocks, "settings_add")
        assert add is not None
        assert add["elements"][0]["action_id"] == "settings_add"
        assert add["elements"][0]["style"] == "primary"
        assert add["elements"][0]["text"]["text"] == "Add language"

    def test_row_menus_follow_slk_06_and_skip_the_reading_language(self) -> None:
        blocks = tab()
        assert "accessory" not in (block(blocks, "language_row_en") or {})
        team = (block(blocks, "language_row_es") or {})["accessory"]
        customer = (block(blocks, "language_row_ko") or {})["accessory"]
        assert team["type"] == "overflow" and team["action_id"] == "settings_row"
        assert "confirm" not in team  # D-1
        assert [(o["text"]["text"], o["value"]) for o in team["options"]] == [
            ("Make customer language", '{"v":1,"op":"to_customer","code":"es"}'),
            ("Remove", '{"v":1,"op":"remove","code":"es"}'),
        ]
        assert [(o["text"]["text"], o["value"]) for o in customer["options"]] == [
            ("Make team language", '{"v":1,"op":"to_team","code":"ko"}'),
            ("Remove", '{"v":1,"op":"remove","code":"ko"}'),
        ]

    def test_at_twenty_the_limit_line_replaces_add(self) -> None:
        codes = [c for c in SUPPORTED_LANGUAGES if c != "en"][:19]
        blocks = tab(listed(("en", "team"), *[(c, "customer") for c in codes]))
        assert block(blocks, "settings_add") is None
        assert text(blocks, "settings_limit") == (
            "The list has the maximum of 20 languages. Remove one to add another."
        )

    def test_no_customer_languages(self) -> None:
        only_team = listed(("en", "team"), ("es", "team"))
        assert text(tab(only_team), "settings_empty") == (
            "No customer languages. No messages get a translation offer, and there are no reply "
            "languages. Members can still translate a message from its menu. Choose Add language "
            "to add one."
        )
        assert text(tab(only_team, admin=False), "settings_empty") == (
            "No customer languages. No messages get a translation offer, and there are no reply "
            "languages. Members can still translate a message from its menu. Ask an app admin to "
            "add one."
        )

    def test_the_last_change_names_the_admin_and_the_date(self) -> None:
        history = (
            SettingsChange(at=AT, by="U0ADMIN01", action="add", code=LanguageCode("ja"),
                           role="customer"),
        )  # fmt: skip
        assert text(tab(listed(("en", "team"), ("ja", "customer"), history=history)),
                    "settings_last_change") == (
            "Last change: <@U0ADMIN01> added Japanese as a customer language · "
            "<!date^1796825100^{date_short_pretty} at {time}|2026-12-09 14:05 UTC>"
        )  # fmt: skip

    @pytest.mark.parametrize(
        ("action", "role", "words"),
        [
            ("add", "team", "added Japanese as a team language"),
            ("to_team", "team", "made Japanese a team language"),
            ("to_customer", "customer", "made Japanese a customer language"),
            ("remove", "customer", "removed Japanese"),
        ],
    )
    def test_every_last_change_action(self, action: str, role: str, words: str) -> None:
        history = (SettingsChange(AT, "U0ADMIN01", action, LanguageCode("ja"), role),)  # type: ignore[arg-type]
        line = text(tab(listed(("en", "team"), history=history)), "settings_last_change")
        assert line is not None and line.startswith(f"Last change: <@U0ADMIN01> {words} · ")


class TestReadOnlyView:
    def test_same_list_no_controls_and_the_who_line(self) -> None:
        blocks = tab(admin=False)
        assert [i for i in ids(blocks) if i.startswith("language_row_")] == [
            i for i in ids(tab()) if i.startswith("language_row_")
        ]
        assert not any("accessory" in b for b in blocks)
        assert block(blocks, "settings_add") is None
        assert text(blocks, "settings_who") == (
            "Only workspace admins and app admins can change these languages."
        )

    def test_a_change_notice_is_never_shown_to_a_member(self) -> None:
        notice = Notice("saved", ChangeRequest("remove", LanguageCode("ko")))
        assert block(tab(admin=False, notice=notice), "settings_notice") is None

    def test_a_refused_action_gets_the_not_admin_notice_after_the_who_line(self) -> None:
        blocks = tab(admin=False, notice=Notice("not_admin"))
        assert ids(blocks)[2:4] == ["settings_who", "settings_notice"]
        assert text(blocks, "settings_notice") == (
            "You can’t change languages. Only workspace admins and app admins can."
        )
        assert not any("accessory" in b for b in blocks)

    def test_a_plain_open_has_no_notice(self) -> None:
        assert block(tab(admin=False), "settings_notice") is None


class TestStatusLines:
    """UI-50 as 21.18 settles it."""

    UNREACHABLE = (
        "The saved language settings couldn’t be loaded. This list may be out of date, and "
        "changes may fail."
    )
    UNREACHABLE_SEED = (
        "The saved language settings couldn’t be loaded, so this is the bot’s starting list. "
        "Changes may fail until the settings can be read."
    )
    PAUSED = (
        "Changes are paused because the settings file has an error. Someone with access to the "
        "file must fix it by hand. Until then this is the last valid list."
    )
    OFF = "Language changes aren’t set up for this bot. This list comes from its configuration."

    def test_unreachable_is_for_admins_only_and_keeps_controls(self) -> None:
        for origin, line in (("stored", self.UNREACHABLE), ("seed", self.UNREACHABLE_SEED)):
            state = SettingsState(origin, "unreachable")  # type: ignore[arg-type]
            admin = tab(state=state)
            assert text(admin, "settings_status") == line
            assert block(admin, "settings_add") is not None
            member = tab(admin=False, state=state)
            assert block(member, "settings_status") is None
            assert block(member, "settings_who") is not None

    @pytest.mark.parametrize(("health", "line"), [("invalid", PAUSED), ("off", OFF)])
    def test_paused_and_not_set_up_are_shown_to_admins_without_controls(
        self, health: str, line: str
    ) -> None:
        blocks = tab(state=SettingsState("seed", health))  # type: ignore[arg-type]
        assert text(blocks, "settings_status") == line
        assert block(blocks, "settings_who") is None
        assert not any("accessory" in b for b in blocks)
        assert block(blocks, "settings_add") is None

    @pytest.mark.parametrize(
        "state",
        [
            SettingsState("stored", "unreachable"),
            SettingsState("seed", "unreachable"),
            SettingsState("stored", "invalid"),
            SettingsState("seed", "invalid"),
            SettingsState("seed", "off"),
        ],
        ids=["unreachable stored", "unreachable seed", "invalid stored", "invalid seed", "off"],
    )
    def test_a_member_never_gets_a_status_line(self, state: SettingsState) -> None:
        """Coordinator decision, 9 Dec 2026 (UI-50): admin view only; members cannot act on it."""
        blocks = tab(admin=False, state=state)
        assert block(blocks, "settings_status") is None
        assert text(blocks, "settings_who") == (
            "Only workspace admins and app admins can change these languages."
        )
        assert ids(blocks) == ids(tab(admin=False))
        assert not any("accessory" in b for b in blocks)

    def test_the_notice_comes_after_the_status_line(self) -> None:
        notice = Notice("paused", ChangeRequest("to_team", LanguageCode("ko")))
        blocks = tab(state=SettingsState("stored", "invalid"), notice=notice)
        assert ids(blocks)[2:4] == ["settings_status", "settings_notice"]
        assert (block(blocks, "settings_notice") or {})["text"]["type"] == "plain_text"


KO = LanguageCode("ko")


@pytest.mark.parametrize(
    ("kind", "request_", "words"),
    [
        ("saved", ChangeRequest("add", LanguageCode("ja"), "customer"),
         "Added Japanese as a customer language."),
        ("saved", ChangeRequest("add", LanguageCode("ja"), "team"),
         "Added Japanese as a team language."),
        ("saved", ChangeRequest("to_team", KO), "Korean is now a team language."),
        ("saved", ChangeRequest("to_customer", KO), "Korean is now a customer language."),
        ("saved", ChangeRequest("remove", LanguageCode("vi")), "Removed Vietnamese."),
        ("unchanged", ChangeRequest("add", KO, "customer"), "Korean is already in the list."),
        ("unchanged", ChangeRequest("to_team", KO), "Korean is already a team language."),
        ("unchanged", ChangeRequest("to_customer", KO), "Korean is already a customer language."),
        ("unchanged", ChangeRequest("remove", KO), "Korean was already removed."),
        ("not_saved", ChangeRequest("remove", KO),
         "We couldn’t save your change to Korean. Nothing was changed. Try again in a moment."),
        ("paused", ChangeRequest("remove", KO),
         "Your change to Korean wasn’t saved because changes are paused."),
        ("not_set_up", ChangeRequest("remove", KO),
         "Your change to Korean wasn’t saved because language changes aren’t set up here."),
        ("limit_reached", ChangeRequest("add", LanguageCode("ja"), "customer"),
         "The list already has 20 languages. Remove one before adding another."),
        ("reading_language", ChangeRequest("remove", EN),
         "English is the reading language and can’t be changed."),
        ("not_listed", ChangeRequest("to_team", LanguageCode("ja")),
         "That language isn’t in the list. Nothing was changed."),
    ],
)  # fmt: skip
def test_ui_47_notices_word_for_word(kind: NoticeKind, request_: ChangeRequest, words: str) -> None:
    assert notice_text(Notice(kind, request_)) == words
    assert text(tab(notice=Notice(kind, request_)), "settings_notice") == words


def test_ff_14_the_largest_view_stays_within_the_block_budget() -> None:
    codes = [c for c in SUPPORTED_LANGUAGES if c != "en"][:19]
    full = listed(("en", "team"), *[(c, "customer") for c in codes])
    longest = Notice("not_set_up", ChangeRequest("remove", LanguageCode("zu")))
    states = [SettingsState("seed", h) for h in ("ok", "unreachable", "invalid", "off")]  # type: ignore[arg-type]
    sizes: list[int] = []
    for state in states:
        for admin in (True, False):
            blocks = tab(full, admin=admin, state=state, notice=longest)
            sizes.append(len(blocks))
            block_ids = [b["block_id"] for b in blocks if "block_id" in b]
            assert len(block_ids) == len(set(block_ids))
    # The Design spec counts 29; an admin with the UI-50 unreachable line and a notice gets 30.
    assert max(sizes) == 30 <= MAX_HOME_BLOCKS


class TestAddDialog:
    def test_the_whole_catalog_sorted_with_already_added_marked(self) -> None:
        view = present.add_dialog(SEED)
        assert view["callback_id"] == "language_add"
        assert "private_metadata" not in view
        assert [view["title"], view["submit"], view["close"]] == [  # type: ignore[index]
            {"type": "plain_text", "text": t} for t in ("Add language", "Add", "Cancel")
        ]
        pick, role = view["blocks"]  # type: ignore[misc]
        assert pick["block_id"] == "language_pick"
        assert pick["label"]["text"] == "Language"
        assert pick["hint"]["text"] == "Only languages loomit Translator can detect are listed."
        element = pick["element"]
        assert element["type"] == "static_select" and element["action_id"] == "language"
        assert element["placeholder"]["text"] == "Type a name or code"
        assert "min_query_length" not in element
        labels = [o["text"]["text"] for o in element["options"]]
        assert len(labels) == 75 <= 100
        assert labels[0] == "Afrikaans (af)" and "Japanese (ja)" in labels
        assert "Korean (ko) · already added" in labels
        names = [label.split(" (")[0] for label in labels]
        assert names == sorted(names)
        assert all(len(o["value"]) == 2 for o in element["options"])
        assert role["block_id"] == "language_role"
        assert role["element"]["action_id"] == "role"
        assert role["element"]["initial_option"]["value"] == "customer"
        assert [
            (o["text"]["text"], o["description"]["text"], o["value"])
            for o in role["element"]["options"]
        ] == [
            ("Customer language",
             "Messages in it get a translation offer. Members can reply in it.", "customer"),
            ("Team language", "Recognized so no translation is offered.", "team"),
        ]  # fmt: skip

    @pytest.mark.parametrize(
        ("error", "code", "words"),
        [
            ("already_listed", KO,
             "Korean is already in the list. To change its role, use the menu on its row."),
            ("limit_reached", None,
             "The list already has 20 languages. Remove one before adding another."),
            ("unknown_language", None, "Choose a language from the list."),
            ("reading_language", EN, "English is the reading language and can’t be changed."),
            ("not_admin", None, "You can no longer change languages."),
        ],
    )  # fmt: skip
    def test_errors_word_for_word_on_the_language_block(
        self, error: str, code: LanguageCode | None, words: str
    ) -> None:
        assert add_error_text(error, code) == words  # type: ignore[arg-type]
        assert present.add_errors(error, code) == {"language_pick": words}  # type: ignore[arg-type]


class TestRemoveDialog:
    def body(self, languages: LanguageList, code: str) -> str:
        view = present.remove_dialog(languages, LanguageCode(code))
        assert view["callback_id"] == "language_remove"
        assert view["private_metadata"] == code
        assert [view["title"], view["submit"], view["close"]] == [  # type: ignore[index]
            {"type": "plain_text", "text": t} for t in ("Remove language", "Remove", "Cancel")
        ]
        (only,) = view["blocks"]  # type: ignore[misc]
        assert only["text"]["type"] == "plain_text"
        return only["text"]["text"]

    def test_a_customer_language(self) -> None:
        assert self.body(SEED, "ko") == (
            "Remove Korean (ko)? Messages in Korean will no longer get a translation offer, and "
            "Korean will leave the reply languages. Offers and drafts already open keep working."
        )

    def test_a_team_language(self) -> None:
        assert self.body(SEED, "es") == (
            "Remove Spanish (es)? loomit Translator will stop recognizing Spanish, so it can no "
            "longer tell that Spanish messages need no translation."
        )

    def test_the_last_customer_language(self) -> None:
        assert self.body(listed(("en", "team"), ("ko", "customer")), "ko").endswith(
            "keep working. This is the last customer language. No messages will get a "
            "translation offer until one is added."
        )


def test_the_empty_view_names_nothing() -> None:
    assert present.empty_home() == {
        "type": "home",
        "blocks": [{"type": "section", "text": {"type": "plain_text", "text": " "}}],
    }


def test_the_home_view_wraps_the_blocks() -> None:
    view = present.home(HomeTab(SEED, OK, True, EN))
    assert view["type"] == "home" and view["blocks"] == tab()
