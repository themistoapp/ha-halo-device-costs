"""Finding, pricing and keeping charging sessions."""

import asyncio
import json
import select
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.device_costs.const import DOMAIN
from custom_components.device_costs.prices import Price, PriceHistory
from custom_components.device_costs.sessions import (
    Detector,
    hourly_sessions,
    price_use,
    record_use,
    to_record,
)

from .test_costs import NOW, OFF, PEAK, THIS_HOUR, H, edf, seed, settle, setup  # noqa: F401

M = 60
DAY_ONE = (THIS_HOUR - timedelta(days=149)).date()
CAR = "sensor.car_power"
TRACK = {"track": True, "min_power": 1.0, "start_after": 2, "end_after": 15}
EV = {"EV": {"source_entity": CAR, "sessions": TRACK}}


def run(readings, until, detector=None):
    d = detector or Detector(1.0, 2 * M, 15 * M)
    done = []
    for t, kw in readings:
        done += d.feed(t, kw)
    return d, done + d.advance(until)


def total(session):
    return pytest.approx(sum(session.use.values()))


def test_one_session_with_a_pause():
    d, done = run([(0, 0.0), (600, 7.2), (4200, 0.01), (4800, 7.2), (8400, 0.01)], 8400 + 14 * M)
    assert not done
    assert not d.charging
    done = d.advance(8400 + 15 * M)
    assert [(s.start, s.end) for s in done] == [(600, 8400)]
    # The pause's own trickle counts; what follows the end doesn't.
    assert total(done[0]) == 14.4 + 0.01 / 6
    assert d.current is None


def test_short_spikes_and_dips():
    d, done = run([(0, 0), (60, 7), (120, 0), (600, 7), (660, 0)], 9000)
    assert not done
    assert d.current is None
    d, _ = run([(0, 7), (1000, 0)], 1030)
    assert d.charging  # a half-minute dip
    d.advance(1070)
    assert not d.charging


@pytest.mark.parametrize(
    ("gap", "after", "ends", "kwh"),
    [
        (30 * M, 6.0, [], 6.0 * 1.5),  # filled in at the last power known
        (30 * M, 0.0, [3600], 6.0),  # stopped at some point: nothing guessed
        (90 * M, 6.0, [3600], 6.0),  # too long to fill in
    ],
)
def test_missing_readings(gap, after, ends, kwh):
    d, done = run([(0, 6.0), (3600, None), (3600 + gap, after)], 3600 + gap)
    assert [s.end for s in done] == ends
    assert total(done[0] if done else d.current) == kwh


def test_survives_being_saved():
    first, _ = run([(0, 7.2), (3600, 0)], 3700)
    second = Detector(1.0, 2 * M, 15 * M)
    second.restore(json.loads(json.dumps(first.dump())))
    done = second.feed(3600 + 16 * M, 0)
    assert [(s.start, s.end) for s in done] == [(0, 3600)]
    assert total(done[0]) == 7.2


def test_price_splits_at_the_rate_change():
    midnight = datetime(2026, 12, 10, tzinfo=UTC)
    prices = PriceHistory([Price(midnight - 6 * H, 0.25, False), Price(midnight, 0.09, True)])
    start = midnight.timestamp()
    d, _ = run([(start - 80 * M, 7.2)], start + 135 * M)
    record = to_record(d.current)
    cost = price_use(record_use(record), prices)
    assert (cost["peak_cost"], cost["off_peak_cost"], cost["cost"]) == (2.4, 1.46, 3.86)
    assert (cost["peak_kwh"], cost["off_peak_kwh"]) == (9.6, 16.2)
    assert price_use({int(start - 9 * 3600): 1.0}, prices) is None


def test_hourly_estimate():
    t = datetime(2026, 1, 1, 22, tzinfo=UTC)
    kwh = [0.0, 3.6, 7.2, 7.2, 1.8, 0.0, 0.0, 0.15, 0.0]
    (s,) = hourly_sessions([(t + i * H, v) for i, v in enumerate(kwh)], 1.0)
    assert s.start == (t + 1.5 * H).timestamp()
    assert s.end == (t + 4.25 * H).timestamp()
    assert total(s) == 19.8
    assert s.approx


