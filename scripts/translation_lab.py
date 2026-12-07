"""US-13 · The shared parts of the terminal tools that try translations outside Slack.

`translate_one.py` and `translate_file.py` use the bot's own translator
(`slack_translator.infrastructure.openai_translator`) unchanged: same prompt, same request. Only
the settings differ, and they come from an env file named on the command line, validated by the
bot's own `Settings` so the rules cannot drift. No Slack token is needed.

Sample and results files hold real message text. They never go into a log line, and the tools
print no message text except the translation the person asked to see.
"""

import csv
import io
import json
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Protocol, cast
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from slack_translator.delivery.settings import Settings, invalid_keys
from slack_translator.domain.detection import Detection
from slack_translator.domain.errors import ModelCallRecord, ModelError, Purpose
from slack_translator.domain.intake import classify_result
from slack_translator.domain.languages import SUPPORTED_LANGUAGES, LanguageCandidate, LanguageCode
from slack_translator.domain.ports import Telemetry
from slack_translator.domain.text import MIN_LETTERS, clean_for_detection, letter_count
from slack_translator.infrastructure.lingua_classifier import LinguaClassifier
from slack_translator.infrastructure.openai_translator import (
    READING_PROMPT,
    REPLY_PROMPT,
    VERIFICATION_PROMPT,
    OpenAITranslator,
    Prompt,
)
from slack_translator.infrastructure.system_clock import SystemClock

REPO: Final = Path(__file__).resolve().parents[1]

# The bot's settings need Slack values the tools never use. These fixed placeholders are not
# secrets, and they win over anything in the file, so a real token there is never read.
_PLACEHOLDERS: Final = {
    "CHANNEL_ALLOWLIST": "C00000000",
    "SLACK_BOT_TOKEN": "xoxb-not-used-by-this-tool",
    "SLACK_APP_TOKEN": "xapp-not-used-by-this-tool",
    "APP_ENV": "development",
}

TARGET_TAG: Final = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
_MESSAGE_COLUMNS: Final = ("message", "text", "source")

RESULT_COLUMNS: Final = (
    "source",
    "translation",
    "target_language",
    "seconds",
    "worked",
    "error",
    "http_status",
    "slack_tokens",
    "detected_language",
    "lead",
    "bot_decision",
    "model",
    "endpoint",
    "prompt_tokens",
    "completion_tokens",
    "case_id",
    "category",
    "purpose",
    "verdict",
    "verdict_reason",
    "rating",
    "notes",
)

RATINGS: Final = ("usable", "needs edits", "wrong")

# What a call is for (CR-13), and the prompt each purpose uses.
PURPOSES: Final[tuple[Purpose, ...]] = ("read", "reply", "verify")
_PROMPTS: Final[dict[Purpose, Prompt]] = {
    "read": READING_PROMPT,
    "reply": REPLY_PROMPT,
    "verify": VERIFICATION_PROMPT,
}

_CODE_BLOCK: Final = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE: Final = re.compile(r"`[^`\n]*`")
_CONTROL: Final = re.compile(r"<(?:[@#!]|https?:|mailto:|tel:)[^<>\n]*>")
_EMOJI: Final = re.compile(r":[A-Za-z+_][A-Za-z0-9_+\-]*:")

_DECISIONS: Final = {
    "customer": "offer (customer language)",
    "team": "no offer (team language)",
    "other": "no offer (other language)",
    "low_confidence": "no offer (lead too low)",
    "error": "no offer (detection failed)",
}


class ProfileError(Exception):
    """A problem the person can fix: a bad env file, a missing sample, an unsafe results path.

    The message names keys and paths and never a setting's value.
    """


def _env_value(raw: str) -> str:
    """A quoted value is what sits between its quotes; in an unquoted one, ` #` starts a comment."""
    value = raw.strip()
    if value and value[0] in "\"'":
        end = value.find(value[0], 1)
        if end != -1:
            return value[1:end]
        return value
    comment = re.search(r"\s#", value)
    return value[: comment.start()].rstrip() if comment else value


