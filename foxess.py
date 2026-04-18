"""
FoxESS OpenAPI client.

Three functions used by AEMS v2:
  get_live_soc()      — current battery SOC from real-time telemetry
  get_soc_history()   — 48 half-hourly SOC readings for a past date
  push_schedule()     — write Mode Scheduler V3 periods to the inverter

Auth: MD5-signature scheme (token + timestamp, documented in FoxESS OpenAPI docs).

Note on get_soc_history(): FoxESS logs at ~5-min intervals internally.
We aggregate to 30-min slots by finding the reading closest to each slot midpoint.
The exact response shape of /op/v1/device/history/query may need adjustment
once tested against the live API — the parsing is written to handle the two
most common FoxESS response structures.
"""

import hashlib
import json
import re as _re
import time
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

BASE = "https://www.foxesscloud.com"
TZ = ZoneInfo("Europe/London")
UTC = ZoneInfo("UTC")

# FoxESS v3 scheduler uses string mode names, not integers.
_WORK_MODE_STR = {
    "SelfUse":        "SelfUse",
    "Feedin":         "Feedin",
    "Backup":         "Backup",
    "ForceCharge":    "ForceCharge",
    "ForceDischarge": "ForceDischarge",
}


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

def _sign(path: str, token: str) -> dict:
    ts = str(int(time.time() * 1000))
    # Literal backslash-r-backslash-n separators, NOT actual CR+LF
    sig = hashlib.md5(f"{path}\\r\\n{token}\\r\\n{ts}".encode()).hexdigest()
    return {
        "token": token,
        "timestamp": ts,
        "signature": sig,
        "Content-Type": "application/json",
        "lang": "en",
        "Timezone": "Europe/London",
        "User-Agent": "AEMS/2.0",
    }


def _post(path: str, token: str, body: dict):
    url = f"{BASE}{path}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=_sign(path, token), method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode())
    errno = payload.get("errno", -1)
    if errno != 0:
        raise RuntimeError(
            f"FoxESS API error {path}: errno={errno} msg={payload.get('msg', '?')}"
        )
    return payload.get("result", {})


# ---------------------------------------------------------------------------
# Live SOC
# ---------------------------------------------------------------------------

def get_live_soc(api_key: str, device_sn: str) -> float:
    """Return current battery SOC (%) from real-time telemetry."""
    result = _post(
        "/op/v0/device/real/query",
        api_key,
        {"sns": [device_sn], "variables": ["SoC"]},
    )
    devices = result if isinstance(result, list) else [result]
    if not devices:
        raise RuntimeError("get_live_soc: empty device list from FoxESS")
    for d in devices[0].get("datas") or devices[0].get("data") or []:
        if d.get("variable") == "SoC":
            return float(d.get("value", 50.0))
    raise RuntimeError("SoC variable not found in FoxESS real/query response")


# ---------------------------------------------------------------------------
# Historical SOC
# ---------------------------------------------------------------------------

def _parse_ts(t_raw) -> datetime | None:
    """Parse a FoxESS timestamp (int ms, or string like '2026-04-16 00:04:24 BST+0100')."""
    try:
        if isinstance(t_raw, (int, float)):
            return datetime.fromtimestamp(t_raw / 1000, tz=UTC).astimezone(TZ)
        t_str = _re.sub(r'\s+[A-Z]{2,5}([+-])', r'\1', str(t_raw))
        if "+" not in t_str and t_str[-1] != "Z":
            return datetime.fromisoformat(t_str).replace(tzinfo=TZ)
        return datetime.fromisoformat(t_str.replace("Z", "+00:00")).astimezone(TZ)
    except (ValueError, TypeError):
        return None


def _fetch_raw_variables(
    api_key: str, device_sn: str, target_date: str, variables: list[str]
) -> dict[str, list[tuple[datetime, float]]]:
    """
    Fetch raw 5-min-resolution time series from FoxESS for one or more variables.

    Returns {variable_name: [(datetime, value), ...]} sorted by time.
    When the v0 API omits a 'variable'/'key' field in each block (only observed when
    a single variable is requested), blocks are matched by position against the
    request order.
    """
    d = date.fromisoformat(target_date)
    local_start = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=TZ)
    local_end   = local_start + timedelta(days=1) - timedelta(seconds=1)
    begin_ms = int(local_start.astimezone(UTC).timestamp() * 1000)
    end_ms   = int(local_end.astimezone(UTC).timestamp() * 1000)

    result  = _post("/op/v0/device/history/query", api_key,
                    {"sn": device_sn, "variables": variables, "begin": begin_ms, "end": end_ms})
    entries = result if isinstance(result, list) else [result]

    buckets: dict[str, list[tuple[datetime, float]]] = {v: [] for v in variables}

    for entry in entries:
        datas = entry.get("datas") or entry.get("data") or []
        if not isinstance(datas, list):
            datas = [datas]
        for block_idx, block in enumerate(datas):
            if not isinstance(block, dict):
                continue
            # Identify which variable this block belongs to
            var_name = block.get("variable") or block.get("key") or block.get("name")
            if var_name not in buckets:
                # Fall back to positional match (single-variable or unnamed multi-var response)
                var_name = variables[block_idx] if block_idx < len(variables) else None
            if var_name is None or var_name not in buckets:
                continue
            for pt in (block.get("data") or block.get("values") or []):
                if not isinstance(pt, dict):
                    continue
                dt  = _parse_ts(pt.get("time") or pt.get("timestamp"))
                val = pt.get("value")
                if dt is not None and val is not None:
                    buckets[var_name].append((dt, float(val)))

    for v in buckets:
        buckets[v].sort(key=lambda x: x[0])
    return buckets


