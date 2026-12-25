"""What validating a refused report costs: the errors of one item, not of every item."""

import json
import time
from typing import Any

import pytest
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas.fleet import MAX_REPORT_BYTES
from silvasonic.fleet.routes.reports import parse_report

#: The lists of models a report carries, as paths into it.
LISTS = [("microphones",), ("status", "components"), ("detection_timeline", "items")]

#: Before 2026-12-06 a quarter MiB of ``{}`` as microphones made 1.2 million
#: errors and took 5.7 s, on the event loop; now about 10 ms and 14 errors.
#: The errors carry the claim without a clock.  The budget is CPU time of the
#: test's thread, so a process the scheduler holds back under load does not
#: count: by the wall clock a parallel unit stage once took 1.16 s.
BUDGET_S = 1.0
MOST_ERRORS = 20


def _filled(example: dict[str, Any], path: tuple[str, ...], item: Any) -> bytes:
    """The example report, the list at ``path`` full of ``item``: ``MAX_REPORT_BYTES`` at most."""

    def body(count: int) -> bytes:
        document = json.loads(json.dumps(example))
        target = document
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = [item] * count
        return json.dumps(document, separators=(",", ":")).encode()

    room = MAX_REPORT_BYTES - len(body(0))
    return body(room // (len(json.dumps(item, separators=(",", ":"))) + 1))


@pytest.mark.unit
class TestRefusedReports:
    @pytest.mark.parametrize("path", LISTS, ids=[".".join(path) for path in LISTS])
    @pytest.mark.parametrize("item", [{}, 1, {"x": 1}], ids=["empty", "number", "unknown"])
    def test_a_list_of_invalid_items_is_refused_with_the_errors_of_the_first(
        self, example: dict[str, Any], path: tuple[str, ...], item: Any
    ) -> None:
        body = _filled(example, path, item)
        assert len(body) <= MAX_REPORT_BYTES

        started = time.thread_time()
        with pytest.raises(ApiError) as refused:
            parse_report(body)
        took_s = time.thread_time() - started

        assert refused.value.status == 422
        assert 0 < len(refused.value.errors) <= MOST_ERRORS
        assert took_s < BUDGET_S
