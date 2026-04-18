"""
Octopus Agile API client.

Fetches half-hourly electricity prices for a given date.
Returns 48 slots indexed 0-47 (local midnight → 23:30).

Auth: HTTP Basic, API key as username, empty password.
Rate limits: generous — no practical concern for daily use.

Tariff discovery: provide octopus_postcode in config and the tariff code is
resolved automatically:
  postcode → GSP region letter  (Octopus grid-supply-points API)
  account API                   → current product code
  combined                      → E-1R-{product}-{region}
"""

import base64
import json
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/London")
BASE = "https://api.octopus.energy"


def _slot_start(slot: int) -> str:
    return f"{(slot * 30) // 60:02d}:{(slot * 30) % 60:02d}"


def _product_from_tariff(tariff_code: str) -> str:
    """'E-1R-AGILE-FLEX-22-11-25-A' → 'AGILE-FLEX-22-11-25'"""
    parts = tariff_code.split("-")
    if len(parts) < 4:
        raise ValueError(f"Cannot derive product code from tariff '{tariff_code}'")
    return "-".join(parts[2:-1])


def _get(url: str, api_key: str) -> dict:
    creds = base64.b64encode(f"{api_key}:".encode()).decode()
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Basic {creds}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise RuntimeError(f"Octopus HTTP {e.code} for {url}\n  {body[:300]}") from e


# ---------------------------------------------------------------------------
# Tariff discovery
# ---------------------------------------------------------------------------

def _region_from_postcode(api_key: str, postcode: str) -> str:
    """
    Resolve a UK postcode to an Octopus grid region letter (e.g. 'H').
    Uses the Octopus industry/grid-supply-points API.
    """
    clean = postcode.replace(" ", "").upper()
    url = f"{BASE}/v1/industry/grid-supply-points/?postcode={clean}"
    data = _get(url, api_key)
    results = data.get("results", [])
    if not results:
        raise RuntimeError(
            f"No grid supply point found for postcode '{postcode}'. "
            "Check the postcode is correct."
        )
    group_id = results[0].get("group_id", "")   # e.g. "_H"
    region = group_id.lstrip("_")
    if not region:
        raise RuntimeError(f"Unexpected GSP group_id format: '{group_id}'")
    return region   # e.g. "H"


def _current_agile_product(api_key: str) -> str:
    """
    Find the currently active Agile product code from the Octopus products API.
    Returns e.g. 'AGILE-24-10-01'.
    """
    url = f"{BASE}/v1/products/?is_variable=true&brand=OCTOPUS_ENERGY&page_size=100"
    data = _get(url, api_key)
    products = data.get("results", [])
    active_agile = [
        p for p in products
        if "AGILE" in p.get("code", "").upper() and p.get("available_to") is None
    ]
    if not active_agile:
        raise RuntimeError(
            "No active Agile product found via Octopus products API. "
            "Set octopus_tariff_code in config.json as a fallback."
        )
    active_agile.sort(key=lambda p: p.get("available_from", ""), reverse=True)
    return active_agile[0]["code"]


def get_tariff_from_account(api_key: str) -> str:
    """Return the active Agile tariff code from the Octopus account (most accurate)."""
    data = _get(f"{BASE}/v1/accounts/", api_key)
    for prop in data.get("properties", []):
        for emp in prop.get("electricity_meter_points", []):
            for agreement in emp.get("agreements", []):
                tc = agreement.get("tariff_code", "")
                if "AGILE" in tc.upper() and agreement.get("valid_to") is None:
                    return tc
    raise RuntimeError(
        "No active Agile tariff found on this Octopus account. "
        "Check api key, or set octopus_tariff_code directly in config.json."
    )


def discover_tariff(api_key: str, postcode: str) -> str:
    """
    Auto-discover the current Agile tariff code for a UK postcode.

    1. Resolve postcode → grid region letter via GSP endpoint.
    2. Get product code: tries account API first (exact match), falls back to
       products API (most-recently-launched active Agile product).
    3. Construct and return 'E-1R-{product}-{region}'.
    """
    region = _region_from_postcode(api_key, postcode)

    # Account API gives us the exact product code in use
    try:
        account_tariff = get_tariff_from_account(api_key)
        product = _product_from_tariff(account_tariff)
    except Exception:
        # Fall back to products API
        product = _current_agile_product(api_key)

    return f"E-1R-{product}-{region}"


# ---------------------------------------------------------------------------
# Price fetch
# ---------------------------------------------------------------------------

def get_agile_prices(
    api_key: str,
    tariff_code: str,
    target_date: str,
) -> list[dict]:
    """
    Fetch 48 half-hourly Agile prices for target_date (YYYY-MM-DD, local time).

    Returns list of 48 dicts: {slot, slot_start, price_pence}
    Prices are inc. VAT in pence/kWh.
    """
    product_code = _product_from_tariff(tariff_code)
    d = date.fromisoformat(target_date)

    local_midnight = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=TZ)
    local_end = local_midnight + timedelta(days=1)
    utc = ZoneInfo("UTC")
    period_from = local_midnight.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    period_to   = local_end.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    url = (
        f"{BASE}/v1/products/{product_code}"
        f"/electricity-tariffs/{tariff_code}"
        f"/standard-unit-rates/"
        f"?period_from={period_from}&period_to={period_to}&page_size=100"
    )

    data = _get(url, api_key)
    results = data.get("results", [])

    if not results:
        raise RuntimeError(
            f"Octopus returned no Agile prices for {target_date}.\n"
            f"  URL: {url}\n"
            f"  Run 'python aems.py test' to verify your tariff code."
        )

    slot_map: dict[int, float] = {}
    for r in results:
        valid_from_str = r.get("valid_from", "")
        price = r.get("value_inc_vat", 0.0)
        try:
            utc_dt = datetime.fromisoformat(valid_from_str.replace("Z", "+00:00"))
            local_dt = utc_dt.astimezone(TZ)
        except (ValueError, TypeError):
            continue
        if local_dt.date() != d:
            continue
        slot = (local_dt.hour * 60 + local_dt.minute) // 30
        slot_map[slot] = price

    if len(slot_map) < 48:
        print(f"  Warning: only {len(slot_map)}/48 Agile slots mapped for {target_date} "
              f"(API returned {len(results)} results)")

    return [
        {"slot": i, "slot_start": _slot_start(i), "price_pence": round(slot_map.get(i, 0.0), 4)}
        for i in range(48)
    ]
