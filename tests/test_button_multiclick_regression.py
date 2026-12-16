"""Keep ordered multiclicks intact when REST overtakes batched Hue events."""

import asyncio
import heapq
import itertools
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from test_runtime import make_runtime

KEY = ("dial-a", 1)


class Clock:
    def __init__(self):
        self.now = -2.0
        self.timers = []
        self.sequence = itertools.count()

    def call_later(self, delay, callback, *args):
        timer = SimpleNamespace(cancelled=False)
        timer.cancel = lambda: setattr(timer, "cancelled", True)
        heapq.heappush(self.timers, (self.now + delay, next(self.sequence), timer, callback, args))
        return timer

    def advance(self, when):
        assert when >= self.now
        while self.timers and self.timers[0][0] <= when:
            deadline, _, timer, callback, args = heapq.heappop(self.timers)
            self.now = deadline
            if not timer.cancelled:
                callback(*args)
        self.now = when


def report(event, updated):
    return {
        "id": "button-a",
        "type": "button",
        "owner": {"rid": "owner-a"},
        "metadata": {"control_id": 1},
        "button": {
            "button_report": {
                "event": event,
                "updated": datetime.fromtimestamp(updated, UTC).isoformat(),
            }
        },
    }


def sse(runtime, events, created=None):
    envelope = {"type": "update", "data": [report(*event) for event in events]}
    if created is not None:
        envelope["creationtime"] = datetime.fromtimestamp(created, UTC).isoformat()
    runtime.consume_buttons([envelope])


@pytest.fixture
async def button_clock(monkeypatch, resource):
    actions = {
        "short": ["light.a"],
        "double": ["light.b"],
        "triple": ["light.c"],
        "long": ["light.d"],
        "long_mode": "dimming",
    }
    runtime, _ = make_runtime(
        monkeypatch,
        {
            "poll_interval": 0.5,
            "controllers": {
                "dial-a": {"enabled": True, "controller_kind": "button", "button_1": actions}
            },
        },
    )
    runtime.resources = [resource()]
    runtime.map_buttons([report("initial_press", 0)])
    clock = Clock()
    monkeypatch.setattr(
        "custom_components.hue_reconfigo.runtime.time",
        SimpleNamespace(monotonic=lambda: clock.now),
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "call_later", clock.call_later)
    emitted = []
    runtime.gestures.emit = lambda *args: emitted.append((clock.now, args[-1]))
    # Observe the real protocol wrapper without executing light commands.
    runtime.button_hold_event = Mock()
    yield SimpleNamespace(runtime=runtime, clock=clock, emitted=emitted, actions=actions)
    await runtime.close()


@pytest.mark.parametrize("rest_phase", ["none", "all", 0, 1])
@pytest.mark.parametrize("fragment_style", ["all_frame", "initial_then_tail", "first_then_second"])
async def test_synthetic_six_doubles_survive_rest_phases_and_sse_fragments(
    button_clock, rest_phase, fragment_style
):
    """Generate artificial clicks and network delivery independently of home data."""
    case = button_clock
    bridge_epoch = 10_000.0
    physical = []
    delivery = []
    for pair in range(6):
        # Six uniformly spaced pairs: 60/70 ms holds and a 180 ms gap.
        first_press = 2.0 + pair * 4.0
        clicks = [
            (first_press, "initial_press"),
            (first_press + 0.060, "short_release"),
            (first_press + 0.240, "initial_press"),
            (first_press + 0.310, "short_release"),
        ]
        physical.extend(clicks)
        if fragment_style == "all_frame":
            fragments = [(clicks, 0.9)]
        elif fragment_style == "initial_then_tail":
            fragments = [(clicks[:1], 0.8), (clicks[1:], 1.0)]
        else:
            fragments = [(clicks[:2], 0.8), (clicks[2:], 1.0)]
        for fragment, delay in fragments:
            # Each frame arrives 800–1000 ms after its newest event.
            delivery.append((fragment[-1][0] + delay, "sse", fragment))

    # Generate latest-state REST snapshots at query start, with a 30 ms RTT.
    # Selecting alternating samples gives both phases of a 500 ms interval.
    for index in range(102):
        selected = rest_phase == "all" or (rest_phase in (0, 1) and index % 2 == rest_phase)
        if not selected:
            continue
        query_start = index * 0.25
        latest = next(
            (item for item in reversed(physical) if item[0] <= query_start),
            (-1.0, "short_release"),
        )
        delivery.append((query_start + 0.030, "rest", (query_start, latest)))

    for receipt, source, payload in sorted(delivery):
        case.clock.advance(receipt)
        if source == "rest":
            query_start, (updated, event) = payload
            case.runtime.consume_button_snapshots(
                [report(event, bridge_epoch + updated)],
                baseline=query_start < 2.0,
                checked_at=query_start,
            )
        else:
            case.runtime.consume_buttons(
                [
                    {
                        "type": "update",
                        "creationtime": datetime.fromtimestamp(
                            int(bridge_epoch + updated), UTC
                        ).isoformat(),
                        "data": [report(event, bridge_epoch + updated)],
                    }
                    for updated, event in payload
                ]
            )
    case.clock.advance(case.clock.now + 2)
    assert [action for _, action in case.emitted] == ["double"] * 6
    assert not case.runtime.gestures.pending
    assert not case.runtime.button_gaps


