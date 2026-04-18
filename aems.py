#!/usr/bin/env python3
"""
AEMS v2 — standalone energy management scheduler.

Usage:
    python aems.py fetch --date 2026-04-17      # fetch APIs for one date
    python aems.py fetch --backfill              # fetch last 7 days + today
    python aems.py fetch --date 2026-04-17 --force   # re-fetch even if stored
    python aems.py schedule --date 2026-04-17   # build schedule from SQLite
    python aems.py show --date 2026-04-17       # display all data for a date
    python aems.py dates                         # show which dates are in SQLite
"""

import argparse
import json
import logging
import logging.handlers
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import agile
import db
import foxess
import scheduler
import solcast
import tuya_switch

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

LOG_PATH = Path(__file__).parent / "aems.log"

TZ = ZoneInfo("Europe/London")
CONFIG_PATH = Path(__file__).parent / "config.json"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        print(f"Error: config.json not found.")
        print("Copy config.json.example → config.json and fill in your API keys.")
        sys.exit(1)
    with open(CONFIG_PATH) as f:
        return json.load(f)


def _holiday_profile(cfg: dict, target_date: str) -> list[float] | None:
    """Return a flat 48-slot load profile if target_date falls within a holiday window.

    Config example:
      "holidays": [{"start": "2026-07-01", "end": "2026-08-15", "load_kwh_per_slot": 0.175}]
    """
    for h in cfg.get("holidays", []):
        if h.get("start", "") <= target_date <= h.get("end", ""):
            kwh = float(h.get("load_kwh_per_slot", 0.175))
            return [kwh] * 48
    return None


def resolve_tariff(cfg: dict) -> str:
    """
    Return the Octopus Agile tariff code.

    Priority:
      1. octopus_tariff_code in config (explicit override)
      2. Discovered from octopus_postcode via GSP + account/products API
    """
    tc = cfg.get("octopus_tariff_code", "").strip()
    if tc:
        return tc
    postcode = cfg.get("octopus_postcode", "").strip()
    if not postcode:
        print("Error: config.json must have 'octopus_tariff_code' or 'octopus_postcode'.")
        sys.exit(1)
    print(f"  Resolving Agile tariff for postcode {postcode} ... ", end="", flush=True)
    tc = agile.discover_tariff(cfg["octopus_api_key"], postcode)
    print(tc)
    return tc


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------

def cmd_fetch(args, cfg: dict) -> None:
    tariff_code = resolve_tariff(cfg)

    if args.backfill:
        today = datetime.now(TZ).date()
        dates = [
            (today - timedelta(days=i)).isoformat()
            for i in range(7, -1, -1)   # 7 days ago → today
        ]
    else:
        dates = [args.date]

    for d in dates:
        print(f"\n── {d} ──────────────────────────────")
        _fetch_one(d, cfg, tariff_code, force=args.force)


def _fetch_one(target_date: str, cfg: dict, tariff_code: str, force: bool = False) -> None:
    today = datetime.now(TZ).date().isoformat()

    # ── Agile prices ─────────────────────────────────────────────────────────
    if not force and db.has_agile(target_date):
        print("  Agile:   already stored")
    else:
        print("  Agile:   fetching ... ", end="", flush=True)
        try:
            slots = agile.get_agile_prices(
                cfg["octopus_api_key"],
                tariff_code,
                target_date,
            )
            db.save_agile(target_date, slots)
            total = sum(s["price_pence"] for s in slots) / len(slots) if slots else 0
            detail = f"{len(slots)} slots, avg {total:.1f}p"
            print(f"ok  ({detail})")
            db.log_event("octopus", "agile_fetch", "ok", detail, target_date)
        except Exception as e:
            print(f"FAILED: {e}")
            db.log_event("octopus", "agile_fetch", "error", str(e), target_date)

    # ── Solcast PV ───────────────────────────────────────────────────────────
    # Past/future dates: fetch once and cache permanently.
    # Today: re-fetch every 3 hours (up to ~8x/day) so the forecast stays
    # current, but only overwrite future slots to preserve the forecast that
    # was visible when past decisions were made.
    is_today = (target_date == today)
    solcast_skip = not force and (
        db.solcast_needs_refresh(target_date) is False   # today, still fresh
        if is_today
        else db.has_solcast(target_date)                 # other dates: once only
    )
    if solcast_skip:
        print("  Solcast: already stored (fresh)")
    else:
        print("  Solcast: fetching ... ", end="", flush=True)
        try:
            slots = solcast.get_pv_data(
                cfg["solcast_api_key"],
                cfg["solcast_resource_id"],
                target_date,
            )
            if is_today and db.has_solcast(target_date):
                # Intraday refresh — preserve past slots, update future only
                now_slot = (datetime.now(TZ).hour * 60 + datetime.now(TZ).minute) // 30
                db.save_solcast_from_slot(target_date, slots, from_slot=now_slot)
                n_future = len([s for s in slots if s["slot"] >= now_slot])
                detail = f"{n_future} future slots updated from slot {now_slot}"
            else:
                db.save_solcast(target_date, slots)
                total_pv = sum(s["pv_kwh"] for s in slots)
                detail = f"{len(slots)} slots, {total_pv:.2f} kWh"
            print(f"ok  ({detail})")
            db.log_event("solcast", "pv_fetch", "ok", detail, target_date)
        except Exception as e:
            print(f"FAILED: {e}")
            db.log_event("solcast", "pv_fetch", "error", str(e), target_date)

    # ── FoxESS actuals (for load profile accumulation) ───────────────────────
    if target_date < today:
        if not force and db.has_fox_actuals(target_date):
            print("  Actuals: already stored")
        else:
            print("  Actuals: fetching ... ", end="", flush=True)
            try:
                actuals = foxess.get_actuals(
                    cfg["fox_api_key"], cfg["fox_device_sn"], target_date
                )
                db.save_fox_actuals(target_date, actuals)
                detail = f"{len(actuals)} slots"
                print(f"ok  ({detail})")
                db.log_event("foxess", "actuals_fetch", "ok", detail, target_date)
            except Exception as e:
                print(f"FAILED: {e}")
                db.log_event("foxess", "actuals_fetch", "error", str(e), target_date)

    # ── FoxESS battery SOC ───────────────────────────────────────────────────
    if target_date > today:
        pass  # no SOC history exists for future dates
    elif not force and db.has_fox(target_date):
        print("  FoxESS:  already stored")
    else:
        print("  FoxESS:  fetching ... ", end="", flush=True)
        try:
            if target_date == today:
                soc = foxess.get_live_soc(cfg["fox_api_key"], cfg["fox_device_sn"])
                now = datetime.now(TZ)
                slot_i = (now.hour * 60 + now.minute) // 30
                slot_start = f"{(slot_i * 30) // 60:02d}:{(slot_i * 30) % 60:02d}"
                db.save_fox(target_date, [{"slot": slot_i, "slot_start": slot_start, "soc_pct": soc}])
                detail = f"live SOC {soc}% at {slot_start}"
                print(f"ok  ({detail})")
                db.log_event("foxess", "soc_fetch", "ok", detail, target_date)
            else:
                slots = foxess.get_soc_history(
                    cfg["fox_api_key"],
                    cfg["fox_device_sn"],
                    target_date,
                )
                db.save_fox_replace(target_date, slots)
                detail = f"{len(slots)} slots"
                print(f"ok  ({detail})")
                db.log_event("foxess", "soc_fetch", "ok", detail, target_date)
        except Exception as e:
            print(f"FAILED: {e}")
            db.log_event("foxess", "soc_fetch", "error", str(e), target_date)