def read_env_file(path: Path) -> dict[str, str]:
    """`KEY=VALUE` lines. Comments, blank lines, `export`, quotes and a trailing ` # comment`
    after an unquoted value are handled."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ProfileError(f"env file not found: {path}") from None
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        values[key] = _env_value(value)
    return values


def env_paths(given: Sequence[str]) -> list[Path]:
    """The env files named on the command line: repeated flags or comma-separated, in order."""
    return [Path(part.strip()) for item in given for part in item.split(",") if part.strip()]


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    settings: Settings

    @property
    def model(self) -> str:
        return self.settings.translator_model

    @property
    def host(self) -> str:
        return urlsplit(self.settings.translator_base_url).hostname or "unknown"


def load_profile_layers(paths: Sequence[Path]) -> Profile:
    """Settings from several env files; a later file overrides an earlier one key by key.

    A base file can hold the key and a small overlay can switch only the model, so no secret is
    copied. The profile is named after the last file.
    """
    values: dict[str, str] = {}
    for path in paths:
        values.update(read_env_file(path))
    try:
        settings = Settings.from_environ({**values, **_PLACEHOLDERS})
    except ValidationError as error:
        names = ", ".join(invalid_keys(error))
        files = ", ".join(path.name for path in paths)
        raise ProfileError(f"missing or invalid settings in {files}: {names}") from None
    return Profile(name=paths[-1].stem, settings=settings)


def load_profile(path: Path) -> Profile:
    return load_profile_layers([path])


@dataclass(frozen=True, slots=True)
class TokenCheck:
    """Slack tokens of the source that the translation lost or changed, and control sequences it
    added (step 9 says to leave mentions, links, emoji codes and code untouched)."""

    missing: tuple[str, ...]
    added: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.missing and not self.added

    def describe(self) -> str:
        def shown(tokens: Sequence[str]) -> str:
            return ", ".join(token.replace("\n", "\\n") for token in tokens)

        parts: list[str] = []
        if self.missing:
            parts.append(f"missing: {shown(self.missing)}")
        if self.added:
            parts.append(f"added: {shown(self.added)}")
        return "; ".join(parts) or "ok"


def _scan(text: str) -> tuple[Counter[str], Counter[str]]:
    """The protected tokens of a text, and the Slack control sequences outside code."""
    protected: Counter[str] = Counter()
    controls: Counter[str] = Counter()
    rest = text
    for pattern in (_CODE_BLOCK, _INLINE_CODE):
        protected.update(match.group(0) for match in pattern.finditer(rest))
        rest = pattern.sub(" ", rest)
    found = [match.group(0) for match in _CONTROL.finditer(rest)]
    protected.update(found)
    controls.update(found)
    rest = _CONTROL.sub(" ", rest)
    protected.update(match.group(0) for match in _EMOJI.finditer(rest))
    return protected, controls


def check_slack_tokens(source: str, translation: str) -> TokenCheck:
    source_tokens, source_controls = _scan(source)
    translated_tokens, translated_controls = _scan(translation)
    missing = list((source_tokens - translated_tokens).elements())
    added = list((translated_controls - source_controls).elements())
    return TokenCheck(missing=tuple(missing), added=tuple(added))


def read_messages(path: Path) -> list[str]:
    """One message per line, or a CSV (a `message`, `text` or `source` column, else the first)."""
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except FileNotFoundError:
        raise ProfileError(f"sample file not found: {path}") from None
    return parse_messages(text, is_csv=path.suffix.lower() == ".csv", name=str(path))


def parse_messages(text: str, *, is_csv: bool, name: str) -> list[str]:
    """The messages in the text of a sample file. `name` is only used to word the error."""
    messages = _csv_messages(text) if is_csv else [m for m in text.splitlines() if m.strip()]
    if not messages:
        raise ProfileError(f"no messages in {name}")
    return messages


def _csv_messages(text: str) -> list[str]:
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        return []
    header = [cell.strip().lower() for cell in rows[0]]
    column = next((header.index(name) for name in _MESSAGE_COLUMNS if name in header), None)
    body = rows[1:] if column is not None else rows
    index = column if column is not None else 0
    return [row[index] for row in body if len(row) > index and row[index].strip()]


def ensure_private_path(path: Path) -> None:
    """Refuse a results path inside the repository that git would not ignore."""
    resolved = path.resolve()
    if not resolved.is_relative_to(REPO):
        return
    try:
        result = subprocess.run(
            ["git", "-C", str(REPO), "check-ignore", "-q", "--", str(resolved)],
            capture_output=True,
            check=False,
        )
    except OSError:
        return
    if result.returncode == 1:
        raise ProfileError(
            f"{path} is inside the repository and not ignored by git; "
            "use the lab/ folder or a place outside the repository"
        )


def default_results_path(sample: Path, profile: Profile, target: str, now: datetime) -> Path:
    stamp = f"{now:%Y%m%d-%H%M%S}"
    return REPO / "lab" / "results" / f"{sample.stem}-{profile.name}-{target}-{stamp}.csv"


@dataclass(frozen=True, slots=True)
class Outcome:
    source: str
    translation: str
    target: str
    seconds: float
    worked: bool
    error: str = ""
    http_status: int | None = None
    check: TokenCheck = TokenCheck((), ())
    detected_code: str | None = None
    detected_name: str | None = None
    lead: float | None = None
    decision: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    case_id: str = ""
    category: str = ""
    purpose: Purpose = "read"
    verdict: str = ""  # `pass`, `fail` or `error` when the rule of translation_cases was applied
    verdict_reason: str = ""
    rating: str = ""
    notes: str = ""


_FORMULA_STARTS: Final = ("=", "+", "-", "@", "\t", "\r")


def spreadsheet_safe(value: str | int) -> str | int:
    """A text a spreadsheet would run as a formula gets a leading apostrophe, which Excel and
    Sheets show as plain text. Source text comes from customers and translations from a model, so
    a results file must never carry a live formula. Numbers and other text are left as they are."""
    if isinstance(value, str) and value.startswith(_FORMULA_STARTS):
        return f"'{value}"
    return value


def write_results(path: Path, outcomes: Sequence[Outcome], profile: Profile) -> None:
    """One row per message, with `rating` (one of `RATINGS`) and `notes` columns. The terminal
    tools leave them empty for a person to fill in; the page fills them from the person's marks.
    A cell that would be a formula in a spreadsheet gets a leading apostrophe (`spreadsheet_safe`).
    UTF-8 with a byte-order mark so a spreadsheet reads Korean."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(RESULT_COLUMNS)
        for outcome in outcomes:
            row = [
                outcome.source,
                outcome.translation,
                outcome.target,
                f"{outcome.seconds:.2f}",
                "yes" if outcome.worked else "no",
                outcome.error,
                "" if outcome.http_status is None else outcome.http_status,
                outcome.check.describe() if outcome.worked else "",
                outcome.detected_code or "",
                "" if outcome.lead is None else f"{outcome.lead:.3f}",
                outcome.decision,
                profile.model,
                profile.host,
                "" if outcome.prompt_tokens is None else outcome.prompt_tokens,
                "" if outcome.completion_tokens is None else outcome.completion_tokens,
                outcome.case_id,
                outcome.category,
                outcome.purpose,
                outcome.verdict,
                outcome.verdict_reason,
                outcome.rating,
                outcome.notes,
            ]
            writer.writerow([spreadsheet_safe(cell) for cell in row])


