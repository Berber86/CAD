"""Bounded staged race for primary and reserve extraction attempts.

Attempt callables must validate their result before returning. In-flight
requests cannot necessarily be cancelled; their late results are never
published after this function has returned.
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Callable, TypeVar, cast

T = TypeVar('T')


class ReserveScheduleError(RuntimeError):
    """No attempt produced an accepted result within the staged deadlines."""


def run_reserve_schedule(primary: Callable[[], T], reserve: Callable[[], T], *,
                         timeout: float = 500.0) -> T:
    """Run primary once, then primary+reserve twice, with per-stage deadlines.

    A stage advances immediately when all its attempts fail, otherwise at its
    deadline. Earlier in-flight attempts can still win until a result is
    accepted or the final deadline expires. Requests can continue afterwards
    and incur cost; their results cannot alter the returned result.
    """
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    results: queue.Queue[tuple[int, bool, object]] = queue.Queue()
    failures: list[Exception] = []

    def worker(stage_index: int, fn: Callable[[], T]) -> None:
        try:
            results.put((stage_index, True, fn()))
        except Exception as exc:
            results.put((stage_index, False, exc))

    for index, stage in enumerate(((primary,), (primary, reserve), (primary, reserve))):
        deadline = time.monotonic() + timeout
        for fn in stage:
            threading.Thread(target=worker, args=(index, fn), daemon=True,
                             name='llm-reserve-attempt').start()
        remaining = len(stage)
        while remaining:
            wait = deadline - time.monotonic()
            if wait <= 0:
                break
            try:
                result_stage, ok, value = results.get(timeout=wait)
            except queue.Empty:
                break
            if time.monotonic() > deadline:
                break
            if ok:
                return cast(T, value)
            failures.append(cast(Exception, value))
            if result_stage == index:
                remaining -= 1
    raise ReserveScheduleError('No accepted response from primary or reserve') from (failures[-1] if failures else None)