# In Home Assistant


@pytest.fixture(autouse=True)
def folder(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    return tmp_path / DOMAIN


def tracker(entry):
    return entry.runtime_data.trackers["ev"]


async def at(hass, freezer, moment, watts=None):
    freezer.move_to(moment)
    if watts is not None:
        value = watts if isinstance(watts, str) else str(watts)
        hass.states.async_set(CAR, value, {"unit_of_measurement": "W", "device_class": "power"})
    async_fire_time_changed(hass, moment)
    await hass.async_block_till_done(wait_background_tasks=True)


def entity(hass, domain, key):
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"ev_{key}")


async def connect(hass, hass_ws_client, user, credential):
    """A fresh login, as moving the clock ends earlier ones."""
    refresh = await hass.auth.async_create_refresh_token(user, "https://example.com/app", credential=credential)
    return await hass_ws_client(hass, hass.auth.async_create_access_token(refresh))


async def test_live_session_marks_restart_and_csv(
    hass, freezer, setup, folder, hass_ws_client, hass_client_no_auth, hass_admin_user, hass_admin_credential  # noqa: F811
):
    assert await async_setup_component(hass, "auth", {})
    assert await async_setup_component(hass, DOMAIN, {})
    price, _, _ = edf(hass)
    await seed(hass, CAR, THIS_HOUR - 3 * H, THIS_HOUR, lambda h: 0, "W")
    await at(hass, freezer, NOW, 0)
    entry = await setup(EV, price)
    begin = NOW + timedelta(minutes=5)
    await at(hass, freezer, begin, 7200)
    await at(hass, freezer, begin + timedelta(minutes=1))
    charging = entity(hass, "binary_sensor", "charging")
    assert hass.states.get(charging).state == "off"
    await at(hass, freezer, begin + timedelta(minutes=2))
    assert hass.states.get(charging).state == "on"
    await at(hass, freezer, begin + H)
    session = hass.states.get(entity(hass, "sensor", "session_cost"))
    assert float(session.state) == pytest.approx(7.2 * PEAK)

    ws = await connect(hass, hass_ws_client, hass_admin_user, hass_admin_credential)
    await ws.send_json_auto_id({"type": "device_costs/sessions/subscribe", "entity_id": charging})
    assert (await ws.receive_json())["success"]
    seen = (await ws.receive_json())["event"]
    assert seen["charging"]
    assert seen["cost_per_hour"] == pytest.approx(7.2 * PEAK)
    assert seen["this_month"]["unmarked"] == {"cost": 2.88, "kwh": 7.2, "count": 1}
    live = seen["session"]
    assert live["live"]
    await ws.send_json_auto_id(
        {"type": "device_costs/sessions/mark", "entity_id": charging, "session_id": live["id"], "mark": "business"}
    )
    assert (await ws.receive_json())["event"]["session"]["mark"] == "business"
    assert (await ws.receive_json())["success"]

    # Home Assistant off for ten minutes, mid-charge.
    await hass.config_entries.async_unload(entry.entry_id)
    await at(hass, freezer, begin + H + timedelta(minutes=10))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert tracker(entry).charging
    await at(hass, freezer, begin + 2 * H, 5)
    await at(hass, freezer, begin + 2 * H + timedelta(minutes=5))
    assert hass.states.get(charging).state == "off"
    await at(hass, freezer, begin + 2 * H + timedelta(minutes=16))
    (record,) = tracker(entry).sessions
    assert record["start"] == begin.timestamp()
    assert record["end"] == (begin + 2 * H).timestamp()
    assert (record["mark"], record["cost"], record["final"]) == ("business", round(14.4 * PEAK, 2), True)
    assert record["kwh"] == pytest.approx(14.4)
    assert float(hass.states.get(entity(hass, "sensor", "business_this_month")).state) == record["cost"]

    file = folder / "ev_2026-12.csv"
    assert ",Business,14.4,0.0,14.4,0.0,5.76,5.76,No" in file.read_text()
    http = await hass_client_no_auth()
    path = f"/api/device_costs/sessions/{charging}/2026-12"
    assert (await http.get(path)).status == 401
    ws = await connect(hass, hass_ws_client, hass_admin_user, hass_admin_credential)
    await ws.send_json_auto_id({"type": "auth/sign_path", "path": path})
    reply = await ws.receive_json()
    response = await http.get(reply["result"]["path"])
    assert response.status == 200
    assert (await response.text()).splitlines() == file.read_text().splitlines()
    await ws.send_json_auto_id({"type": "device_costs/sessions/subscribe", "entity_id": "binary_sensor.other"})
    reply = await ws.receive_json()
    assert reply["error"]["code"] == "not_found"