def get_soc_history(api_key: str, device_sn: str, target_date: str) -> list[dict]:
    """
    Fetch 48 half-hourly SOC readings for target_date (YYYY-MM-DD, local time).
    Returns list of 48 dicts: {slot, slot_start, soc_pct}
    """
    d = date.fromisoformat(target_date)
    local_start = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=TZ)
    buckets = _fetch_raw_variables(api_key, device_sn, target_date, ["SoC"])
    raw = buckets["SoC"]

    if not raw:
        raise RuntimeError(
            f"FoxESS returned no SOC history for {target_date}. "
            "Check device_sn and that the date is within the API's retention window."
        )

    def _ss(i: int) -> str:
        return f"{(i * 30) // 60:02d}:{(i * 30) % 60:02d}"

    slots = []
    for i in range(48):
        midpoint = local_start + timedelta(minutes=i * 30 + 15)
        _, val = min(raw, key=lambda p: abs((p[0] - midpoint).total_seconds()))
        slots.append({"slot": i, "slot_start": _ss(i), "soc_pct": round(val, 1)})
    return slots


# ---------------------------------------------------------------------------
# Actuals (multi-variable, for forecast vs observed comparison)
# ---------------------------------------------------------------------------

def get_actuals(api_key: str, device_sn: str, target_date: str) -> list[dict]:
    """
    Fetch 48-slot observed actuals for target_date.

    Variables: SoC (%), generationPower (kW→kWh), feedinPower (kW→kWh), loadsPower (kW→kWh).

    SOC aggregation: reading closest to slot midpoint (same as get_soc_history).
    Power aggregation: average of all readings in the 30-min window × 0.5 → kWh.

    Returns list of 48 dicts: {slot, slot_start, soc_pct, pv_kwh, export_kwh, load_kwh}
    Any slot with no readings gets None for that metric.
    """
    _POWER_VARS = ["pvPower", "feedinPower", "loadsPower"]
    variables   = ["SoC"] + _POWER_VARS

    d = date.fromisoformat(target_date)
    local_start = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=TZ)

    buckets = _fetch_raw_variables(api_key, device_sn, target_date, variables)

    def _ss(i: int) -> str:
        return f"{(i * 30) // 60:02d}:{(i * 30) % 60:02d}"

    def _closest(readings, midpoint):
        if not readings:
            return None
        _, val = min(readings, key=lambda p: abs((p[0] - midpoint).total_seconds()))
        return round(val, 1)

    def _avg_kwh(readings, slot_start_dt, slot_end_dt):
        in_slot = [v for dt, v in readings if slot_start_dt <= dt < slot_end_dt]
        if not in_slot:
            return None
        return round(sum(in_slot) / len(in_slot) * 0.5, 3)  # avg kW × 0.5 h = kWh

    slots = []
    for i in range(48):
        midpoint      = local_start + timedelta(minutes=i * 30 + 15)
        slot_start_dt = local_start + timedelta(minutes=i * 30)
        slot_end_dt   = local_start + timedelta(minutes=i * 30 + 30)
        slots.append({
            "slot":       i,
            "slot_start": _ss(i),
            "soc_pct":    _closest(buckets["SoC"], midpoint),
            "pv_kwh":     _avg_kwh(buckets["pvPower"],         slot_start_dt, slot_end_dt),
            "export_kwh": _avg_kwh(buckets["feedinPower"],     slot_start_dt, slot_end_dt),
            "load_kwh":   _avg_kwh(buckets["loadsPower"],      slot_start_dt, slot_end_dt),
        })
    return slots


# ---------------------------------------------------------------------------
# Push schedule
# ---------------------------------------------------------------------------

def push_schedule(api_key: str, device_sn: str, periods: list[dict]) -> bool:
    """
    Write a Mode Scheduler V3 to the inverter.

    periods: list of dicts with keys start, end, mode, min_soc, max_soc.
    The v3 API uses string workMode names (not integers), accepts up to 96
    groups, and requires a top-level "enable": 1 to activate the scheduler.
    """
    groups = []
    for p in periods:
        sh, sm = map(int, p["start"].split(":"))
        eh, em = map(int, p["end"].split(":"))
        # fdSoc meaning differs by mode:
        #   ForceCharge:    charging cut-off SOC  = stop charging at this %   → max_soc (100%)
        #   ForceDischarge: discharging cut-off SOC = stop discharging at this % → min_soc (10%)
        fd_soc = p.get("min_soc", 10) if p.get("mode") == "ForceDischarge" else p.get("max_soc", 100)
        groups.append({
            "enable": 1,
            "startHour": sh, "startMinute": sm,
            "endHour": eh, "endMinute": em,
            "workMode": _WORK_MODE_STR.get(p["mode"], "SelfUse"),
            "minSocOnGrid": p.get("min_soc", 10),
            "fdSoc": fd_soc,
            "fdPwr": 0,
        })

    _post("/op/v3/device/scheduler/enable", api_key,
          {"deviceSN": device_sn, "enable": 1, "groups": groups})
    return True
