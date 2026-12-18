"""The host behind an environment answers through the edge, or the train stops in ``pre``."""

from __future__ import annotations

import urllib.error
import urllib.request

import pytest

from common.deploy import origin_ready


def _probe(answers: list[int | str], **kw):
    queue = list(answers)
    pauses: list[float] = []
    ok, detail = origin_ready.probe_origin(
        "todo.example.test",
        sleep=pauses.append,
        status=lambda _domain: queue.pop(0),
        **kw,
    )
    return ok, detail, pauses, queue


def test_an_origin_that_the_edge_cannot_reach_is_red_after_the_attempts() -> None:
    """Replay of 2026-12-16: Docker was down, the edge answered 521, and the trains
    v4.10.26 and v4.10.27 started a deploy that failed one minute later."""
    for status in (521, 522, 523):
        ok, detail, pauses, left = _probe([status] * 4, attempts=4, pause_seconds=3.0)
        assert not ok
        assert f"answered {status} on each of 4 attempts" in detail
        assert "the edge cannot reach the host" in detail
        assert pauses == [3.0, 3.0, 3.0] and left == []


def test_a_host_that_comes_back_inside_the_attempts_passes() -> None:
    ok, detail, pauses, left = _probe([521, 522, 200, 521], attempts=4)
    assert ok and "answered 200 (attempt 3 of 4)" in detail
    assert len(pauses) == 2 and left == [521]


@pytest.mark.parametrize("answer", [200, 302, 401, 404, 500, 502, 503, 504, 520, 524])
def test_an_answer_of_the_application_or_the_proxy_passes(answer: int) -> None:
    """A broken Canary must not stop the deploy that repairs it (#2194): only the three
    statuses of an unreachable origin are red."""
    ok, detail, pauses, _ = _probe([answer], attempts=4)
    assert ok and f"answered {answer} (attempt 1 of 4)" in detail
    assert pauses == []


def test_no_answer_is_the_case_of_the_edge_check_and_passes_here() -> None:
    ok, detail, _, _ = _probe(["timed out"], attempts=4)
    assert ok and "answered timed out" in detail


def test_origin_status_reads_the_status_of_an_http_error_and_the_reason_of_no_answer(
    monkeypatch,
) -> None:
    timeouts: list[float] = []

    class Opener:
        def __init__(self, outcome) -> None:
            self.outcome = outcome

        def open(self, request, timeout=0):
            timeouts.append(timeout)
            assert request.full_url == "https://todo.example.test/api/health"
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    outcomes = [
        urllib.error.HTTPError("u", 521, "Web server is down", {}, None),
        OSError("name resolution failed"),
        Response(),
    ]
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *_h: Opener(outcomes.pop(0))
    )
    assert origin_ready.origin_status("todo.example.test") == 521
    assert origin_ready.origin_status("todo.example.test") == "name resolution failed"
    assert origin_ready.origin_status("todo.example.test") == 200
    # 522 comes after the 19 seconds that the edge waits for the handshake: a shorter timeout
    # reads "timed out" and passes a host that is off.
    assert timeouts == [origin_ready.ORIGIN_TIMEOUT_SECONDS] * 3
    assert origin_ready.ORIGIN_TIMEOUT_SECONDS > 19
