"""FLOW-09 · Reading `/translate "language" "message"` (0.4, use case D, UI-34).

Pure. Two quoted arguments: the first names a configured customer language by English name,
Spanish name or code, without regard to case; the second is the member's message. The message
runs to the last closing quote, so it may itself contain quotes. Nothing else is accepted.
"""

import re
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Final, Literal

from slack_translator.domain.drafts import DEFAULT_CHINESE_SCRIPT, input_problem
from slack_translator.domain.languages import ConfiguredLanguage, Script

OPENING_QUOTES: Final = '"“„«'
CLOSING_QUOTES: Final = '"”“»'

# Spanish names of the languages a team might configure as customer languages (UI-34).
SPANISH_NAMES: Final[Mapping[str, str]] = {
    "ar": "árabe",
    "de": "alemán",
    "en": "inglés",
    "es": "español",
    "fr": "francés",
    "hi": "hindi",
    "id": "indonesio",
    "it": "italiano",
    "ja": "japonés",
    "ko": "coreano",
    "ms": "malayo",
    "nl": "neerlandés",
    "pl": "polaco",
    "pt": "portugués",
    "ru": "ruso",
    "th": "tailandés",
    "tl": "tagalo",
    "tr": "turco",
    "uk": "ucraniano",
    "vi": "vietnamita",
    "zh": "chino",
}

# Decision 10 (Federico, 28 Nov 2026): Simplified. The forms that name a Chinese script are
# honoured; plain "Chinese" uses the default.
_CHINESE_SCRIPTS: Final[Mapping[str, Script]] = {
    "zh-hans": "Hans",
    "chinese simplified": "Hans",
    "chinese (simplified)": "Hans",
    "simplified chinese": "Hans",
    "chino simplificado": "Hans",
    "zh-hant": "Hant",
    "chinese traditional": "Hant",
    "chinese (traditional)": "Hant",
    "traditional chinese": "Hant",
    "chino tradicional": "Hant",
}

CommandProblem = Literal["syntax", "language", "blank", "too_long"]


@dataclass(frozen=True, slots=True)
class CommandRequest:
    target: str  # BCP 47, as a reply draft's target: "ko", "zh-Hans"
    text: str


def parse_command(
    raw: str, languages: Collection[ConfiguredLanguage]
) -> CommandRequest | CommandProblem:
    parts = _two_quoted(raw)
    if parts is None:
        return "syntax"
    name, text = parts
    target = resolve_target(name, languages)
    if target is None:
        return "language"
    problem = input_problem(text)
    if problem is not None:
        return problem
    return CommandRequest(target, text)


def resolve_target(name: str, languages: Collection[ConfiguredLanguage]) -> str | None:
    """The target tag a language name names, among the configured customer languages."""
    key = _folded(name)
    customers = {lang.code for lang in languages if lang.role == "customer"}
    if "zh" in customers and key in _CHINESE_SCRIPTS:
        return f"zh-{_CHINESE_SCRIPTS[key]}"
    for lang in languages:
        if lang.role != "customer":
            continue
        names = {_folded(lang.code), _folded(lang.name)}
        spanish = SPANISH_NAMES.get(lang.code)
        if spanish is not None:
            names.add(_folded(spanish))
        if key in names:
            return f"zh-{DEFAULT_CHINESE_SCRIPT}" if lang.code == "zh" else str(lang.code)
    return None


def _folded(name: str) -> str:
    """Case, spacing and accents do not matter: "Inglés", "ingles" and "INGLÉS" are one name."""
    decomposed = unicodedata.normalize("NFKD", " ".join(name.split()).casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _two_quoted(raw: str) -> tuple[str, str] | None:
    text = raw.strip()
    if len(text) < 4 or text[0] not in OPENING_QUOTES:
        return None
    end = next((i for i in range(1, len(text)) if text[i] in CLOSING_QUOTES), None)
    if end is None:
        return None
    name = text[1:end]
    rest = text[end + 1 :]
    if not rest[:1].isspace():
        return None
    rest = rest.strip()
    if len(rest) < 2 or rest[0] not in OPENING_QUOTES or rest[-1] not in CLOSING_QUOTES:
        return None
    message = rest[1:-1]
    if not name.strip() or _QUOTED_LANGUAGE.search(name):
        return None
    return name.strip(), message


_QUOTED_LANGUAGE: Final = re.compile(r"[\n\r]")
