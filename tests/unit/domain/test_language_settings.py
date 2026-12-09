"""IF-10 · The rules for changing the language list and the invariants of a stored list."""

from datetime import UTC, datetime, timedelta

import pytest

from slack_translator.domain.language_settings import (
    MAX_HISTORY,
    ChangeRequest,
    LanguageList,
    SettingsChange,
    apply_change,
    check_list,
    seeded_list,
)
from slack_translator.domain.languages import (
    MAX_CONFIGURED_LANGUAGES,
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
    parse_language_seed,
)

EN = LanguageCode("en")
ADMIN = "U0ADMIN01"
AT = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
SEED = parse_language_seed("en:team,es:team,ko:customer")


def listed(*entries: str) -> LanguageList:
    return LanguageList(
        languages=parse_language_seed(",".join(entries)),
        updated_by=None,
        updated_at=None,
        history=(),
    )


def change(
    current: LanguageList, action: str, code: str, role: str | None = None
) -> LanguageList | str | None:
    return apply_change(
        current,
        ChangeRequest(action, LanguageCode(code), role),  # type: ignore[arg-type]
        read_language=EN,
        by=ADMIN,
        at=AT,
    )


class TestApplyChange:
    def test_add_appends_with_the_catalog_name_and_records_who_and_when(self) -> None:
        result = change(listed("en:team"), "add", "vi", "customer")

        assert isinstance(result, LanguageList)
        assert result.languages[-1] == ConfiguredLanguage(
            LanguageCode("vi"), "Vietnamese", "customer"
        )
        assert (result.updated_by, result.updated_at) == (ADMIN, AT)
        assert result.history == (
            SettingsChange(at=AT, by=ADMIN, action="add", code=LanguageCode("vi"), role="customer"),
        )

    def test_role_changes_and_remove_keep_the_order_of_the_others(self) -> None:
        current = listed("en:team", "es:team", "ko:customer")

        moved = change(current, "to_customer", "es")
        assert isinstance(moved, LanguageList)
        assert [(lang.code, lang.role) for lang in moved.languages] == [
            ("en", "team"),
            ("es", "customer"),
            ("ko", "customer"),
        ]
        removed = change(moved, "remove", "es")
        assert isinstance(removed, LanguageList)
        assert [lang.code for lang in removed.languages] == ["en", "ko"]
        assert removed.history[-1].role == "customer", "remove records the role it had"

    @pytest.mark.parametrize(
        ("action", "code", "role", "expected"),
        [
            ("add", "xx", "customer", "unknown_language"),
            ("remove", "xx", None, "unknown_language"),
            ("remove", "en", None, "reading_language"),
            ("to_customer", "en", None, "reading_language"),
            ("add", "en", "team", "reading_language"),
            ("to_team", "vi", None, "not_listed"),
            ("to_customer", "vi", None, "not_listed"),
        ],
    )
    def test_refusals(self, action: str, code: str, role: str | None, expected: str) -> None:
        assert change(listed("en:team", "ko:customer"), action, code, role) == expected

    @pytest.mark.parametrize(
        ("action", "code", "role"),
        [
            ("add", "ko", "customer"),
            ("add", "ko", "team"),
            ("to_customer", "ko", None),
            ("remove", "vi", None),
        ],
    )
    def test_an_end_state_that_already_holds_is_nothing_to_write(
        self, action: str, code: str, role: str | None
    ) -> None:
        assert change(listed("en:team", "ko:customer"), action, code, role) is None

    def test_the_rules_run_in_the_contracts_order(self) -> None:
        full = LanguageList(
            languages=tuple(
                ConfiguredLanguage(LanguageCode(code), name, "team" if code == "en" else "customer")
                for code, name in list(SUPPORTED_LANGUAGES.items())[:MAX_CONFIGURED_LANGUAGES]
            ),
            updated_by=None,
            updated_at=None,
            history=(),
        )
        assert any(lang.code == "en" for lang in full.languages)
        listed_code = full.languages[0].code

        assert change(full, "add", "zz", "customer") == "unknown_language"
        assert change(full, "add", "en", "customer") == "reading_language"
        assert change(full, "add", listed_code, "customer") is None, "already holds beats the limit"
        assert change(full, "add", "zu", "customer") == "limit_reached"

    def test_add_without_a_role_adds_a_customer_language(self) -> None:
        result = change(listed("en:team"), "add", "ko")
        assert isinstance(result, LanguageList) and result.languages[-1].role == "customer"

    def test_the_history_keeps_the_newest_fifty(self) -> None:
        old = tuple(
            SettingsChange(AT - timedelta(minutes=i), ADMIN, "add", LanguageCode("ko"), "customer")
            for i in range(MAX_HISTORY + 7, 0, -1)
        )
        current = LanguageList(listed("en:team").languages, None, None, old)

        result = change(current, "add", "vi", "customer")

        assert isinstance(result, LanguageList)
        assert len(result.history) == MAX_HISTORY
        assert result.history[-1].code == "vi"
        assert result.history[0] == old[-(MAX_HISTORY - 1)]

    def test_a_list_with_no_customer_language_is_valid(self) -> None:
        result = change(listed("en:team", "ko:customer"), "remove", "ko")
        assert isinstance(result, LanguageList) and result.customer_count == 0
        assert check_list(result, read_language=EN) is None

    def test_hand_written_names_are_replaced_by_the_catalogs(self) -> None:
        current = LanguageList((ConfiguredLanguage(EN, "Inglés", "team"),), None, None, ())
        result = change(current, "add", "ko", "customer")
        assert isinstance(result, LanguageList)
        assert [lang.name for lang in result.languages] == ["English", "Korean"]


class TestCheckList:
    @pytest.mark.parametrize(
        ("languages", "problem"),
        [
            ((("en", "team"), ("xx", "customer")), "unknown_code"),
            ((("en", "team"), ("ko", "customer"), ("ko", "team")), "duplicate_code"),
            ((), "count"),
            ((("es", "team"),), "read_language"),
            ((("en", "customer"),), "read_language"),
        ],
    )
    def test_each_broken_invariant_is_named(
        self, languages: tuple[tuple[str, str], ...], problem: str
    ) -> None:
        list_ = LanguageList(
            tuple(
                ConfiguredLanguage(LanguageCode(code), code, role)  # type: ignore[arg-type]
                for code, role in languages
            ),
            None,
            None,
            (),
        )
        assert check_list(list_, read_language=EN) == problem

    def test_more_than_twenty_is_a_count_problem(self) -> None:
        codes = list(SUPPORTED_LANGUAGES)[: MAX_CONFIGURED_LANGUAGES + 1]
        list_ = LanguageList(
            tuple(
                ConfiguredLanguage(LanguageCode(c), c, "team" if c == "en" else "customer")
                for c in codes
            ),
            None,
            None,
            (),
        )
        assert "en" in codes
        assert check_list(list_, read_language=EN) == "count"


def test_the_seeded_list_names_nobody_and_has_one_seed_entry() -> None:
    seeded = seeded_list(SEED, at=AT)

    assert seeded.languages == SEED
    assert (seeded.updated_by, seeded.updated_at) == (None, None)
    assert seeded.history == (SettingsChange(at=AT, by=None, action="seed", code=None, role=None),)
    assert check_list(seeded, read_language=EN) is None
