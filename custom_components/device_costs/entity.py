"""Shared by the sensors."""

from __future__ import annotations

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .tracker import SessionTracker


def device_info(device: ConfigSubentry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, device.subentry_id)},
        name=f"{device.title} cost",
        entry_type=DeviceEntryType.SERVICE,
    )


class SessionEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, tracker: SessionTracker, device: ConfigSubentry, key: str) -> None:
        self._tracker = tracker
        self._attr_translation_key = key
        self._attr_unique_id = f"{device.subentry_id}_{key}"
        self._attr_device_info = device_info(device)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._tracker.async_listen(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self._tracker.ready
