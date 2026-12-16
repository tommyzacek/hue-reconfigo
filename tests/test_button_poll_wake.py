"""SSE may advance a pending quiet deadline without bypassing polling limits."""

import asyncio
from types import SimpleNamespace

import pytest
from test_button_polling import button, sse
from test_runtime import make_runtime

from custom_components.hue_reconfigo.api import BridgeError


class PollClock:
    """Advance only the worker's waits; retain real tasks and Events."""

    def __init__(self):
        self.now = 0.0
        self.wake_at = 0.1
        self.wake = None
        self.runtime = None
        self.waits = []
        self.sleeps = []

    def deliver_wake(self):
        callback, self.wake = self.wake, None
        callback()

    async def sleep(self, delay):
        self.sleeps.append(delay)
        end = self.now + delay
        if self.wake and self.now <= self.wake_at <= end:
            self.now = self.wake_at
            self.deliver_wake()
        self.now = end

    async def wait_for(self, awaitable, timeout):
        self.waits.append((self.now, timeout))
        if len(self.waits) > 10:
            awaitable.close()
            pytest.fail("A wake-up must not create a zero-time polling loop")
        if self.runtime.button_wake.is_set():
            return await awaitable
        end = self.now + timeout
        if self.wake and self.now <= self.wake_at <= end:
            self.now = self.wake_at
            self.deliver_wake()
            return await awaitable
        self.now = end
        awaitable.close()
        raise TimeoutError

    def __getattr__(self, name):
        return getattr(asyncio, name)


@pytest.fixture
async def polling_clock(monkeypatch, resource):
    runtime, _ = make_runtime(
        monkeypatch,
        {
            "polling_mode": "continuous",
            "poll_interval": 0.5,
            "controllers": {
                "dial-a": {
                    "enabled": True,
                    "button_1": {
                        "short": ["light.a"],
                        "double": ["light.b"],
                        "triple": ["light.c"],
                    },
                }
            },
        },
    )
    runtime.resources = [resource()]
    runtime.map_buttons([button("initial_press", 0)])
    runtime.button_baselined = True
    clock = PollClock()
    clock.runtime = runtime
    monkeypatch.setattr("custom_components.hue_reconfigo.runtime.asyncio", clock)
    monkeypatch.setattr(
        "custom_components.hue_reconfigo.runtime.time",
        SimpleNamespace(monotonic=lambda: clock.now),
    )
    yield runtime, clock
    await runtime.close()


async def test_sse_release_replans_an_existing_500_ms_sleep_to_quiet_deadline(polling_clock):
    runtime, clock = polling_clock
    queried, emitted = [], []

    async def fetch():
        queried.append(clock.now)
        clock.now += 0.02
        return [button("short_release", 1.28)]

    def emit(*args):
        emitted.append((args[-1], clock.now))
        runtime.closed = True

    runtime.client.button_resources = fetch
    runtime.gestures.emit = emit
    sse(runtime, "initial_press", 1.0)
    clock.wake = lambda: runtime.consume_buttons(
        [
            {
                "type": "update",
                "data": [
                    button("short_release", 1.08),
                    button("initial_press", 1.20),
                    button("short_release", 1.28),
                ],
            }
        ]
    )

    await runtime.poll_buttons()

    # REST first saw R2 at 20 ms; its confirming query must start only after
    # the full 350 ms quiet window, rather than the old 500 ms interval.
    assert queried == pytest.approx([0.0, 0.371])
    assert emitted == [("double", pytest.approx(0.391))]
    assert clock.waits == [pytest.approx((0.02, 0.48)), pytest.approx((0.1, 0.271))]
    assert not clock.sleeps


async def test_wake_without_a_quiet_deadline_keeps_the_original_poll_interval(polling_clock):
    runtime, clock = polling_clock
    queried = []

    async def fetch():
        queried.append(clock.now)
        clock.now += 0.02
        if len(queried) == 2:
            runtime.closed = True
        return []

    runtime.client.button_resources = fetch
    clock.wake = runtime.wake_buttons

    await runtime.poll_buttons()

    assert queried == pytest.approx([0.0, 0.5])
    assert clock.waits == [pytest.approx((0.02, 0.48)), pytest.approx((0.1, 0.4))]


