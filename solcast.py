"""
Solcast rooftop PV API client.

Routes by date:
  - Past dates  → /estimated_actuals  (satellite-derived historical, ~7 days)
  - Today/future → /forecasts          (forward-looking model)

Both endpoints return the same shape; the only difference is the JSON key.
Rate limit: 10 calls/day on the free hobbyist tier (shared across both endpoints).
The db idempotency check means we only call once per date per endpoint.

Returns 48 slots indexed 0-47 (local midnight → 23:30).
pv_kwh is energy generated in that 30-min slot (kW * 0.5h).
"""

import json
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
BASE = "https://api.solcast.com.au"


def _slot_start(slot: int) -> str:
    return f"{(slot * 30) // 60:02d}:{(slot * 30) % 60:02d}"


def _fetch(api_key: str, url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "AEMS/2.0",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _periods_to_slots(periods: list[dict], target_date: date) -> list[dict]:
    """Convert a Solcast period list to 48 indexed slots for target_date."""
    slot_map: dict[int, float] = {}
    for entry in periods:
        period_end_str = entry.get("period_end", "")
        pv_kw = entry.get("pv_estimate", 0.0)
        utc_end = datetime.fromisoformat(period_end_str.replace("Z", "+00:00"))
        # period_end is the END of the 30-min window; slot starts 30 min earlier
        local_start = utc_end.astimezone(TZ) - timedelta(minutes=30)
        if local_start.date() != target_date:
            continue
        slot = (local_start.hour * 60 + local_start.minute) // 30
        slot_map[slot] = round(pv_kw * 0.5, 4)  # kW × 0.5 h = kWh

    if len(slot_map) < 48:
        print(f"  Warning: only {len(slot_map)}/48 Solcast slots found for {target_date}")

    return [
        {"slot": i, "slot_start": _slot_start(i), "pv_kwh": slot_map.get(i, 0.0)}
        for i in range(48)
    ]


def get_pv_data(api_key: str, resource_id: str, target_date: str) -> list[dict]:
    """
    Fetch 48 half-hourly PV estimates for target_date (YYYY-MM-DD, local time).

    Uses estimated_actuals for past dates, forecasts for today/future.
    Returns list of 48 dicts: {slot, slot_start, pv_kwh}
    """
    d = date.fromisoformat(target_date)
    today = datetime.now(TZ).date()

    if d < today:
        url = f"{BASE}/rooftop_sites/{resource_id}/estimated_actuals?format=json&hours=168"
        data = _fetch(api_key, url)
        periods = data.get("estimated_actuals", [])
        if not periods:
            raise RuntimeError(
                f"Solcast estimated_actuals empty for {target_date} "
                f"(may be older than 7 days or API limit reached)"
            )
    else:
        url = f"{BASE}/rooftop_sites/{resource_id}/forecasts?format=json&hours=48"
        data = _fetch(api_key, url)
        periods = data.get("forecasts", [])
        if not periods:
            raise RuntimeError("Solcast forecasts returned empty response")

    return _periods_to_slots(periods, d)