async def test_rest_release_two_cannot_discard_missing_sse_intermediate_click(button_clock):
    case = button_clock
    case.clock.advance(0.05)
    sse(case.runtime, [("initial_press", 1.0)], created=1.0)
    case.clock.advance(0.55)
    case.runtime.consume_button_snapshots([report("short_release", 1.28)], checked_at=0.50)
    # REST cannot tell release 1 from release 2; retain the ordered SSE cursor.
    assert case.runtime.gestures.latest[KEY] == 1.0
    assert case.runtime.gestures.pending[KEY].pressed
    assert not case.emitted
    case.clock.advance(0.60)
    sse(
        case.runtime,
        [("short_release", 1.08), ("initial_press", 1.20), ("short_release", 1.28)],
        created=1.0,
    )
    case.clock.advance(1.05)
    case.runtime.consume_button_snapshots([report("short_release", 1.28)], checked_at=1.0)
    assert case.emitted == [(1.05, "double")]


async def test_late_creationtime_does_not_confirm_an_older_inflight_rest_query(button_clock):
    case = button_clock
    case.actions.pop("triple")
    case.clock.advance(0.50)
    sse(case.runtime, [("initial_press", 1.0), ("short_release", 1.08)], created=1.45)
    case.clock.advance(0.55)
    case.runtime.consume_button_snapshots([report("short_release", 1.08)], checked_at=0.10)
    assert not case.emitted
    case.clock.advance(0.60)
    sse(case.runtime, [("initial_press", 1.20), ("short_release", 1.28)], created=1.55)
    assert case.emitted == [(0.60, "double")]


async def test_rest_cannot_start_a_multiclick_sequence_before_its_first_sse(button_clock):
    case = button_clock
    for when, event, updated in [
        (0.25, "initial_press", 1.20),
        (0.35, "short_release", 1.28),
    ]:
        case.clock.advance(when)
        case.runtime.consume_button_snapshots([report(event, updated)])
    assert not case.runtime.gestures.latest
    assert not case.emitted
    case.clock.advance(0.60)
    sse(
        case.runtime,
        [
            ("initial_press", 1.0),
            ("short_release", 1.08),
            ("initial_press", 1.20),
            ("short_release", 1.28),
        ],
    )
    case.clock.advance(0.80)
    case.runtime.consume_button_snapshots([report("short_release", 1.28)])
    assert case.emitted == [(0.80, "double")]


async def test_complete_triple_still_runs_at_the_sse_release(button_clock):
    case = button_clock
    case.clock.advance(0.8)
    sse(
        case.runtime,
        [
            ("initial_press", 1.0),
            ("short_release", 1.08),
            ("initial_press", 1.2),
            ("short_release", 1.28),
            ("initial_press", 1.4),
            ("short_release", 1.48),
        ],
    )
    assert case.emitted == [(0.8, "triple")]
    assert not case.runtime.gestures.pending


async def test_short_only_keeps_immediate_rest_release_recovery(button_clock):
    case = button_clock
    case.actions.pop("double")
    case.actions.pop("triple")
    case.clock.advance(0.2)
    case.runtime.consume_button_snapshots([report("short_release", 1.08)])
    assert case.emitted == [(0.2, "short")]
    assert not case.runtime.gestures.pending


async def test_rest_long_report_waits_for_ordered_sse_start_with_multiclick(button_clock):
    case = button_clock
    case.clock.advance(0.05)
    sse(case.runtime, [("initial_press", 1.0)])
    case.clock.advance(0.85)
    case.runtime.consume_button_snapshots([report("long_press", 1.8)])
    case.runtime.button_hold_event.assert_not_called()
    assert case.runtime.gestures.latest[KEY] == 1.0
    case.clock.advance(1.05)
    sse(case.runtime, [("long_press", 1.8)])
    case.runtime.button_hold_event.assert_called_once_with(*KEY, "start", 1.8)
    assert not case.emitted


