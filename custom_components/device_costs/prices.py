"""What electricity cost at any moment, past ones included."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import RATE_PROVIDERS, SERVICE_GET_RATES
from .history import async_hourly, async_source_kind

HOUR = timedelta(hours=1)


class PriceError(HomeAssistantError):
    """Prices can't be worked out right now."""


@dataclass(frozen=True)
class Price:
    start: datetime
    value: float  # per kWh
    off_peak: bool | None  # None when there is only one price that day


class PriceHistory:
    """Prices in time order, each lasting until the next."""

    def __init__(self, prices: list[Price]) -> None:
        self._prices = sorted(prices, key=lambda p: p.start)
        self._starts = [p.start for p in self._prices]

    def at(self, moment: datetime) -> Price | None:
        """The price at a moment; None before the first one known."""
        i = bisect_right(self._starts, moment)
        return self._prices[i - 1] if i else None

    def with_price(self, price: Price) -> PriceHistory:
        return PriceHistory([*(p for p in self._prices if p.start < price.start), price])


def parse_unit(unit: str | None, currency: str) -> tuple[float, str] | None:
    """(factor to currency per kWh, currency) for a price sensor's unit, or None if it isn't a price."""
    money, _, energy = (unit or "").partition("/")
    scale = {"kWh": 1.0, "MWh": 0.001}.get(energy.strip())
    money = money.strip()
    if scale is None or not money:
        return None
    if money in ("p", "pence"):
        return scale / 100, "GBP"
    if len(money) == 3 and money.isalpha() and money.isupper():
        return scale, money
    if money in ("£", "€", "$"):
        return scale, {"£": "GBP", "€": "EUR"}.get(money, currency)
    return None


def provider_for(hass: HomeAssistant, entity_id: str) -> str | None:
    """The integration that can list this sensor's past prices, if it is one that can."""
    registered = er.async_get(hass).async_get(entity_id)
    return registered.platform if registered and registered.platform in RATE_PROVIDERS else None


async def async_price_history(
    hass: HomeAssistant, entity_id: str, scale: float, start: datetime, end: datetime
) -> PriceHistory:
    if provider := provider_for(hass, entity_id):
        if not hass.services.has_service(provider, SERVICE_GET_RATES):
            raise PriceError(f"{provider} isn't loaded, or is too old to list past prices")
        try:
            result = await hass.services.async_call(
                provider,
                SERVICE_GET_RATES,
                {"entity_id": entity_id, "start": start.isoformat(), "end": end.isoformat()},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            raise PriceError(str(err)) from err
        return PriceHistory(
            [
                Price(dt_util.parse_datetime(r["start"]), float(r["price"]), r.get("off_peak"))
                for r in result["rates"]
            ]
        )
    if await async_source_kind(hass, entity_id) != "mean":
        raise PriceError(f"{entity_id} has no long-term statistics to take past prices from")
    # A day earlier too, in case the sensor was unavailable for the first hours.
    hours = await async_hourly(hass, entity_id, "mean", start - 24 * HOUR, end)
    return PriceHistory([Price(hour, value * scale, None) for hour, value in hours])
