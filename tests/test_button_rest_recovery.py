"""Recover a genuinely missed release without discarding delayed SSE clicks."""

import pytest
from test_button_polling import button, sse
from test_runtime import make_runtime

KEY = "dial-a", 1


@pytest.fixture
async def short_only(monkeypatch, resource):
    runtime, _ = make_runtime(
        monkeypatch,
        {"controllers": {"dial-a": {"enabled": True, "button_1": {"short": ["light.a"]}}}},
    )
    runtime.resources = [resource()]
    runtime.map_buttons([button("initial_press", 0)])
    emitted = []
    runtime.gestures.emit = lambda *args: emitted.append(args[-1])
    yield runtime, emitted
    await runtime.close()


async def test_rest_next_press_waits_for_the_delayed_first_release(short_only):
    runtime, emitted = short_only
    sse(runtime, "initial_press", 1.0)
    # The latest-state poll missed R1, but the ordered stream has not lost it.
    runtime.consume_button_snapshots([button("initial_press", 1.20)])
    assert runtime.gestures.latest[KEY] == 1.0
    assert runtime.button_gaps == {KEY: 1.20}
    assert not emitted

    runtime.consume_buttons(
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
    assert emitted == ["short", "short"]
    assert not runtime.button_gaps
    assert not runtime.gestures.pending


@pytest.mark.parametrize("rest_saw_new_press", [False, True])
async def test_fresh_sse_press_still_recovers_a_genuinely_missing_release(
    short_only, rest_saw_new_press
):
    runtime, emitted = short_only
    sse(runtime, "initial_press", 1.0)
    if rest_saw_new_press:
        runtime.consume_button_snapshots([button("initial_press", 2.0)])
        assert runtime.gestures.latest[KEY] == 1.0
    # There is no R1 to recover from REST. The fresh ordered P2 resets it.
    sse(runtime, "initial_press", 2.0)
    sse(runtime, "short_release", 2.08)
    assert emitted == ["short"]
    assert not runtime.button_gaps
    assert not runtime.gestures.pending
