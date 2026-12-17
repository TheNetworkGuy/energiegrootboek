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

## Installation
Add this repository as a custom repository in the Home Assistant Marketplace (category: integration),
install, restart, then *Settings → Devices & services → Add integration → Energiegrootboek*.

Manual: copy `custom_components/energiegrootboek` into your `config/custom_components/`.

## Roadmap
1. ✅ Sampler and append-only ledger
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