# ---------------------------------------------------------------------------
# schedule
# ---------------------------------------------------------------------------

def cmd_schedule(args, cfg: dict) -> None:
    target_date = args.date
    print(f"\n── Schedule for {target_date} ───────────────────────────")

    agile_slots   = db.get_agile(target_date)
    solcast_slots = db.get_solcast(target_date)
    fox_slots     = db.get_fox(target_date)

    if not agile_slots:
        print(f"  Error: no Agile data. Run:  python aems.py fetch --date {target_date}")
        sys.exit(1)

    today      = datetime.now(TZ).date()
    sched_date = date.fromisoformat(target_date)
    is_today   = (sched_date == today)
    now_slot   = (datetime.now(TZ).hour * 60 + datetime.now(TZ).minute) // 30 if is_today else 0

    # Starting SOC: use most recent FoxESS reading, or config default
    batt_cfg = cfg.get("battery", {})
    if fox_slots:
        start_soc = fox_slots[-1]["soc_pct"]
        print(f"  Starting SOC: {start_soc}% (from FoxESS slot {fox_slots[-1]['slot_start']})")
    else:
        start_soc = batt_cfg.get("default_start_soc_pct", 50.0)
        print(f"  Starting SOC: {start_soc}% (config default — no FoxESS data)")

    econ_cfg = cfg.get("economics", {})

    holiday = _holiday_profile(cfg, target_date)
    if holiday:
        load_profile = holiday
        print(f"  Load profile: HOLIDAY ({holiday[0]:.3f} kWh/slot = {sum(holiday):.1f} kWh/day)")
    else:
        load_profile, profile_stats = db.get_load_profile(min_days=3)
        n_total    = profile_stats["days_total"]
        n_used     = profile_stats["days_used"]
        n_excluded = profile_stats["days_excluded"]
        if load_profile:
            peak_i = load_profile.index(max(load_profile))
            excl_str = f", {n_excluded} excluded as anomalous" if n_excluded else ""
            print(f"  Load profile: {n_used}/{n_total} days used{excl_str}  "
                  f"(weighted daily total {sum(load_profile):.1f} kWh, "
                  f"peak slot {max(load_profile):.3f} kWh @ "
                  f"{peak_i * 30 // 60:02d}:{peak_i * 30 % 60:02d})")
        else:
            print(f"  Load profile: flat {cfg.get('daily_load_kwh', 22.0) / 48:.3f} kWh/slot "
                  f"(have {n_total}/3 days of actuals needed for real profile)")

    # For today's live schedule, only optimise future slots so projected SOC
    # reflects actual current state rather than a full-day replay from midnight.
    agile_lp   = agile_slots[now_slot:] if is_today else agile_slots
    profile_lp = load_profile[now_slot:] if (is_today and load_profile) else load_profile

    result = scheduler.build_schedule(
        agile_slots=agile_lp,
        solcast_slots=solcast_slots,
        battery={
            "soc":               start_soc,
            "capacity_kwh":      batt_cfg.get("capacity_kwh", 8.554),
            "min_soc_pct":       batt_cfg.get("min_soc_pct", 10.0),
            "max_charge_rate_kw": batt_cfg.get("charge_rate_kw", 5.0),
        },
        economics={
            "batt_wear_p_per_kwh":  econ_cfg.get("battery_wear_pence_per_kwh", 5.0),
            "roundtrip_efficiency": econ_cfg.get("efficiency", 0.9),
            "export_rate_p":        econ_cfg.get("export_rate_pence", 12.0),
            "inverter_max_ac_kw":   econ_cfg.get("inverter_max_ac_kw", 6.0),
        },
        peak_window=(
            cfg.get("peak_window_start", "16:00"),
            cfg.get("peak_window_end",   "19:00"),
        ),
        daily_load_kwh=cfg.get("daily_load_kwh", 22.0),
        load_profile=profile_lp,
        pre_peak_protect_hours=float(cfg.get("pre_peak_protect_hours", 4.0)),
    )

    db.save_schedule(target_date, result.slots)

    # ── Daily summary ────────────────────────────────────────────────────────
    s = result.summary
    print(f"  Grid charge:  {s.get('charge_kwh', 0):.1f} kWh")
    print(f"  Solar:        {s.get('solar_kwh', 0):.1f} kWh")
    print(f"  PV cover:     {s.get('pv_cover_pct', 0)}%")
    print(f"  Break-even:   {s.get('break_even_p', 0):.1f}p/kWh")
    print(f"  Avg peak:     {s.get('avg_peak_price_p', 0):.1f}p/kWh")
    for k in ("soc_midnight", "soc_0600", "soc_at_peak"):
        if k in s:
            print(f"  {k}: {s[k]}%")

    # ── FoxESS periods ───────────────────────────────────────────────────────
    if result.periods:
        print(f"\n  FoxESS periods ({len(result.periods)}/8 max):")
        for p in result.periods:
            print(f"    {p['start']}–{p['end']}  {p['mode']:<16}  avg {p.get('avg_price_p', '?')}p")
    else:
        print("\n  No non-SelfUse periods (all day SelfUse)")

    # ── Fetch observed actuals from FoxESS ───────────────────────────────────
    obs_by_slot: dict[int, dict] = {}

    if sched_date > today:
        obs_note = "(future date — no observed data)"
    else:
        # Past: cache forever. Today: always refresh (data still accumulating).
        if sched_date < today and db.has_fox_actuals(target_date):
            actuals = db.get_fox_actuals(target_date)
            obs_note = "(observed from SQLite cache)"
        else:
            print("  Fetching FoxESS actuals ... ", end="", flush=True)
            try:
                actuals = foxess.get_actuals(
                    cfg["fox_api_key"], cfg["fox_device_sn"], target_date
                )
                db.save_fox_actuals(target_date, actuals)
                obs_note = "(observed fetched from FoxESS)"
                print("ok")
                db.log_event("foxess", "actuals_fetch", "ok", f"{len(actuals)} slots", target_date)
            except Exception as e:
                actuals  = []
                obs_note = f"(fetch failed: {e})"
                print(f"FAILED: {e}")
                db.log_event("foxess", "actuals_fetch", "error", str(e), target_date)
        obs_by_slot = {s["slot"]: s for s in actuals}

    # ── 48-slot table ────────────────────────────────────────────────────────
    _C_GREEN  = "\033[32m"
    _C_YELLOW = "\033[33m"
    _C_RED    = "\033[31m"
    _C_RESET  = "\033[0m"

    def _price_str(p: float) -> str:
        s = f"{p:>7.2f}p"
        if p < 0:   return f"{_C_GREEN}{s}{_C_RESET}"
        if p > 25:  return f"{_C_RED}{s}{_C_RESET}"
        return s

    def _mode_str(m: str) -> str:
        if m == "ForceCharge":    return f"{_C_GREEN}{m:<13}{_C_RESET}"
        if m == "ForceDischarge": return f"{_C_YELLOW}{m:<13}{_C_RESET}"
        return f"{m:<13}"

    def _f(val, width=6, fmt=".3f") -> str:
        """Forecast value — blank when zero (reduces clutter for sparse columns like Export)."""
        if val == 0.0: return f"{'':>{width}}"
        return f"{val:{width}{fmt}}"

    def _o(val, width=6, fmt=".3f") -> str:
        """Observed value — dash when unavailable, blank when zero."""
        if val is None:  return f"{'—':>{width}}"
        if val == 0.0:   return f"{'':>{width}}"
        return f"{val:{width}{fmt}}"

    def _o_always(val, width=6, fmt=".3f") -> str:
        """Observed value — always show if present (for Load, PV, SOC where 0 is meaningful)."""
        if val is None: return f"{'—':>{width}}"
        return f"{val:{width}{fmt}}"

    # Two-row header: group names on row 1, Fcst/Obs labels on row 2
    # Column widths: Load 6, PV 6, Export 6, SOC 5 — each pair separated by 2 spaces
    _IMM_W = 10  # width for immersion column: fits "M:ON G:OFF"
    _PFX = f"{'':>2}  {'':5}  {'':>8}  {'':13}  {'':>{_IMM_W}}"
    h1 = (
        f"{_PFX}  "
        f"{'── Load ──':^14}  {'──── PV ────':^14}  {'─ Export ─':^14}  {'─ SOC% ─':^12}"
    )
    h2 = (
        f"{'#':>2}  {'Time':5}  {'Price':>8}  {'Mode':<13}  {'Imm':<{_IMM_W}}  "
        f"{'Fcst':>6}  {'Obs':>6}  {'Fcst':>6}  {'Obs':>6}  "
        f"{'Fcst':>6}  {'Obs':>6}  {'Fcst':>5}  {'Obs':>5}"
    )
    sep = "─" * len(h2)
    print(f"\n{h1}\n{h2}\n{sep}")

    result_by_slot = {s["slot"]: s for s in result.slots}
    agile_by_slot  = {s["slot"]: s for s in agile_slots}

    for i in range(48):
        t  = f"{(i*30)//60:02d}:{(i*30)%60:02d}"
        sl = result_by_slot.get(i)
        ag = agile_by_slot.get(i, {})

        if sl is not None:
            price  = sl["price_pence"]
            mode   = sl["work_mode"]
            imm    = tuya_switch.imm_display(price, cfg.get("tuya"))
            f_load = f"{sl.get('load_kwh', 0.0):>6.3f}"
            f_pv   = f"{sl['pv_kwh']:>6.3f}"
            f_exp  = _f(sl.get("export_kwh", 0.0))
            f_soc  = f"{sl['projected_soc']:>5.1f}"
        else:
            price  = ag.get("price_pence")
            mode   = ""
            imm    = ""
            f_load = f"{'—':>6}"
            f_pv   = f"{'—':>6}"
            f_exp  = f"{'—':>6}"
            f_soc  = f"{'—':>5}"

        is_future = sched_date > today or i > now_slot
        if is_future:
            o_pv = o_exp = o_soc = o_load = None
        else:
            obs    = obs_by_slot.get(i, {})
            o_pv   = obs.get("pv_kwh")
            o_exp  = obs.get("export_kwh")
            o_soc  = obs.get("soc_pct")
            o_load = obs.get("load_kwh")

        price_col = _price_str(price) if price is not None else f"{'':>8}"
        print(
            f"{i:>2}  {t:5}  {price_col}  {_mode_str(mode)}  {imm:<{_IMM_W}}  "
            f"{f_load}  {_o_always(o_load)}  "
            f"{f_pv}  {_o_always(o_pv)}  "
            f"{f_exp}  {_o(o_exp)}  "
            f"{f_soc}  {_o_always(o_soc, 5, '.1f')}"
        )
    print(f"  {obs_note}")

    print(f"\n  Schedule saved to SQLite.")
    db.log_event("scheduler", "build", "ok",
                 f"{len(result.periods)} periods, {len(result.slots)} slots", target_date)

    # ── Push to inverter / immersion switch ──────────────────────────────────
    if args.push:
        # FoxESS inverter schedule
        if result.periods:
            print(f"\n  Pushing {len(result.periods)} periods to FoxESS inverter ... ", end="", flush=True)
            try:
                foxess.push_schedule(
                    cfg["fox_api_key"], cfg["fox_device_sn"], result.periods
                )
                print("ok  ✓")
                db.log_event("foxess", "push_schedule", "ok",
                             f"{len(result.periods)} periods", target_date)
            except Exception as e:
                print(f"FAILED: {e}")
                db.log_event("foxess", "push_schedule", "error", str(e), target_date)
        else:
            print("\n  Nothing to push (all-SelfUse day)")
            db.log_event("foxess", "push_schedule", "ok", "all-SelfUse, nothing to push", target_date)

        # Tuya immersion switches: control based on per-switch price thresholds
        bank = tuya_switch.ImmersionSwitchBank.from_config(cfg.get("tuya"))
        if bank:
            now_slot_i = (datetime.now(TZ).hour * 60 + datetime.now(TZ).minute) // 30
            current_slots = [s for s in result.slots if s["slot"] == now_slot_i]
            if current_slots:
                current_price = current_slots[0]["price_pence"]
                state = bank.set_for_slot(current_price)
                print(f"  Immersion: {state} (slot {now_slot_i} price {current_price:.2f}p)")
                db.log_event("tuya", "set_switch", "ok" if "ERR" not in state else "error",
                             f"{state} at {current_price:.2f}p (slot {now_slot_i})", target_date)


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------