class _Records:
    """A telemetry that only keeps the model call records, to read time and tokens from."""

    def __init__(self) -> None:
        self.records: list[ModelCallRecord] = []

    def model_call(self, record: ModelCallRecord, *, correlation_id: str | None = None) -> None:
        self.records.append(record)


_ALL_LANGUAGES: Final = tuple(
    LanguageCandidate(LanguageCode(code), name) for code, name in SUPPORTED_LANGUAGES.items()
)


class Lab:
    """Runs messages through the bot's own translator and, if asked, Lingua."""

    def __init__(self, profile: Profile, *, detect: bool = True, hint: str = "auto") -> None:
        self._profile = profile
        self._hint = hint
        self._records = _Records()
        telemetry = cast(Telemetry, self._records)
        settings = profile.settings
        reading = OpenAITranslator(
            base_url=settings.translator_base_url,
            model=settings.translator_model,
            api_key=settings.translator_api_key,
            timeout=settings.translator_timeout,
            telemetry=telemetry,
            clock=SystemClock(),
            extra_body=settings.translator_extra_body,
            prompt=READING_PROMPT,
        )
        self._translator = reading
        self._translators = {
            purpose: reading if purpose == "read" else reading.with_prompt(_PROMPTS[purpose])
            for purpose in PURPOSES
        }
        self._classifier = (
            LinguaClassifier(telemetry=telemetry, clock=SystemClock(), timeout=30.0)
            if detect
            else None
        )

    async def start(self) -> None:
        if self._classifier is not None:
            await self._classifier.preload()

    async def aclose(self) -> None:
        await self._translator.aclose()
        if self._classifier is not None:
            await self._classifier.aclose()

    async def run(self, text: str, target: str, purpose: Purpose = "read") -> Outcome:
        """Translate one message with the prompt of `purpose`, as the bot does for reading a
        customer's message, translating a reply and translating a draft back (CR-13). Raises
        `ValueError` for a blank text or a bad target."""
        code, name, lead, decision = await self._detect(text)
        hint = self._choose_hint(code, decision)

        started = time.perf_counter()
        translation = ""
        error = ""
        http_status: int | None = None
        before = len(self._records.records)
        try:
            translation = await self._translators[purpose].translate(text, target, hint)
        except ModelError as failure:
            error = failure.category.value
            http_status = failure.http_status
        seconds = time.perf_counter() - started

        record = next(
            (r for r in self._records.records[before:] if r.operation == "translate"), None
        )
        if record is not None and http_status is None:
            http_status = record.http_status
        worked = error == ""
        return Outcome(
            source=text,
            translation=translation,
            target=target,
            seconds=seconds,
            worked=worked,
            error=error,
            http_status=http_status,
            purpose=purpose,
            check=check_slack_tokens(text, translation) if worked else TokenCheck((), ()),
            detected_code=code,
            detected_name=name,
            lead=lead,
            decision=decision,
            prompt_tokens=record.prompt_tokens if record else None,
            completion_tokens=record.completion_tokens if record else None,
        )

    async def language_of(self, text: str) -> tuple[str | None, float | None]:
        """The language Lingua reads in a text and its lead, or `None` when it cannot say."""
        if self._classifier is None or letter_count(clean_for_detection(text)) < MIN_LETTERS:
            return None, None
        try:
            detection = await self._classifier.detect(clean_for_detection(text), _ALL_LANGUAGES)
        except ModelError:
            return None, None
        if detection.language == "other":
            return None, None
        return detection.language, detection.confidence

    async def _detect(self, text: str) -> tuple[str | None, str | None, float | None, str]:
        if self._classifier is None:
            return None, None, None, ""
        cleaned = clean_for_detection(text)
        if letter_count(cleaned) < MIN_LETTERS:
            return None, None, None, "no offer (too few letters)"
        try:
            detection = await self._classifier.detect(cleaned, _ALL_LANGUAGES)
        except ModelError:
            return None, None, None, _DECISIONS["error"]
        if detection.language == "other":
            return None, None, detection.confidence, _DECISIONS["other"]
        settings = self._profile.settings
        result = classify_result(
            Detection(detection.language, detection.confidence),
            settings.language_seed,
            settings.classifier_min_confidence,
        )
        decision = _DECISIONS[result]
        if result == "low_confidence":
            decision = f"no offer (lead below {settings.classifier_min_confidence:g})"
        return (
            detection.language,
            SUPPORTED_LANGUAGES[detection.language],
            detection.confidence,
            decision,
        )

    def _choose_hint(self, code: str | None, decision: str) -> LanguageCode | None:
        """`auto` hints like the bot: a configured language known with enough lead."""
        if self._hint == "none":
            return None
        if self._hint != "auto":
            return LanguageCode(self._hint)
        if code is not None and (decision.startswith("offer") or "team language" in decision):
            return LanguageCode(code)
        return None


