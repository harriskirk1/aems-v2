"""
AEMS schedule builder — LP optimizer (scipy) with heuristic fallback.

LP variables per slot t (0..T-1), where T=48 for today-only or T=96 for
today+tomorrow joint optimisation:
  c_pv[t]  — kWh into battery from PV surplus (zero wear — inverter-automatic in SelfUse)
  c_grid[t]— kWh into battery from grid (wear cost — LP-discretionary ForceCharge)
  d[t]     — kWh discharged from battery
  imp[t]   — total grid import kWh
  exp[t]   — grid export kWh
  soc[t]   — battery SOC kWh at END of slot t

Energy balance:   pv[t] + imp[t] + d[t] = load[t] + exp[t] + c_pv[t] + c_grid[t]
SOC dynamics:     soc[t] = soc[t-1] + η·(c_pv[t]+c_grid[t]) - d[t]  (soc[-1] = soc_init)
Objective:        min Σ[ imp[t]·price[t] − exp[t]·export_p + wear·(c_grid[t]+d[t]) ]

Splitting charge into c_pv (free) and c_grid (costly) means the LP correctly models
FoxESS SelfUse behaviour: the inverter absorbs PV surplus into the battery at no
discretionary cost before exporting the remainder.
"""

from __future__ import annotations

import math
import logging
from dataclasses import dataclass, field

log = logging.getLogger("scheduler")

# Minimum kWh movement to classify a slot as forced (not SelfUse)
_FORCE_THRESH = 0.02
# Minutes to shave off the end of a ForceCharge period before a non-FC period


@dataclass
class ScheduleResult:
    slots: list[dict] = field(default_factory=list)
    periods: list[dict] = field(default_factory=list)
    summary: dict = field(default_factory=dict)