async def test_sse_first_release_starts_quiet_time_before_the_first_matching_rest(polling_clock):
    runtime, clock = polling_clock
    queried, emitted = [], []

    async def fetch():
        queried.append(clock.now)
        clock.now += 0.02
        return [
            button("initial_press", 1.0) if len(queried) == 1 else button("short_release", 1.28)
        ]

    def emit(*args):
        emitted.append((args[-1], clock.now))
        runtime.closed = True

    runtime.client.button_resources = fetch
    runtime.gestures.emit = emit
    sse(runtime, "initial_press", 1.0)
    clock.wake = lambda: runtime.consume_buttons(
        [
            {
                "type": "update",
                "data": [
                    button("short_release", 1.08),
                    button("initial_press", 1.20),
                    button("short_release", 1.28),
                ],
            }
        ]
    )

    await runtime.poll_buttons()

    # SSE first observed R2 at 100 ms. A query started at 451 ms proves
    # its complete local quiet window without waiting to see it twice via REST.
    assert queried == pytest.approx([0.0, 0.451])
    assert emitted == [("double", pytest.approx(0.471))]
    assert runtime.button_snapshots[("dial-a", 1)][2] == 0.1


async def test_old_sse_reports_cannot_replace_the_newer_rest_observation(polling_clock):
    runtime, clock = polling_clock
    key = "dial-a", 1
    clock.now = 0.02
    runtime.consume_button_snapshots([button("short_release", 1.28)])
    clock.now = 0.1
    runtime.consume_buttons(
        [
            {
                "type": "update",
                "data": [
                    button("initial_press", 1.0),
                    button("short_release", 1.08),
                    button("initial_press", 1.20),
                    button("short_release", 1.28),
                ],
            }
        ]
    )
    assert runtime.button_observations == {key: (1.28, "short_release", 0.02)}
    assert runtime.gestures.latest[key] == 1.28
    clock.now = 0.2
    runtime.consume_button_snapshots([button("short_release", 1.08)])
    assert runtime.button_observations == {key: (1.28, "short_release", 0.02)}


async def test_shared_first_observation_still_requires_a_query_started_after_quiet(polling_clock):
    runtime, clock = polling_clock
    emitted = []
    runtime.gestures.emit = lambda *args: emitted.append(args[-1])
    clock.now = 0.1
    runtime.consume_buttons(
        [
            {
                "type": "update",
                "creationtime": "2099-01-01T00:00:00Z",
                "data": [
                    button("initial_press", 1.0),
                    button("short_release", 1.08),
                    button("initial_press", 1.20),
                    button("short_release", 1.28),
                ],
            }
        ]
    )
    clock.now = 0.6
    runtime.consume_button_snapshots([button("short_release", 1.28)], checked_at=0.2)
    assert not emitted
    # A slow response from an earlier request cannot confirm the window.
    assert runtime.button_poll_delay(0.5, started=0.2) == 0
    clock.now = 0.62
    runtime.consume_button_snapshots([button("short_release", 1.28)], checked_at=0.6)
    assert emitted == ["double"]


async def test_overdue_sse_quiet_deadline_does_not_spin_on_older_rest_snapshots(polling_clock):
    runtime, clock = polling_clock
    clock.now = 0.1
    sse(runtime, "initial_press", 1.0)
    sse(runtime, "short_release", 1.08)
    for now in (0.6, 1.1):
        clock.now = now
        runtime.consume_button_snapshots([button("initial_press", 1.0)], checked_at=now - 0.05)
        assert runtime.button_poll_delay(0.5, started=now - 0.05) == pytest.approx(0.45)


async def test_sse_wake_does_not_interrupt_bridge_error_backoff(polling_clock):
    runtime, clock = polling_clock
    queried = []
    runtime.button_observations[("dial-a", 1)] = (1.28, "short_release", 0.0)

    async def fetch():
        queried.append(clock.now)
        if len(queried) == 1:
            raise BridgeError("temporary outage")
        runtime.closed = True
        return []

    runtime.client.button_resources = fetch
    clock.wake = runtime.wake_buttons

    await runtime.poll_buttons()

    assert queried == pytest.approx([0.0, 1.0])
    assert clock.sleeps == [1]
    assert not clock.waits
    assert runtime.button_error_count == 1
    assert not runtime.button_observations


async def test_idle_active_polling_wakes_once_without_losing_the_first_event(polling_clock):
    runtime, clock = polling_clock
    runtime.entry.options["polling_mode"] = "active"
    queried = []

    async def fetch():
        queried.append(clock.now)
        runtime.closed = True
        return []

    runtime.client.button_resources = fetch
    worker = asyncio.create_task(runtime.poll_buttons())
    await asyncio.sleep(0)
    assert not queried

    runtime.wake_buttons()
    await worker

    assert queried == [0.0]
    assert not clock.waits and not clock.sleeps


async def test_close_clears_the_shared_button_observations(polling_clock):
    runtime, _ = polling_clock
    sse(runtime, "initial_press", 1.0)
    assert runtime.button_observations
    await runtime.close()
    assert not runtime.button_observations
