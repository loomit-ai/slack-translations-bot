"""UI-41 to UI-50 · The Home tab and its two dialogs (Design spec: language settings).

Identifiers follow the Architecture contract 21.18 (final). Names come from the catalog, so the
tab, the offer and the reply selector call a language the same thing. Nothing here is a person's
text: the only person is the last-change author, shown as a Slack mention that Slack renders.
"""

from datetime import datetime
from typing import Any, Final

from slack_translator.delivery.views.notices import APP_NAME
from slack_translator.domain.home_tab import (
    AddError,
    HomeTab,
    LastChange,
    Notice,
    encode_row_value,
    language_name,
    last_change,
)
from slack_translator.domain.language_settings import LanguageList
from slack_translator.domain.languages import (
    MAX_CONFIGURED_LANGUAGES,
    SUPPORTED_LANGUAGES,
    ConfiguredLanguage,
    LanguageCode,
)

# SLK-07 as revised in 21.18
ROW_MENU: Final = "settings_row"
ADD_BUTTON: Final = "settings_add"
ADD_DIALOG: Final = "language_add"
REMOVE_DIALOG: Final = "language_remove"
PICK_BLOCK: Final = "language_pick"
PICK_ACTION: Final = "language"
ROLE_BLOCK: Final = "language_role"
ROLE_ACTION: Final = "role"
NOTICE_BLOCK: Final = "settings_notice"
STATUS_BLOCK: Final = "settings_status"
WHO_BLOCK: Final = "settings_who"
MAX_HOME_BLOCKS: Final = 100

HEADING: Final = "Language settings"
INTRO: Final = (
    f"{APP_NAME} recognizes these languages in the channels it serves. Messages in a customer "
    "language get a private translation offer for X3M members."
)
WHO: Final = "Only workspace admins and app admins can change these languages."
TEAM_HEADING: Final = "*Team languages* · no translation offer"
CUSTOMER_HEADING: Final = "*Customer languages* · translation offer"
CHINESE_LINE: Final = "Simplified and Traditional characters"
LIMIT_LINE: Final = (
    f"The list has the maximum of {MAX_CONFIGURED_LANGUAGES} languages. Remove one to add another."
)
_EMPTY: Final = (
    "No customer languages. No messages get a translation offer, and there are no reply "
    "languages. Members can still translate a message from its menu."
)
EMPTY_ADMIN: Final = f"{_EMPTY} Choose Add language to add one."
EMPTY_READ_ONLY: Final = f"{_EMPTY} Ask an app admin to add one."
NO_CHANGES: Final = "No changes yet. These are the languages set at first start."

# UI-50, keyed by (health, origin). `ok` has no line.
STATUS_UNREACHABLE_STORED: Final = (
    "The saved language settings couldn’t be loaded. This list may be out of date, and changes "
    "may fail."
)
STATUS_UNREACHABLE_SEED: Final = (
    "The saved language settings couldn’t be loaded, so this is the bot’s starting list. Changes "
    "may fail until the settings can be read."
)
STATUS_PAUSED: Final = (
    "Changes are paused because the settings file has an error. Someone with access to the file "
    "must fix it by hand. Until then this is the last valid list."
)
STATUS_OFF: Final = (
    "Language changes aren’t set up for this bot. This list comes from its configuration."
)

# 21.18: after a person's own settings action is refused because they are not an admin.
NOT_ADMIN_NOTICE: Final = "You can’t change languages. Only workspace admins and app admins can."

# UI-45
PLACEHOLDER: Final = "Type a name or code"
HINT: Final = f"Only languages {APP_NAME} can detect are listed."
CUSTOMER_DESCRIPTION: Final = "Messages in it get a translation offer. Members can reply in it."
TEAM_DESCRIPTION: Final = "Recognized so no translation is offered."
LIMIT_ERROR: Final = (
    f"The list already has {MAX_CONFIGURED_LANGUAGES} languages. Remove one before adding another."
)


class SlackSettingsPresenter:
    """`SettingsPresenter` with the Design spec's blocks."""

    def home(self, tab: HomeTab) -> dict[str, object]:
        return {"type": "home", "blocks": home_blocks(tab)}

    def empty_home(self) -> dict[str, object]:
        # D-3: one blank section, no text naming anything.
        return {"type": "home", "blocks": [{"type": "section", "text": {"type": "plain_text",
                                                                        "text": " "}}]}  # fmt: skip

    def add_dialog(self, languages: LanguageList) -> dict[str, object]:
        return add_dialog(languages)

    def remove_dialog(self, languages: LanguageList, code: LanguageCode) -> dict[str, object]:
        return remove_dialog(languages, code)

    def add_errors(self, error: AddError, code: LanguageCode | None) -> dict[str, str]:
        return {PICK_BLOCK: add_error_text(error, code)}


