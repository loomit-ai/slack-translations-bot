"""The rows of `make drill` (D1 to D5), run here against an in-process fake translator.

`make drill` runs the same rows against the fake translator as a subprocess. Keeping them in the
suite means `make check` fails when a row would.
"""

import json

import pytest
from tests.support.drill import (
    GROUPS,
    Row,
    leak_sites,
    render,
    scene,
    translator_in_process,
)


@pytest.mark.parametrize("group", list(GROUPS))
async def test_every_drill_row_passes(group: str) -> None:
    rows = await GROUPS[group](translator_in_process)

    assert rows, "a drill group must produce rows"
    failures = [message for row in rows for message in row.failures()]
    assert not failures, "\n".join(failures)


class TestADrillThatExplainsItself:
    def test_a_leak_names_the_secret_the_line_and_the_event_never_the_line(self) -> None:
        lines = [
            json.dumps({"event": "startup.ready"}),
            json.dumps({"event": "model.call", "outcome": "ok", "note": "a SECRET-1 here"}),
            json.dumps({"event": "trace", "text": "caf\u00e9 \u00e9"}),
        ]
        sites = leak_sites(
            lines,
            "translator_x 1\nSECRET-2 3",
            {"first": "SECRET-1", "accent": "café é", "metric": "SECRET-2", "clean": "NOPE"},
        )

        assert sites == [
            "first in log line 2 (model.call)",
            "accent in log line 3 (trace)",
            "metric in the metrics",
        ]
        assert all("SECRET" not in site for site in sites)

    def test_a_clean_scan_has_no_sites(self) -> None:
        assert leak_sites(['{"event":"x"}'], "metrics", {"a": "zzz"}) == []

    def test_a_failing_row_is_followed_by_what_the_app_did(self) -> None:
        row = Row(
            "D9", "an example", counts="translate=1", evidence=["model.call translate attempt=1"]
        )
        row.expect("something", False, "the marker was missing")

        text = render([row])

        assert "D9 something: the marker was missing" in text
        assert "What the app did in the failing rows:" in text
        assert "D9 saw: model.call translate attempt=1" in text

    def test_a_passing_row_prints_no_evidence(self) -> None:
        row = Row("D9", "an example", evidence=["model.call translate attempt=1"])
        row.expect("something", True)

        assert "saw:" not in render([row]) and row.explain() == []

    async def test_what_a_scene_summarises_has_only_the_fixed_vocabulary(self) -> None:
        marker = "SOURCE-MARKER-9f"
        async with scene(translator_in_process, ["--answer", "RESULT-MARKER-9f"]) as s:
            window = s.mark()
            await s.shortcut(f"{marker} 파란 상자에 종이 별이 세 개 있어요.")

            summary = "\n".join(window.summary())

        assert "model.call operation=translate attempt=1 outcome=ok" in summary
        assert "model.call operation=detect" in summary and "translate.completed" in summary
        assert marker not in summary
        assert "correlation" not in summary and "user_id" not in summary