async def test_past_sessions_and_never_lost(hass, freezer, setup):  # noqa: F811
    price, _, _ = edf(hass)
    first = THIS_HOUR.replace(hour=0) - timedelta(days=40)

    def watts(h):
        # 00:00 to 02:30 every fifth night.
        return {0: 7000, 1: 7000, 2: 3500}.get(h.hour, 0) if (h - first).days % 5 == 0 else 0

    await seed(hass, CAR, first, THIS_HOUR, watts, "W")
    # Detailed readings for the last 30 hours only, with a charge from 20:10 to 21:40 yesterday.
    evening = THIS_HOUR.replace(hour=20, minute=10) - timedelta(days=1)
    for moment, value in (
        (THIS_HOUR - 30 * H, 0), (evening, 7000), (evening + 0.5 * H, 6800), (evening + H, 7000), (evening + 1.5 * H, 3)
    ):
        freezer.move_to(moment)
        hass.states.async_set(CAR, str(value), {"unit_of_measurement": "W"})
        await async_wait_recording_done(hass)
    freezer.move_to(NOW)
    get_instance(hass).states_manager._oldest_ts = (THIS_HOUR - 30 * H).timestamp()
    entry = await setup(EV, price)
    sessions = tracker(entry).sessions
    rough, exact = sessions[:-1], sessions[-1]
    assert len(rough) == 8
    assert all(s["approx"] and s["final"] and s["cost"] == round(17.5 * OFF, 2) for s in rough)
    assert rough[0]["end"] - rough[0]["start"] == 2.5 * 3600
    assert not exact["approx"]
    assert (exact["start"], exact["end"]) == (evening.timestamp(), (evening + 1.5 * H).timestamp())
    assert exact["kwh"] == pytest.approx(10.4)

    assert await tracker(entry).async_mark(rough[0]["id"], "personal")
    old = tracker(entry).month("2026-10")
    assert old["personal"]["count"] == 1

    # Reloading finds nothing twice, whatever happens to the recorder.
    before = json.dumps(sessions)
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert json.dumps(tracker(entry).sessions) == before

    # Removing the integration keeps them, for a device added again with the same sensor.
    await hass.config_entries.async_remove(entry.entry_id)
    await settle(hass)
    again = await setup({"Car": EV["EV"]}, price)
    assert json.dumps(again.runtime_data.trackers["car"].sessions) == before


async def test_prices_later_and_turning_off(hass, freezer, setup, folder):  # noqa: F811
    price, _, state = edf(hass, failing=True)
    await seed(hass, CAR, THIS_HOUR - 10 * H, THIS_HOUR, lambda h: 7000 if h.hour in (4, 5) else 0, "W")
    get_instance(hass).states_manager._oldest_ts = NOW.timestamp()
    entry = await setup(EV, price)
    (record,) = tracker(entry).sessions
    assert record["cost"] is None
    assert not record["final"]
    state["failing"] = False
    await at(hass, freezer, NOW + timedelta(minutes=3))
    assert record["cost"] == round(14 * OFF, 2)
    assert Path(folder / "ev_2026-12.csv").exists()

    hass.config_entries.async_update_subentry(entry, entry.subentries["ev"], data={"source_entity": CAR})
    await settle(hass)
    assert entity(hass, "binary_sensor", "charging") is None
    assert entity(hass, "sensor", "cost_today")


