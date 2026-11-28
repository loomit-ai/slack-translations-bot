"""The rows of `make drill` (D1 to D5), run here against an in-process fake translator.

`make drill` runs the same rows against the fake translator as a subprocess. Keeping them in the
suite means `make check` fails when a row would.
"""

import pytest
from tests.support.drill import GROUPS, translator_in_process


@pytest.mark.parametrize("group", list(GROUPS))
async def test_every_drill_row_passes(group: str) -> None:
    rows = await GROUPS[group](translator_in_process)

    assert rows, "a drill group must produce rows"
    failures = [message for row in rows for message in row.failures()]
    assert not failures, "\n".join(failures)