class Runner(Protocol):
    async def run(self, text: str, target: str) -> Outcome: ...


async def run_all(
    runner: Runner,
    messages: Sequence[str],
    target: str,
    on_progress: Callable[[int, int, Outcome], None] | None = None,
) -> list[Outcome]:
    """Translate every message once, in order. A failed message is an outcome, not a stop.

    `on_progress(number, total, outcome)` is for a screen or a terminal; it gets the outcome, so
    the caller decides what to show.
    """
    outcomes: list[Outcome] = []
    for number, message in enumerate(messages, start=1):
        outcome = await runner.run(message, target)
        outcomes.append(outcome)
        if on_progress is not None:
            on_progress(number, len(messages), outcome)
    return outcomes


@dataclass(frozen=True, slots=True)
class Summary:
    total: int
    translated: int
    failed: int
    flagged: int
    average_seconds: float

    @property
    def all_failed(self) -> bool:
        return self.translated == 0


def summarize(outcomes: Sequence[Outcome]) -> Summary:
    worked = [o for o in outcomes if o.worked]
    return Summary(
        total=len(outcomes),
        translated=len(worked),
        failed=len(outcomes) - len(worked),
        flagged=sum(1 for o in worked if not o.check.ok),
        average_seconds=sum(o.seconds for o in outcomes) / len(outcomes) if outcomes else 0.0,
    )


