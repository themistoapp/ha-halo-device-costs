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

## Changing things

Changing a device's name or sensors, or the price sensor, works its costs out again from
history. Removing a device removes its costs; its own sensor's history isn't touched.

## Development

```sh
python -m venv .venv && .venv/bin/pip install homeassistant pytest-homeassistant-custom-component
.venv/bin/pytest
```
