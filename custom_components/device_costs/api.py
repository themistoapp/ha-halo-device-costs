"""What the EV charging card talks to."""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol
from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .const import BUSINESS, DOMAIN, PERSONAL
from .tracker import DATA_TRACKERS, SessionTracker

MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_mark)
    if hass.http is not None:
        hass.http.register_view(SessionsCsvView())


def _tracker(hass: HomeAssistant, entity_id: str) -> SessionTracker | None:
    """The tracker behind a Charging sensor."""
    registered = er.async_get(hass).async_get(entity_id)
    if registered is None or registered.platform != DOMAIN or not registered.unique_id.endswith("_charging"):
        return None
    return hass.data.get(DATA_TRACKERS, {}).get(registered.unique_id.removesuffix("_charging"))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "device_costs/sessions/subscribe",
        vol.Required("entity_id"): cv.entity_id,
        vol.Optional("month"): vol.Match(MONTH),
    }
)
@callback
def ws_subscribe(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    if not connection.user.permissions.check_entity(msg["entity_id"], POLICY_READ):
        connection.send_error(msg["id"], websocket_api.ERR_UNAUTHORIZED, "Not allowed")
        return
    if (tracker := _tracker(hass, msg["entity_id"])) is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Not a charger's Charging sensor")
        return

    @callback
    def send() -> None:
        connection.send_event(msg["id"], tracker.overview(msg.get("month")))

    connection.subscriptions[msg["id"]] = tracker.async_listen(send)
    connection.send_result(msg["id"])
    send()


@websocket_api.websocket_command(
    {
        vol.Required("type"): "device_costs/sessions/mark",
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("session_id"): str,
        vol.Required("mark"): vol.Any(BUSINESS, PERSONAL, None),
    }
)
@websocket_api.async_response
async def ws_mark(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if not connection.user.permissions.check_entity(msg["entity_id"], POLICY_CONTROL):
        connection.send_error(msg["id"], websocket_api.ERR_UNAUTHORIZED, "Not allowed")
        return
    tracker = _tracker(hass, msg["entity_id"])
    if tracker is None or not await tracker.async_mark(msg["session_id"], msg["mark"]):
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "No such session")
        return
    connection.send_result(msg["id"])


class SessionsCsvView(HomeAssistantView):
    """A month's sessions as a spreadsheet, through a signed link."""

    url = "/api/device_costs/sessions/{entity_id}/{month}"
    name = "api:device_costs:sessions"

    async def get(self, request: web.Request, entity_id: str, month: str) -> web.Response:
        hass = request.app[KEY_HASS]
        if not request[KEY_HASS_USER].permissions.check_entity(entity_id, POLICY_READ):
            return web.Response(status=401)
        tracker = _tracker(hass, entity_id)
        if tracker is None or not MONTH.match(month):
            return web.Response(status=404)
        return web.Response(
            text=tracker.csv(month),
            content_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{tracker.file_name(month)}"'},
        )