def _show_detail(i: int, sched_s: dict, capacity_kwh: float,
                  wear_p: float, export_rate_p: float, efficiency: float,
                  avg_peak_p: float, break_even_p: float) -> str:
    """Compute a human-readable economic explanation for a scheduled slot."""
    if i not in sched_s:
        return ""
    s     = sched_s[i]
    mode  = s.get("work_mode", "")
    pv    = s.get("pv_kwh")    or 0.0
    load  = s.get("load_kwh")  or 0.0
    exp   = s.get("export_kwh") or 0.0
    price = s.get("price_pence") or 0.0
    soc   = s.get("projected_soc") or 0.0

    prev_s   = sched_s.get(i - 1) if i > 0 else None
    prev_soc = (prev_s.get("projected_soc") or soc) if prev_s else soc
    delta    = soc - prev_soc                          # positive = charged, negative = discharged
    kwh      = abs(delta) * capacity_kwh / 100.0

    if mode == "ForceCharge":
        net_cost = price + wear_p
        spread   = avg_peak_p - net_cost
        grid_kwh = kwh / efficiency          # energy drawn from grid to achieve SOC gain
        grid_cost_p = grid_kwh * price
        return (
            f"CHARGE: import ~{grid_kwh:.2f}kWh from grid @ {price:.1f}p = {grid_cost_p:.1f}p cost  "
            f"| +{wear_p:.0f}p/kWh wear → net cost {net_cost:.1f}p/kWh  "
            f"| break-even {break_even_p:.1f}p | spread vs peak = +{spread:.1f}p  "
            f"| batt {prev_soc:.1f}%→{soc:.1f}% (+{kwh:.2f}kWh stored)"
        )

    if mode == "ForceDischarge":
        earn_p    = exp * export_rate_p
        wear_cost = exp * wear_p
        net_p     = earn_p - wear_cost
        net_pkwh  = export_rate_p - wear_p
        return (
            f"DISCHARGE: export {exp:.2f}kWh @ {export_rate_p:.0f}p = {earn_p:.1f}p revenue  "
            f"| −{wear_cost:.1f}p wear ({wear_p:.0f}p/kWh × {exp:.2f}kWh) → net +{net_p:.1f}p ({net_pkwh:.0f}p/kWh net)  "
            f"| batt {prev_soc:.1f}%→{soc:.1f}% (−{kwh:.2f}kWh)"
        )

    if mode == "SelfUse":
        parts = []
        surplus = pv - load
        if surplus > 0.02:
            parts.append(f"PV {pv:.2f}kWh > load {load:.2f}kWh (surplus {surplus:.2f}kWh)")
            if exp > 0.01:
                parts.append(f"export {exp:.2f}kWh @ {export_rate_p:.0f}p = {exp*export_rate_p:.1f}p revenue")
            if delta > 0.5:
                parts.append(f"batt charges +{delta:.1f}% (+{kwh:.2f}kWh)")
        elif delta < -0.5:
            avoided_import_p = kwh * price
            parts.append(
                f"batt {prev_soc:.1f}%→{soc:.1f}% (−{kwh:.2f}kWh) covers load {load:.2f}kWh"
            )
            parts.append(f"avoids grid import @ {price:.1f}p (saves ~{avoided_import_p:.1f}p)")
            if pv > 0.01:
                parts.append(f"PV also contributing {pv:.2f}kWh")
        elif pv > 0.01 and delta > -0.5:
            parts.append(f"PV {pv:.2f}kWh ≈ load {load:.2f}kWh, batt steady @ {soc:.1f}%")
        else:
            parts.append(f"grid covers load {load:.2f}kWh @ {price:.1f}p, batt idle @ {soc:.1f}%")
        return "  |  ".join(parts)

    return s.get("reason", "")