async def test_orphan_rest_repeat_does_not_block_the_earlier_sse_hold_start(button_clock):
    case = button_clock
    case.clock.advance(0.85)
    case.runtime.consume_button_snapshots([report("repeat", 1.81)])
    case.runtime.button_hold_event.assert_not_called()
    case.clock.advance(1.05)
    sse(case.runtime, [("initial_press", 1.0), ("long_press", 1.8)])
    case.runtime.button_hold_event.assert_called_once_with(*KEY, "start", 1.8)


async def test_rest_hold_release_stops_promptly_without_moving_sse_cursor(button_clock):
    case = button_clock
    case.clock.advance(1.0)
    sse(case.runtime, [("initial_press", 1.0), ("long_press", 1.8)])
    assert case.runtime.gestures.latest[KEY] == 1.8
    case.clock.advance(1.65)
    case.runtime.consume_button_snapshots([report("repeat", 2.61)])
    assert case.runtime.gestures.latest[KEY] == 1.8
    case.runtime.button_hold_event.assert_called_once_with(*KEY, "start", 1.8)
    case.clock.advance(1.85)
    case.runtime.consume_button_snapshots([report("long_release", 2.8)])
    assert case.runtime.gestures.latest[KEY] == 1.8
    assert case.runtime.button_hold_reports[KEY] == (2.8, False)
    assert case.runtime.button_hold_event.call_args_list == [
        call(*KEY, "start", 1.8),
        call(*KEY, "release", 2.8),
    ]
    # Late SSE still completes recognition but cannot replay native commands.
    case.clock.advance(2.05)
    sse(case.runtime, [("repeat", 1.81), ("repeat", 2.61), ("long_release", 2.8)])
    assert case.runtime.button_hold_event.call_count == 2
    assert not case.runtime.gestures.pending
    assert not case.emitted


async def test_release_before_sse_hold_start_prevents_a_late_ramp(button_clock):
    case = button_clock
    case.clock.advance(1.25)
    case.runtime.consume_button_snapshots([report("long_release", 2.2)])
    assert case.runtime.button_hold_reports[KEY] == (2.2, False)
    case.clock.advance(1.50)
    sse(
        case.runtime,
        [("initial_press", 1.0), ("long_press", 1.8), ("repeat", 1.81), ("long_release", 2.2)],
    )
    case.runtime.button_hold_event.assert_not_called()
    assert not case.runtime.gestures.pending
    assert not case.emitted


async def test_protocol_hold_deduplicates_old_reports_and_accepts_a_new_hold(button_clock):
    case = button_clock
    protocol = case.runtime.button_protocol_hold_event
    for event, updated in [
        ("start", 1.8),
        ("repeat", 2.61),
        ("start", 1.8),
        ("repeat", 1.81),
        ("repeat", 2.61),
        ("repeat", 3.4),
        ("release", 3.5),
        ("release", 3.5),
        ("repeat", 3.4),
        ("start", 1.8),
        ("start", 4.3),
    ]:
        protocol(*KEY, event, updated)
    assert case.runtime.button_hold_event.call_args_list == [
        call(*KEY, "start", 1.8),
        call(*KEY, "repeat", 2.61),
        call(*KEY, "repeat", 3.4),
        call(*KEY, "release", 3.5),
        call(*KEY, "start", 4.3),
    ]


async def test_gate_stop_is_immediate_and_does_not_use_bridge_timestamp_order(button_clock):
    case = button_clock
    case.runtime.button_protocol_hold_event(*KEY, "start", 1001.8)
    case.runtime.button_ramp_timestamps[KEY] = 1001.8
    case.runtime.motion.gate_changed = AsyncMock()
    case.runtime.control_allowed = lambda *args: False
    case.clock.advance(2.0)
    await case.runtime.gate_changed()
    assert case.runtime.button_hold_event.call_args == call(*KEY, "release", 2.0)
    assert not case.runtime.button_hold_reports[KEY][1]
    # The stale SSE start cannot resurrect the hold after its safety stop.
    case.runtime.button_protocol_hold_event(*KEY, "start", 1001.8)
    assert case.runtime.button_hold_event.call_count == 2


async def test_short_only_hold_still_starts_from_rest_without_sse_delay(button_clock):
    case = button_clock
    case.actions.pop("double")
    case.actions.pop("triple")
    case.clock.advance(0.05)
    sse(case.runtime, [("initial_press", 1.0)])
    case.clock.advance(0.85)
    case.runtime.consume_button_snapshots([report("long_press", 1.8)])
    case.runtime.button_hold_event.assert_called_once_with(*KEY, "start", 1.8)
    assert not case.emitted


