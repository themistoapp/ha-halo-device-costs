"""The Device Costs integration: what each device costs to run, past and present."""

from __future__ import annotations

from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_utc_time_change

from .const import CONF_PRICE_ENTITY
from .coordinator import CostCoordinator, marks_store
from .history import all_statistic_ids

PLATFORMS = [Platform.SENSOR]

type DeviceCostsConfigEntry = ConfigEntry[CostCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> bool:
    coordinator = CostCoordinator(
        hass, entry, entry.data[CONF_PRICE_ENTITY], entry.data["scale"], entry.data["currency"]
    )
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # The first run may have years to price, so it doesn't hold up startup.
    @callback
    def _update(_now=None) -> None:
        entry.async_create_background_task(hass, coordinator.async_refresh(), "device_costs update")

    _update()
    # Home Assistant has each hour's statistics within a few minutes of its end.
    entry.async_on_unload(async_track_utc_time_change(hass, _update, minute=6, second=0))
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> None:
    """The costs can be rebuilt from the devices' own history, so take them away too."""
    store = marks_store(hass, entry.entry_id)
    if marks := await store.async_load():
        get_instance(hass).async_clear_statistics([i for d in marks for i in all_statistic_ids(d)])
    await store.async_remove()
