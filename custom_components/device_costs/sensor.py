"""Cost sensors for each device."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPower
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter

from . import DeviceCostsConfigEntry
from .const import BUSINESS, CONF_EXCLUDE, CONF_POWER_ENTITY, CONF_SOURCE_ENTITY, PERSONAL
from .coordinator import CostCoordinator, DeviceCosts, Period
from .entity import SessionEntity, device_info
from .history import async_source_kind
from .tracker import SessionTracker


def _period_attrs(period: Period) -> dict[str, Any]:
    return {
        "energy_kwh": round(period.energy, 3),
        "off_peak_cost": round(period.off_peak_cost, 2),
        "off_peak_energy_kwh": round(period.off_peak_energy, 3),
    }


@dataclass(frozen=True, kw_only=True)
class CostDescription(SensorEntityDescription):
    value_fn: Callable[[DeviceCosts], float]
    attrs_fn: Callable[[DeviceCosts], dict[str, Any]]


SENSORS = (
    CostDescription(
        key="cost_today",
        translation_key="cost_today",
        value_fn=lambda d: d.today.cost,
        attrs_fn=lambda d: {
            **_period_attrs(d.today),
            "up_to": d.priced_to.isoformat() if d.priced_to else None,
        },
    ),
    CostDescription(
        key="cost_yesterday",
        translation_key="cost_yesterday",
        value_fn=lambda d: d.yesterday.cost,
        attrs_fn=lambda d: _period_attrs(d.yesterday),
    ),
    CostDescription(
        key="cost_this_month",
        translation_key="cost_this_month",
        value_fn=lambda d: d.month.cost,
        attrs_fn=lambda d: _period_attrs(d.month),
    ),
    CostDescription(
        key="total_cost",
        translation_key="total_cost",
        value_fn=lambda d: d.total,
        attrs_fn=lambda d: {"since": d.since.isoformat() if d.since else None},
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: DeviceCostsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    for device_id, tracker in coordinator.trackers.items():
        device = entry.subentries[device_id]
        async_add_entities(
            [
                SessionCostSensor(tracker, device, "session_cost"),
                MonthCostSensor(tracker, device, BUSINESS),
                MonthCostSensor(tracker, device, PERSONAL),
            ],
            config_subentry_id=device_id,
        )
    for device_id, device in entry.subentries.items():
        entities: list[SensorEntity] = [CostSensor(coordinator, device, desc) for desc in SENSORS]
        # A circuit's live power includes the loads inside it, so its cost now would be wrong.
        if not device.data.get(CONF_EXCLUDE):
            power = device.data.get(CONF_POWER_ENTITY)
            source = device.data[CONF_SOURCE_ENTITY]
            if power is None and await async_source_kind(hass, source) == "power":
                power = source
            if power:
                entities.append(CurrentCostSensor(coordinator, device, power))
        async_add_entities(entities, config_subentry_id=device_id)


class CostSensor(CoordinatorEntity[CostCoordinator], SensorEntity):
    """A total from the device's own statistics, which hold the history."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2
    entity_description: CostDescription

    def __init__(self, coordinator: CostCoordinator, device: ConfigSubentry, description: CostDescription) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._device_id = device.subentry_id
        self._attr_unique_id = f"{device.subentry_id}_{description.key}"
        self._attr_native_unit_of_measurement = coordinator.currency
        self._attr_device_info = device_info(device)

    @property
    def _costs(self) -> DeviceCosts | None:
        return (self.coordinator.data or {}).get(self._device_id)

    @property
    def available(self) -> bool:
        # Unavailable, not zero, until something has been priced.
        return super().available and self._costs is not None and self._costs.priced_to is not None

    @property
    def native_value(self) -> float | None:
        return round(self.entity_description.value_fn(self._costs), 4) if self._costs else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return self.entity_description.attrs_fn(self._costs) if self._costs else None


def _number(state: State | None) -> float | None:
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


class CurrentCostSensor(SensorEntity):
    """Live power x the price now."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "current_cost"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: CostCoordinator, device: ConfigSubentry, power_entity: str) -> None:
        self._power_entity = power_entity
        self._price_entity = coordinator.price_entity
        self._scale = coordinator.scale
        self._attr_unique_id = f"{device.subentry_id}_current_cost"
        self._attr_native_unit_of_measurement = f"{coordinator.currency}/h"
        self._attr_device_info = device_info(device)

    async def async_added_to_hass(self) -> None:
        @callback
        def changed(_event) -> None:
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._power_entity, self._price_entity], changed)
        )

    @property
    def native_value(self) -> float | None:
        state = self.hass.states.get(self._power_entity)
        power, price = _number(state), _number(self.hass.states.get(self._price_entity))
        unit = state.attributes.get("unit_of_measurement") if state else None
        if power is None or price is None or unit not in PowerConverter.VALID_UNITS:
            return None
        return round(PowerConverter.convert(power, unit, UnitOfPower.KILO_WATT) * price * self._scale, 4)


class SessionCostSensor(SessionEntity, SensorEntity):
    """The session so far while charging, then the last one."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2

    @property
    def native_unit_of_measurement(self) -> str:
        return self._tracker.currency

    @property
    def native_value(self) -> float | None:
        return self._tracker.latest["cost"] if self._tracker.latest else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (session := self._tracker.latest) is None:
            return None
        return {
            "started": dt_util.utc_from_timestamp(session["start"]).isoformat(),
            "energy_kwh": session["kwh"],
            "peak_cost": session["peak_cost"],
            "off_peak_cost": session["off_peak_cost"],
            "use": session["mark"],
        }


class MonthCostSensor(SessionEntity, SensorEntity):
    """This month's sessions with one mark."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2

    def __init__(self, tracker: SessionTracker, device: ConfigSubentry, mark: str) -> None:
        super().__init__(tracker, device, f"{mark}_this_month")
        self._mark = mark
        self._attr_native_unit_of_measurement = tracker.currency

    @property
    def native_value(self) -> float:
        return self._tracker.month()[self._mark]["cost"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        month = self._tracker.month()[self._mark]
        return {"energy_kwh": month["kwh"], "sessions": month["count"]}
