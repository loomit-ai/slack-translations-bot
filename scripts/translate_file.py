"""US-13 · Translate a file of messages with the model named in an env file, outside Slack.

    uv run python scripts/translate_file.py --env lab/local.env lab/sample.txt --target en

The sample is one message per line (.txt) or a CSV (a `message`, `text` or `source` column, else
the first). Every message is translated once; a failed one becomes a row, not a stop. The results
file has the source, the translation, the target, the time, whether it worked, the Slack token
check, Lingua's language and lead, and empty `rating` (usable, needs edits, wrong) and `notes`
columns for you. A CSV can carry `expect`, `forbid`, `max_words`, `target`, `id`, `category` and
`purpose` columns. `purpose` (`read`, `reply` or `verify`) picks the prompt of that call, and
`--purpose` is the default for rows without one. With expectations (or with `--judge`) every
answer is judged by one rule, "a translation of the input into the target language, not a reply
to it", and the summary gives the pass rate, by purpose when the file has more than one.
Results go to lab/results/ unless `--out` says otherwise, and a place inside the repository that
git does not ignore is refused. Progress and the summary never print message text.
Exit code 0 when the file was written, 1 when every message failed, 2 when something you can fix
is wrong.
"""

import argparse
import asyncio
import re
import sys
from datetime import datetime
from pathlib import Path

from translation_cases import has_expectations, read_cases, run_cases, summarize_rule
from translation_lab import (
    PURPOSES,
    Lab,
    Outcome,
    ProfileError,
    default_results_path,
    ensure_private_path,
    env_paths,
    load_profile_layers,
    summarize,
    use_utf8_output,
    validate_target,
    write_results,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="translate_file.py", description="Translate a file of messages outside Slack (US-13)."
    )
    parser.add_argument("sample", type=Path, help="one message per line, or a CSV")
    parser.add_argument(
        "--env",
        required=True,
        action="append",
        help="env file with the model settings; repeat or use commas to stack files (later wins)",
    )
    parser.add_argument("--target", help="target language code (default: the reading language)")
    parser.add_argument("--out", type=Path, help="results file (default: under lab/results/)")
    parser.add_argument("--hint", default="auto", help="auto (like the bot), none, or a code")
    parser.add_argument(
        "--purpose",
        choices=PURPOSES,
        default="read",
        help="what the calls are for when a row does not say: read, reply or verify (CR-13)",
    )
    parser.add_argument(
        "--no-detect", action="store_true", help="skip Lingua (and so the language check)"
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="judge every answer (on by itself when the CSV has expect, forbid or max_words)",
    )
    return parser


def rule_lines(outcomes: list[Outcome]) -> str:
    rule = summarize_rule(outcomes)
    rate = f"{rule.pass_rate:.0%}"
    lines = [
        f"Rule: {rule.passed} of {rule.answered} passed ({rate}) · {rule.failed} failed · "
        f"{rule.errors} errors (no answer, not counted)"
    ]
    if len(rule.by_purpose) > 1:
        lines.append(
            "By purpose: "
            + " · ".join(f"{k} {p}/{t}" for k, (p, t) in sorted(rule.by_purpose.items()))
        )
    if rule.by_category:
        lines.append(
            "By kind: "
            + " · ".join(f"{k} {p}/{t}" for k, (p, t) in sorted(rule.by_category.items()))
        )
    failed = [o.case_id for o in outcomes if o.verdict == "fail"]
    if failed:
        lines.append("Failed: " + ", ".join(failed))
    return "\n".join(lines)


def summary(outcomes: list[Outcome], model: str, host: str, path: Path, judged: bool) -> str:
    totals = summarize(outcomes)
    rule = rule_lines(outcomes) + "\n" if judged else ""
    return (
        f"{totals.translated} of {totals.total} translated · {totals.failed} failed · "
        f"{totals.flagged} with Slack token flags · average {totals.average_seconds:.2f} s · "
        f"{model} at {host}\n"
        f"{rule}"
        f"Results: {path}\n"
        "Fill the rating column with usable, needs edits or wrong, and use notes for anything else."
    )


def show_progress(number: int, total: int, outcome: Outcome) -> None:
    """One line, no message text and no expected words: only the kind of failure."""
    state = "ok" if outcome.worked else f"failed ({outcome.error})"
    if outcome.verdict in ("pass", "fail"):
        kinds = re.findall(
            r"(?:^|; )(language|expected|forbidden|length|tokens|leak):", outcome.verdict_reason
        )
        state = outcome.verdict if outcome.verdict == "pass" else f"fail ({', '.join(kinds)})"
    flag = "" if outcome.check.ok else " · Slack token flag"
    sys.stderr.write(f"[{number}/{total}] {state} {outcome.seconds:.1f} s{flag}\n")


async def run(arguments: argparse.Namespace) -> int:
    profile = load_profile_layers(env_paths(arguments.env))
    target = validate_target(arguments.target or profile.settings.read_language)
    cases = read_cases(arguments.sample)
    judged = arguments.judge or has_expectations(cases)
    out = arguments.out or default_results_path(arguments.sample, profile, target, datetime.now())
    ensure_private_path(out)

    lab = Lab(profile, detect=not arguments.no_detect, hint=arguments.hint)
    await lab.start()
    try:
        outcomes = await run_cases(
            lab,
            cases,
            target,
            judged=judged,
            default_purpose=arguments.purpose,
            on_progress=show_progress,
        )
    finally:
        await lab.aclose()

    write_results(out, outcomes, profile)
    sys.stdout.write(summary(outcomes, profile.model, profile.host, out, judged) + "\n")
    return 1 if summarize(outcomes).all_failed else 0


def main(argv: list[str]) -> int:
    use_utf8_output()
    arguments = build_parser().parse_args(argv)
    try:
        return asyncio.run(run(arguments))
    except (ProfileError, ValueError) as problem:
        sys.stderr.write(f"{problem}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
