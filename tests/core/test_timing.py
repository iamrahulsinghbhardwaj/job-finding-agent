"""core/timing: steps add up, a failing step is still timed, names and seconds only."""

import logging

import pytest

from jobagent.core.timing import SETUP_SECONDS, StepTimer, duration


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def test_steps_add_up_and_the_summary_names_each(caplog: pytest.LogCaptureFixture) -> None:
    clock = Clock()
    timer = StepTimer(clock)
    with caplog.at_level(logging.INFO):
        with timer.step("crawl fetch"):
            clock.t += 100
        with timer.step("digest"):
            clock.t += 4
        timer.add("digest", 2)
    assert timer.steps == {"crawl fetch": 100, "digest": 6}
    assert timer.slowest == ("crawl fetch", 100)
    assert timer.elapsed == 104 + SETUP_SECONDS
    assert timer.summary() == "time: about 2 min 14 s with setup (crawl fetch 1 min 40 s, digest 6 s)"
    assert caplog.messages[0] == "time: crawl fetch 1 min 40 s"  # logged as it ends, not at the end


def test_a_step_that_fails_is_still_timed() -> None:
    clock = Clock()
    timer = StepTimer(clock)

    def fails() -> None:
        with timer.step("ranking"):
            clock.t += 7
            raise RuntimeError("no")

    with pytest.raises(RuntimeError, match="no"):
        fails()
    assert timer.steps == {"ranking": 7}


def test_no_steps() -> None:
    timer = StepTimer(Clock())
    assert timer.slowest is None
    assert timer.summary() == "time: about 30 s with setup"


@pytest.mark.parametrize(("seconds", "text"), [(0.4, "0 s"), (59.6, "1 min 0 s"), (370, "6 min 10 s")])
def test_duration(seconds: float, text: str) -> None:
    assert duration(seconds) == text