@dataclass(frozen=True, slots=True)
class Diagnosis:
    reached: bool
    status: int | None
    message: str


_PING: Final = "Reply with the single word: ok"


async def diagnose(profile: Profile) -> Diagnosis:
    """Send one fixed made-up request with the profile's own settings and report what the
    provider itself answers.

    The translator never keeps a provider's error body, because bodies can echo the request. This
    request holds no message of anyone, so the provider's own words (a model that does not exist,
    a routing rule that matches no endpoint, memory that is not enough) are safe to show.
    """
    settings = profile.settings
    body = {
        **settings.translator_extra_body,
        "model": settings.translator_model,
        "temperature": 0,
        "messages": [{"role": "user", "content": _PING}],
    }
    headers = {"Authorization": f"Bearer {settings.translator_api_key.get_secret_value()}"}
    url = f"{settings.translator_base_url}/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=settings.translator_timeout) as client:
            response = await client.post(url, json=body, headers=headers)
    except httpx.TimeoutException:
        return Diagnosis(reached=True, status=None, message="no answer within the timeout")
    except httpx.HTTPError:
        return Diagnosis(reached=False, status=None, message="could not connect to the endpoint")
    return Diagnosis(reached=True, status=response.status_code, message=_provider_words(response))


def _provider_words(response: httpx.Response) -> str:
    if response.is_success:
        return "the model answered the test request"
    try:
        payload = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return response.text[:300].strip() or "no message"
    error = payload.get("error") if isinstance(payload, dict) else None
    detail = error.get("message") if isinstance(error, dict) else error
    return (str(detail) if detail else response.text)[:500].strip() or "no message"


def validate_target(target: str) -> str:
    if not TARGET_TAG.fullmatch(target):
        raise ProfileError("the target language must be a code such as en, ko or zh-Hant")
    return target


def use_utf8_output() -> None:
    """Korean must print correctly whatever the terminal's default encoding is."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