def _mins(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def _hhmm(mins: int) -> str:
    return f"{(mins // 60) % 24:02d}:{mins % 60:02d}"


def _solar_bell(hour: float) -> float:
    """Cumulative solar fraction for a UK south-facing roof (peaks ~13:00)."""
    return max(0.0, min(1.0, (math.erf((hour - 13.0) / 3.5) + 1.0) / 2.0))


def _estimate_pv(slot_start: str, daily_kwh: float) -> float:
    h = int(slot_start[:2]) + int(slot_start[3:]) / 60.0
    fraction = _solar_bell(min(h + 0.5, 20.0)) - _solar_bell(min(h, 20.0))
    return daily_kwh * max(0.0, fraction)


# ---------------------------------------------------------------------------
# LP scheduler
# ---------------------------------------------------------------------------

def _build_schedule_lp(
    agile_slots: list[dict],
    solcast_slots: list[dict],
    battery: dict,
    economics: dict,
    peak_window: tuple[str, str],
    daily_load_kwh: float,
    daily_solar_estimate_kwh: float,
    load_profile: list[float] | None,
    pre_peak_protect_hours: float = 4.0,
) -> ScheduleResult:
    import numpy as np
    from scipy.optimize import linprog

    # ── Config ───────────────────────────────────────────────────────────────
    soc_pct       = float(battery.get("soc", 50.0))
    capacity_kwh  = float(battery.get("capacity_kwh") or 8.554)
    min_soc_pct   = float(battery.get("min_soc_pct", 10.0))
    max_charge_kw = float(battery.get("max_charge_rate_kw", 5.0))

    wear_p          = float(economics.get("batt_wear_p_per_kwh", 5.0))
    efficiency      = float(economics.get("roundtrip_efficiency", 0.9))
    export_rate_p   = float(economics.get("export_rate_p", 12.0))
    inverter_max_kw = float(economics.get("inverter_max_ac_kw", 6.0))

    peak_start = _mins(peak_window[0])
    peak_end   = _mins(peak_window[1])

    # ── Per-slot load and PV ─────────────────────────────────────────────────
    pv_by_slot  = {s["slot"]: s["pv_kwh"] for s in solcast_slots}
    has_solcast = bool(pv_by_slot)

    T = len(agile_slots)

    if load_profile and len(load_profile) >= T:
        _load = load_profile[:T]
        daily_load_kwh = sum(_load[:48])
    else:
        flat  = daily_load_kwh / 48.0
        _load = [flat] * T

    pv     = []
    prices = []
    for s in agile_slots:
        slot_num = s.get("slot", _mins(s["slot_start"]) // 30)
        t_str    = s["slot_start"]
        pv.append(pv_by_slot.get(
            slot_num,
            _estimate_pv(t_str, daily_solar_estimate_kwh) if not has_solcast else 0.0,
        ))
        prices.append(s["price_pence"])

    soc_init     = capacity_kwh * soc_pct / 100.0
    soc_min      = capacity_kwh * min_soc_pct / 100.0
    soc_max      = capacity_kwh
    max_c_slot   = max_charge_kw * 0.5    # kWh per 30-min slot, battery charge limit
    max_d_slot   = max_charge_kw * 0.5    # battery discharge limit
    max_inv_slot = inverter_max_kw * 0.5  # kWh/slot — AC inverter hard limit for imp & exp

    # ── Variable layout ──────────────────────────────────────────────────────
    # [c_pv0,c_grid0,d0,imp0,exp0, c_pv1,c_grid1,d1,imp1,exp1, ..., soc0..soc_{T-1}]
    # c_pv[t]  = 5t+0  (kWh into battery from PV surplus — zero wear)
    # c_grid[t]= 5t+1  (kWh into battery from grid — wear cost)
    # d[t]     = 5t+2  (kWh out of battery)
    # imp[t]   = 5t+3
    # exp[t]   = 5t+4
    # soc[t]   = 5*T+t  (SOC kWh at end of slot t)
    N = 6 * T

    # Objective
    c_obj = np.zeros(N)
    for t in range(T):
        c_obj[5*t]   = 0.0             # c_pv: zero wear (inverter-automatic)
        c_obj[5*t+1] = wear_p          # c_grid: charge degradation
        c_obj[5*t+2] = wear_p          # d: discharge degradation
        c_obj[5*t+3] = prices[t]       # import cost (pence/kWh)
        c_obj[5*t+4] = -export_rate_p  # export revenue

    # Bounds: c_pv capped at available PV surplus; c_grid bounded by charge rate
    bounds = []
    for t in range(T):
        pv_surplus_t = max(0.0, pv[t] - _load[t])
        bounds += [
            (0, min(max_c_slot, pv_surplus_t)),  # c_pv
            (0, max_c_slot),                      # c_grid
            (0, max_d_slot),                      # d
            (0, max_inv_slot),                    # imp
            (0, max_inv_slot),                    # exp
        ]
    bounds += [(soc_min, soc_max)] * T

    # Pre-peak protection window: slots where battery must NOT export to grid.
    # Load estimates are uncertain; keeping the battery full before peak avoids
    # shortfalls at peak prices.  Since export rate is flat all day, any energy
    # that can't export before peak can export identically after peak ends.
    protect_start_mins = peak_start - int(pre_peak_protect_hours * 60)
    protected_slots = [
        t for t in range(T)
        if protect_start_mins <= _mins(agile_slots[t]["slot_start"]) < peak_end
    ]

    # Inequality constraints
    # Row 0..T-1  : exp[t] ≤ pv[t] + d[t]          — no grid pass-through arbitrage
    # Row T..2T-1 : c_pv[t]+c_grid[t]+d[t] ≤ max_c  — single battery port
    # Row 2T..end : exp[t] ≤ pv[t] for protected    — no battery export near peak
    n_ub = 2 * T + len(protected_slots)
    A_ub = np.zeros((n_ub, N))
    b_ub = np.zeros(n_ub)
    for t in range(T):
        A_ub[t, 5*t+4] = +1        # +exp[t]
        A_ub[t, 5*t+2] = -1        # -d[t]
        b_ub[t] = pv[t]             # ≤ pv[t] + d[t]
        A_ub[T+t, 5*t]   = +1      # +c_pv[t]
        A_ub[T+t, 5*t+1] = +1      # +c_grid[t]
        A_ub[T+t, 5*t+2] = +1      # +d[t]
        b_ub[T+t] = max_c_slot      # ≤ max_c_slot (single battery port)
    for row_offset, t in enumerate(protected_slots):
        row = 2*T + row_offset
        A_ub[row, 5*t+4] = +1      # +exp[t]
        b_ub[row] = pv[t]           # ≤ pv[t]  (d[t] excluded → no battery export)

    # Equality constraints: A_eq @ x = b_eq
    # Row 0..T-1  : energy balance per slot
    # Row T..2T-1 : SOC dynamics per slot
    n_eq = 2 * T
    A_eq = np.zeros((n_eq, N))
    b_eq = np.zeros(n_eq)

    for t in range(T):
        # Energy balance: imp[t] + d[t] - c_pv[t] - c_grid[t] - exp[t] = load[t] - pv[t]
        A_eq[t, 5*t]   = -1   # -c_pv
        A_eq[t, 5*t+1] = -1   # -c_grid
        A_eq[t, 5*t+2] = +1   # +d
        A_eq[t, 5*t+3] = +1   # +imp
        A_eq[t, 5*t+4] = -1   # -exp
        b_eq[t] = _load[t] - pv[t]

        # SOC dynamics: soc[t] - η·(c_pv[t]+c_grid[t]) + d[t] - soc[t-1] = 0
        row = T + t
        A_eq[row, 5*t]     = -efficiency  # -η·c_pv[t]
        A_eq[row, 5*t+1]   = -efficiency  # -η·c_grid[t]
        A_eq[row, 5*t+2]   = +1           # +d[t]
        A_eq[row, 5*T + t] = +1           # +soc[t]
        if t == 0:
            b_eq[row] = soc_init
        else:
            A_eq[row, 5*T + t - 1] = -1   # -soc[t-1]
            b_eq[row] = 0.0

    # ── Solve ────────────────────────────────────────────────────────────────
    res = linprog(c_obj, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq, b_eq=b_eq,
                  bounds=bounds, method="highs")

    if res.status != 0:
        log.warning(
            f"LP solver failed (status={res.status}: {res.message}) — falling back to heuristic"
        )
        return _build_schedule_heuristic(
            agile_slots, solcast_slots, battery, economics,
            peak_window, daily_load_kwh, daily_solar_estimate_kwh, load_profile,
        )

    x = res.x
    c_pv_sol   = [float(x[5*t])   for t in range(T)]
    c_grid_sol = [float(x[5*t+1]) for t in range(T)]
    c_sol      = [c_pv_sol[t] + c_grid_sol[t] for t in range(T)]
    d_sol      = [float(x[5*t+2]) for t in range(T)]
    imp_sol    = [float(x[5*t+3]) for t in range(T)]
    exp_sol    = [float(x[5*t+4]) for t in range(T)]

    # ── Net out simultaneous charge+discharge (single-port battery) ──────────
    # The LP can exploit negative-price slots by cycling (import→charge while
    # simultaneously discharge→export) since that's profitable on paper.
    # A real inverter has one battery port: either charging OR discharging per slot.
    # Net out c and d, then recompute derived flows and SOC from scratch.
    for t in range(T):
        if c_sol[t] > 1e-4 and d_sol[t] > 1e-4:
            net = c_sol[t] - d_sol[t]
            if net >= 0:
                c_sol[t] = float(net);  d_sol[t] = 0.0
            else:
                c_sol[t] = 0.0;         d_sol[t] = float(-net)
            # Attribute remaining combined charge back to c_grid (c_pv is already capped by surplus)
            c_grid_sol[t] = max(0.0, c_sol[t] - c_pv_sol[t])
            # Re-clamp export: can't exceed PV + discharge or inverter limit
            exp_sol[t] = float(min(exp_sol[t], pv[t] + d_sol[t], max_inv_slot))
            exp_sol[t] = max(0.0, exp_sol[t])
            # Re-derive import from energy balance
            imp_sol[t] = float(max(0.0, _load[t] - pv[t] + exp_sol[t] + c_sol[t] - d_sol[t]))

    # Recompute SOC forward from netting (LP soc_sol may now be inconsistent)
    soc_sol: list[float] = []
    soc_cur = soc_init
    for t in range(T):
        soc_cur = min(soc_max, max(soc_min, soc_cur + efficiency * c_sol[t] - d_sol[t]))
        soc_sol.append(soc_cur)

    # ── Mode classification ──────────────────────────────────────────────────
    # PV surplus in this slot — charging up to this amount is "free" (SelfUse).
    # Any charging BEYOND the PV surplus must come from the grid → ForceCharge.
    # Any export BEYOND the PV surplus must come from the battery → ForceDischarge.
    out_slots: list[dict] = []
    milestones: dict = {}
    total_charge_kwh = 0.0
    total_solar_kwh  = sum(pv[t] for t, s in enumerate(agile_slots) if s.get("slot", t) < 48)

    for i, s in enumerate(agile_slots):
        t_str  = s["slot_start"]
        price  = s["price_pence"]
        pv_surplus = max(0.0, pv[i] - _load[i])

        # Grid charge: c_grid is already grid-only (c_pv accounts for PV surplus).
        grid_charge = c_grid_sol[i]

        # Battery export: export beyond total PV output must come from battery.
        # (Grid pass-through is blocked by LP constraint, so only source is battery.)
        # Using pv[i] (not pv_surplus) here avoids false ForceDischarge when
        # the battery is only covering load while solar exports simultaneously.
        battery_export = max(0.0, exp_sol[i] - pv[i])

        if grid_charge > _FORCE_THRESH:
            mode   = "ForceCharge"
            reason = f"LP: grid charge at {price:.1f}p"
            total_charge_kwh += grid_charge
        elif battery_export > _FORCE_THRESH:
            mode   = "ForceDischarge"
            reason = f"LP: battery export at {export_rate_p}p"
        else:
            mode = "SelfUse"
            if pv[i] > _load[i]:
                reason = "LP: PV surplus absorbed"
            elif d_sol[i] > _FORCE_THRESH:
                reason = "LP: battery covering load"
            else:
                reason = "LP: grid covering load"

        soc_pct_now = round(soc_sol[i] / capacity_kwh * 100.0, 1)

        out_slots.append({
            "slot":          s.get("slot", _mins(t_str) // 30),
            "slot_start":    t_str,
            "work_mode":     mode,
            "reason":        reason,
            "projected_soc": soc_pct_now,
            "price_pence":   price,
            "pv_kwh":        round(pv[i], 3),
            "load_kwh":      round(_load[i], 3),
            "export_kwh":    round(max(0.0, exp_sol[i]), 3),
        })

        s_num = s.get("slot", i)
        if t_str == "00:00"        and s_num < 48: milestones["soc_midnight"] = soc_pct_now
        if t_str == "06:00"        and s_num < 48: milestones["soc_0600"]    = soc_pct_now
        if t_str == peak_window[0] and s_num < 48: milestones["soc_at_peak"] = soc_pct_now

    periods    = _consolidate([s for s in out_slots if s["slot"] < 48])
    peak_slots = [s["price_pence"] for s in agile_slots
                  if s.get("slot", 0) < 48 and peak_start <= _mins(s["slot_start"]) < peak_end]
    avg_peak_p   = sum(peak_slots) / len(peak_slots) if peak_slots else 25.0
    break_even_p = (avg_peak_p - wear_p) * efficiency
    pv_cover     = round(total_solar_kwh / daily_load_kwh * 100, 0) if daily_load_kwh else 0

    summary = {
        "charge_kwh":       round(float(total_charge_kwh), 1),
        "solar_kwh":        round(float(total_solar_kwh), 1),
        "load_kwh":         round(float(daily_load_kwh), 1),
        "pv_cover_pct":     int(pv_cover),
        "soc_start":        round(float(soc_pct), 0),
        "avg_peak_price_p": round(float(avg_peak_p), 1),
        "break_even_p":     round(float(break_even_p), 1),
        **{k: round(float(v), 1) for k, v in milestones.items()},
    }

    log.info(
        f"LP schedule: {total_charge_kwh:.1f} kWh grid charge, "
        f"{total_solar_kwh:.1f} kWh solar, {len(periods)} periods, "
        f"solver obj={res.fun:.1f}p"
    )
    return ScheduleResult(slots=out_slots, periods=periods, summary=summary)


# ---------------------------------------------------------------------------
# Heuristic scheduler (fallback)
# ---------------------------------------------------------------------------

def _build_schedule_heuristic(
    agile_slots: list[dict],
    solcast_slots: list[dict],
    battery: dict,
    economics: dict,
    peak_window: tuple[str, str],
    daily_load_kwh: float,
    daily_solar_estimate_kwh: float,
    load_profile: list[float] | None,
) -> ScheduleResult:
    if not agile_slots:
        log.warning("No Agile price data — returning empty schedule")
        return ScheduleResult()

    soc_pct       = float(battery.get("soc", 50.0))
    capacity_kwh  = float(battery.get("capacity_kwh") or 8.554)
    min_soc_pct   = float(battery.get("min_soc_pct", 10.0))
    max_charge_kw = float(battery.get("max_charge_rate_kw", 5.0))

    wear_p        = float(economics.get("batt_wear_p_per_kwh", 5.0))
    efficiency    = float(economics.get("roundtrip_efficiency", 0.9))
    export_rate_p = float(economics.get("export_rate_p", 12.0))

    peak_start = _mins(peak_window[0])
    peak_end   = _mins(peak_window[1])

    pv_by_slot  = {s["slot"]: s["pv_kwh"] for s in solcast_slots}
    has_solcast = bool(pv_by_slot)

    if load_profile and len(load_profile) == 48:
        _load = load_profile[:]
        daily_load_kwh = sum(_load)
    else:
        flat  = daily_load_kwh / 48.0
        _load = [flat] * 48

    max_charge_slot  = max_charge_kw * 0.5

    peak_prices = [
        s["price_pence"] for s in agile_slots
        if s.get("slot", 0) < 48 and peak_start <= _mins(s["slot_start"]) < peak_end
    ]
    avg_peak_p = sum(peak_prices) / len(peak_prices) if peak_prices else 25.0
    break_even_p = (avg_peak_p - wear_p) * efficiency

    off_peak_prices = [
        s["price_pence"] for s in agile_slots
        if s.get("slot", 0) < 48 and not (peak_start <= _mins(s["slot_start"]) < peak_end)
    ]
    cheapest_refill_p = min(off_peak_prices) if off_peak_prices else 99.0

    peak_load_kwh = peak_pv_kwh = pre_peak_pv_kwh = pre_peak_load_kwh = 0.0
    total_solar_kwh = 0.0

    for s in agile_slots:
        si       = _mins(s["slot_start"]) // 30   # time-of-day index (0-47)
        t        = _mins(s["slot_start"])
        slot_num = s.get("slot", si)
        pv = pv_by_slot.get(slot_num,
             _estimate_pv(s["slot_start"], daily_solar_estimate_kwh) if not has_solcast else 0.0)
        if s.get("slot", si) < 48:
            total_solar_kwh += pv
        if peak_start <= t < peak_end:
            peak_load_kwh += _load[si]
            peak_pv_kwh   += pv
        elif t < peak_start:
            pre_peak_pv_kwh   += pv
            pre_peak_load_kwh += _load[si]

    usable_kwh = capacity_kwh * max(0.0, soc_pct - min_soc_pct) / 100.0
    energy_needed = max(
        0.0,
        (peak_load_kwh - peak_pv_kwh) - usable_kwh - pre_peak_pv_kwh + pre_peak_load_kwh
    ) / efficiency

    pre_peak = sorted(
        [(i, s["price_pence"]) for i, s in enumerate(agile_slots)
         if _mins(s["slot_start"]) < peak_start],
        key=lambda x: x[1],
    )

    charge_indices: set[int] = set()
    allocated = 0.0
    for idx, price in pre_peak:
        if allocated >= energy_needed and price > 0:
            break
        if price <= 0 or price < break_even_p:
            charge_indices.add(idx)
            allocated += max_charge_slot * efficiency
        if allocated >= energy_needed and price > 0:
            break

    for i, s in enumerate(agile_slots):
        if s["price_pence"] <= 0:
            charge_indices.add(i)

    soc_kwh     = capacity_kwh * soc_pct / 100.0
    min_soc_kwh = capacity_kwh * min_soc_pct / 100.0
    max_soc_kwh = capacity_kwh

    out_slots: list[dict] = []
    total_charge_kwh = 0.0
    milestones: dict = {}

    for i, s in enumerate(agile_slots):
        t_str  = s["slot_start"]
        price  = s["price_pence"]
        t      = _mins(t_str)
        spread = round(avg_peak_p - price, 1)
        is_peak    = peak_start <= t < peak_end
        is_daytime = 6 * 60 <= t < 18 * 60
        slot_num = s.get("slot", _mins(t_str) // 30)
        pv = pv_by_slot.get(slot_num,
             _estimate_pv(t_str, daily_solar_estimate_kwh) if not has_solcast else 0.0)
        load_per_slot = _load[i % 48]
        net = pv - load_per_slot

        soc_before = soc_kwh

        battery_full = soc_kwh >= max_soc_kwh - 0.01

        if price <= 0:
            if battery_full:
                # Battery already full — importing from negative-price grid does nothing useful.
                # Treat as SelfUse so the display is honest about what's happening.
                mode = "SelfUse"
                reason = "Battery full — solar exporting, negative price absorbed by load"
                soc_kwh = max(min_soc_kwh, min(max_soc_kwh, soc_kwh + net))
            else:
                mode = "ForceCharge"
                reason = (f"Negative price ({price}p) — paid to charge"
                          if price < 0 else "Free electricity — charge at no cost")
                added = min(max_charge_slot, max_soc_kwh - soc_kwh)
                soc_kwh += added * efficiency
                total_charge_kwh += added

        elif i in charge_indices:
            if battery_full:
                mode = "SelfUse"
                reason = f"Battery full — cheap slot ({price}p) but no capacity"
                soc_kwh = max(min_soc_kwh, min(max_soc_kwh, soc_kwh + net))
            else:
                mode = "ForceCharge"
                if spread > 15 and not (has_solcast and pv > load_per_slot * 1.5):
                    reason = f"Low PV, {spread}p spread — charge for peak"
                elif spread > 15:
                    reason = f"Cheap slot ({price}p), topping up despite good PV"
                else:
                    reason = f"Cheapest available ({price}p) — charge before peak"
                added = min(max_charge_slot, max_soc_kwh - soc_kwh)
                soc_kwh += added * efficiency
                total_charge_kwh += added

        elif is_peak and soc_kwh > min_soc_kwh + 0.5:
            refill_profit = round(export_rate_p - wear_p - cheapest_refill_p, 1)
            if price > export_rate_p and soc_kwh > max_soc_kwh * 0.90 and refill_profit > 0:
                mode = "ForceDischarge"
                reason = (
                    f"Very full ({round(soc_kwh / capacity_kwh * 100)}%), "
                    f"exporting at {export_rate_p}p — net {refill_profit}p/kWh after wear"
                )
                disc = min(max_charge_slot, soc_kwh - min_soc_kwh)
                soc_kwh -= disc
            else:
                mode = "SelfUse"
                reason = "Peak period — battery powering house"
                soc_kwh = max(min_soc_kwh, soc_kwh + net)

        else:
            mode = "SelfUse"
            if pv > load_per_slot and is_daytime:
                reason = "Solar surplus — PV charging battery"
            elif spread > 0 and break_even_p > 0 and spread > break_even_p:
                reason = "PV covers load — no grid charge needed"
            elif spread > 0:
                reason = f"Spread {spread}p < break-even {break_even_p:.0f}p — not worth charging"
            else:
                reason = "Solar + battery in balance"
            soc_kwh = max(min_soc_kwh, min(max_soc_kwh, soc_kwh + net))

        soc_kwh = max(min_soc_kwh, min(max_soc_kwh, soc_kwh))
        soc_now = round(soc_kwh / capacity_kwh * 100.0, 1)

        pv_surplus = max(0.0, pv - load_per_slot)
        if mode == "ForceDischarge":
            disc_actual = soc_before - soc_kwh
            export_kwh  = round(disc_actual + pv_surplus, 3)
        elif mode == "ForceCharge":
            battery_was_full = soc_before >= max_soc_kwh - 0.01
            export_kwh = round(pv_surplus if battery_was_full else 0.0, 3)
        else:
            battery_space = max_soc_kwh - soc_before
            export_kwh = round(max(0.0, pv_surplus - battery_space), 3)

        out_slots.append({
            "slot":          s.get("slot", _mins(t_str) // 30),
            "slot_start":    t_str,
            "work_mode":     mode,
            "reason":        reason,
            "projected_soc": soc_now,
            "price_pence":   price,
            "pv_kwh":        round(pv, 3),
            "load_kwh":      round(load_per_slot, 3),
            "export_kwh":    export_kwh,
        })

        s_num = s.get("slot", i)
        if t_str == "00:00"        and s_num < 48: milestones["soc_midnight"] = soc_now
        if t_str == "06:00"        and s_num < 48: milestones["soc_0600"]    = soc_now
        if t_str == peak_window[0] and s_num < 48: milestones["soc_at_peak"] = soc_now

    periods  = _consolidate([s for s in out_slots if s["slot"] < 48])
    pv_cover = round(total_solar_kwh / daily_load_kwh * 100, 0) if daily_load_kwh else 0
    summary  = {
        "charge_kwh":       round(total_charge_kwh, 1),
        "solar_kwh":        round(total_solar_kwh, 1),
        "load_kwh":         round(daily_load_kwh, 1),
        "pv_cover_pct":     int(pv_cover),
        "soc_start":        round(soc_pct, 0),
        "avg_peak_price_p": round(avg_peak_p, 1),
        "break_even_p":     round(break_even_p, 1),
        **milestones,
    }

    log.info(
        f"Heuristic schedule: {total_charge_kwh:.1f} kWh grid charge, "
        f"{total_solar_kwh:.1f} kWh solar, {len(periods)} FoxESS periods"
    )
    return ScheduleResult(slots=out_slots, periods=periods, summary=summary)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def build_schedule(
    agile_slots: list[dict],
    solcast_slots: list[dict],
    battery: dict,
    economics: dict,
    peak_window: tuple[str, str],
    daily_load_kwh: float,
    daily_solar_estimate_kwh: float = 10.0,
    load_profile: list[float] | None = None,
    pre_peak_protect_hours: float = 4.0,
) -> ScheduleResult:
    """
    Build a schedule covering len(agile_slots) slots (48 for today only, 96
    for today+tomorrow joint optimisation).  Tries the LP optimizer first;
    falls back to the heuristic if scipy is unavailable or the solver fails.

    For 96-slot mode: agile_slots/solcast_slots are today's 48 + tomorrow's 48
    (tomorrow's re-indexed to slots 48-95); load_profile is the 48-slot profile
    doubled.  result.slots contains all 96 slots; result.periods covers only
    today's half (slots 0-47) and is safe to push directly to the inverter.

    pre_peak_protect_hours: battery will not export to grid in the N hours
    leading up to (and including) peak.  Since export rate is flat all day,
    any deferred export can happen identically after peak ends — with zero
    profit loss but zero risk of a flat battery during peak.
    """
    if not agile_slots:
        log.warning("No Agile price data — returning empty schedule")
        return ScheduleResult()

    try:
        import scipy  # noqa: F401
        return _build_schedule_lp(
            agile_slots, solcast_slots, battery, economics,
            peak_window, daily_load_kwh, daily_solar_estimate_kwh, load_profile,
            pre_peak_protect_hours=pre_peak_protect_hours,
        )
    except ImportError:
        log.warning("scipy not available — using heuristic scheduler")
        return _build_schedule_heuristic(
            agile_slots, solcast_slots, battery, economics,
            peak_window, daily_load_kwh, daily_solar_estimate_kwh, load_profile,
        )


# ---------------------------------------------------------------------------
# Period consolidation
# ---------------------------------------------------------------------------

def _consolidate(slots: list[dict]) -> list[dict]:
    """Merge adjacent same-mode slots into FoxESS time-range periods."""
    if not slots:
        return []

    raw: list[dict] = []
    mode    = slots[0]["work_mode"]
    start_i = 0

    for i in range(1, len(slots)):
        if slots[i]["work_mode"] != mode:
            raw.append(_period(slots[start_i]["slot_start"],
                               slots[i]["slot_start"], mode, slots[start_i:i]))
            mode    = slots[i]["work_mode"]
            start_i = i

    raw.append(_period(slots[start_i]["slot_start"], "23:58", mode, slots[start_i:]))

    active = [p for p in raw if p["mode"] != "SelfUse"]

    if len(active) > 8:
        log.warning(f"{len(active)} active periods — trimming to FoxESS max of 8")
        active.sort(key=lambda p: (
            0 if (p.get("avg_price_p") or 0) <= 0 else 1,
            -(_mins(p["end"]) - _mins(p["start"])),
        ))
        active = sorted(active[:8], key=lambda p: _mins(p["start"]))

    for p in active:
        p["min_soc"] = 10
        p["max_soc"] = 100

    return active


def _period(start: str, end: str, mode: str, members: list[dict]) -> dict:
    prices  = [s["price_pence"] for s in members]
    avg_p   = round(sum(prices) / len(prices), 1) if prices else None
    reasons = list(dict.fromkeys(s.get("reason", "") for s in members if s.get("reason")))
    reason  = reasons[0] if len(reasons) == 1 else "; ".join(reasons[:2])
    return {"start": start, "end": end, "mode": mode, "avg_price_p": avg_p, "reason": reason}
