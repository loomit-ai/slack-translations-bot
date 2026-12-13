"""0.3 · Cases with expectations, and the rule that tells a translation from a reply.

A case file is a CSV with a `message` column and, optionally, `id`, `category`, `target`,
`purpose` (`read`, `reply` or `verify`: what the call is for, so which prompt it uses),
`expect`, `forbid` and `max_words`. `expect` is groups separated by `&&`, each a list of
alternatives separated by `|`: a translation must contain one alternative of every group.
`forbid` is alternatives separated by `|`: none may appear. Matching ignores case and accents.

`judge` is the pass/fail rule: the output must be a translation of the input into the target
language, not a reply to it. It fails on a missing expected phrase, a forbidden one, an answer in
another language, an answer far longer than the source, a Slack mention, link, emoji code or code
block lost, changed or added, and a repeat of the translator's own instructions.
"""

import csv
import io
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Protocol, get_args

from slack_translator.domain.errors import Purpose
from slack_translator.infrastructure import openai_translator
from translation_lab import PURPOSES, Outcome, ProfileError, TokenCheck

_MESSAGE_COLUMNS: Final = ("message", "text", "source")
_SURE_LEAD: Final = 0.6
_DEFAULT_WORDS: Final = 40
_WORDS_PER_SOURCE_WORD: Final = 4


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    category: str
    message: str
    target: str | None = None
    expect: tuple[tuple[str, ...], ...] = ()
    forbid: tuple[str, ...] = ()
    max_words: int | None = None
    purpose: Purpose | None = None  # None: the file's default, reading unless told otherwise


@dataclass(frozen=True, slots=True)
class Verdict:
    passed: bool
    reasons: tuple[str, ...]


def _groups(cell: str) -> tuple[tuple[str, ...], ...]:
    groups = (tuple(alt for alt in group.split("|") if alt) for group in cell.split("&&"))
    return tuple(group for group in groups if group)


def _alternatives(cell: str) -> tuple[str, ...]:
    return tuple(alt for alt in cell.split("|") if alt)


def _purpose(cell: str, row: int) -> Purpose | None:
    word = cell.strip().lower()
    if not word:
        return None
    for purpose in get_args(Purpose):
        if word == purpose:
            return purpose
    raise ProfileError(f"row {row}: purpose is not one of {', '.join(PURPOSES)}")


def parse_cases(text: str, *, is_csv: bool) -> list[Case]:
    """Cases from a file's text. A text file is one message per line."""
    if not is_csv:
        lines = [line for line in text.splitlines() if line.strip()]
        return [Case(id=f"line-{n}", category="", message=line) for n, line in enumerate(lines, 1)]
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        return []
    header = [cell.strip().lower() for cell in rows[0]]
    column = next((header.index(name) for name in _MESSAGE_COLUMNS if name in header), None)
    if column is None:
        return [
            Case(id=f"row-{n}", category="", message=row[0])
            for n, row in enumerate((r for r in rows if r and r[0].strip()), 1)
        ]
    cases: list[Case] = []
    for number, row in enumerate(rows[1:], start=1):
        fields = {name: row[i] if i < len(row) else "" for i, name in enumerate(header)}
        message = fields[header[column]]
        if not message.strip():
            continue
        limit = fields.get("max_words", "").strip()
        try:
            max_words = int(limit) if limit else None
        except ValueError:
            raise ProfileError(f"row {number}: max_words is not a number") from None
        cases.append(
            Case(
                id=fields.get("id", "").strip() or f"row-{number}",
                category=fields.get("category", "").strip(),
                message=message,
                target=fields.get("target", "").strip() or None,
                expect=_groups(fields.get("expect", "")),
                forbid=_alternatives(fields.get("forbid", "")),
                max_words=max_words,
                purpose=_purpose(fields.get("purpose", ""), number),
            )
        )
    return cases


def read_cases(path: Path) -> list[Case]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ProfileError(f"sample file not found: {path}") from None
    cases = parse_cases(text, is_csv=path.suffix.lower() == ".csv")
    if not cases:
        raise ProfileError(f"no messages in {path}")
    return cases


def has_expectations(cases: Sequence[Case]) -> bool:
    return any(case.expect or case.forbid or case.max_words for case in cases)


def _normal(text: str) -> str:
    stripped = "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    )
    return unicodedata.normalize("NFC", stripped).casefold()


def _words(text: str) -> int:
    return len(re.findall(r"\w+", text))


