"""A missed release must not contaminate the next physical gesture."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.hue_reconfigo.gestures import Gestures

KEY = "controller", 1


@pytest.fixture
async def recovery(monkeypatch):
    actions = {
        "short": ["light.single"],
        "double": ["light.double"],
        "triple": ["light.triple"],
        "long": ["light.long"],
        "long_mode": "dimming",
    }
    emitted, holds, timers = [], [], []

    def call_later(delay, callback, *args):
        timer = SimpleNamespace(cancelled=False)
        timer.cancel = lambda: setattr(timer, "cancelled", True)
        timers.append(timer)
        return timer

    monkeypatch.setattr(asyncio.get_running_loop(), "call_later", call_later)
    engine = Gestures(
        lambda *args: actions,
        lambda *args: emitted.append(args[-1]),
        hold_event=lambda *args: holds.append(args),
    )
    yield SimpleNamespace(
        engine=engine, actions=actions, emitted=emitted, holds=holds, timers=timers
    )
    engine.cancel()


@pytest.mark.parametrize("new_press", [0.250, 5.000])
async def test_missing_short_release_drops_incomplete_sequence_before_a_new_double(
    recovery, new_press
):
    case = recovery
    # Synthetic incomplete sequence: P/R/P, with the second release omitted.
    for event, updated in [
        ("initial_press", 0.0),
        ("short_release", 0.100),
        ("initial_press", 0.200),
    ]:
        assert case.engine.feed(*KEY, event, updated)
    old_state = case.engine.pending[KEY]
    assert old_state.pressed and old_state.count == 1

    assert case.engine.feed(*KEY, "initial_press", new_press)
    assert case.engine.pending[KEY] is not old_state
    assert case.engine.pending[KEY].count == 0
    assert not case.emitted and not case.holds
    for event, updated in [
        ("short_release", new_press + 0.100),
        ("initial_press", new_press + 0.300),
        ("short_release", new_press + 0.400),
    ]:
        assert case.engine.feed(*KEY, event, updated)
    case.engine.finish(KEY, force=True)
    assert case.emitted == ["double"]
    assert not case.engine.pending


async def test_missing_first_release_does_not_invent_an_extra_click(recovery):
    case = recovery
    assert case.engine.feed(*KEY, "initial_press", 1.0)
    assert case.engine.feed(*KEY, "initial_press", 2.0)
    assert not case.emitted
    assert case.engine.feed(*KEY, "short_release", 2.08)
    case.engine.finish(KEY, force=True)
    assert case.emitted == ["short"]


async def test_recovery_cancels_an_old_expiry_waiting_for_stream_confirmation(recovery):
    case = recovery
    for event, updated in [
        ("initial_press", 1.0),
        ("short_release", 1.08),
        ("initial_press", 1.2),
    ]:
        case.engine.feed(*KEY, event, updated)
    # An expiry already queued before P2 can be waiting for a newer SSE report.
    case.engine.ready = lambda *args: False
    case.engine.finish(KEY)
    old_timer = case.timers[-1]
    assert not old_timer.cancelled
    assert case.engine.feed(*KEY, "initial_press", 3.0)
    assert old_timer.cancelled
    assert case.engine.pending[KEY].count == 0
    assert not case.emitted


async def test_new_press_stops_an_unreleased_hold_before_its_own_hold_start(recovery):
    case = recovery
    for event, updated in [
        ("initial_press", 1.0),
        ("long_press", 1.8),
        ("repeat", 2.6),
        ("initial_press", 3.0),
        ("long_press", 3.8),
        ("repeat", 4.6),
        ("long_release", 5.0),
    ]:
        assert case.engine.feed(*KEY, event, updated)
    assert case.holds == [
        (*KEY, "start", 1.8),
        (*KEY, "repeat", 2.6),
        (*KEY, "release", 3.0),
        (*KEY, "start", 3.8),
        (*KEY, "repeat", 4.6),
        (*KEY, "release", 5.0),
    ]
    assert not case.emitted and not case.engine.pending


@pytest.mark.parametrize("old_initial", [1.0, 1.8, 2.5, 2.6])
async def test_duplicate_or_older_initial_cannot_reset_a_valid_hold(recovery, old_initial):
    case = recovery
    for event, updated in [("initial_press", 1.0), ("long_press", 1.8), ("repeat", 2.6)]:
        assert case.engine.feed(*KEY, event, updated)
    held = case.engine.pending[KEY]
    assert not case.engine.feed(*KEY, "initial_press", old_initial)
    assert case.engine.pending[KEY] is held
    assert held.pressed and held.held
    assert case.engine.latest[KEY] == 2.6
    assert case.holds == [(*KEY, "start", 1.8), (*KEY, "repeat", 2.6)]
    assert not case.emitted
    assert case.engine.feed(*KEY, "long_release", 3.0)
    assert case.holds[-1] == (*KEY, "release", 3.0)


async def test_late_old_hold_release_does_not_cancel_the_recovered_press(recovery):
    case = recovery
    for event, updated in [("initial_press", 1.0), ("long_press", 1.8), ("initial_press", 3.0)]:
        assert case.engine.feed(*KEY, event, updated)
    new_state = case.engine.pending[KEY]
    assert not case.engine.feed(*KEY, "long_release", 2.8)
    assert case.engine.pending[KEY] is new_state
    assert case.engine.feed(*KEY, "long_press", 3.8)
    assert case.holds == [(*KEY, "start", 1.8), (*KEY, "release", 3.0), (*KEY, "start", 3.8)]


async def test_recovery_of_a_long_action_does_not_send_a_dimming_stop(recovery):
    case = recovery
    case.actions["long_mode"] = "action"
    assert case.engine.feed(*KEY, "initial_press", 1.0)
    assert case.engine.feed(*KEY, "long_press", 1.8)
    assert case.emitted == ["long"]
    assert case.engine.feed(*KEY, "initial_press", 3.0)
    assert case.emitted == ["long"] and not case.holds
    assert case.engine.feed(*KEY, "short_release", 3.08)
    case.engine.finish(KEY, force=True)
    assert case.emitted == ["long", "short"]
