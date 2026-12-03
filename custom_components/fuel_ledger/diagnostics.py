"""Diagnostics download: the configuration, the inputs and the stored ledger, for bug reports.

With the recorder, it also holds what the inputs and Fuel Ledger's own entities recorded over the last days, and when
Home Assistant started meanwhile, so a run can be followed from the download alone. Contains entity IDs, names,
deliveries and readings as entered; no credentials and no entity the ledger does not read.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from . import FuelLedgerConfigEntry
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# As many days as the recorder keeps (10 unless set otherwise), at most this many: the file grows with every day.
MAX_DAYS = 30
# A power meter may report every second: of an entity with more rows, the latest are kept.
MAX_ROWS = 50_000
# The first thing in the file: Home Assistant downloads it without asking, so this is the only place to say it.
NOTICE = (
    "This file contains your deliveries and what your burner and tanks recorded over the last days (as many as your "
    f"recorder keeps, up to {MAX_DAYS}), which shows when you heated. Do not attach it to a public issue or post; "
    "share it only in a private way."
)


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: FuelLedgerConfigEntry) -> dict[str, Any]:
    integration = await async_get_integration(hass, DOMAIN)
    result: dict[str, Any] = {
        "notice": NOTICE,
        "versions": {DOMAIN: str(integration.version), "home_assistant": HA_VERSION},
        "data": dict(entry.data),
        "options": dict(entry.options),
        "subentries": [
            {"id": s.subentry_id, "type": s.subentry_type, "title": s.title, "data": dict(s.data)}
            for s in entry.subentries.values()
        ],
    }
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        result["loaded"] = False
        return result
    result["loaded"] = True
    power = runtime.spec.power
    keys = [
        runtime.spec.burner.key,
        runtime.spec.burner.state_key,
        power.key if power else None,
        *(t.level_key for t in runtime.spec.tanks),
    ]
    inputs = list(dict.fromkeys(k for k in keys if k))
    result["inputs"] = {}
    for entity_id in inputs:
        state = hass.states.get(entity_id)
        result["inputs"][entity_id] = {
            "state": state.state if state else None,
            "unit": state.attributes.get("unit_of_measurement") if state else None,
            "last_changed": state.last_changed.isoformat() if state else None,
        }
    ledger = runtime.ledger
    measured = ledger.measured_factor()
    result["nominal_flow"] = runtime.spec.burner.nominal_flow
    result["measured_factor"] = measured.as_dict() if measured else None
    if runtime.power is not None:
        result["components"] = {
            c.id: {"running": runtime.power.state.get(c.id), "power": runtime.power.power(c.id)}
            for c in power.components
        }
    result["ledger"] = ledger.to_dict()
    result["history"] = await _async_history(hass, entry, inputs)
    return result


async def _async_history(hass: HomeAssistant, entry: FuelLedgerConfigEntry, inputs: list[str]) -> dict[str, Any] | None:
    """The recorded states of the inputs and of Fuel Ledger's own entities over the days the recorder keeps (at most
    MAX_DAYS), every change as [time in seconds since 1970 (UTC), state], and when Home Assistant started meanwhile.
    None without the recorder; a failure is reported in the download instead of failing it."""
    if "recorder" not in hass.config.components:
        return None
    from homeassistant.components.recorder import get_instance, history

    instance = get_instance(hass)
    days = min(instance.keep_days, MAX_DAYS)
    end = dt_util.utcnow()
    start = end - timedelta(days=days)
    own = [e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)]
    entity_ids = sorted({*inputs, *own})

    def read() -> dict[str, list[State]]:
        # Every change with the state at the start; no attributes, the ledger reads none.
        return history.get_significant_states(hass, start, end, entity_ids, None, True, False, False, True)

    try:
        states = await instance.async_add_executor_job(read)
        starts = await instance.async_add_executor_job(_recorder_starts, hass, start)
    except Exception as err:  # the rest of the download is still worth having
        _LOGGER.warning("%s: the recorded states could not be read for the diagnostics", entry.title, exc_info=True)
        return {"error": repr(err)}
    truncated = {entity_id: len(found) - MAX_ROWS for entity_id, found in states.items() if len(found) > MAX_ROWS}
    return {
        "days": days,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "home_assistant_starts": [dt_util.utc_from_timestamp(t).isoformat() for t in starts],
        "truncated": dict(sorted(truncated.items())),
        "states": {
            entity_id: [[round(s.last_updated_timestamp, 3), s.state] for s in found[-MAX_ROWS:]]
            for entity_id, found in sorted(states.items())
        },
    }


def _recorder_starts(hass: HomeAssistant, since: datetime) -> list[float]:
    """When the recorder started since then, that is, Home Assistant. Read from the recorder's own table, which no
    public function returns."""
    from homeassistant.components.recorder.db_schema import RecorderRuns
    from homeassistant.components.recorder.models import process_timestamp
    from homeassistant.components.recorder.util import session_scope

    with session_scope(hass=hass, read_only=True) as session:
        rows = session.query(RecorderRuns.start).filter(RecorderRuns.start >= since).all()
    return sorted(process_timestamp(row.start).timestamp() for row in rows)