def home_blocks(tab: HomeTab) -> list[dict[str, Any]]:
    """UI-41 (admin) or UI-42 (read-only), in the Design spec's reading order: heading, intro,
    status or who-can-change line, notice, the two groups, Add or limit, last change."""
    controls = tab.controls
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "block_id": "settings_heading",
            "text": {"type": "plain_text", "text": HEADING},
        },
        {
            "type": "section",
            "block_id": "settings_intro",
            "text": {"type": "mrkdwn", "text": INTRO},
        },
    ]
    status = _status_line(tab)
    if status is not None:
        blocks.append(_context(STATUS_BLOCK, status, "plain_text"))
    elif not tab.admin:
        blocks.append(_context(WHO_BLOCK, WHO, "plain_text"))
    # A member's view carries one notice only: the refusal of their own action (21.18).
    if tab.notice is not None and (tab.admin or tab.notice.kind == "not_admin"):
        blocks.append(
            {
                "type": "section",
                "block_id": NOTICE_BLOCK,
                "text": {"type": "plain_text", "text": notice_text(tab.notice)},
            }
        )
    blocks.append({"type": "divider"})

    team, customer = _groups(tab)
    blocks.append(_section("settings_team_heading", TEAM_HEADING))
    blocks += [_row(lang, tab, controls=controls) for lang in team]
    blocks.append(_section("settings_customer_heading", CUSTOMER_HEADING))
    if customer:
        blocks += [_row(lang, tab, controls=controls) for lang in customer]
    else:
        empty = EMPTY_ADMIN if controls else EMPTY_READ_ONLY
        blocks.append(
            {"type": "section", "block_id": "settings_empty",
             "text": {"type": "plain_text", "text": empty}}
        )  # fmt: skip
    blocks.append({"type": "divider"})

    if controls:
        if len(tab.languages.languages) >= MAX_CONFIGURED_LANGUAGES:
            blocks.append(_context("settings_limit", LIMIT_LINE, "plain_text"))
        else:
            blocks.append(
                {
                    "type": "actions",
                    "block_id": "settings_add",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": ADD_BUTTON,
                            "style": "primary",
                            "text": {"type": "plain_text", "text": "Add language"},
                        }
                    ],
                }
            )
    blocks.append(_context("settings_last_change", last_change_text(tab.languages), "mrkdwn"))
    return blocks


def notice_text(notice: Notice) -> str:
    """UI-47, word for word."""
    if notice.kind == "not_admin":
        return NOT_ADMIN_NOTICE
    request = notice.request
    assert request is not None, "every notice but not_admin names the change"
    name = language_name(request.code)
    kind = notice.kind
    if kind == "saved":
        if request.action == "add":
            return f"Added {name} as a {request.role or 'customer'} language."
        if request.action == "remove":
            return f"Removed {name}."
        role = "team" if request.action == "to_team" else "customer"
        return f"{name} is now a {role} language."
    if kind == "unchanged":
        if request.action == "add":
            return f"{name} is already in the list."
        if request.action == "remove":
            return f"{name} was already removed."
        role = "team" if request.action == "to_team" else "customer"
        return f"{name} is already a {role} language."
    if kind == "not_saved":
        return (
            f"We couldn’t save your change to {name}. Nothing was changed. Try again in a moment."
        )
    if kind == "paused":
        return f"Your change to {name} wasn’t saved because changes are paused."
    if kind == "not_set_up":
        return f"Your change to {name} wasn’t saved because language changes aren’t set up here."
    if kind == "limit_reached":
        return LIMIT_ERROR
    if kind == "reading_language":
        return f"{name} is the reading language and can’t be changed."
    return "That language isn’t in the list. Nothing was changed."


def last_change_text(languages: LanguageList) -> str:
    """UI-48. Slack renders the mention as the person's name and the date in the viewer's zone."""
    change = last_change(languages)
    if change is None:
        return NO_CHANGES
    return f"Last change: <@{change.by}> {_action_words(change)} · {_date_token(change.at)}"


def add_dialog(languages: LanguageList) -> dict[str, object]:
    """UI-45 with a `static_select` of the whole catalog (ADR-016)."""
    listed = {lang.code for lang in languages.languages}
    options = [
        {"text": {"type": "plain_text", "text": _option_label(code, name, code in listed)},
         "value": code}
        for code, name in sorted(SUPPORTED_LANGUAGES.items(), key=lambda item: item[1])
    ]  # fmt: skip
    customer = {
        "text": {"type": "plain_text", "text": "Customer language"},
        "description": {"type": "plain_text", "text": CUSTOMER_DESCRIPTION},
        "value": "customer",
    }
    team = {
        "text": {"type": "plain_text", "text": "Team language"},
        "description": {"type": "plain_text", "text": TEAM_DESCRIPTION},
        "value": "team",
    }
    return {
        "type": "modal",
        "callback_id": ADD_DIALOG,
        "title": {"type": "plain_text", "text": "Add language"},
        "submit": {"type": "plain_text", "text": "Add"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": PICK_BLOCK,
                "label": {"type": "plain_text", "text": "Language"},
                "hint": {"type": "plain_text", "text": HINT},
                "element": {
                    "type": "static_select",
                    "action_id": PICK_ACTION,
                    "placeholder": {"type": "plain_text", "text": PLACEHOLDER},
                    "options": options,
                },
            },
            {
                "type": "input",
                "block_id": ROLE_BLOCK,
                "label": {"type": "plain_text", "text": "Role"},
                "element": {
                    "type": "radio_buttons",
                    "action_id": ROLE_ACTION,
                    "initial_option": customer,
                    "options": [customer, team],
                },
            },
        ],
    }