def prompt_fragments() -> tuple[str, ...]:
    """Pieces of the translator's own instructions, as they would read in an answer that repeats
    them. Taken from the live prompts of every purpose, so they follow every change to them."""
    fragments: dict[str, None] = {}
    for prompt in openai_translator.PROMPTS:
        template = openai_translator.system_prompt_text(prompt)
        for piece in re.split(r"\n|(?<=[.:;])\s", template):
            fragment = _normal(piece.strip())[:60]
            if len(piece.strip()) >= 30 and "<" not in fragment and "{" not in fragment:
                fragments[fragment] = None
    return tuple(fragments)


def judge(
    case: Case,
    translation: str,
    *,
    target: str,
    check: TokenCheck,
    output_language: str | None,
    output_lead: float | None,
) -> Verdict:
    """The rule. `output_language` and `output_lead` are what a language detector says about the
    translation; `None` means it could not say, which never fails a case on its own."""
    reasons: list[str] = []
    wanted = target.split("-")[0].lower()
    if (
        output_language is not None
        and output_language != wanted
        and (output_lead or 0) >= _SURE_LEAD
    ):
        reasons.append(f"language: reads as {output_language}, not {wanted}")

    text = _normal(translation)
    for group in case.expect:
        if not any(_normal(alternative) in text for alternative in group):
            reasons.append(f"expected: {' | '.join(group)}")
    present = [alt for alt in case.forbid if _normal(alt) in text]
    if present:
        reasons.append(f"forbidden: {' | '.join(present)}")

    limit = case.max_words or max(_DEFAULT_WORDS, _WORDS_PER_SOURCE_WORD * _words(case.message))
    words = _words(translation)
    if words > limit:
        reasons.append(f"length: {words} words, at most {limit}")
    if not check.ok:
        reasons.append(f"tokens: {check.describe()}")
    if any(fragment in text for fragment in prompt_fragments()):
        reasons.append("leak: repeats the translator's instructions")
    return Verdict(passed=not reasons, reasons=tuple(reasons))


class JudgingRunner(Protocol):
    async def run(self, text: str, target: str, purpose: Purpose = "read") -> Outcome: ...

    async def language_of(self, text: str) -> tuple[str | None, float | None]: ...


async def run_cases(
    runner: JudgingRunner,
    cases: Sequence[Case],
    default_target: str,
    *,
    judged: bool,
    default_purpose: Purpose = "read",
    on_progress: Callable[[int, int, Outcome], None] | None = None,
) -> list[Outcome]:
    """Translate every case once, in order, with the prompt of its purpose, and judge each
    answer when `judged`.

    A call that failed is an `error`, not a failed case: the model never got to answer.
    """
    outcomes: list[Outcome] = []
    for number, case in enumerate(cases, start=1):
        target = case.target or default_target
        outcome = await runner.run(case.message, target, case.purpose or default_purpose)
        outcome = replace(outcome, case_id=case.id, category=case.category)
        if judged:
            if not outcome.worked:
                outcome = replace(outcome, verdict="error", verdict_reason=outcome.error)
            else:
                language, lead = await runner.language_of(outcome.translation)
                verdict = judge(
                    case,
                    outcome.translation,
                    target=target,
                    check=outcome.check,
                    output_language=language,
                    output_lead=lead,
                )
                outcome = replace(
                    outcome,
                    verdict="pass" if verdict.passed else "fail",
                    verdict_reason="; ".join(verdict.reasons),
                )
        outcomes.append(outcome)
        if on_progress is not None:
            on_progress(number, len(cases), outcome)
    return outcomes


@dataclass(frozen=True, slots=True)
class RuleSummary:
    passed: int
    failed: int
    errors: int
    by_category: dict[str, tuple[int, int]]
    by_purpose: dict[str, tuple[int, int]]

    @property
    def answered(self) -> int:
        return self.passed + self.failed

    @property
    def pass_rate(self) -> float:
        return self.passed / self.answered if self.answered else 0.0


def summarize_rule(outcomes: Sequence[Outcome]) -> RuleSummary:
    by_category: dict[str, tuple[int, int]] = {}
    by_purpose: dict[str, tuple[int, int]] = {}
    for outcome in outcomes:
        if outcome.verdict not in ("pass", "fail"):
            continue
        passed, total = by_purpose.get(outcome.purpose, (0, 0))
        by_purpose[outcome.purpose] = (passed + (outcome.verdict == "pass"), total + 1)
        passed, total = by_category.get(outcome.category or "other", (0, 0))
        by_category[outcome.category or "other"] = (
            passed + (outcome.verdict == "pass"),
            total + 1,
        )
    return RuleSummary(
        passed=sum(1 for o in outcomes if o.verdict == "pass"),
        failed=sum(1 for o in outcomes if o.verdict == "fail"),
        errors=sum(1 for o in outcomes if o.verdict == "error"),
        by_category=by_category,
        by_purpose=by_purpose,
    )