@pytest.mark.parametrize("problem", ["slow", "broken"])
async def test_shown_before_prices(hass, freezer, setup, problem):  # noqa: F811
    price, _, _ = edf(hass)
    answer = asyncio.Event()

    async def get_rates(call):
        if problem == "broken":
            raise KeyError("rates")
        await answer.wait()
        return {"rates": [{"start": call.data["start"], "price": OFF, "off_peak": True}]}

    hass.services.async_register("edf_kraken", "get_rates", get_rates, supports_response=SupportsResponse.ONLY)
    # Two charges five months apart, so they're priced separately.
    await seed(
        hass, CAR, THIS_HOUR - 150 * 24 * H, THIS_HOUR,
        lambda h: 7000 if h.hour in (4, 5) and h.date() in (THIS_HOUR.date(), DAY_ONE) else 0, "W",
    )
    get_instance(hass).states_manager._oldest_ts = NOW.timestamp()
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=price, data={"price_entity": price, "scale": 1.0, "currency": "GBP"},
        subentries_data=[
            ConfigSubentryData(data=EV["EV"], subentry_type="device", title="EV", unique_id=None, subentry_id="ev")
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    told = []
    tracker(entry).async_listen(lambda: told.append(tracker(entry).overview()))
    for _ in range(500):
        await asyncio.sleep(0)
        if told:
            break
        await hass.async_add_executor_job(select.select, [], [], [], 0.01)
    assert told[0]["ready"]
    assert told[0]["session"]["kwh"] == 14.0
    assert told[0]["session"]["cost"] is None
    assert told[0]["this_month"]["pricing"]
    answer.set()
    await settle(hass)
    costs = [s["cost"] for s in tracker(entry).sessions]
    assert costs == ([None, None] if problem == "broken" else [1.4, 1.4])


async def test_other_price_sensor_settles_after_the_hour(hass, freezer, setup):  # noqa: F811
    await seed(hass, "sensor.price", THIS_HOUR - 24 * H, THIS_HOUR, lambda h: 0.2, "GBP/kWh")
    await seed(hass, CAR, THIS_HOUR - 2 * H, THIS_HOUR, lambda h: 0, "W")
    hass.states.async_set("sensor.price", "0.3", {"unit_of_measurement": "GBP/kWh"})
    await at(hass, freezer, NOW, 0)
    entry = await setup(EV)
    await at(hass, freezer, NOW + timedelta(minutes=5), 6000)
    await at(hass, freezer, NOW + timedelta(minutes=25), 0)
    await at(hass, freezer, NOW + timedelta(minutes=41))
    (record,) = tracker(entry).sessions
    assert (record["cost"], record["peak_kwh"], record["final"]) == (0.6, 2.0, False)
    await seed(hass, "sensor.price", THIS_HOUR, THIS_HOUR + H, lambda h: 0.25, "GBP/kWh")
    await at(hass, freezer, THIS_HOUR + H + timedelta(minutes=7))
    assert (record["cost"], record["final"]) == (0.5, True)


async def test_flow_checks_the_sensor(hass, setup):  # noqa: F811
    await seed(hass, "sensor.price", THIS_HOUR - 24 * H, THIS_HOUR, lambda h: 0.2, "GBP/kWh")
    await seed(hass, CAR, THIS_HOUR - 2 * H, THIS_HOUR, lambda h: 0, "W")
    await seed(hass, "sensor.car_energy", THIS_HOUR - 2 * H, THIS_HOUR, lambda h: 0)
    entry = await setup({})
    flow = await hass.config_entries.subentries.async_init((entry.entry_id, "device"), context={"source": "user"})

    async def submit(**data):
        return await hass.config_entries.subentries.async_configure(flow["flow_id"], {"name": "EV", **data})

    result = await submit(source_entity="sensor.car_energy", sessions=TRACK)
    assert result["errors"] == {"base": "sessions_need_power"}
    result = await submit(source_entity=CAR, exclude_entities=["sensor.car_energy"], sessions=TRACK)
    assert result["errors"] == {"base": "sessions_leave_out"}
    result = await submit(source_entity="sensor.car_energy", power_entity=CAR, sessions=TRACK)
    assert result["type"] == "create_entry"
    await settle(hass)
    assert len(entry.runtime_data.trackers) == 1
    assert dt_util.utcnow() == NOW
