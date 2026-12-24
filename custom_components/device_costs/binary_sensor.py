"""Whether each EV is charging."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DeviceCostsConfigEntry
from .entity import SessionEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: DeviceCostsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    for device_id, tracker in entry.runtime_data.trackers.items():
        async_add_entities(
            [ChargingSensor(tracker, entry.subentries[device_id], "charging")], config_subentry_id=device_id
        )


class ChargingSensor(SessionEntity, BinarySensorEntity):
    """Also what the EV charging card is pointed at."""

    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING

    @property
    def is_on(self) -> bool:
        return self._tracker.charging
