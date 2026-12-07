import threading
import time

import pytest

from llm_reserve_schedule import ReserveScheduleError, run_reserve_schedule


def test_first_primary_success_does_not_start_reserve():
    def reserve():
        pytest.fail('reserve must not start')
    assert run_reserve_schedule(lambda: 'primary', reserve, timeout=1) == 'primary'


def test_failed_primary_starts_pair_and_waits_for_other():
    lock = threading.Lock()
    calls = 0

    def primary():
        nonlocal calls
        with lock:
            calls += 1
        raise ValueError('bad response')

    def reserve():
        time.sleep(.01)
        return 'reserve'

    assert run_reserve_schedule(primary, reserve, timeout=1) == 'reserve'
    assert calls == 2


def test_all_failures_advance_to_final_pair():
    calls = []
    def fail(name):
        calls.append(name)
        raise ValueError(name)
    with pytest.raises(ReserveScheduleError):
        run_reserve_schedule(lambda: fail('p'), lambda: fail('r'), timeout=1)
    assert calls.count('p') == 3
    assert calls.count('r') == 2


def test_timed_out_earlier_attempt_can_win_before_final_choice():
    lock = threading.Lock()
    calls = 0
    def primary():
        nonlocal calls
        with lock:
            calls += 1
            number = calls
        if number == 1:
            time.sleep(.07)
            return 'first primary'
        time.sleep(.2)
        return 'later primary'
    def reserve():
        time.sleep(.2)
        return 'reserve'
    assert run_reserve_schedule(primary, reserve, timeout=.05) == 'first primary'


def test_all_hung_attempts_stop_at_final_deadline():
    release = threading.Event()
    def hung():
        release.wait(2)
        return 'late'
    try:
        with pytest.raises(ReserveScheduleError):
            run_reserve_schedule(hung, hung, timeout=.02)
    finally:
        release.set()
