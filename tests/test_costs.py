"""Costing devices from their history and from now on."""

from datetime import datetime, timedelta
from types import MappingProxyType

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics, statistics_during_period
from homeassistant.config_entries import ConfigSubentry, ConfigSubentryData
from homeassistant.core import SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.device_costs.const import DOMAIN
from custom_components.device_costs.prices import parse_unit

H = timedelta(hours=1)
NOW = datetime(2026, 12, 10, 12, 10, tzinfo=dt_util.UTC)
THIS_HOUR = NOW.replace(minute=0)
PRICE = "sensor.price"
PEAK, OFF = 0.40, 0.10  # off-peak 00:00-06:00


async def seed(hass, entity_id, start, end, value, unit="kWh"):
    """Hourly long-term statistics, as the recorder writes them."""
    is_energy = unit == "kWh"
    rows, total, hour = [], 0.0, start
    while hour < end:
        v = value(hour)
        total += v
        rows.append({"start": hour, "state": total, "sum": total} if is_energy else {"start": hour, "mean": v, "min": v, "max": v})
        hour += H
    async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.NONE if is_energy else StatisticMeanType.ARITHMETIC,
            "has_sum": is_energy,
            "name": None,
            "source": "recorder",
            "statistic_id": entity_id,
            "unit_class": {"kWh": "energy", "W": "power"}.get(unit),
            "unit_of_measurement": unit,
        },
        rows,
    )
    await async_wait_recording_done(hass)


def price_at(hour):
    return OFF if hour.hour < 6 else PEAK


@pytest.fixture
async def setup(hass, freezer):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(NOW)

    async def _setup(devices, price=PRICE):
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=price,
            data={"price_entity": price, "scale": 1.0, "currency": "GBP"},
            subentries_data=[
                ConfigSubentryData(
                    data=data, subentry_type="device", title=name, unique_id=None, subentry_id=name.lower()
                )
                for name, data in devices.items()
            ],
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await settle(hass)
        return entry

    return _setup


async def settle(hass):
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def rows(hass, device_id, kind):
    stat_id = f"{DOMAIN}:{device_id}_{kind}"
    result = await hass.async_add_executor_job(
        statistics_during_period, hass, NOW - timedelta(days=900), None, {stat_id}, "hour", None, {"state", "sum"}
    )
    return {dt_util.utc_from_timestamp(r["start"]): r for r in result.get(stat_id, [])}


def sensor(hass, device_id, key):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{device_id}_{key}")
    return hass.states.get(entity_id) if entity_id else None


def edf(hass, failing=False):
    """An EDF price sensor, whose past rates come from the get_rates action."""
    price = er.async_get(hass).async_get_or_create("sensor", "edf_kraken", "rate").entity_id
    calls, state = [], {"failing": failing}

    async def get_rates(call):
        calls.append(call.data)
        if state["failing"]:
            raise HomeAssistantError("EDF is down")
        day = datetime.fromisoformat(call.data["start"]).replace(hour=0, minute=0)
        rates = []
        while day < datetime.fromisoformat(call.data["end"]):
            rates.append({"start": day.isoformat(), "price": OFF, "off_peak": True})
            rates.append({"start": (day + 6 * H).isoformat(), "price": PEAK, "off_peak": False})
            day += timedelta(days=1)
        return {"currency": "GBP", "rates": rates}

    hass.services.async_register("edf_kraken", "get_rates", get_rates, supports_response=SupportsResponse.ONLY)
    return price, calls, state


async def test_edf_backfills_whole_history_then_carries_on(hass, freezer, setup):
    start = THIS_HOUR.replace(hour=0) - timedelta(days=60)
    await seed(hass, "sensor.spa", start, THIS_HOUR + H, lambda h: 1.0)
    price, calls, _ = edf(hass)
    entry = await setup({"Spa": {"source_entity": "sensor.spa"}}, price)

    cost = await rows(hass, "spa", "cost")
    # Every hour since the sensor began, up to the last complete one.
    assert min(cost) == start
    assert max(cost) == THIS_HOUR - H
    assert len(cost) == 60 * 24 + 12
    day = 6 * OFF + 18 * PEAK
    assert cost[THIS_HOUR - H]["sum"] == pytest.approx(60 * day + 6 * OFF + 6 * PEAK)
    assert float(sensor(hass, "spa", "cost_yesterday").state) == pytest.approx(day)
    today = sensor(hass, "spa", "cost_today")
    assert float(today.state) == pytest.approx(6 * OFF + 6 * PEAK)
    assert today.attributes["off_peak_cost"] == pytest.approx(0.6)
    assert float(sensor(hass, "spa", "cost_this_month").state) == pytest.approx(9 * day + 3.0)
    total = sensor(hass, "spa", "total_cost")
    assert float(total.state) == pytest.approx(60 * day + 3.0)
    assert total.attributes["since"] == start.isoformat()

    freezer.move_to(NOW + H)
    await entry.runtime_data.async_refresh()
    await settle(hass)
    later = await rows(hass, "spa", "cost")
    assert len(later) == len(cost) + 1
    assert later[THIS_HOUR]["sum"] == pytest.approx(cost[THIS_HOUR - H]["sum"] + PEAK)
    # Only the new hour was asked for.
    assert calls[-1]["start"] == THIS_HOUR.isoformat()