def cmd_show(args, cfg: dict) -> None:
    target_date = args.date
    agile_s   = {s["slot"]: s for s in db.get_agile(target_date)}
    solcast_s = {s["slot"]: s for s in db.get_solcast(target_date)}
    fox_s     = {s["slot"]: s for s in db.get_fox(target_date)}
    sched_s   = {s["slot"]: s for s in db.get_schedule(target_date)}
    actuals_s = {s["slot"]: s for s in db.get_fox_actuals(target_date)}

    if not any([agile_s, solcast_s, fox_s, sched_s, actuals_s]):
        print(f"No data for {target_date}. Run:  ./aems fetch --date {target_date}")
        return

    # ── Economics header ─────────────────────────────────────────────────────
    batt_cfg = cfg.get("battery", {})
    econ_cfg = cfg.get("economics", {})
    capacity_kwh  = float(batt_cfg.get("capacity_kwh", 10.0))
    wear_p        = float(econ_cfg.get("battery_wear_pence_per_kwh", 5.0))
    export_rate_p = float(econ_cfg.get("export_rate_pence", 12.0))
    efficiency    = float(econ_cfg.get("efficiency", 0.9))

    peak_s = cfg.get("peak_window_start", "16:00")
    peak_e = cfg.get("peak_window_end",   "19:00")
    def _m(hhmm): h, m = map(int, hhmm.split(":")); return h * 60 + m
    peak_prices = [agile_s[i]["price_pence"] for i in agile_s
                   if _m(peak_s) <= _m(agile_s[i]["slot_start"]) < _m(peak_e)]
    avg_peak_p   = sum(peak_prices) / len(peak_prices) if peak_prices else 0.0
    break_even_p = (avg_peak_p - wear_p) * efficiency

    n_fox    = len(fox_s)
    fox_note = f"LiveSOC: {n_fox} reading(s) (fox_battery)  |  Actuals: {len(actuals_s)} slots (fox_actuals)"

    print(f"\n  Date: {target_date}  |  {fox_note}")
    print(f"\n  ── LP Economics ──────────────────────────────────────────────────────────")
    print(f"  Battery wear:      {wear_p:.0f}p/kWh  (applied to every kWh charged or discharged)")
    print(f"  Export (SEG) rate: {export_rate_p:.0f}p/kWh  →  ForceDischarge net = {export_rate_p:.0f}p − {wear_p:.0f}p wear = {export_rate_p - wear_p:.0f}p/kWh")
    print(f"  Peak avg price:    {avg_peak_p:.1f}p/kWh  ({peak_s}–{peak_e})")
    print(f"  Break-even:        {break_even_p:.1f}p/kWh  (charge below this → profitable to store for peak)")
    print(f"  Interpretation:    ForceCharge if price < {break_even_p:.1f}p  |  ForceDischarge earns {export_rate_p - wear_p:.0f}p/kWh net")
    print(f"  ──────────────────────────────────────────────────────────────────────────")

    def _v(val, w=6, fmt=".3f"):
        return f"{val:{w}{fmt}}" if val is not None else f"{'—':>{w}}"

    def _vz(val, w=6, fmt=".3f"):
        if val is None: return f"{'—':>{w}}"
        if val == 0.0:  return f"{'':>{w}}"
        return f"{val:{w}{fmt}}"

    # Two-row header matching column groups
    grp = (
        f"{'':>2}  {'':5}  {'':>7}  "
        f"{'── Load kWh ──':^14}  "
        f"{'──── PV kWh ────':^14}  "
        f"{'─ Export kWh ─':^14}  "
        f"{'───── SOC% ─────':^18}  "
        f"{'':13}"
    )
    hdr = (
        f"{'#':>2}  {'Time':5}  {'Price':>7}  "
        f"{'Fcst':>6}  {'Obs':>6}  "
        f"{'Fcst':>6}  {'Obs':>6}  "
        f"{'Fcst':>6}  {'Obs':>6}  "
        f"{'FcstSOC':>7}  {'ObsSOC':>6}  {'LiveSOC':>6}  "
        f"{'Mode':<13}"
    )
    sep = "─" * len(hdr)
    print(f"\n{grp}\n{hdr}\n{sep}")

    for i in range(48):
        t     = f"{(i*30)//60:02d}:{(i*30)%60:02d}"
        ag    = agile_s.get(i, {})
        sch   = sched_s.get(i)
        obs   = actuals_s.get(i, {})
        live  = fox_s.get(i)

        price     = ag.get("price_pence")
        price_str = f"{price:>7.2f}" if price is not None else f"{'':>7}"

        f_load = sch.get("load_kwh")      if sch else None
        f_pv   = (sch.get("pv_kwh") if sch else None) or solcast_s.get(i, {}).get("pv_kwh")
        f_exp  = sch.get("export_kwh")    if sch else None
        f_soc  = sch.get("projected_soc") if sch else None
        mode   = sch.get("work_mode", "") if sch else ""

        o_load = obs.get("load_kwh")
        o_pv   = obs.get("pv_kwh")
        o_exp  = obs.get("export_kwh")
        o_soc  = obs.get("soc_pct")
        l_soc  = live["soc_pct"] if live else None

        mode_str = f"{mode:<13}"
        if mode == "ForceCharge":
            mode_str = f"\033[32m{mode:<13}\033[0m"
        elif mode == "ForceDischarge":
            mode_str = f"\033[33m{mode:<13}\033[0m"

        print(
            f"{i:>2}  {t:5}  {price_str}  "
            f"{_v(f_load)}  {_v(o_load)}  "
            f"{_v(f_pv)}  {_v(o_pv)}  "
            f"{_vz(f_exp)}  {_vz(o_exp)}  "
            f"{_v(f_soc,7,'.1f')}  {_v(o_soc,6,'.1f')}  {_v(l_soc,6,'.1f')}  "
            f"{mode_str}"
        )

        detail = _show_detail(i, sched_s, capacity_kwh, wear_p, export_rate_p,
                               efficiency, avg_peak_p, break_even_p)
        if detail:
            print(f"    └─ {detail}")


