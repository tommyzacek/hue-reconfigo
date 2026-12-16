"""An old asynchronous hold stop must finish before the next hold can write."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_runtime import make_runtime

KEY = ("dial-a", 1)
RESOURCES = (("grouped_light", "group-a"),)


async def drain_actions(runtime):
    # A deferred start can create preparation/write tasks after its blocker ends.
    while tasks := tuple(runtime.action_tasks):
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
async def old_stop(monkeypatch):
    runtime, _ = make_runtime(
        monkeypatch,
        {
            "controllers": {
                "dial-a": {
                    "enabled": True,
                    "button_1": {"long": ["light.a"], "long_mode": "dimming"},
                }
            }
        },
    )
    started, allow = asyncio.Event(), asyncio.Event()
    stopped = []

    async def stop(resources):
        started.set()
        await allow.wait()
        stopped.append(resources)

    runtime._cancel_and_stop_native = AsyncMock(side_effect=stop)
    runtime.hue_dimming_resources = lambda lights: RESOURCES
    runtime.adaptive.mark = AsyncMock()
    runtime.client.read_brightness = AsyncMock(return_value=80.0)
    runtime.client.brightness_delta = AsyncMock()
    runtime.button_ramp_timestamps[KEY] = 1.8
    runtime.button_ramp_states[KEY] = {
        "resources": RESOURCES,
        "lights": ("light.a",),
        "direction": "down",
        "brightness": 70.0,
        "finished": False,
        "pending": False,
    }
    runtime.button_hold_reports[KEY] = (1.8, True)
    yield SimpleNamespace(runtime=runtime, started=started, allow=allow, stopped=stopped)
    allow.set()
    await runtime.close()


async def test_new_hold_waits_until_the_old_stop_finishes(old_stop):
    case = old_stop
    case.runtime.button_protocol_hold_event(*KEY, "release", 2.0)
    await case.started.wait()
    case.runtime.button_protocol_hold_event(*KEY, "start", 3.0)
    await asyncio.sleep(0)
    case.runtime.client.read_brightness.assert_not_awaited()
    case.runtime.client.brightness_delta.assert_not_awaited()
    assert KEY in case.runtime.button_hold_starts

    case.allow.set()
    await drain_actions(case.runtime)
    assert case.stopped == [RESOURCES]
    case.runtime.client.read_brightness.assert_awaited_once_with(*RESOURCES[0])
    case.runtime.client.brightness_delta.assert_awaited_once_with(*RESOURCES[0], -10.0, 800)
    assert not case.runtime.button_hold_starts
    assert not case.runtime.button_actions_pending[KEY[0]]


async def test_release_cancels_the_new_hold_while_the_old_stop_is_still_pending(old_stop):
    case = old_stop
    case.runtime.button_protocol_hold_event(*KEY, "release", 2.0)
    await case.started.wait()
    case.runtime.button_protocol_hold_event(*KEY, "start", 3.0)
    await asyncio.sleep(0)
    assert KEY in case.runtime.button_hold_starts
    case.runtime.button_protocol_hold_event(*KEY, "release", 3.2)
    assert not case.runtime.button_hold_reports[KEY][1]

    case.allow.set()
    await drain_actions(case.runtime)
    assert case.stopped == [RESOURCES]
    case.runtime.client.read_brightness.assert_not_awaited()
    case.runtime.client.brightness_delta.assert_not_awaited()
    assert not case.runtime.button_hold_starts
    assert not case.runtime.button_actions_pending[KEY[0]]
