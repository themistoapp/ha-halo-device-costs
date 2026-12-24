"""Keep every device's cost up to date, back to the start of its history."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import history
from .const import CONF_EXCLUDE, CONF_SOURCE_ENTITY, DOMAIN
from .prices import PriceError, async_price_history
from .tracker import SessionTracker

_LOGGER = logging.getLogger(__name__)
RETRY = timedelta(minutes=2)


@dataclass
class Period:
    cost: float = 0.0
    energy: float = 0.0
    off_peak_cost: float = 0.0
    off_peak_energy: float = 0.0


@dataclass
class DeviceCosts:
    today: Period
    yesterday: Period
    month: Period
    total: float
    since: datetime | None
    priced_to: datetime | None


class CostCoordinator(DataUpdateCoordinator[dict[str, DeviceCosts]]):
    """Runs just after each hour, once Home Assistant has that hour's statistics."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, price_entity: str, scale: float, currency: str) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.price_entity = price_entity
        self.scale = scale
        self.currency = currency
        self._lock = asyncio.Lock()
        # Devices whose charging sessions are followed.
        self.trackers: dict[str, SessionTracker] = {}
        # Per device: what its statistics were worked out from, and since when.
        self._store = marks_store(hass, entry.entry_id)

    async def _async_update_data(self) -> dict[str, DeviceCosts]:
        async with self._lock:
            try:
                data = await self._update()
            except PriceError as err:
                # Often just the price integration still starting up.
                self.update_interval = RETRY
                raise UpdateFailed(str(err)) from err
            self.update_interval = None
            return data

    async def _update(self) -> dict[str, DeviceCosts]:
        marks: dict[str, Any] = await self._store.async_load() or {}
        devices = self.config_entry.subentries

        # Start again for devices that were changed, and tidy up after removed ones.
        stale = [
            device_id
            for device_id, mark in marks.items()
            if device_id not in devices or mark["made_from"] != self._made_from(devices[device_id])
        ]
        if stale:
            get_instance(self.hass).async_clear_statistics([i for d in stale for i in history.all_statistic_ids(d)])
            await history.async_wait_for_recorder(self.hass)
            for device_id in stale:
                marks.pop(device_id)
            await self._store.async_save(marks)
        await history.async_wait_for_recorder(self.hass)

        for device_id, device in devices.items():
            priced = await self._new_hours(device_id, device)
            if not priced:
                continue
            if device_id not in marks:
                # Saved first, so statistics never exist without a record of what they came from.
                marks[device_id] = {"made_from": self._made_from(device), "since": priced[0][0].isoformat()}
                await self._store.async_save(marks)
            await history.async_append(self.hass, device_id, device.title, self.currency, priced)
        await history.async_wait_for_recorder(self.hass)
        return {device_id: await self._summary(device_id, marks.get(device_id)) for device_id in devices}

    def _made_from(self, device: ConfigSubentry) -> list[Any]:
        return [
            self.price_entity,
            self.currency,
            device.title,
            device.data[CONF_SOURCE_ENTITY],
            sorted(device.data.get(CONF_EXCLUDE, [])),
        ]

    async def _new_hours(self, device_id: str, device: ConfigSubentry) -> list[tuple[datetime, dict[str, float]]]:
        """Every complete hour not costed yet, priced."""
        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        start = await history.async_last_written(self.hass, device_id) or history.EPOCH
        hours = await self._hours(device.data[CONF_SOURCE_ENTITY], start, end)
        if not hours:
            return []
        inside: dict[datetime, float] = {}
        for entity_id in device.data.get(CONF_EXCLUDE, []):
            for hour, kwh in await self._hours(entity_id, hours[0][0], end):
                inside[hour] = inside.get(hour, 0.0) + kwh
        used = [(hour, max(kwh - inside.get(hour, 0.0), 0.0)) for hour, kwh in hours]
        prices = await async_price_history(self.hass, self.price_entity, self.scale, hours[0][0], end)
        return history.price_hours(used, prices)

    async def _hours(self, entity_id: str, start: datetime, end: datetime) -> list[history.Hour]:
        kind = await history.async_source_kind(self.hass, entity_id)
        if kind not in ("energy", "power"):
            _LOGGER.warning("%s has no long-term energy or power statistics, so it can't be costed", entity_id)
            return []
        return await history.async_hourly(self.hass, entity_id, kind, start, end)

    async def _summary(self, device_id: str, mark: dict[str, Any] | None) -> DeviceCosts:
        today = dt_util.start_of_local_day()
        yesterday = dt_util.start_of_local_day(today.date() - timedelta(days=1))
        month = dt_util.start_of_local_day(today.date().replace(day=1))
        written = await history.async_written(self.hass, device_id, min(yesterday, month))

        def period(start: datetime, end: datetime | None = None) -> Period:
            return Period(
                **{
                    kind: sum(v for hour, v in written[kind] if hour >= start and (end is None or hour < end))
                    for kind in ("cost", "energy", "off_peak_cost", "off_peak_energy")
                }
            )

        return DeviceCosts(
            today=period(today),
            yesterday=period(yesterday, today),
            month=period(month),
            total=await history.async_total(self.hass, device_id),
            since=dt_util.parse_datetime(mark["since"]) if mark else None,
            priced_to=await history.async_last_written(self.hass, device_id),
        )


def marks_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}")
