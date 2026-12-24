"""Follow each charger's sessions, and keep them for good.

Sessions live in their own file, not in the recorder, so clearing out old history
never touches them. Removing the device or the integration leaves them there too: a
device added later for the same sensor picks them up again.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.components.recorder.statistics import get_metadata
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, UnitOfPower
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify
from homeassistant.util.file import write_utf8_file_atomic
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.unit_conversion import PowerConverter

from . import history
from .const import (
    BUSINESS,
    CONF_END_AFTER,
    CONF_MIN_POWER,
    CONF_POWER_ENTITY,
    CONF_SESSIONS,
    CONF_SOURCE_ENTITY,
    CONF_START_AFTER,
    CONF_TRACK,
    DOMAIN,
    PERSONAL,
    SESSION_DEFAULTS,
)
from .prices import Price, PriceError, PriceHistory, async_price_history, provider_for
from .sessions import (
    MAX_GAP,
    NO_PRICE,
    Detector,
    Session,
    hourly_sessions,
    price_use,
    record_use,
    to_record,
)

_LOGGER = logging.getLogger(__name__)
TICK = timedelta(minutes=1)
SAVE_CHARGING, SAVE_IDLE = 300, 3600
PRICES_FOR = 1800
RETRY_PRICES = 120
PRICE_TIMEOUT = 180
# Past sessions are priced this many days at a time, newest first.
PRICE_SPAN = 60 * 86400
DAY = 86400

DATA_STORE: HassKey[SessionStore] = HassKey(f"{DOMAIN}_session_store")
DATA_TRACKERS: HassKey[dict[str, SessionTracker]] = HassKey(f"{DOMAIN}_trackers")


class SessionStore:
    """One file for every charger: .storage/device_costs.sessions"""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.sessions")
        self._lock = asyncio.Lock()
        self.devices: dict[str, Any] | None = None

    async def async_device(self, device_id: str, entity_id: str) -> dict[str, Any]:
        async with self._lock:
            if self.devices is None:
                self.devices = (await self._store.async_load() or {}).get("devices", {})
        if device_id not in self.devices:
            in_use = {s for e in self._hass.config_entries.async_entries(DOMAIN) for s in e.subentries}
            old = next((d for d, v in self.devices.items() if d not in in_use and v["entity"] == entity_id), None)
            self.devices[device_id] = self.devices.pop(old) if old else {"entity": entity_id, "sessions": []}
        return self.devices[device_id]

    async def async_save(self) -> None:
        await self._store.async_save({"devices": self.devices})


def power_entity(device: ConfigSubentry) -> str:
    return device.data.get(CONF_POWER_ENTITY) or device.data[CONF_SOURCE_ENTITY]


def tracks_sessions(device: ConfigSubentry) -> bool:
    return bool(device.data.get(CONF_SESSIONS, {}).get(CONF_TRACK))


def month_of(t: float) -> str:
    return dt_util.as_local(dt_util.utc_from_timestamp(t)).strftime("%Y-%m")


class SessionTracker:
    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, device: ConfigSubentry, price_entity: str, scale: float,
        currency: str,
    ) -> None:
        self.hass = hass
        self.name = device.title
        self.currency = currency
        self.device_id = device.subentry_id
        self.ready = False
        self._entry = entry
        self._entity = power_entity(device)
        self._price_entity, self._scale = price_entity, scale
        options = SESSION_DEFAULTS | dict(device.data[CONF_SESSIONS])
        self._detector = Detector(
            options[CONF_MIN_POWER], options[CONF_START_AFTER] * 60, options[CONF_END_AFTER] * 60
        )
        self._data: dict[str, Any] = {}
        self._live: dict[str, Any] | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._waiting: list[Session] = []
        self._buffer: list[State] = []
        self._lock = asyncio.Lock()
        self._saved_at = 0.0
        self._price_after = 0.0
        self._live_prices: tuple[str, float, PriceHistory] | None = None
        self._dirty_months: set[str] = set()
        self._month = ""
        self._pricing: asyncio.Task[None] | None = None
        self._price_error: str | None = None

    # Starting and stopping

    async def async_start(self) -> None:
        self._store = self.hass.data[DATA_STORE]
        self._data = await self._store.async_device(self.device_id, self._entity)
        if self._data["entity"] != self._entity:
            # A different sensor: carry on from the last session it knows about.
            self._data |= {"entity": self._entity, "live": None}
            if self.sessions:
                self._data["synced"] = self.sessions[-1]["end"]
        self.hass.data[DATA_TRACKERS][self.device_id] = self
        unload = self._entry.async_on_unload
        unload(async_track_state_change_event(self.hass, [self._entity], self._changed))
        unload(async_track_time_interval(self.hass, self._tick, TICK))
        unload(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_FINAL_WRITE, self._final_write))
        self._entry.async_create_background_task(self.hass, self._catch_up(), f"{DOMAIN} sessions")

    async def async_stop(self) -> None:
        self.hass.data[DATA_TRACKERS].pop(self.device_id, None)
        await self._save()

    async def _final_write(self, _event: Event) -> None:
        await self._save()

    async def _save(self) -> None:
        now = dt_util.utcnow().timestamp()
        # Until it has caught up, what was saved before is still the place to start from.
        if self.ready:
            self._data |= {"live": self._detector.dump(), "synced": now}
        self._saved_at = now
        await self._store.async_save()

    async def _catch_up(self) -> None:
        """Read everything since it last ran, or ever, then go live."""
        try:
            await self._replay()
        except Exception:
            _LOGGER.exception("Couldn't read past sessions of %s; following new ones only", self.name)
        self.ready = True
        for state in self._buffer:
            self._feed(state)
        self._buffer = []
        if state := self.hass.states.get(self._entity):
            self._waiting += self._detector.feed(dt_util.utcnow().timestamp(), self._kw(state))
        self._dirty_months |= {month_of(r["start"]) for r in self.sessions}
        await self._process()

    async def _replay(self) -> None:
        recorder = get_instance(self.hass)
        await history.async_wait_for_recorder(self.hass)
        until = dt_util.utcnow().timestamp()
        since = self._data.get("synced")
        if saved := self._data.get("live"):
            self._detector.restore(saved)
            # Home Assistant wasn't running from here, so this may be a gap.
            self._waiting += self._detector.feed(since, None)
        detailed = recorder.states_manager.oldest_ts or until
        if since is None or since < detailed:
            detailed = await self._replay_hours(since, detailed)
        begin = max(since or 0.0, detailed)
        unit = await self._unit()
        while begin < until:
            end = min(begin + DAY, until)
            self._waiting += await recorder.async_add_executor_job(self._replay_states, begin, end, unit)
            begin = end

    async def _replay_hours(self, since: float | None, detailed: float) -> float:
        """Rough sessions from hourly statistics, up to an idle hour with detailed readings. Returns that hour."""
        start = dt_util.utc_from_timestamp(since) if since else history.EPOCH
        if await history.async_source_kind(self.hass, self._entity) != "power":
            return detailed
        hours = await history.async_hourly(self.hass, self._entity, "power", start, dt_util.utcnow())
        idle = 0.1 * self._detector.min_kw
        # Only switch between sessions, or one would be cut in two.
        switch = next((h.timestamp() for h, kwh in hours if h.timestamp() >= detailed and kwh < idle), detailed)
        self._waiting += hourly_sessions(
            [(h, kwh) for h, kwh in hours if h.timestamp() < switch], self._detector.min_kw
        )
        return switch

    def _replay_states(self, begin: float, end: float, unit: str) -> list[Session]:
        states = state_changes_during_period(
            self.hass,
            dt_util.utc_from_timestamp(begin),
            dt_util.utc_from_timestamp(end),
            self._entity,
            no_attributes=True,
            include_start_time_state=not self._detector.t,
        ).get(self._entity, [])
        found, detector = [], self._detector
        for state in states:
            t = max(state.last_updated.timestamp(), begin)
            if t - detector.t > MAX_GAP and (detector.kw or 0) >= detector.min_kw:
                # No live charger holds one exact reading this long: Home Assistant was off.
                found += detector.feed(detector.t, None)
            found += detector.feed(t, _kilowatts(state.state, unit))
        return found

    async def _unit(self) -> str:
        state = self.hass.states.get(self._entity)
        if state and (unit := state.attributes.get("unit_of_measurement")):
            return unit
        meta = await get_instance(self.hass).async_add_executor_job(
            lambda: get_metadata(self.hass, statistic_ids={self._entity})
        )
        if self._entity in meta and (unit := meta[self._entity][1].get("unit_of_measurement")):
            return unit
        registered = er.async_get(self.hass).async_get(self._entity)
        return (registered and registered.unit_of_measurement) or UnitOfPower.WATT

    # Live

    def _kw(self, state: State | None) -> float | None:
        return _kilowatts(state.state, state.attributes.get("unit_of_measurement")) if state else None

    @callback
    def _changed(self, event: Event) -> None:
        state = event.data["new_state"]
        if not self.ready:
            if state:
                self._buffer.append(state)
            return
        was = self._detector.charging
        if state is None:
            self._waiting += self._detector.feed(event.time_fired_timestamp, None)
        else:
            self._feed(state)
        if self._waiting or self._detector.charging != was:
            self._entry.async_create_task(self.hass, self._process())

    def _feed(self, state: State) -> None:
        self._waiting += self._detector.feed(state.last_updated.timestamp(), self._kw(state))

    async def _tick(self, _now: datetime) -> None:
        if not self.ready:
            return
        now = dt_util.utcnow().timestamp()
        self._waiting += self._detector.advance(now)
        unpriced = now >= self._price_after and any(not r["final"] for r in self.sessions)
        if self._waiting or self._detector.is_open or self._live or unpriced:
            await self._process()
        elif self._month != month_of(now):
            self._notify()
        self._month = month_of(now)
        if now - self._saved_at >= (SAVE_CHARGING if self._detector.is_open else SAVE_IDLE):
            await self._save()

    async def _process(self) -> None:
        """Record sessions that ended and tell everyone, then price what needs it."""
        async with self._lock:
            new, self._waiting = self._waiting, []
            for session in new:
                if any(session.start < r["end"] and session.end > r["start"] for r in self.sessions):
                    continue
                self.sessions.append(to_record(session, self._live_mark(session.id)))
            if new:
                self.sessions.sort(key=lambda r: r["start"])
                self._price_after = 0.0
                await self._save()
            # Shown before anything is priced, as prices can be slow or fail.
            self._refresh_live()
            self._notify()
            await self._price_live()
        self._notify()
        now = dt_util.utcnow().timestamp()
        waiting = now >= self._price_after and any(not r["final"] for r in self.sessions)
        if waiting and (self._pricing is None or self._pricing.done()):
            self._pricing = self._entry.async_create_background_task(
                self.hass, self._price_sessions(), f"{DOMAIN} session prices"
            )
        elif not waiting:
            await self._write_csv()

    async def _prices(self, start: float, end: float) -> PriceHistory:
        try:
            async with asyncio.timeout(PRICE_TIMEOUT):
                prices = await async_price_history(
                    self.hass, self._price_entity, self._scale, dt_util.utc_from_timestamp(start),
                    dt_util.utc_from_timestamp(end),
                )
        except PriceError:
            raise
        except TimeoutError as err:
            raise PriceError(f"no answer from {self._price_entity} in {PRICE_TIMEOUT} seconds") from err
        except Exception as err:
            _LOGGER.exception("Unexpected error getting prices for %s", self.name)
            raise PriceError(repr(err)) from err
        if provider_for(self.hass, self._price_entity):
            return prices
        # Statistics stop at the last full hour, so the price now covers this one.
        state = self.hass.states.get(self._price_entity)
        try:
            now = float(state.state) * self._scale if state else None
        except ValueError:
            now = None
        if now is None:
            return prices
        hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        return prices.with_price(Price(hour, now, None))

    async def _price_sessions(self) -> None:
        exact = provider_for(self.hass, self._price_entity) is not None
        todo = [r for r in self.sessions if not r["final"]]
        while todo:
            newest = todo[-1]["end"]
            batch = [r for r in todo if r["start"] > newest - PRICE_SPAN] or todo[-1:]
            todo = todo[: -len(batch)]
            now = dt_util.utcnow().timestamp()
            try:
                prices = await self._prices(batch[0]["start"] - 300, newest + 300)
            except PriceError as err:
                if str(err) != self._price_error:
                    _LOGGER.warning("Can't price %s's sessions yet, still trying: %s", self.name, err)
                self._price_error = str(err)
                self._price_after = now + RETRY_PRICES
                break
            self._price_error = None
            for record in batch:
                record |= price_use(record_use(record), prices) or NO_PRICE | {"rates": []}
                # Other price sensors settle once the last hour's statistics are in.
                record["final"] = exact or now >= (record["end"] // 3600 + 1) * 3600 + 360
                self._dirty_months.add(month_of(record["start"]))
            self._price_after = now + PRICES_FOR / 3
            await self._save()
            self._notify()
        async with self._lock:
            await self._write_csv()

    @callback
    def _refresh_live(self) -> None:
        """The session so far, at the prices already known for it."""
        session = self._detector.current
        if session is None:
            self._live = self._live_prices = None
            return
        known = self._live_prices
        if known and known[0] != session.id:
            known = self._live_prices = None
        self._live = to_record(session, self._live_mark(session.id))
        if known:
            self._live |= price_use(session.use, known[2]) or {}

    async def _price_live(self) -> None:
        now = dt_util.utcnow().timestamp()
        known = self._live_prices
        if self._live is None or (known and now < known[1]):
            return
        session_id = self._live["id"]
        try:
            prices = await self._prices(self._live["start"] - 300, now + 3600)
            self._live_prices = (session_id, now + PRICES_FOR, prices)
        except PriceError as err:
            _LOGGER.debug("No live price for %s yet: %s", self.name, err)
            self._live_prices = (session_id, now + RETRY_PRICES, known[2] if known else PriceHistory([]))
        self._refresh_live()

    def _live_mark(self, session_id: str) -> str | None:
        mark = self._data.get("live_mark")
        return mark[1] if mark and mark[0] == session_id else None

    # What the card and sensors read

    @property
    def sessions(self) -> list[dict[str, Any]]:
        return self._data["sessions"]

    @property
    def charging(self) -> bool:
        return self._detector.charging

    @property
    def latest(self) -> dict[str, Any] | None:
        """The session so far, or the last one."""
        return self._live or (self.sessions[-1] if self.sessions else None)

    @callback
    def async_listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def _all(self) -> list[dict[str, Any]]:
        return [*self.sessions, self._live] if self._live else self.sessions

    def month(self, key: str | None = None) -> dict[str, Any]:
        """A month's totals and sessions, newest first. A session belongs to the month it started in."""
        key = key or month_of(dt_util.utcnow().timestamp())
        rows = [r for r in self._all() if month_of(r["start"]) == key]
        totals = {}
        for name, mark in ((BUSINESS, BUSINESS), (PERSONAL, PERSONAL), ("unmarked", None)):
            mine = [r for r in rows if r["mark"] == mark]
            totals[name] = {
                "cost": round(sum(r["cost"] or 0 for r in mine), 2),
                "kwh": round(sum(r["kwh"] for r in mine), 1),
                "count": len(mine),
            }
        totals["pricing"] = any(r["cost"] is None and not r["final"] for r in rows)
        return {"key": key, **totals, "sessions": [self._brief(r) for r in reversed(rows)]}

    def _brief(self, record: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in record.items() if k not in ("use", "use_from", "rates")} | {
            "live": record is self._live
        }

    def overview(self, month: str | None = None) -> dict[str, Any]:
        now = dt_util.utcnow().timestamp()
        price = self._live_prices[2].at(dt_util.utcnow()) if self._live_prices else None
        kw = self._detector.kw
        this_month = self.month()
        return {
            "name": self.name,
            "currency": self.currency,
            "ready": self.ready,
            "charging": self.charging,
            "kw": round(kw, 2) if kw is not None else None,
            "cost_per_hour": round(kw * price.value, 3) if price and kw is not None and self.charging else None,
            "session": self._brief(self.latest) if self.latest else None,
            "this_month": {k: v for k, v in this_month.items() if k != "sessions"},
            "month": self.month(month) if month else this_month,
            "months": sorted({month_of(r["start"]) for r in self._all()} | {month_of(now)}, reverse=True),
        }

    async def async_mark(self, session_id: str, mark: str | None) -> bool:
        record = next((r for r in self.sessions if r["id"] == session_id), None)
        if record:
            record["mark"] = mark
            self._dirty_months.add(month_of(record["start"]))
        elif (current := self._detector.current) and current.id == session_id:
            self._data["live_mark"] = [session_id, mark]
            if self._live:
                self._live["mark"] = mark
        else:
            return False
        self._notify()
        await self._save()
        async with self._lock:
            await self._write_csv()
        return True

    # Spreadsheets

    def csv(self, month: str) -> str:
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(
            ["Start", "End", "Use", "kWh", "Off-peak kWh", "Peak kWh", f"Off-peak {self.currency}",
             f"Peak {self.currency}", f"Total {self.currency}", "Times approximate"]
        )
        for r in self.sessions:
            if month_of(r["start"]) == month:
                start, end = (
                    dt_util.as_local(dt_util.utc_from_timestamp(r[k])).strftime("%Y-%m-%d %H:%M")
                    for k in ("start", "end")
                )
                writer.writerow(
                    [start, end, (r["mark"] or "not marked").capitalize(), r["kwh"], r["off_peak_kwh"],
                     r["peak_kwh"], r["off_peak_cost"], r["peak_cost"], r["cost"], "Yes" if r["approx"] else "No"]
                )
        return out.getvalue()

    def file_name(self, month: str) -> str:
        slug = slugify(self.name)
        others = [t for t in self.hass.data[DATA_TRACKERS].values() if t is not self]
        if any(slugify(t.name) == slug for t in others):
            slug = f"{slug}_{self.device_id[-6:].lower()}"
        return f"{slug}_{month}.csv"

    async def _write_csv(self) -> None:
        """Keep a spreadsheet per month in <config>/device_costs, as a second copy."""
        months, self._dirty_months = self._dirty_months, set()
        if not months:
            return
        folder = Path(self.hass.config.path(DOMAIN))
        files = {folder / self.file_name(m): self.csv(m) for m in months}

        def write() -> None:
            folder.mkdir(exist_ok=True)
            for path, text in files.items():
                write_utf8_file_atomic(str(path), text)

        try:
            await self.hass.async_add_executor_job(write)
        except Exception as err:  # noqa: BLE001 - the sessions themselves are saved elsewhere
            _LOGGER.warning("Couldn't write %s's session spreadsheets: %s", self.name, err)
            self._dirty_months |= months


def _kilowatts(value: str, unit: str | None) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    if unit not in PowerConverter.VALID_UNITS or not math.isfinite(number):
        return None
    return PowerConverter.convert(number, unit, UnitOfPower.KILO_WATT)