# ---------------------------------------------------------------------------
# test
# ---------------------------------------------------------------------------

def cmd_test(args, cfg: dict) -> None:
    """Verify connectivity to each API. Does not write to SQLite."""
    print("\nTesting API connections ...\n")

    # Octopus
    print("Octopus Energy:")
    try:
        postcode = cfg.get("octopus_postcode", "")
        if postcode:
            region = agile._region_from_postcode(cfg["octopus_api_key"], postcode)
            print(f"  Postcode {postcode} → region '{region}'")
        tariff = resolve_tariff(cfg)
        print(f"  Resolved tariff: {tariff}")
        yesterday = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
        slots = agile.get_agile_prices(cfg["octopus_api_key"], tariff, yesterday)
        prices = [s["price_pence"] for s in slots if s["price_pence"]]
        print(f"  Yesterday prices: {len(slots)} slots, "
              f"avg {sum(prices)/len(prices):.1f}p, "
              f"min {min(prices):.1f}p, max {max(prices):.1f}p  ✓")
    except Exception as e:
        print(f"  FAILED: {e}")

    # Solcast — check stored data only; do NOT make a live API call.
    # Solcast free tier allows only 10 calls/day. The test command must not burn them.
    print("\nSolcast:")
    dates = db.available_dates()
    solcast_dates = dates.get("solcast_data", [])
    if solcast_dates:
        print(f"  SQLite has Solcast data for {len(solcast_dates)} dates "
              f"({solcast_dates[0]} → {solcast_dates[-1]})  ✓")
        print(f"  (Live API not called — would burn 1 of your 10 daily calls)")
    else:
        print(f"  No Solcast data in SQLite yet.")
        print(f"  Run 'python aems.py fetch --backfill' to populate.")
        print(f"  Solcast key/resource_id can only be verified by a live fetch.")

    # FoxESS
    print("\nFoxESS:")
    fox_key = cfg.get("fox_api_key", "")
    fox_sn  = cfg.get("fox_device_sn", "")
    # Print key diagnostics without exposing the full key
    if fox_key:
        print(f"  API key:   length={len(fox_key)}, starts='{fox_key[:4]}...'")
    else:
        print("  API key:   MISSING in config.json")
    if fox_sn:
        print(f"  Device SN: {fox_sn}")
    else:
        print("  Device SN: MISSING in config.json")

    try:
        soc = foxess.get_live_soc(fox_key, fox_sn)
        print(f"  Live SOC:  {soc}%  ✓")
        # Only test history if live SOC passed
        try:
            yesterday = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
            slots = foxess.get_soc_history(fox_key, fox_sn, yesterday)
            socs = [s["soc_pct"] for s in slots]
            print(f"  SOC history ({yesterday}): {len(slots)} slots, "
                  f"range {min(socs):.0f}%–{max(socs):.0f}%  ✓")
        except Exception as e:
            print(f"  SOC history FAILED: {e}")
    except Exception as e:
        print(f"  Live SOC FAILED: {e}")
        if "40256" in str(e) or "signature" in str(e).lower():
            print()
            print("  errno=40256 = invalid signature. Almost always caused by a wrong API key.")
            print("  The FoxESS OpenAPI key is NOT your login password.")
            print("  To find it: foxesscloud.com → Account → API Management")
            print("  It should be a long alphanumeric string, often UUID-format.")