def add_error_text(error: AddError, code: LanguageCode | None) -> str:
    """UI-45 errors, word for word."""
    name = language_name(code) if code is not None else ""
    if error == "already_listed":
        return f"{name} is already in the list. To change its role, use the menu on its row."
    if error == "limit_reached":
        return LIMIT_ERROR
    if error == "reading_language":
        return f"{name} is the reading language and can’t be changed."
    if error == "not_admin":
        return "You can no longer change languages."
    return "Choose a language from the list."


def remove_dialog(languages: LanguageList, code: LanguageCode) -> dict[str, object]:
    """UI-46. `private_metadata` is the code alone (SLK-06)."""
    name = language_name(code)
    listed = next((lang for lang in languages.languages if lang.code == code), None)
    if listed is not None and listed.role == "team":
        text = (
            f"Remove {name} ({code})? {APP_NAME} will stop recognizing {name}, so it can no "
            f"longer tell that {name} messages need no translation."
        )
    else:
        text = (
            f"Remove {name} ({code})? Messages in {name} will no longer get a translation offer, "
            f"and {name} will leave the reply languages. Offers and drafts already open keep "
            "working."
        )
        if languages.customer_count == 1 and listed is not None:
            text += (
                " This is the last customer language. No messages will get a translation offer "
                "until one is added."
            )
    return {
        "type": "modal",
        "callback_id": REMOVE_DIALOG,
        "private_metadata": code,
        "title": {"type": "plain_text", "text": "Remove language"},
        "submit": {"type": "plain_text", "text": "Remove"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [{"type": "section", "text": {"type": "plain_text", "text": text}}],
    }


def _status_line(tab: HomeTab) -> str | None:
    """UI-50, admin view only (coordinator decision, 9 Dec 2026): members cannot act on the
    store's state, so they always get the plain read-only list with the who-can-change line."""
    if not tab.admin:
        return None
    health, origin = tab.state.health, tab.state.origin
    if health == "invalid":
        return STATUS_PAUSED
    if health == "off":
        return STATUS_OFF
    if health == "unreachable":
        return STATUS_UNREACHABLE_SEED if origin == "seed" else STATUS_UNREACHABLE_STORED
    return None


def _groups(
    tab: HomeTab,
) -> tuple[list[ConfiguredLanguage], list[ConfiguredLanguage]]:
    """Reading language first, then alphabetical by English name in each group (UI-41)."""
    by_name = sorted(tab.languages.languages, key=lambda lang: language_name(lang.code))
    reading = [lang for lang in by_name if lang.code == tab.read_language]
    team = reading + [l for l in by_name if l.role == "team" and l.code != tab.read_language]  # noqa: E741
    customer = [lang for lang in by_name if lang.role == "customer"]
    return team, customer


def _row(lang: ConfiguredLanguage, tab: HomeTab, *, controls: bool) -> dict[str, Any]:
    name = language_name(lang.code)
    text = f"*{name}* ({lang.code})"
    reading = lang.code == tab.read_language
    if reading:
        text += f"\nTranslations are shown in {name}. This language can't be changed."
    elif lang.code == "zh":
        text += f"\n{CHINESE_LINE}"
    block: dict[str, Any] = {
        "type": "section",
        "block_id": f"language_row_{lang.code}",
        "text": {"type": "mrkdwn", "text": text},
    }
    if controls and not reading:
        if lang.role == "team":
            first = ("Make customer language", encode_row_value("to_customer", lang.code))
        else:
            first = ("Make team language", encode_row_value("to_team", lang.code))
        remove = ("Remove", encode_row_value("remove", lang.code))
        block["accessory"] = {
            "type": "overflow",
            "action_id": ROW_MENU,
            "options": [
                {"text": {"type": "plain_text", "text": label}, "value": value}
                for label, value in (first, remove)
            ],
        }
    return block


def _section(block_id: str, text: str) -> dict[str, Any]:
    return {"type": "section", "block_id": block_id, "text": {"type": "mrkdwn", "text": text}}


def _context(block_id: str, text: str, kind: str) -> dict[str, Any]:
    return {"type": "context", "block_id": block_id, "elements": [{"type": kind, "text": text}]}


def _option_label(code: str, name: str, listed: bool) -> str:
    return f"{name} ({code}) · already added" if listed else f"{name} ({code})"


def _action_words(change: LastChange) -> str:
    name = language_name(change.code)
    if change.action == "add":
        return f"added {name} as a {change.role} language"
    if change.action == "remove":
        return f"removed {name}"
    return f"made {name} a {'team' if change.action == 'to_team' else 'customer'} language"


def _date_token(at: datetime) -> str:
    epoch = int(at.timestamp())
    fallback = at.strftime("%Y-%m-%d %H:%M")
    return f"<!date^{epoch}^{{date_short_pretty}} at {{time}}|{fallback} UTC>"
