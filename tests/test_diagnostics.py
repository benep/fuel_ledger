"""Diagnostics download."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.fuel_ledger import diagnostics
from custom_components.fuel_ledger.const import (
    CONF_CAPACITY,
    CONF_ENTITY,
    CONF_KIND,
    CONF_NOZZLE_GPH,
    CONF_PER_CM,
    DOMAIN,
    SUBENTRY_TANK,
)

RUNTIME = "sensor.burner_runtime"
START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """The recorder's database has to be prepared before Home Assistant is; tests asking for recorder_mock get it."""


async def setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Heating oil",
        data={"initial_stock": 900.0},
        options={CONF_ENTITY: RUNTIME, CONF_KIND: "runtime", CONF_NOZZLE_GPH: 0.5},
        subentries_data=[
            {
                "subentry_id": "tank",
                "subentry_type": SUBENTRY_TANK,
                "title": "Tank",
                "unique_id": None,
                "data": {CONF_CAPACITY: 1000.0, CONF_PER_CM: 8.0},
            }
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def run_burner(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """The runtime counter at 100 h, then three times a tenth of an hour more, a minute apart."""
    for step in range(4):
        freezer.move_to(START + timedelta(minutes=step))
        hass.states.async_set(RUNTIME, f"{100 + step / 10:.1f}", {"unit_of_measurement": "h"})
        await hass.async_block_till_done()
    freezer.move_to(START + timedelta(minutes=5))  # the history ends before now


async def test_without_recorder_there_is_no_history(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(START)
    hass.states.async_set(RUNTIME, "100.0", {"unit_of_measurement": "h"})
    entry = await setup(hass)

    result = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    json.dumps(result)  # the download is JSON

    assert next(iter(result)) == "notice"  # the first thing in the file
    assert result["loaded"] is True
    assert result["inputs"][RUNTIME]["state"] == "100.0"
    assert result["history"] is None


async def test_history_of_the_inputs_and_the_own_entities(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(START)
    hass.states.async_set(RUNTIME, "99.0", {"unit_of_measurement": "h"})
    entry = await setup(hass)
    await run_burner(hass, freezer)
    await async_wait_recording_done(hass)

    result = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    json.dumps(result)
    history = result["history"]

    assert [state for _, state in history["states"][RUNTIME]][-4:] == ["100.0", "100.1", "100.2", "100.3"]
    times = [time for time, _ in history["states"][RUNTIME]][-4:]
    assert [b - a for a, b in itertools.pairwise(times)] == pytest.approx([60, 60, 60], abs=1)
    own = {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert own
    assert own <= set(history["states"])
    assert history["home_assistant_starts"]
    assert history["truncated"] == {}
    assert history["days"] == recorder_mock.keep_days  # 10 unless set otherwise


async def test_history_covers_what_the_recorder_keeps_up_to_a_month(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    freezer.move_to(START)
    hass.states.async_set(RUNTIME, "99.0", {"unit_of_measurement": "h"})
    entry = await setup(hass)
    monkeypatch.setattr(recorder_mock, "keep_days", 3)
    history = (await diagnostics.async_get_config_entry_diagnostics(hass, entry))["history"]
    assert history["days"] == 3
    assert datetime.fromisoformat(history["end"]) - datetime.fromisoformat(history["start"]) == timedelta(days=3)

    monkeypatch.setattr(recorder_mock, "keep_days", 365)
    history = (await diagnostics.async_get_config_entry_diagnostics(hass, entry))["history"]
    assert history["days"] == diagnostics.MAX_DAYS


async def test_an_entity_with_too_many_rows_keeps_the_latest(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    freezer.move_to(START)
    hass.states.async_set(RUNTIME, "99.0", {"unit_of_measurement": "h"})
    entry = await setup(hass)
    await run_burner(hass, freezer)
    await async_wait_recording_done(hass)
    monkeypatch.setattr(diagnostics, "MAX_ROWS", 2)

    history = (await diagnostics.async_get_config_entry_diagnostics(hass, entry))["history"]

    assert [state for _, state in history["states"][RUNTIME]] == ["100.2", "100.3"]
    assert history["truncated"][RUNTIME] == 3