# ---------------------------------------------------------------------------
# dates
# ---------------------------------------------------------------------------

def cmd_dates(args, cfg: dict) -> None:
    all_dates = db.available_dates()
    print("\nDates stored in SQLite:\n")
    for table, dates in all_dates.items():
        count = len(dates)
        span  = f"{dates[0]} → {dates[-1]}" if dates else "none"
        print(f"  {table:<20} {count:>3} days   {span}")


# ---------------------------------------------------------------------------
# 96-slot joint optimisation (today + tomorrow)
# ---------------------------------------------------------------------------

def _run_96slot_schedule(today_s: str, tomorrow_s: str, cfg: dict, push: bool) -> None:
    """Build a 96-slot LP covering today and tomorrow together, save both, push today."""
    print(f"\n── Building 96-slot schedule (today + tomorrow) ──")

    agile_today      = db.get_agile(today_s)
    agile_tomorrow   = db.get_agile(tomorrow_s)
    solcast_today    = db.get_solcast(today_s)
    solcast_tomorrow = db.get_solcast(tomorrow_s)
    fox_slots        = db.get_fox(today_s)

    if not agile_today or not agile_tomorrow:
        print("  Missing Agile data — falling back to 48-slot")
        fake_args = argparse.Namespace(date=today_s, push=push)
        cmd_schedule(fake_args, cfg)
        return

    batt_cfg = cfg.get("battery", {})
    econ_cfg = cfg.get("economics", {})

    if fox_slots:
        start_soc = fox_slots[-1]["soc_pct"]
        print(f"  Starting SOC: {start_soc}% (from FoxESS {fox_slots[-1]['slot_start']})")
    else:
        start_soc = batt_cfg.get("default_start_soc_pct", 50.0)
        print(f"  Starting SOC: {start_soc}% (config default — no FoxESS data)")

    holiday = _holiday_profile(cfg, today_s)
    if holiday:
        load_profile = holiday
        print(f"  Load profile: HOLIDAY ({holiday[0]:.3f} kWh/slot = {sum(holiday):.1f} kWh/day)")
    else:
        load_profile, profile_stats = db.get_load_profile(min_days=3)
        n_total = profile_stats["days_total"]
        n_used  = profile_stats["days_used"]
        if load_profile:
            excl = profile_stats["days_excluded"]
            print(f"  Load profile: {n_used}/{n_total} days"
                  + (f", {excl} excluded" if excl else ""))
        else:
            print(f"  Load profile: flat ({n_total}/3 days of actuals)")

    # Re-index tomorrow's slots to 48-95 so LP treats them as unique positions
    agile_tomorrow_96   = [{**s, "slot": s["slot"] + 48} for s in agile_tomorrow]

    # Tomorrow's Solcast: use today's as proxy if not yet fetched
    if solcast_tomorrow:
        solcast_tomorrow_96 = [{**s, "slot": s["slot"] + 48} for s in solcast_tomorrow]
        print(f"  Tomorrow Solcast: {len(solcast_tomorrow)} slots from DB")
    else:
        solcast_tomorrow_96 = [{**s, "slot": s["slot"] + 48} for s in solcast_today]
        print(f"  Tomorrow Solcast: using today's as proxy (not yet fetched)")

    now_slot   = (datetime.now(TZ).hour * 60 + datetime.now(TZ).minute) // 30

    agile_96   = agile_today + agile_tomorrow_96
    solcast_96 = solcast_today + solcast_tomorrow_96

    # Trim to future slots: today's remaining + all of tomorrow
    agile_lp   = agile_96[now_slot:]
    profile_96 = (load_profile[now_slot:] + load_profile) if load_profile else None

    result = scheduler.build_schedule(
        agile_slots=agile_lp,
        solcast_slots=solcast_96,
        battery={
            "soc":                start_soc,
            "capacity_kwh":       batt_cfg.get("capacity_kwh", 8.554),
            "min_soc_pct":        batt_cfg.get("min_soc_pct", 10.0),
            "max_charge_rate_kw": batt_cfg.get("charge_rate_kw", 5.0),
        },
        economics={
            "batt_wear_p_per_kwh":  econ_cfg.get("battery_wear_pence_per_kwh", 5.0),
            "roundtrip_efficiency": econ_cfg.get("efficiency", 0.9),
            "export_rate_p":        econ_cfg.get("export_rate_pence", 12.0),
            "inverter_max_ac_kw":   econ_cfg.get("inverter_max_ac_kw", 6.0),
        },
        peak_window=(
            cfg.get("peak_window_start", "16:00"),
            cfg.get("peak_window_end",   "19:00"),
        ),
        daily_load_kwh=cfg.get("daily_load_kwh", 22.0),
        load_profile=profile_96,
        pre_peak_protect_hours=float(cfg.get("pre_peak_protect_hours", 4.0)),
    )

    # Split: slots 0-47 = today, 48-95 = tomorrow (re-index tomorrow to 0-47)
    today_slots    = [s for s in result.slots if s["slot"] < 48]
    tomorrow_slots = [{**s, "slot": s["slot"] - 48} for s in result.slots if s["slot"] >= 48]

    db.save_schedule(today_s,    today_slots)
    db.save_schedule(tomorrow_s, tomorrow_slots)
    db.log_event("scheduler", "build", "ok",
                 f"96-slot: {len(result.periods)} today periods", today_s)
    db.log_event("scheduler", "build", "ok",
                 "96-slot: tomorrow pre-built", tomorrow_s)

    print(f"  Today:    {len(result.periods)} FoxESS periods saved")
    print(f"  Tomorrow: schedule pre-built and saved to SQLite")

    if push and result.periods:
        print(f"\n  Pushing {len(result.periods)} periods to FoxESS ... ", end="", flush=True)
        try:
            foxess.push_schedule(cfg["fox_api_key"], cfg["fox_device_sn"], result.periods)
            print("ok  ✓")
            db.log_event("foxess", "push_schedule", "ok",
                         f"{len(result.periods)} periods (96-slot)", today_s)
        except Exception as e:
            print(f"FAILED: {e}")
            db.log_event("foxess", "push_schedule", "error", str(e), today_s)
    elif push:
        print("\n  Nothing to push (all-SelfUse today)")

    if push:
        bank = tuya_switch.ImmersionSwitchBank.from_config(cfg.get("tuya"))
        if bank:
            now_slot_i = (datetime.now(TZ).hour * 60 + datetime.now(TZ).minute) // 30
            current_slots = [s for s in today_slots if s["slot"] == now_slot_i]
            if current_slots:
                current_price = current_slots[0]["price_pence"]
                state = bank.set_for_slot(current_price)
                print(f"  Immersion: {state} (slot {now_slot_i} price {current_price:.2f}p)")
                db.log_event("tuya", "set_switch",
                             "ok" if "ERR" not in state else "error",
                             f"{state} at {current_price:.2f}p (slot {now_slot_i})", today_s)


