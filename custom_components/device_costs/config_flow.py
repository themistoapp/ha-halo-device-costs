"""Config flow for Device Costs."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
)

from .const import (
    CONF_END_AFTER,
    CONF_EXCLUDE,
    CONF_MIN_POWER,
    CONF_POWER_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_SESSIONS,
    CONF_SOURCE_ENTITY,
    CONF_START_AFTER,
    CONF_TRACK,
    DOMAIN,
    SESSION_DEFAULTS,
    SUBENTRY_DEVICE,
)
from .history import async_source_kind
from .prices import parse_unit, provider_for

USE = [SensorDeviceClass.ENERGY, SensorDeviceClass.POWER]


def _number(low: float, high: float, step: float, unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(min=low, max=high, step=step, unit_of_measurement=unit, mode=NumberSelectorMode.BOX)
    )


class DeviceCostsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._price_step("user", user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._price_step("reconfigure", user_input)

    async def _price_step(self, step_id: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            entity_id = user_input[CONF_PRICE_ENTITY]
            state = self.hass.states.get(entity_id)
            unit = parse_unit(
                state.attributes.get("unit_of_measurement") if state else None, self.hass.config.currency
            )
            if unit is None:
                errors[CONF_PRICE_ENTITY] = "not_a_price"
            elif not provider_for(self.hass, entity_id) and await async_source_kind(self.hass, entity_id) != "mean":
                errors[CONF_PRICE_ENTITY] = "no_statistics"
            else:
                data = {CONF_PRICE_ENTITY: entity_id, "scale": unit[0], "currency": unit[1]}
                await self.async_set_unique_id(entity_id)
                if step_id == "reconfigure":
                    entry = self._get_reconfigure_entry()
                    if entity_id != entry.unique_id:
                        self._abort_if_unique_id_configured()
                    # The update listener reloads the entry.
                    self.hass.config_entries.async_update_entry(entry, unique_id=entity_id, title=self._title(entity_id), data=data)
                    return self.async_abort(reason="reconfigure_successful")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=self._title(entity_id), data=data)
        current = user_input or (self._get_reconfigure_entry().data if step_id == "reconfigure" else {})
        schema = vol.Schema(
            {
                vol.Required(CONF_PRICE_ENTITY, default=current.get(CONF_PRICE_ENTITY, vol.UNDEFINED)): (
                    EntitySelector(EntitySelectorConfig(domain="sensor"))
                )
            }
        )
        return self.async_show_form(step_id=step_id, data_schema=schema, errors=errors)

    def _title(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        return state.name if state else entity_id

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_DEVICE: DeviceSubentryFlow}


class DeviceSubentryFlow(ConfigSubentryFlow):
    """Add or edit a device."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._step("user", user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._step("reconfigure", user_input)

    async def _step(self, step_id: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            excluded = user_input.get(CONF_EXCLUDE, [])
            if await async_source_kind(self.hass, user_input[CONF_SOURCE_ENTITY]) not in ("energy", "power"):
                errors[CONF_SOURCE_ENTITY] = "no_statistics"
            if user_input[CONF_SOURCE_ENTITY] in excluded:
                errors[CONF_EXCLUDE] = "excludes_itself"
            else:
                for entity_id in excluded:
                    if await async_source_kind(self.hass, entity_id) not in ("energy", "power"):
                        errors[CONF_EXCLUDE] = "no_statistics"
            if not errors and user_input.get(CONF_SESSIONS, {}).get(CONF_TRACK):
                power = user_input.get(CONF_POWER_ENTITY) or user_input[CONF_SOURCE_ENTITY]
                if excluded:
                    errors["base"] = "sessions_leave_out"
                elif await async_source_kind(self.hass, power) != "power":
                    errors["base"] = "sessions_need_power"
            if not errors:
                title = user_input[CONF_NAME]
                if step_id == "reconfigure":
                    return self.async_update_and_abort(
                        self._get_entry(), self._get_reconfigure_subentry(), title=title, data=user_input
                    )
                return self.async_create_entry(title=title, data=user_input)

        current = user_input or (self._get_reconfigure_subentry().data if step_id == "reconfigure" else {})
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): TextSelector(),
                vol.Required(CONF_SOURCE_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class=USE)
                ),
                vol.Optional(CONF_POWER_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class=SensorDeviceClass.POWER)
                ),
                vol.Optional(CONF_EXCLUDE): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class=USE, multiple=True)
                ),
                vol.Required(CONF_SESSIONS): section(
                    vol.Schema(
                        {
                            vol.Required(CONF_TRACK, default=False): BooleanSelector(),
                            vol.Required(CONF_MIN_POWER, default=SESSION_DEFAULTS[CONF_MIN_POWER]): _number(
                                0.1, 10, 0.1, "kW"
                            ),
                            vol.Required(CONF_START_AFTER, default=SESSION_DEFAULTS[CONF_START_AFTER]): _number(
                                0, 30, 1, "min"
                            ),
                            vol.Required(CONF_END_AFTER, default=SESSION_DEFAULTS[CONF_END_AFTER]): _number(
                                1, 240, 1, "min"
                            ),
                        }
                    ),
                    {"collapsed": not current.get(CONF_SESSIONS, {}).get(CONF_TRACK, False)},
                ),
            }
        )
        return self.async_show_form(
            step_id=step_id, data_schema=self.add_suggested_values_to_schema(schema, current), errors=errors
        )
