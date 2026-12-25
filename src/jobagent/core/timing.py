"""Wall-clock time per step of one run: a log line as each step ends (a run killed at its time limit
still shows where it was), and one line for the run summary. Step names and seconds only."""

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

log = logging.getLogger(__name__)

SETUP_SECONDS = 30.0  # GitHub's checkout, install and migration before the process starts (about 25-30 s)


class StepTimer:
    """Steps in the order they first ended; a step timed twice adds up."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.now = clock
        self._started = clock()
        self.steps: dict[str, float] = {}

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        """Time a block, also when it raises."""
        started = self.now()
        try:
            yield
        finally:
            self.add(name, self.now() - started)

    def add(self, name: str, seconds: float) -> None:
        self.steps[name] = self.steps.get(name, 0.0) + seconds
        log.info("time: %s %s", name, duration(seconds))

    @property
    def elapsed(self) -> float:
        """Seconds of the run's time limit used so far: this process, plus the setup before it."""
        return self.now() - self._started + SETUP_SECONDS

    @property
    def slowest(self) -> tuple[str, float] | None:
        return max(self.steps.items(), key=lambda item: item[1]) if self.steps else None

    def summary(self) -> str:
        steps = ", ".join(f"{name} {duration(seconds)}" for name, seconds in self.steps.items())
        return f"time: about {duration(self.elapsed)} with setup" + (f" ({steps})" if steps else "")


def duration(seconds: float) -> str:
    """ "45 s", "6 min 10 s"."""
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"
