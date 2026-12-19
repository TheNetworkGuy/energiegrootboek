# Energiegrootboek

An energy **ledger** for Home Assistant. It records every meter each minute, together with the dynamic
price of every slot, in an append-only SQLite database. From that ledger it will allocate the real cost
of electricity to the things that use it (house, EV, home battery), including solar and batteries,
with rules you configure.

Built for households that need to split an energy bill fairly, for example when one person's EV charges
at home, or when a home battery stores solar and cheap grid power for later.

> **Status: phase 1 (measurement).** The integration samples and stores data. The cost allocation
> (phase 2), month close and checks against the invoice follow later. Data collected now is used
> by those later phases, so install early.

## What it records
| Channel | Source |
|---|---|
| `grid_import` / `grid_export` | two counters (kWh) or two power sensors (W) |
| `grid` | one net counter, or one signed power sensor (positive = import) |
| `solar` | production counter or power sensor |
| `consumer:<name>` | any load with its own meter, e.g. an EV charger |

Prices: the `prices` attribute (list of `{from, till, price}`) of the import and export price sensors,
captured every 15 minutes. Without such an attribute, the current state is stored per quarter hour.

### Universal input
Any meter can be an **energy counter** (kWh, Wh, MWh) or a **power sensor** (W, kW). The unit decides:

- **Counters**: resets, small backwards noise and implausible jumps are detected and flagged. Because
  counters are cumulative, energy used while Home Assistant was down is still recorded after a restart
  (flagged `gap`).
- **Power sensors** are integrated with the left Riemann sum on every state change and every minute.
  Signed sensors (battery, grid) are split into both directions, with an optional sign flip and dead band.
  Energy during an outage is unknown and **not guessed** (flagged `gap`).

### The ledger
`/config/energiegrootboek.db`. Tables `samples`, `prices` and `events` are append-only: SQLite triggers
block every UPDATE and DELETE. A price that changes after it was stored is not overwritten; the revision is
logged as an event. All later calculations can be redone from this file. **Include it in your backups.**

## Allocation
Until the full calculation core is ready, a simple preview runs on every sample, for today and for this
month, so you can validate the data on a dashboard:

- solar goes to the house first, the rest to the consumers (pro rata), the remainder was exported
- a consumer pays the import price of each slot for grid energy (negative prices count) and the export
  price for solar energy (never below 0)
- house cost = energy bill (import cost − export revenue) − consumer costs; fixed costs are not included
- the allocation runs per quarter hour (the price slot). Export not yet explained by solar is carried
  over for up to two hours, so a solar counter that counts in coarse steps (e.g. 0.1 kWh) still adds up.
  `imbalance` counts what could not be matched; over a day it should be close to zero.
- the solar meter can be an energy counter (kWh) or a power sensor (W). A counter gives the exact
  total; a power sensor gives finer timing. Best of both: a counter plus an optional **timing sensor**
  (power, W). Each counter step is then spread over the minutes since the previous step, following
  the power profile, so the total stays exactly the counter's.
- more solar installations (e.g. a second inverter) can be added under *Configure → Solar
  installations*, each with its own counter and optional timing sensor; they are added up. `without price` counts kWh for which no price slot was stored.

Sensors: `sensor.energiegrootboek_<metric>_today` / `_month` for import, export, solar, solar used
locally, house, house from solar, each consumer (total, from solar, from grid, cost), import cost, export
revenue, energy bill and house cost, plus the current import and export price.

Export price formula (options): `(price sensor + fee) × factor`. Example: a raw market price with a
supplier fee of −0.035 EUR/kWh and 21% VAT → fee `-0.035`, factor `1.21`.

A ready-made debug dashboard is in [`examples/debug-dashboard.yaml`](examples/debug-dashboard.yaml).

### Periods, cache and recalculation (v0.3)
Sensors exist for **today, this month and this year**, plus averages (EUR/kWh per flow and consumer,
solar share). Completed hours are cached in the ledger (`hour_totals`); only the last few hours are
recomputed on every sample. When you change a setting that affects the calculation (meters, prices,
export formula), the cache is dropped and everything is recomputed from the raw samples, so totals
always follow the current settings. The `_year` sensors feed Home Assistant's long-term statistics,
so a statistics graph with period *month* shows the cost per month.

### Export
Action `energiegrootboek.export` writes a CSV with totals per `hour`, `day` or `month` (local time) to
the `energiegrootboek_export` folder in your configuration directory. Rows whose hours are not settled
yet (the last ~3 hours) are marked `final = no`.

### Measurement problems
`binary_sensor.energiegrootboek_problem` turns on when no sample was written for 3 minutes, a meter is
unavailable, or a meter had a gap or implausible jump in the last 10 minutes. A problem that lasts 15
minutes also shows up under Settings → Repairs.

### Validation (v0.4, in development)
Optional: compare each day with what your supplier reports for yesterday. Under
*Configure → Validation*, choose the sensor with yesterday's grid import (kWh) and,
if available, yesterday's cost. If that cost excludes the energy tax while your import
price includes it, also choose a sensor (or number helper) with the tax per kWh.

- `sensor.energiegrootboek_validation`: `ok`, `measurement` (the energy differs: look at the
  meter), `price` (only the cost differs: look at the price or tax) or `no_reference`.
  A repair issue appears only when a day does not match.
- Margin per day: 1%, at least 0.10 kWh and EUR 0.10.
- Statistics `energiegrootboek:validation_kwh` and `energiegrootboek:validation_eur`, booked on
  the day itself. In a statistics graph card, `change` shows the difference per day and `sum`
  the running total; a line that keeps going one way points to a wrong setting.
- Old or empty figures just after midnight are ignored. Corrections by the supplier are kept as
  revisions; the last one counts. Days that were not measured completely are not judged.

## Backups (v0.3.1)
The ledger (`energiegrootboek.db`) is part of every Home Assistant backup that includes the configuration.
While a backup runs, the database file is kept unchanged and new samples go to the WAL, so the copy is
always consistent; sampling continues. Backups made with v0.3.0 or older can contain an unreadable ledger
if a checkpoint happened during the copy.

## Installation
Add this repository as a custom repository in the Home Assistant Marketplace (category: integration),
install, restart, then *Settings → Devices & services → Add integration → Energiegrootboek*.

Manual: copy `custom_components/energiegrootboek` into your `config/custom_components/`.

## Roadmap
1. ✅ Sampler and append-only ledger
1b. ✅ Allocation per quarter hour, solar timing, multiple solar installations, debug dashboard
1c. ✅ Hour cache, year sensors, averages, CSV export, problem sensor
2. Calculation core: per-slot flow solving (solar → house first by default, configurable priorities),
   consumers valued at import price, solar to a consumer valued at the export price (never below 0),
   negative prices honoured for grid charging
3. Home battery as inventory with weighted average cost (multiple batteries), loss booked to the owner
4. Month close, export, checks against the supplier's invoice, Repairs notifications

## Development
```bash
python -m venv .venv && . .venv/bin/activate
pip install pytest-homeassistant-custom-component
python -m pytest tests                     # pure core, fast, no Home Assistant needed
PYTHONPATH=. python -m pytest tests_ha     # config flow, setup and sampling in a test Home Assistant
```

Licence: MIT.
