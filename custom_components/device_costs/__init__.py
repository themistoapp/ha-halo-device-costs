"""The Device Costs integration: what each device costs to run, past and present."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .api import async_register
from .const import CONF_PRICE_ENTITY, DOMAIN
from .coordinator import CostCoordinator, marks_store
from .history import all_statistic_ids
from .tracker import DATA_STORE, DATA_TRACKERS, SessionStore, SessionTracker, tracks_sessions

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SESSION_ENTITIES = (
    ("binary_sensor", "charging"),
    ("sensor", "session_cost"),
    ("sensor", "business_this_month"),
    ("sensor", "personal_this_month"),
)
CARD_URL = f"/{DOMAIN}/ev-charging-card.js"

type DeviceCostsConfigEntry = ConfigEntry[CostCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    hass.data[DATA_STORE] = SessionStore(hass)
    hass.data[DATA_TRACKERS] = {}
    async_register(hass)
    # The charging card ships with the integration, so it loads on every dashboard without a separate install.
    if hass.http is not None and "frontend" in hass.config.components:
        from homeassistant.components.frontend import add_extra_js_url
        from homeassistant.components.http import StaticPathConfig

        path = Path(__file__).parent / "frontend" / "ev-charging-card.js"
        await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, str(path), cache_headers=False)])
        version = (await async_get_integration(hass, DOMAIN)).version
        add_extra_js_url(hass, f"{CARD_URL}?v={version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> bool:
    coordinator = CostCoordinator(
        hass, entry, entry.data[CONF_PRICE_ENTITY], entry.data["scale"], entry.data["currency"]
    )
    entry.runtime_data = coordinator
    for device_id, device in entry.subentries.items():
        if tracks_sessions(device):
            tracker = SessionTracker(
                hass, entry, device, coordinator.price_entity, coordinator.scale, coordinator.currency
            )
            await tracker.async_start()
            coordinator.trackers[device_id] = tracker
        else:
            _remove_session_entities(hass, device_id)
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


def _remove_session_entities(hass: HomeAssistant, device_id: str) -> None:
    """After tracking is turned off for a device."""
    registry = er.async_get(hass)
    for domain, key in SESSION_ENTITIES:
        if entity_id := registry.async_get_entity_id(domain, DOMAIN, f"{device_id}_{key}"):
            registry.async_remove(entity_id)


async def _async_reload(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        for tracker in entry.runtime_data.trackers.values():
            await tracker.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: DeviceCostsConfigEntry) -> None:
    """The costs can be rebuilt from the devices' own history, so take them away too.

    Charging sessions can't be, so those stay in .storage/device_costs.sessions.
    """
    store = marks_store(hass, entry.entry_id)
    if marks := await store.async_load():
        get_instance(hass).async_clear_statistics([i for d in marks for i in all_statistic_ids(d)])
    await store.async_remove()
