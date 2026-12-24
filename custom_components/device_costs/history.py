"""Read a device's past use from Home Assistant's statistics, and write its cost back.

Home Assistant keeps hourly long-term statistics indefinitely for any sensor
with a state class: the change over the hour for energy sensors, and the mean
for power and price sensors.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from .const import DOMAIN

if TYPE_CHECKING:
    from .prices import PriceHistory

Hour = tuple[datetime, float]  # (hour start UTC, value)
HOUR = timedelta(hours=1)
EPOCH = datetime(2015, 1, 1, tzinfo=dt_util.UTC)

KINDS = {
    "energy": "energy",
    "cost": "cost",
    "peak_energy": "peak energy",
    "peak_cost": "peak cost",
    "off_peak_energy": "off-peak energy",
    "off_peak_cost": "off-peak cost",
}


class _DoneTask(RecorderTask):
    """Says when the recorder reaches it, with everything before it written."""

    def __init__(self, done: asyncio.Event) -> None:
        self._done = done

    def run(self, instance: Recorder) -> None:
        instance.hass.loop.call_soon_threadsafe(self._done.set)


async def async_wait_for_recorder(hass: HomeAssistant) -> None:
    """Wait until everything queued so far is in the database.

    The recorder's own async_block_till_done returns at once when its queue is
    empty, even if the last task taken from it is still being written.
    """
    done = asyncio.Event()
    get_instance(hass).queue_task(_DoneTask(done))
    await done.wait()


def statistic_id(device_id: str, kind: str) -> str:
    return f"{DOMAIN}:{device_id}_{kind}".lower()


def all_statistic_ids(device_id: str) -> list[str]:
    return [statistic_id(device_id, kind) for kind in KINDS]


async def async_source_kind(hass: HomeAssistant, entity_id: str) -> str | None:
    """"energy", "power" or "mean" (any other measurement), or None without long-term statistics."""
    meta = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={entity_id})
    )
    if entity_id not in meta:
        return None
    info = meta[entity_id][1]
    unit = info.get("unit_of_measurement")
    if info.get("has_sum"):
        return "energy" if unit in EnergyConverter.VALID_UNITS else None
    if info.get("mean_type") == StatisticMeanType.ARITHMETIC:
        return "power" if unit in PowerConverter.VALID_UNITS else "mean"
    return None


async def async_hourly(
    hass: HomeAssistant, entity_id: str, kind: str, start: datetime, end: datetime
) -> list[Hour]:
    """kWh used (energy, power) or the mean value in each hour from start up to end."""
    if start >= end:
        return []
    units = {
        EnergyConverter.UNIT_CLASS: UnitOfEnergy.KILO_WATT_HOUR,
        PowerConverter.UNIT_CLASS: UnitOfPower.KILO_WATT,
    }
    key = "change" if kind == "energy" else "mean"
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, end, {entity_id}, "hour", units, {key}
    )
    hours = [
        (dt_util.utc_from_timestamp(row["start"]), float(row[key]))
        for row in result.get(entity_id, [])
        if row.get(key) is not None
    ]
    if kind == "mean":
        return hours
    # Use can't be negative: a drop is a sensor reset or correction.
    return [(hour, max(value, 0.0)) for hour, value in hours]


def price_hours(hours: list[Hour], prices: PriceHistory) -> list[tuple[datetime, dict[str, float]]]:
    """Cost each hour's energy, a half hour at a time for half-hourly tariffs.

    Hours before the first known price are left out rather than counted as free.
    """
    priced = []
    for hour, kwh in hours:
        if prices.at(hour) is None:
            continue
        values = dict.fromkeys(KINDS, 0.0)
        for moment in (hour, hour + HOUR / 2):
            price = prices.at(moment)
            half, cost = kwh / 2, kwh / 2 * price.value
            # On a single price everything counts as peak, so the two always add up to the total.
            band = "off_peak" if price.off_peak else "peak"
            values["energy"] += half
            values["cost"] += cost
            values[f"{band}_energy"] += half
            values[f"{band}_cost"] += cost
        priced.append((hour, values))
    return priced


async def _last(hass: HomeAssistant, stat_id: str) -> tuple[datetime, float] | None:
    result = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stat_id, True, {"sum"}
    )
    if not (rows := result.get(stat_id)):
        return None
    return dt_util.utc_from_timestamp(rows[0]["start"]), rows[0]["sum"] or 0.0


async def async_last_written(hass: HomeAssistant, device_id: str) -> datetime | None:
    """End of the last hour every series has, or None if one has never been written."""
    ends = [await _last(hass, stat_id) for stat_id in all_statistic_ids(device_id)]
    return None if None in ends else min(end[0] for end in ends) + HOUR


async def async_append(
    hass: HomeAssistant,
    device_id: str,
    name: str,
    currency: str,
    priced: list[tuple[datetime, dict[str, float]]],
) -> None:
    """Add hours to the device's statistics, each series carrying on from its own last hour."""
    for kind, label in KINDS.items():
        last = await _last(hass, statistic_id(device_id, kind))
        total = last[1] if last else 0.0
        rows = []
        for hour, values in priced:
            if last and hour <= last[0]:
                continue
            total += values[kind]
            rows.append(StatisticData(start=hour, state=values[kind], sum=total))
        if not rows:
            continue
        is_energy = kind.endswith("energy")
        async_add_external_statistics(
            hass,
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=f"{name} {label}",
                source=DOMAIN,
                statistic_id=statistic_id(device_id, kind),
                unit_class=EnergyConverter.UNIT_CLASS if is_energy else None,
                unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR if is_energy else currency,
            ),
            rows,
        )


async def async_written(
    hass: HomeAssistant, device_id: str, start: datetime
) -> dict[str, list[Hour]]:
    """Each series' own hourly values since start."""
    ids = {statistic_id(device_id, kind): kind for kind in KINDS}
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, set(ids), "hour", None, {"state"}
    )
    return {
        kind: [(dt_util.utc_from_timestamp(r["start"]), r["state"] or 0.0) for r in result.get(stat_id, [])]
        for stat_id, kind in ids.items()
    }


async def async_total(hass: HomeAssistant, device_id: str) -> float:
    last = await _last(hass, statistic_id(device_id, "cost"))
    return last[1] if last else 0.0
