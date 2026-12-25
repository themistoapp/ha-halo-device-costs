# Device Costs for Home Assistant

Works out what each device costs to run, such as an EV charger, hot tub or fridge, from its
own energy or power sensor and your electricity price. It works backwards too: when you add a
device, its cost is calculated for as long as Home Assistant has history for it.

Home Assistant's Energy dashboard shows kWh for individual devices but not their cost.

These are estimates from your own sensors. They won't match your supplier's figures exactly.

## Set up

1. In HACS, open the ⋮ menu → **Custom repositories** and add
   `https://github.com/themistoapp/ha-halo-device-costs` as an
   **Integration**. Install **Device Costs** and restart Home Assistant.
2. **Settings → Devices & services → Add integration → Device Costs**, and choose your price
   sensor.
3. On the integration's page choose **Add device** for each device.

| Field | Use |
|---|---|
| Energy or power sensor | The device's energy sensor (kWh) if it has one, as its history is exact. A power sensor (W) works from its hourly average. |
| Power sensor for current cost | Optional, for a live cost per hour when the main sensor measures energy. |
| Leave out | Optional. Sensors for loads this one also measures. For a CT clamp on the house board that also feeds the hot tub, leave out the hot tub so it isn't counted twice. |

## How far back it goes

A device's costs start at the later of:

- **When its sensor began.** Home Assistant keeps hourly long-term statistics indefinitely
  for sensors with a state class, which most energy and power sensors have.
- **When the price is known from:**
  - **EDF Energy (Kraken) 0.3.0 or later:** choose the meter's *Current rate*. Past rates are
    looked up from EDF for the tariff you were on at the time, back to the start of your
    supply, even if the integration was only installed recently.
  - **Any other price sensor:** its own long-term statistics. It needs a state class, and is
    averaged over each hour, so prices that change on the half hour are approximate.

Earlier hours are left out rather than counted as free. The *Total* sensor's `since`
attribute shows where a device starts. If the price sensor is unavailable for a while, the
last known price is used.

## What you get

Each device has **Today**, **Yesterday**, **This month** and **Total** cost sensors, with kWh
and the off-peak share as attributes, and **Now** (cost per hour) if there is a power sensor.
They update a few minutes after each hour, except *Now*, which is live. *Now* isn't created
for a device that leaves others out.

The hourly history is in long-term statistics: `<name> cost`, `<name> energy`, and peak and
off-peak versions of both. Peak and off-peak need the EDF integration; with other price
sensors everything counts as peak. To chart it, add a **Statistics graph** card, pick the
`cost` statistics, and set the period to *Day*, the type to *Change* and the chart to *Bar*.

Standing charges aren't included.

## EV charging sessions

For a charger whose sensor measures only the charger, open **EV charging sessions** when adding
or editing the device and turn on **Track charging sessions**. It needs a power sensor (W or
kW). Each charge is then found, costed at the price at the time and kept.

| Setting | Default | Use |
|---|---|---|
| Charging above | 1 kW | Power that counts as charging |
| Starts after | 2 min | How long it must charge to count as a session |
| Ends after | 15 min | How long charging must stop. Shorter pauses stay in one session |

Changing these affects sessions from then on, not past ones.

You also get **Charging**, **Session** (the cost so far, then the last one), **Business this
month** and **Personal this month** sensors.

### The card

It comes with the integration. Add **EV charging** from the card picker, or:

```yaml
type: custom:ev-charging-card
entity: binary_sensor.ev_cost_charging
size: large # or small
name: EV # optional
```

The title bar says whether it is charging, and at what power. Tap Business or Personal to mark a session, and again to clear it. Tap the bottom row for each
month's sessions and totals. A session belongs to the month it started in.

### Past sessions

Sessions are found in history too when you turn tracking on: exactly for as long as Home
Assistant keeps detailed readings (10 days unless you changed `purge_keep_days`), and before
that from hourly averages. Those older ones are marked "About", as their times are approximate
and two charges close together may be joined.

### Where they are kept

- `.storage/device_costs.sessions` holds every session for good, with its kWh for each 5
  minutes. It isn't part of the recorder, so clearing old history doesn't affect it, and it is
  in Home Assistant's backups. Removing the device or the integration leaves it there: a device
  added later with the same sensor gets its sessions back.
- `<config>/device_costs/<name>_<year>-<month>.csv` is a spreadsheet of each month, rewritten
  when it changes. The card's download button gives you the same file.

If the sensor is unavailable, or Home Assistant is off, for up to an hour mid-charge, the gap is
filled in at the last power known. After a longer gap the session ends where the readings stopped.

## Changing things

Changing a device's name or sensors, or the price sensor, works its costs out again from
history. Removing a device removes its costs, but not its charging
sessions; its own sensor's history isn't touched.

## Development

```sh
python -m venv .venv && .venv/bin/pip install homeassistant pytest-homeassistant-custom-component
.venv/bin/pytest
```
