"""Cycle restarts must happen when the replayed history window ends."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from freezegun.api import real_monotonic
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.presence_simulation import services as ps
from custom_components.presence_simulation.const import DOMAIN
from custom_components.presence_simulation.snapshot import SnapshotState, SnapshotStore

SWITCH = "switch.sim"
LAMP = "input_boolean.lamp"
T0 = datetime(2026, 1, 10, tzinfo=timezone.utc)
DAY = timedelta(days=1)


class VirtualTime:
    """Let the simulation sleep for days without waiting for them."""

    def __init__(self, hass, freezer):
        self.hass, self.freezer = hass, freezer
        self.now = T0
        self.waiters = []

    async def sleep(self, seconds):
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        future = self.hass.loop.create_future()
        self.waiters.append((self.now + timedelta(seconds=seconds), future))
        await future

    async def settle(self):
        """Wait until every pending task is asleep in virtual time."""
        deadline = real_monotonic() + 20
        quiet = 0
        while quiet < 20:
            await asyncio.sleep(0)
            pending = [t for t in self.hass._tasks if not t.done()]
            quiet = quiet + 1 if len(pending) == len(self.waiters) else 0
            assert real_monotonic() < deadline, pending

    async def run_until(self, end):
        await self.settle()
        while self.waiters and min(w[0] for w in self.waiters) <= end:
            self.now = max(self.now, min(w[0] for w in self.waiters))
            self.freezer.move_to(self.now)
            due = [w for w in self.waiters if w[0] <= self.now]
            self.waiters = [w for w in self.waiters if w[0] > self.now]
            for _, future in due:
                future.set_result(None)
            await self.settle()
        self.now = end
        self.freezer.move_to(end)


@pytest.fixture
async def sim(hass, freezer, monkeypatch):
    """Set up the real integration; returns a factory taking the configured delta."""
    freezer.move_to(T0)
    clock = VirtualTime(hass, freezer)
    monkeypatch.setattr(ps, "asyncio", SimpleNamespace(sleep=clock.sleep))
    await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"lamp": {}}})
    starts, actions = [], []
    original = ps.PresenceSimulationServices.start_simulation

    async def spy(self, call, restart=False, switch_id=None):
        starts.append((clock.now, restart))
        await original(self, call, restart, switch_id)

    monkeypatch.setattr(ps.PresenceSimulationServices, "start_simulation", spy)

    async def setup(delta):
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=6,
            data={
                "switch": "sim", "entities": LAMP, "labels": [], "delta": delta,
                "interval": 3600, "restore": False, "random": 0,
                "unavailable_as_off": False, "brightness": 0,
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        def changed(event):
            if event.data["entity_id"] == LAMP:
                actions.append((clock.now, event.data["new_state"].state))

        hass.bus.async_listen("state_changed", changed)
        return SimpleNamespace(clock=clock, starts=starts, actions=actions)

    yield setup
    await hass.services.async_call(DOMAIN, "stop", {"switch_id": SWITCH}, blocking=True)
    await clock.run_until(clock.now + timedelta(hours=2))


def evenings(start, days):
    """One evening per day; each day starts an hour later so days are distinguishable."""
    for day in range(days):
        on = start + day * DAY + timedelta(hours=10 + day)
        yield on, "on"
        yield on + timedelta(minutes=30), "off"


async def save_snapshot(hass, days):
    states = [SnapshotState("off", {}, T0 - days * DAY)]
    states += [SnapshotState(state, {}, at) for at, state in evenings(T0 - days * DAY, days)]
    await SnapshotStore(hass, SWITCH).save({LAMP: states}, T0 - days * DAY, T0, [LAMP])


async def record_history(hass, freezer, days):
    freezer.move_to(T0 - days * DAY)
    hass.states.async_set(LAMP, "off")
    for at, state in evenings(T0 - days * DAY, days):
        freezer.move_to(at)
        hass.states.async_set(LAMP, state)
    await async_wait_recording_done(hass)
    freezer.move_to(T0)


async def start(hass, sim, **data):
    # Not blocking on the replay tasks: they sleep in virtual time.
    await hass.services.async_call(DOMAIN, "start", {"switch_id": SWITCH, **data}, blocking=True)


def expected_actions(window, days):
    """The window replayed back to back, without gaps or duplicates."""
    result = []
    for cycle_start in range(0, days, window):
        result += evenings(T0 + cycle_start * DAY, window)
    return [item for item in result if item[0] < T0 + days * DAY]


def restarts(sim):
    return [at - T0 for at, restart in sim.starts if restart]


@pytest.mark.parametrize(("snapshot", "configured"), [(2, 7), (7, 1), (7, 7)])
async def test_snapshot(hass, sim, snapshot, configured):
    env = await sim(configured)
    await save_snapshot(hass, snapshot)
    await start(hass, env, use_snapshot=True)
    await env.clock.run_until(T0 + 15 * DAY)
    assert {"restarts": restarts(env)} == {
        "restarts": [n * DAY for n in range(snapshot, 16, snapshot)]
    }


@pytest.mark.parametrize(("snapshot", "configured"), [(2, 7), (7, 1), (7, 7)])
async def test_snapshot_actions(hass, sim, snapshot, configured):
    env = await sim(configured)
    await save_snapshot(hass, snapshot)
    await start(hass, env, use_snapshot=True)
    await env.clock.run_until(T0 + 15 * DAY)
    assert env.actions == expected_actions(snapshot, 15)


@pytest.mark.parametrize("fixed", [False, True])
@pytest.mark.parametrize(("override", "configured"), [(2, 7), (7, 2), (None, 2)])
async def test_recorder_delta(hass, sim, freezer, fixed, override, configured):
    env = await sim(configured)
    await record_history(hass, freezer, 7)
    env.actions.clear()
    data = {"history_end": T0.isoformat()} if fixed else {}
    if override:
        data["delta"] = override
    window = override or configured
    await start(hass, env, **data)
    await env.clock.run_until(T0 + 8 * DAY)
    assert restarts(env) == [n * DAY for n in range(window, 9, window)]
    first = [i for i in evenings(T0 - 7 * DAY, 7) if i[0] >= T0 - window * DAY]
    cycles = [(at + n * DAY, s) for n in range(window, 15, window) for at, s in first]
    assert env.actions == [i for i in cycles if i[0] < T0 + 8 * DAY]


async def test_stop_and_new_run_invalidate_timer(hass, sim):
    env = await sim(7)
    await save_snapshot(hass, 2)
    await start(hass, env, use_snapshot=True)
    await env.clock.run_until(T0 + DAY)
    await hass.services.async_call(DOMAIN, "stop", {"switch_id": SWITCH}, blocking=True)
    await env.clock.run_until(T0 + 5 * DAY)
    assert restarts(env) == []
    await start(hass, env, use_snapshot=True)
    await env.clock.run_until(T0 + 9 * DAY)
    assert restarts(env) == [6 * DAY, 8 * DAY]


async def test_history_end_in_the_future(hass, sim):
    env = await sim(7)
    await start(hass, env, delta=2, history_end=(T0 + DAY).isoformat())
    await env.clock.run_until(T0 + 6 * DAY)
    assert restarts(env) == [3 * DAY, 5 * DAY]


@pytest.mark.parametrize("delta", [0, -1])
@pytest.mark.parametrize("snapshot", [False, True])
async def test_invalid_delta_is_rejected(hass, sim, delta, snapshot):
    env = await sim(7)
    await save_snapshot(hass, 2)
    await start(hass, env, delta=delta, use_snapshot=snapshot, entity_id=["input_boolean.other"])
    await env.clock.run_until(T0 + DAY)
    assert restarts(env) == []
    assert hass.states.get(SWITCH).state == "off"

    # The rejected call leaves nothing behind.
    await start(hass, env, use_snapshot=False)
    await env.clock.run_until(T0 + 9 * DAY)
    assert hass.states.get(SWITCH).state == "on"
    assert restarts(env) == [8 * DAY]


async def test_invalid_delta_keeps_running_simulation(hass, sim):
    env = await sim(7)
    await save_snapshot(hass, 2)
    await start(hass, env, use_snapshot=True)
    await env.clock.run_until(T0 + DAY)
    await start(hass, env, delta=0)
    await env.clock.run_until(T0 + 5 * DAY)
    assert restarts(env) == [2 * DAY, 4 * DAY]