async def test_short_then_hold_keeps_action_order_despite_a_newer_rest_snapshot(button_clock):
    case = button_clock
    ordered = []
    case.runtime.gestures.emit = lambda *args: ordered.append(args[-1])
    case.runtime.button_hold_event = lambda resource, index, event, updated: ordered.append(event)
    case.clock.advance(0.05)
    sse(case.runtime, [("initial_press", 1.0)])
    case.clock.advance(1.05)
    case.runtime.consume_button_snapshots([report("long_press", 2.0)])
    assert not ordered
    case.clock.advance(1.25)
    sse(
        case.runtime,
        [("short_release", 1.08), ("initial_press", 1.20), ("long_press", 2.0)],
    )
    assert ordered == ["short", "start"]


async def test_rest_repeat_from_a_later_hold_cannot_hide_its_sse_start(button_clock):
    case = button_clock
    case.clock.advance(1.0)
    sse(case.runtime, [("initial_press", 1.0), ("long_press", 1.8)])
    case.clock.advance(2.05)
    # REST cannot say whether this repeat belongs to the old hold or a new one.
    case.runtime.consume_button_snapshots([report("repeat", 3.01)])
    assert case.runtime.button_hold_reports[KEY] == (1.8, True)
    assert case.runtime.gestures.latest[KEY] == 1.8
    case.runtime.button_hold_event.assert_called_once_with(*KEY, "start", 1.8)
    case.clock.advance(2.25)
    sse(
        case.runtime,
        [("long_release", 2.0), ("initial_press", 2.2), ("long_press", 3.0), ("repeat", 3.01)],
    )
    assert case.runtime.button_hold_event.call_args_list == [
        call(*KEY, "start", 1.8),
        call(*KEY, "release", 2.0),
        call(*KEY, "start", 3.0),
        call(*KEY, "repeat", 3.01),
    ]
    assert not case.emitted


async def test_short_action_finishes_before_same_batch_hold_starts(button_clock):
    case = button_clock
    begun, unblock = asyncio.Event(), asyncio.Event()
    executed = []

    async def delayed_button(*args):
        executed.append("short_begin")
        begun.set()
        await unblock.wait()
        executed.append("short_end")

    case.runtime.button = delayed_button
    case.runtime.gestures.emit = case.runtime.emit_button
    case.runtime.button_hold_event = lambda resource, index, event, updated: executed.append(event)
    case.clock.advance(1.25)
    sse(
        case.runtime,
        [
            ("initial_press", 1.0),
            ("short_release", 1.08),
            ("initial_press", 1.2),
            ("long_press", 2.0),
        ],
    )
    await begun.wait()
    assert executed == ["short_begin"]
    unblock.set()
    await asyncio.gather(*tuple(case.runtime.action_tasks), return_exceptions=True)
    assert executed == ["short_begin", "short_end", "start"]


@pytest.mark.parametrize("stop", ["release", "gate"])
async def test_release_or_gate_cancels_a_hold_waiting_for_its_short_action(button_clock, stop):
    case = button_clock
    begun, unblock, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def delayed_button(*args):
        begun.set()
        await unblock.wait()
        finished.set()

    case.runtime.button = delayed_button
    case.runtime.gestures.emit = case.runtime.emit_button
    case.clock.advance(1.25)
    sse(
        case.runtime,
        [
            ("initial_press", 1.0),
            ("short_release", 1.08),
            ("initial_press", 1.2),
            ("long_press", 2.0),
        ],
    )
    await begun.wait()
    if stop == "release":
        case.clock.advance(1.35)
        case.runtime.consume_button_snapshots([report("long_release", 2.3)])
    else:
        case.runtime.motion.gate_changed = AsyncMock()
        case.runtime.control_allowed = lambda *args: False
        await case.runtime.gate_changed()
    unblock.set()
    await asyncio.gather(*tuple(case.runtime.action_tasks), return_exceptions=True)
    assert finished.is_set()
    assert not any(c.args[2] == "start" for c in case.runtime.button_hold_event.call_args_list)
    assert not case.runtime.button_hold_reports[KEY][1]


@pytest.mark.parametrize("let_click_begin", [False, True])
async def test_close_cancels_a_queued_hold_before_or_after_its_worker_starts(
    button_clock, let_click_begin
):
    case = button_clock
    begun, unblock = asyncio.Event(), asyncio.Event()

    async def delayed_button(*args):
        begun.set()
        await unblock.wait()

    case.runtime.button = delayed_button
    case.runtime.gestures.emit = case.runtime.emit_button
    case.clock.advance(1.25)
    sse(
        case.runtime,
        [
            ("initial_press", 1.0),
            ("short_release", 1.08),
            ("initial_press", 1.2),
            ("long_press", 2.0),
        ],
    )
    pending = tuple(case.runtime.action_tasks)
    if let_click_begin:
        await begun.wait()
    await case.runtime.close()
    assert all(task.done() for task in pending)
    assert not case.runtime.button_hold_starts
    case.runtime.button_hold_event.assert_not_called()
