# AEMS v2 — Agile Energy Management System

Automated battery and immersion heater scheduler for a FoxESS inverter on the Octopus Agile tariff. Fetches half-hourly prices, solar forecasts, and battery state; builds an optimised charge/discharge schedule using linear programming; and pushes it to the inverter.

## How it works — the AEMS loop

Every hour, a single cron job runs `./aems run`. Here is what happens end-to-end:

**1. Data fetch (today)**
- Octopus Agile prices for today are fetched and cached. If they are already in the database they are skipped (prices don't change intraday).
- Solcast PV forecast is refreshed if the last fetch was more than 3 hours ago. On the first fetch of the day all 48 slots are stored. On intraday refreshes only future slots are updated — past slots keep the forecast that existed when the inverter was being controlled, so historical schedule decisions remain explainable.
- FoxESS live battery SOC is fetched and stored for the current half-hour slot.
- FoxESS actuals (observed load, PV, export) are fetched for past dates to build the load profile. Today's actuals are fetched during the schedule build (see below).

**2. Schedule optimisation**
- A linear programming solver (scipy) builds a 48-slot schedule for today, minimising grid import cost while respecting battery capacity, charge rate, inverter AC limit, and the pre-peak protection window.
- The starting battery SOC is the most recent live reading from FoxESS.
- The load forecast is a weighted average of recent actual days (exponential recency decay, anomaly exclusion). Once 3 or more days of actuals exist this replaces the flat daily average.
- The full 48-slot schedule (work mode, projected SOC, forecast load/PV/export per slot) is saved to SQLite.

**3. Push to inverter**
- Non-SelfUse periods are consolidated into FoxESS Mode Scheduler V3 time ranges and pushed to the inverter via the FoxESS OpenAPI.
- The immersion heater switch is turned ON or OFF based on the current slot price and each switch's configured price threshold.

**4. Tomorrow's schedule (after 16:30)**
- After 16:30 each hour, AEMS also attempts to fetch tomorrow's Agile prices (published by Octopus around 17:00). If prices are available it builds and pushes tomorrow's schedule immediately. If not yet published it logs the attempt and retries automatically on the next hourly run, continuing until midnight.

**5. Cleanup**
- Data older than 7 days is deleted from all tables on each run, keeping the database size stable.

**What the database stores**

| Table | What it contains | How long kept |
|---|---|---|
| `agile_prices` | Half-hourly Agile prices per date | 7 days |
| `solcast_data` | PV forecasts per slot, past slots frozen at original forecast | 7 days |
| `fox_battery` | Battery SOC readings (live snapshots accumulate intraday) | 7 days |
| `fox_actuals` | Observed load, PV, export per slot — drives load profile | 7 days |
| `schedules` | Full 48-slot optimised schedule per date | 7 days |
| `api_events` | API call log (ok/error) for status page | last 500 rows |

**What changes and what doesn't when the schedule is rebuilt**

When `./aems run` executes, the entire 48-slot schedule is rewritten from scratch using the latest SOC and Solcast data. This means projected-SOC values for past slots will reflect the current optimizer's view rather than what was projected at the time — this is cosmetic. The `Obs` columns in the web UI always show the real FoxESS actuals, which are the ground truth. Work modes already executed by the inverter are unaffected; the inverter ignores periods whose time has passed.

## Hardware

- FoxESS H1-6.0-E-G2 inverter with battery
- Octopus Agile electricity tariff
- Solcast rooftop solar forecast (free tier, 10 API calls/day)
- Tuya smart plug controlling immersion heater (optional)
- Raspberry Pi (recommended for cron automation)

---

## Setup

### 1. Install dependencies

```bash
python3 -m venv venv
venv/bin/pip install scipy tinytuya
```

### 2. Configure

```bash
cp config.json.example config.json
```

Edit `config.json` with your credentials:

| Key | Description |
|---|---|
| `fox_api_key` | FoxESS OpenAPI key — foxesscloud.com → Account → API Management |
| `fox_device_sn` | Inverter serial number |
| `solcast_api_key` | Solcast API key — solcast.com |
| `solcast_resource_id` | Solcast rooftop resource ID |
| `octopus_api_key` | Octopus Energy API key — octopus.energy/dashboard |
| `octopus_postcode` | Your postcode (used to determine grid region) |
| `octopus_tariff_code` | Optional — pin your exact tariff (e.g. `E-1R-AGILE-24-10-01-H`) to skip auto-discovery |
| `battery.capacity_kwh` | Usable battery capacity |
| `battery.min_soc_pct` | Minimum SOC to leave in battery (10 recommended) |
| `battery.charge_rate_kw` | Maximum charge/discharge rate |
| `economics.export_rate_pence` | Your SEG / export rate |
| `economics.inverter_max_ac_kw` | Inverter AC output limit (6.0 for H1-6.0) |
| `peak_window_start` / `peak_window_end` | Peak price window to protect (default 16:00–19:00) |
| `pre_peak_protect_hours` | Hours before peak where battery will not export to grid (default 4) |
| `daily_load_kwh` | Estimated daily household consumption |

### 3. Make the wrapper executable

```bash
chmod +x aems
```

### 4. Test connectivity

```bash
./aems test
```

### 5. Seed historical data

```bash
./aems fetch --backfill
```

This fetches the last 7 days of Agile prices, Solcast forecasts, and FoxESS actuals. After 3 or more days of actuals, the scheduler uses a real half-hourly load profile instead of a flat daily average.

---

## Commands

All commands use the `./aems` wrapper which runs `venv/bin/python3` automatically. Never use bare `python3 aems.py` — it won't find scipy and will fall back to the heuristic scheduler.

### `./aems fetch`

Fetches data from external APIs and stores it in the local SQLite database. Does not build a schedule or push anything to the inverter.

```bash
# Fetch one specific date
./aems fetch --date 2026-04-18

# Fetch last 7 days + today (good for initial setup or catching up)
./aems fetch --backfill

# Re-fetch even if data is already stored
./aems fetch --date 2026-04-18 --force
```

Data fetched per date:
- **Agile prices** — 48 half-hourly slot prices inc. VAT
- **Solcast PV forecast** — 48 half-hourly solar generation estimates (uses 1 of your 10 daily calls)
- **FoxESS live SOC** — current battery state of charge (today only)
- **FoxESS SOC history** — 48 half-hourly readings (past dates only)
- **FoxESS actuals** — observed load, PV, export per slot (past dates, used to build load profile)

Tomorrow's Agile prices are published by Octopus at around 17:00 each day.

### `./aems schedule`

Builds an optimised schedule from data already in SQLite. No API calls are made (except to refresh FoxESS actuals for display). The schedule is saved back to SQLite.

```bash
# Build and display schedule for a date
./aems schedule --date 2026-04-18

# Build schedule and push to FoxESS inverter + control immersion switch
./aems schedule --date 2026-04-18 --push
```

The optimizer uses linear programming (scipy) to minimise grid import cost across all 48 slots while respecting:
- Battery capacity, charge rate, and inverter AC limit
- Pre-peak protection window (battery will not export to grid in the N hours before peak)
- No grid pass-through arbitrage (export must come from PV or stored battery)

Outputs a 48-slot table with forecast vs observed load, PV, export, and SOC, plus up to 8 FoxESS time-range periods.

### `./aems run`

Full automation in one command: fetch today's data, build the schedule, and push it to the inverter. This is the command to use in cron.

```bash
# Fetch + schedule + push
./aems run

# Fetch + schedule but do not push (dry run — safe to test)
./aems run --dry-run
```

### `./aems show`

Displays all raw data stored for a date — Agile prices, Solcast PV, FoxESS SOC, and the saved schedule — in a single table. Useful for debugging.

```bash
./aems show --date 2026-04-18
```

### `./aems dates`

Lists which dates have data in SQLite and how many days are stored per data type.

```bash
./aems dates
```

### `./aems test`

Verifies connectivity to each API. Does not write to SQLite or burn Solcast API calls.

```bash
./aems test
```

---

## Web UI

A simple dark-theme web interface for monitoring schedules on the Raspberry Pi. Shows today's and tomorrow's schedule, historical dates, FoxESS periods, and observed vs forecast comparisons. Auto-refreshes every 5 minutes.

```bash
venv/bin/python3 web.py
# or specify port/host:
venv/bin/python3 web.py --port 8080 --host 0.0.0.0
```

Open `http://<pi-ip>:8080/` in a browser.

To run the web UI as a background service see the systemd section below.

---

## Suggested cron schedule

```
# One job does everything: fetch, optimise, push, immersion control, tomorrow's prices
0 * * * *  cd /home/pi/aems-v2 && ./aems run >> /home/pi/aems-v2/aems.log 2>&1
```

Install with `crontab -e`. The `deploy` script installs this automatically.

After 16:30 each hourly run also attempts to fetch and schedule tomorrow. If Octopus haven't published prices yet it retries silently each hour until they appear (usually by 17:30) — no separate cron job is needed.

---

## systemd service for web UI (optional)

Create `/etc/systemd/system/aems-web.service`:

```ini
[Unit]
Description=AEMS web UI
After=network.target

[Service]
ExecStart=/home/pi/aems-v2/venv/bin/python3 /home/pi/aems-v2/web.py --port 8080
WorkingDirectory=/home/pi/aems-v2
Restart=on-failure
User=pi

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now aems-web
```

---

## Tuya immersion switch setup

The immersion switch uses the Tuya cloud API — the same approach as Home Assistant. No local key or IP address is needed.

1. Log in to [iot.tuya.com](https://iot.tuya.com) and open your project.
2. On the project **Overview** page, copy your **Access ID** (`api_key`) and **Access Secret** (`api_secret`).
3. Find your device ID — it's shown in the Tuya or Smart Life app under the device's settings, or in iot.tuya.com under **Devices**.
4. Add these to `config.json` under the `tuya` block. Region is `eu` for UK/Europe.

```json
"tuya": {
    "device_id":  "YOUR_DEVICE_ID",
    "api_key":    "YOUR_ACCESS_ID",
    "api_secret": "YOUR_ACCESS_SECRET",
    "region":     "eu"
}
```

The immersion switch is turned ON automatically when the current slot price is ≤ 0p (negative or free electricity).

---

## Database

Data is stored in `aems.db` (SQLite). The file is created automatically on first run.

| Table | Contents |
|---|---|
| `agile_prices` | Half-hourly Agile slot prices per date |
| `solcast_data` | Half-hourly PV forecasts per date |
| `fox_soc` | Battery SOC readings per date |
| `fox_actuals` | Observed load, PV, export per slot per date |
| `schedules` | Saved schedule slots per date |

The load profile used by the optimizer is built from `fox_actuals` once 3 or more days of data are available.

---

## Future features

### Day-of-week load matching
The load profile currently uses exponential recency decay across all days equally. A significant improvement would be to weight same-day-of-week data more heavily — averaging past Mondays for a Monday forecast, past Tuesdays for Tuesday, etc. Weekday vs weekend profiles can differ substantially (e.g. home all day on weekends). Requires at least 4 weeks of actuals to have enough samples per day-of-week. Implementation sketch:

- In `get_load_profile`, accept a `target_weekday: int` (0=Monday) parameter.
- Assign a day-of-week boost multiplier (e.g. ×3) to days that match `target_weekday`, on top of the existing recency decay weight.
- Fall back gracefully if there are fewer than 2 matching days.

### Staggered immersion switch activation
When multiple Tuya switches are turned ON simultaneously (e.g. two 3 kW immersions both hitting a cheap slot at the same time), inrush current from cold heating elements can spike well above steady-state draw. On a single-phase 100 A supply with a 6 kW inverter also active, the total steady-state draw is safe (~12 kW of 23 kW available), but simultaneous starts can cause nuisance trips.

When a second immersion switch is added, activation should be staggered by 5–10 seconds. Implementation sketch:

- In `ImmersionSwitchBank.set_for_slot`, sort switches by priority order (e.g. `main` before `guest`).
- After turning ON each switch, `time.sleep(8)` before activating the next.
- Only stagger ON commands — simultaneous OFF is fine (no inrush on de-energising).
- Log each activation with its stagger offset so the event log shows the sequence.

---

## Files

| File | Purpose |
|---|---|
| `aems` | Shell wrapper — always use this instead of `python3 aems.py` |
| `aems.py` | CLI entry point |
| `scheduler.py` | LP optimizer (scipy) with heuristic fallback |
| `agile.py` | Octopus Agile API client |
| `foxess.py` | FoxESS OpenAPI client |
| `solcast.py` | Solcast forecast API client |
| `tuya_switch.py` | Tuya local control for immersion switch |
| `db.py` | SQLite read/write helpers |
| `web.py` | Web UI server |
| `config.json` | Your credentials and settings (gitignored) |
| `config.json.example` | Template — copy to `config.json` to start |