# ---------------------------------------------------------------------------
# run  (cron mode: fetch + schedule + push)
# ---------------------------------------------------------------------------

def cmd_run(args, cfg: dict) -> None:
    """Full automation: fetch today, build schedule, push to inverter and Tuya switch."""
    today   = datetime.now(TZ).date()
    today_s = today.isoformat()
    push    = not args.dry_run

    removed = db.cleanup_old_data(keep_days=7)
    if removed:
        print(f"  Cleanup: removed {removed} rows older than 7 days")

    tariff_code = resolve_tariff(cfg)
    print(f"\n── Fetching {today_s} ───────────────────────")
    _fetch_one(today_s, cfg, tariff_code, force=False)

    # After 16:30, also fetch tomorrow's prices (published by Octopus ~17:00).
    # Retry every hour until they appear.
    now = datetime.now(TZ)
    tomorrow_s = None
    if now.hour > 16 or (now.hour == 16 and now.minute >= 30):
        tomorrow_s = (today + timedelta(days=1)).isoformat()
        print(f"\n── Fetching tomorrow ({tomorrow_s}) ────────────")
        _fetch_one(tomorrow_s, cfg, tariff_code, force=False)

    # Build schedule: 96-slot joint optimisation if tomorrow's prices are ready,
    # otherwise 48-slot for today only.
    if tomorrow_s and db.has_agile(tomorrow_s):
        _run_96slot_schedule(today_s, tomorrow_s, cfg, push)
    else:
        print(f"\n── Building schedule ──────────────────────")
        fake_args = argparse.Namespace(date=today_s, push=push)
        cmd_schedule(fake_args, cfg)
        if tomorrow_s:
            print(f"  Tomorrow: Agile prices not yet published — will retry next hour")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _setup_file_logging() -> None:
    fh = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=500_000, backupCount=3, encoding="utf-8"
    )
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    logging.getLogger().addHandler(fh)
    logging.getLogger().setLevel(logging.INFO)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="AEMS v2 — standalone energy management scheduler",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # fetch
    fp = sub.add_parser("fetch", help="Fetch API data into SQLite")
    grp = fp.add_mutually_exclusive_group(required=True)
    grp.add_argument("--date",     metavar="YYYY-MM-DD", help="Fetch one specific date")
    grp.add_argument("--backfill", action="store_true",  help="Fetch last 7 days + today")
    fp.add_argument("--force", action="store_true", help="Re-fetch even if data already stored")

    # schedule
    sp = sub.add_parser("schedule", help="Build schedule from SQLite (no API calls)")
    sp.add_argument("--date", metavar="YYYY-MM-DD", required=True)
    sp.add_argument("--push", action="store_true",
                    help="Push schedule to FoxESS inverter + control immersion switch")

    # show
    shp = sub.add_parser("show", help="Display stored data for a date")
    shp.add_argument("--date", metavar="YYYY-MM-DD", required=True)

    # dates
    sub.add_parser("dates", help="List dates stored in SQLite")

    # test
    sub.add_parser("test", help="Test connectivity to each API (no SQLite writes)")

    # run — full cron-mode: fetch today + build schedule + push
    rp = sub.add_parser("run", help="Fetch today, build schedule, push to inverter (cron mode)")
    rp.add_argument("--dry-run", action="store_true",
                    help="Fetch and schedule but do not push to FoxESS or Tuya")

    args = parser.parse_args()
    db.init_db()
    _setup_file_logging()
    cfg = load_config()

    if args.command == "fetch":
        cmd_fetch(args, cfg)
    elif args.command == "schedule":
        cmd_schedule(args, cfg)
    elif args.command == "show":
        cmd_show(args, cfg)
    elif args.command == "dates":
        cmd_dates(args, cfg)
    elif args.command == "test":
        cmd_test(args, cfg)
    elif args.command == "run":
        cmd_run(args, cfg)


if __name__ == "__main__":
    main()