async def test_other_price_sensor_starts_where_its_history_does(hass, setup):
    start = THIS_HOUR - timedelta(days=5)
    await seed(hass, "sensor.fridge", start, THIS_HOUR, lambda h: 500, "W")
    await seed(hass, PRICE, start + 48 * H, THIS_HOUR, price_at, "GBP/kWh")
    await setup({"Fridge": {"source_entity": "sensor.fridge"}})
    cost = await rows(hass, "fridge", "cost")
    assert min(cost) == start + 48 * H
    assert all(r["state"] == pytest.approx(0.5 * price_at(h)) for h, r in cost.items())
    # A power sensor gives a live cost too.
    hass.states.async_set("sensor.fridge", "500", {"unit_of_measurement": "W"})
    hass.states.async_set(PRICE, "0.4", {"unit_of_measurement": "GBP/kWh"})
    await hass.async_block_till_done()
    assert float(sensor(hass, "fridge", "current_cost").state) == pytest.approx(0.2)


async def test_leaves_out_loads_and_rebuilds_or_clears_on_change(hass, setup):
    start = THIS_HOUR - timedelta(days=2)
    await seed(hass, "sensor.board", start, THIS_HOUR, lambda h: 3.0)
    await seed(hass, "sensor.spa", start, THIS_HOUR, lambda h: 1.0)
    await seed(hass, PRICE, start, THIS_HOUR, price_at, "GBP/kWh")
    entry = await setup({"House": {"source_entity": "sensor.board", "exclude_entities": ["sensor.spa"]}})
    assert {r["state"] for r in (await rows(hass, "house", "energy")).values()} == {2.0}
    assert sensor(hass, "house", "current_cost") is None

    hass.config_entries.async_update_subentry(
        entry, entry.subentries["house"], data={"source_entity": "sensor.board"}
    )
    await settle(hass)
    energy = await rows(hass, "house", "energy")
    assert {r["state"] for r in energy.values()} == {3.0}
    assert energy[THIS_HOUR - H]["sum"] == pytest.approx(3.0 * 48)

    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data=MappingProxyType({"source_entity": "sensor.spa"}),
            subentry_type="device", title="Spa", unique_id=None, subentry_id="spa",
        ),
    )
    await settle(hass)
    assert len(await rows(hass, "spa", "cost")) == 48

    hass.config_entries.async_remove_subentry(entry, "house")
    await settle(hass)
    assert await rows(hass, "house", "cost") == {}
    assert len(await rows(hass, "spa", "cost")) == 48

    await hass.config_entries.async_remove(entry.entry_id)
    await settle(hass)
    assert await rows(hass, "spa", "cost") == {}


async def test_waits_for_prices_instead_of_guessing(hass, setup):
    await seed(hass, "sensor.spa", THIS_HOUR - 24 * H, THIS_HOUR, lambda h: 1.0)
    price, _, state = edf(hass, failing=True)
    entry = await setup({"Spa": {"source_entity": "sensor.spa"}}, price)
    assert await rows(hass, "spa", "cost") == {}
    assert sensor(hass, "spa", "cost_today").state == "unavailable"
    assert entry.runtime_data.update_interval == timedelta(minutes=2)
    state["failing"] = False
    await entry.runtime_data.async_refresh()
    await settle(hass)
    assert len(await rows(hass, "spa", "cost")) == 24
    assert entry.runtime_data.update_interval is None


async def test_flows(hass, setup):
    async def start_flow():
        return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})

    hass.states.async_set("sensor.temp", "20", {"unit_of_measurement": "°C"})
    hass.states.async_set(PRICE, "0.4", {"unit_of_measurement": "GBP/kWh"})
    flow = await start_flow()
    for entity_id, error in (("sensor.temp", "not_a_price"), (PRICE, "no_statistics")):
        flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {"price_entity": entity_id})
        assert flow["errors"] == {"price_entity": error}
    await seed(hass, PRICE, THIS_HOUR - 24 * H, THIS_HOUR, price_at, "GBP/kWh")
    await seed(hass, "sensor.spa", THIS_HOUR - 24 * H, THIS_HOUR, lambda h: 1.0)
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {"price_entity": PRICE})
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    entry = flow["result"]
    assert entry.data == {"price_entity": PRICE, "scale": 1.0, "currency": "GBP"}
    await settle(hass)

    sub = await hass.config_entries.subentries.async_init((entry.entry_id, "device"), context={"source": "user"})
    sub = await hass.config_entries.subentries.async_configure(
        sub["flow_id"], {"name": "Spa", "source_entity": "sensor.nothing", "sessions": {}}
    )
    assert sub["errors"] == {"source_entity": "no_statistics"}
    sub = await hass.config_entries.subentries.async_configure(
        sub["flow_id"], {"name": "Spa", "source_entity": "sensor.spa", "sessions": {}}
    )
    assert sub["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    device_id = next(iter(entry.subentries))
    assert len(await rows(hass, device_id.lower(), "cost")) == 24

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"price_entity": PRICE})
    assert result["reason"] == "reconfigure_successful"
    await settle(hass)


def test_price_units():
    assert parse_unit("GBP/kWh", "EUR") == (1.0, "GBP")
    assert parse_unit("p/kWh", "EUR") == (0.01, "GBP")
    assert parse_unit("€/MWh", "GBP") == (0.001, "EUR")
    assert parse_unit("kWh", "GBP") is None
    assert parse_unit("°C", "GBP") is None
