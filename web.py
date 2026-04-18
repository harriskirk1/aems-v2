#!/usr/bin/env python3
"""
AEMS web UI — simple HTTP server for monitoring on Raspberry Pi.

Run:  venv/bin/python3 web.py [--port 8080]
      Then open http://<pi-ip>:8080/ in a browser.

Shows today's schedule, tomorrow's (once Agile prices are released ~17:00),
and links to all historical dates in the database.  No frameworks — stdlib only.
"""

import argparse
import html as html_mod
import platform
import shutil
import sys
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))
import db
from scheduler import _consolidate
from tuya_switch import imm_display

LOG_PATH    = Path(__file__).parent / "aems.log"
CONFIG_PATH = Path(__file__).parent / "config.json"

TZ = ZoneInfo("Europe/London")


def _load_config() -> dict:
    try:
        import json
        return json.loads(CONFIG_PATH.read_text())
    except Exception:
        return {}

# ---------------------------------------------------------------------------
# Colours (CSS classes match terminal ANSI colours)
# ---------------------------------------------------------------------------

def _price_class(p: float) -> str:
    if p < 0:   return "neg"
    if p > 25:  return "high"
    return ""

def _mode_class(m: str) -> str:
    if m == "ForceCharge":    return "fc"
    if m == "ForceDischarge": return "fd"
    return ""

def _span(text: str, cls: str) -> str:
    if not cls:
        return html_mod.escape(str(text))
    return f'<span class="{cls}">{html_mod.escape(str(text))}</span>'

# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

_CSS = """
body {
  background: #1a1a1a;
  color: #d4d4d4;
  font-family: 'Courier New', Courier, monospace;
  font-size: 13px;
  margin: 0;
  padding: 16px 24px;
}
a { color: #569cd6; text-decoration: none; }
a:hover { text-decoration: underline; }
h1 { color: #9cdcfe; margin: 0 0 12px 0; font-size: 16px; font-weight: normal; }
.nav { margin-bottom: 20px; background: #252526; padding: 10px 14px; border-radius: 4px; }
.nav-date { display: inline-block; margin-right: 14px; }
.nav-date.current { color: #dcdcaa; font-weight: bold; }
.summary { background: #252526; padding: 10px 14px; border-radius: 4px; margin-bottom: 16px;
           display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 4px 20px; }
.summary-item { display: flex; gap: 8px; }
.summary-label { color: #888; }
.summary-value { color: #ce9178; }
.periods { background: #252526; padding: 10px 14px; border-radius: 4px; margin-bottom: 16px; }
.periods h2 { margin: 0 0 8px 0; font-size: 13px; color: #888; font-weight: normal; }
.period-row { margin: 2px 0; }
table { border-collapse: collapse; width: 100%; }
thead th {
  color: #888; font-weight: normal; text-align: right;
  padding: 2px 6px; border-bottom: 1px solid #333;
  white-space: nowrap;
}
thead th.left { text-align: left; }
thead .group-header { color: #555; text-align: center; border-bottom: none; padding-bottom: 0; }
tbody td {
  padding: 1px 6px; text-align: right; white-space: nowrap;
}
tbody td.left { text-align: left; }
tbody tr:hover { background: #2a2a2a; }
tbody tr.slot-now { background: #1f3a5f; }
tbody tr.slot-past { color: #777; }
.fc   { color: #4ec94e; }
.fd   { color: #d7ba7d; }
.neg  { color: #4ec94e; }
.high { color: #f44747; }
.imm  { color: #4ec94e; font-weight: bold; }
.dash { color: #555; }
.no-data { color: #666; font-style: italic; padding: 20px 0; }
.footer { margin-top: 20px; color: #555; font-size: 11px; }
"""

def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html_mod.escape(title)} — AEMS</title>
<meta http-equiv="refresh" content="300">
<style>{_CSS}</style>
</head>
<body>
{body}
</body>
</html>"""


# ---------------------------------------------------------------------------
# Navigation bar
# ---------------------------------------------------------------------------

def _nav_html(current: str) -> str:
    """Build a date navigation bar from dates in the database."""
    all_dates = db.available_dates()
    known = sorted(set(
        all_dates.get("agile_prices", [])
        + all_dates.get("schedules", [])
    ), reverse=True)

    today     = datetime.now(TZ).date()
    tomorrow  = today + timedelta(days=1)
    today_s   = today.isoformat()
    tomorrow_s= tomorrow.isoformat()

    links = []

    status_cls = 'nav-date current' if current == '__status__' else 'nav-date'
    links.append(f'<span class="{status_cls}"><a href="/status">Status</a></span>')
    links.append('<span class="nav-date" style="color:#555">|</span>')

    def _link(d: str, label: str) -> str:
        cls = 'nav-date current' if d == current else 'nav-date'
        return f'<span class="{cls}"><a href="/schedule/{d}">{html_mod.escape(label)}</a></span>'

    # Always show today + tomorrow first
    links.append(_link(today_s, f"Today ({today_s})"))
    links.append(_link(tomorrow_s, f"Tomorrow ({tomorrow_s})"))

    # Historical dates (most recent first, skip today/tomorrow)
    hist = [d for d in known if d < today_s]
    for d in hist[:14]:
        links.append(_link(d, d))
    if len(hist) > 14:
        links.append(f'<span class="nav-date" style="color:#555">… {len(hist)-14} more</span>')

    return '<div class="nav">' + " ".join(links) + '</div>'


# ---------------------------------------------------------------------------
# Schedule page
# ---------------------------------------------------------------------------

def _fmt(val, fmt=".3f", blank_zero=False) -> str:
    """Format a numeric value; return dash string if None."""
    if val is None:
        return '<span class="dash">—</span>'
    if blank_zero and val == 0.0:
        return ""
    return html_mod.escape(f"{val:{fmt}}")


def _render_schedule(target_date: str) -> str:
    today     = datetime.now(TZ).date()
    today_s   = today.isoformat()
    tomorrow_s= (today + timedelta(days=1)).isoformat()
    sched_d   = date.fromisoformat(target_date)
    now_slot  = (datetime.now(TZ).hour * 60 + datetime.now(TZ).minute) // 30
    tuya_cfg  = _load_config().get("tuya")

    # ── Load data from SQLite ────────────────────────────────────────────────
    schedule  = db.get_schedule(target_date)
    agile     = {s["slot"]: s for s in db.get_agile(target_date)}
    solcast   = {s["slot"]: s for s in db.get_solcast(target_date)}
    actuals   = {s["slot"]: s for s in db.get_fox_actuals(target_date)}

    nav = _nav_html(target_date)

    # ── No data case ─────────────────────────────────────────────────────────
    if not agile and not schedule:
        if target_date == tomorrow_s:
            msg = (f"Tomorrow's Agile prices are typically released around 17:00. "
                   f"Run <code>venv/bin/python3 aems.py fetch --date {target_date}</code> "
                   f"after that to populate.")
        elif target_date > today_s:
            msg = "Future date — no data available."
        else:
            msg = (f"No data found. Run: "
                   f"<code>venv/bin/python3 aems.py fetch --date {target_date}</code>")
        return nav + f'<p class="no-data">{msg}</p>'

    # ── Summary ───────────────────────────────────────────────────────────────
    html_parts = [nav]

    if schedule:
        sched_by_slot = {s["slot"]: s for s in schedule}
        prices = [agile[i]["price_pence"] for i in sorted(agile) if agile[i]["price_pence"]]
        avg_p  = sum(prices) / len(prices) if prices else 0

        # Derive summary from schedule or a quick re-read
        all_fc_kwh = sum(
            (s.get("pv_kwh", 0) - s.get("export_kwh", 0))
            for s in schedule if s["work_mode"] == "ForceCharge"
        )
        total_pv   = sum(s.get("pv_kwh", 0) for s in schedule)
        total_load = sum(s.get("load_kwh", 0) for s in schedule)

        peak_slots = [agile[i]["price_pence"] for i in agile
                      if 32 <= i < 38 and i in agile]  # 16:00-19:00
        avg_peak = sum(peak_slots) / len(peak_slots) if peak_slots else 0

        # SOC milestones
        soc_start = schedule[0]["projected_soc"] if schedule else None
        soc_peak  = sched_by_slot.get(32, {}).get("projected_soc")  # slot at 16:00

        items = [
            ("Date",        target_date),
            ("Avg price",   f"{avg_p:.1f}p/kWh"),
            ("Avg peak",    f"{avg_peak:.1f}p (16–19h)"),
            ("Solar fcst",  f"{total_pv:.1f} kWh"),
            ("Load fcst",   f"{total_load:.1f} kWh"),
            ("SOC @ start", f"{soc_start:.0f}%" if soc_start is not None else "—"),
            ("SOC @ 16:00", f"{soc_peak:.1f}%" if soc_peak is not None else "—"),
        ]
        summary_html = '<div class="summary">' + "".join(
            f'<div class="summary-item"><span class="summary-label">{html_mod.escape(k)}:</span>'
            f'<span class="summary-value">{html_mod.escape(v)}</span></div>'
            for k, v in items
        ) + "</div>"
        html_parts.append(summary_html)

        # FoxESS periods — re-run consolidation so the 2-min FC buffer is included
        active = _consolidate(schedule) if schedule else []
        if active:
            period_rows = []
            for p in active:
                avg = p.get("avg_price_p")
                avg_str = f"avg {avg:.1f}p" if avg is not None else ""
                p_range = f'{p["start"]}–{p["end"]}'
                period_rows.append(
                    f'<div class="period-row">'
                    + _span(p_range, "")
                    + "  "
                    + _span(f'{p["mode"]:<16}', _mode_class(p["mode"]))
                    + "  "
                    + html_mod.escape(avg_str)
                    + "</div>"
                )
            html_parts.append(
                f'<div class="periods"><h2>FoxESS periods ({len(active)}/8)</h2>'
                + "".join(period_rows) + "</div>"
            )

    # ── 48-slot table ─────────────────────────────────────────────────────────
    group_hdr = (
        '<tr>'
        '<th colspan="4" class="left"></th>'
        '<th colspan="1"></th>'
        '<th colspan="2" class="group-header">── Load kWh ──</th>'
        '<th colspan="2" class="group-header">──── PV kWh ────</th>'
        '<th colspan="2" class="group-header">─ Export kWh ─</th>'
        '<th colspan="2" class="group-header">─── SOC % ───</th>'
        '</tr>'
    )
    col_hdr = (
        '<tr>'
        '<th class="left">#</th>'
        '<th class="left">Time</th>'
        '<th>Price</th>'
        '<th class="left">Mode</th>'
        '<th>Imm</th>'
        '<th>Fcst</th><th>Obs</th>'
        '<th>Fcst</th><th>Obs</th>'
        '<th>Fcst</th><th>Obs</th>'
        '<th>Fcst</th><th>Obs</th>'
        '</tr>'
    )

    rows = []
    for i in range(48):
        slot_start = f"{(i*30)//60:02d}:{(i*30)%60:02d}"
        sch  = schedule[i] if i < len(schedule) and schedule[i]["slot"] == i else (
            next((s for s in schedule if s["slot"] == i), None)
        )
        ag   = agile.get(i, {})
        obs  = actuals.get(i, {})

        price  = ag.get("price_pence")
        mode   = sch["work_mode"]     if sch else ""
        f_load = sch.get("load_kwh")  if sch else None
        f_pv   = sch.get("pv_kwh")    if sch else None
        f_exp  = sch.get("export_kwh")if sch else None
        f_soc  = sch.get("projected_soc") if sch else None

        is_future  = sched_d > today or (sched_d == today and i > now_slot)
        is_current = sched_d == today and i == now_slot

        o_load = None if is_future else obs.get("load_kwh")
        o_pv   = None if is_future else obs.get("pv_kwh")
        o_exp  = None if is_future else obs.get("export_kwh")
        o_soc  = None if is_future else obs.get("soc_pct")

        imm_str  = imm_display(price, tuya_cfg) if price is not None else ""
        imm_html = f'<span class="imm">{html_mod.escape(imm_str)}</span>' if imm_str else ""

        tr_class = "slot-now" if is_current else ("slot-past" if not is_future and sched_d == today else "")

        def _td(val, fmt=".3f", blank_zero=False) -> str:
            if val is None:
                return '<td><span class="dash">—</span></td>'
            if blank_zero and val == 0.0:
                return "<td></td>"
            return f"<td>{html_mod.escape(f'{val:{fmt}}')}</td>"

        price_html = (
            f'<td>{_span(f"{price:>7.2f}p", _price_class(price))}</td>'
            if price is not None else '<td></td>'
        )
        mode_html  = f'<td class="left">{_span(f"{mode:<13}", _mode_class(mode))}</td>'

        rows.append(
            f'<tr class="{tr_class}">'
            f'<td class="left">{i}</td>'
            f'<td class="left">{slot_start}</td>'
            f'{price_html}'
            f'{mode_html}'
            f'<td class="left">{imm_html}</td>'
            f'{_td(f_load)}{_td(o_load)}'
            f'{_td(f_pv)}{_td(o_pv)}'
            f'{_td(f_exp, blank_zero=True)}{_td(o_exp, blank_zero=True)}'
            f'{_td(f_soc, ".1f")}{_td(o_soc, ".1f")}'
            '</tr>'
        )

    table_html = (
        '<table><thead>'
        + group_hdr + col_hdr
        + '</thead><tbody>'
        + "".join(rows)
        + '</tbody></table>'
    )
    html_parts.append(table_html)

    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M %Z")
    html_parts.append(f'<div class="footer">Page auto-refreshes every 5 minutes · {now_str}</div>')

    return "\n".join(html_parts)


# ---------------------------------------------------------------------------
# Status page
# ---------------------------------------------------------------------------

_API_LABELS = {
    ("octopus",   "agile_fetch"):    "Octopus — Agile prices",
    ("solcast",   "pv_fetch"):       "Solcast — PV forecast",
    ("foxess",    "soc_fetch"):      "FoxESS — Battery SOC",
    ("foxess",    "actuals_fetch"):  "FoxESS — Actuals",
    ("foxess",    "push_schedule"):  "FoxESS — Push schedule",
    ("tuya",      "set_switch"):     "Tuya — Immersion switch",
    ("scheduler", "build"):          "Scheduler — Build",
}


def _sys_info() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    now = datetime.now(TZ)
    items.append(("Time on server", now.strftime("%Y-%m-%d %H:%M:%S %Z")))
    items.append(("Python", platform.python_version()))

    # Uptime — Linux only (/proc/uptime)
    try:
        secs = float(Path("/proc/uptime").read_text().split()[0])
        d, rem = divmod(int(secs), 86400)
        h, rem = divmod(rem, 3600)
        m = rem // 60
        items.append(("Uptime", f"{d}d {h}h {m}m" if d else f"{h}h {m}m"))
    except Exception:
        pass

    # CPU temperature — Raspberry Pi
    try:
        temp_raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()
        items.append(("CPU temp", f"{int(temp_raw) / 1000:.1f} °C"))
    except Exception:
        pass

    # Disk space
    try:
        usage = shutil.disk_usage(Path(__file__).parent)
        free_gb  = usage.free  / 1_073_741_824
        total_gb = usage.total / 1_073_741_824
        pct_used = (usage.used / usage.total) * 100
        items.append(("Disk", f"{free_gb:.1f} GB free / {total_gb:.1f} GB ({pct_used:.0f}% used)"))
    except Exception:
        pass

    return items


def _render_status() -> str:
    nav = _nav_html("__status__")
    today_s    = datetime.now(TZ).date().isoformat()
    tomorrow_s = (datetime.now(TZ).date() + timedelta(days=1)).isoformat()
    parts = [nav, '<h1>AEMS Status</h1>']

    # ── System info ──────────────────────────────────────────────────────────
    sys_rows = "".join(
        f'<div class="summary-item">'
        f'<span class="summary-label">{html_mod.escape(k)}:</span>'
        f'<span class="summary-value">{html_mod.escape(v)}</span></div>'
        for k, v in _sys_info()
    )
    parts.append(f'<div class="summary" style="margin-bottom:16px">{sys_rows}</div>')

    # ── API health ───────────────────────────────────────────────────────────
    events = db.get_api_summary()
    # Pivot into {(api, action): {ok: row, error: row}}
    pivot: dict = {}
    for e in events:
        key = (e["api"], e["action"])
        pivot.setdefault(key, {})
        pivot[key][e["status"]] = e

    api_rows = []
    for key, label in _API_LABELS.items():
        data = pivot.get(key, {})
        ok_e  = data.get("ok")
        err_e = data.get("error")

        # Determine overall status: error if last error is more recent than last ok
        if err_e and (not ok_e or err_e["ts"] > ok_e["ts"]):
            row_cls = "high"
            icon    = "✗"
        elif ok_e:
            row_cls = "fc"
            icon    = "✓"
        else:
            row_cls = "dash"
            icon    = "—"

        def _ev_html(e: dict | None, cls: str) -> str:
            if not e:
                return '<span class="dash">no data</span>'
            ts_local = datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).astimezone(TZ)
            ts_str   = ts_local.strftime("%m-%d %H:%M")
            detail   = html_mod.escape(e["detail"] or "")
            date_str = f' <span class="summary-label">({e["for_date"]})</span>' if e.get("for_date") else ""
            return f'<span class="{cls}">{ts_str}</span> {detail}{date_str}'

        ok_html  = _ev_html(ok_e,  "fc")
        err_html = _ev_html(err_e, "high") if err_e else ""
        err_row  = f'<br><span class="summary-label">last error:</span> {err_html}' if err_e else ""

        api_rows.append(
            f'<tr>'
            f'<td class="left"><span class="{row_cls}">{icon}</span></td>'
            f'<td class="left">{html_mod.escape(label)}</td>'
            f'<td class="left"><span class="summary-label">last ok:</span> {ok_html}{err_row}</td>'
            f'</tr>'
        )

    parts.append(
        '<div class="periods" style="margin-bottom:16px">'
        '<h2>API Health</h2>'
        '<table><tbody>' + "".join(api_rows) + '</tbody></table>'
        '</div>'
    )

    # ── Schedule coverage ────────────────────────────────────────────────────
    all_dates = db.available_dates()
    sched_dates = set(all_dates.get("schedules", []))
    agile_dates = set(all_dates.get("agile_prices", []))

    coverage_rows = []
    for label, d in [("Today", today_s), ("Tomorrow", tomorrow_s)]:
        has_sched = d in sched_dates
        has_agile = d in agile_dates
        if has_sched:
            sched = db.get_schedule(d)
            periods = _consolidate(sched) if sched else []
            status_html = f'<span class="fc">✓ schedule built — {len(periods)} FoxESS period(s)</span>'
        elif has_agile:
            status_html = '<span class="fd">Agile prices fetched — run schedule to build</span>'
        else:
            status_html = '<span class="dash">—  no data yet</span>'
        coverage_rows.append(
            f'<tr><td class="left" style="width:90px">{label} ({d})</td>'
            f'<td class="left">{status_html}</td></tr>'
        )

    parts.append(
        '<div class="periods" style="margin-bottom:16px">'
        '<h2>Schedule Coverage</h2>'
        '<table><tbody>' + "".join(coverage_rows) + '</tbody></table>'
        '</div>'
    )

    # ── Recent events log ────────────────────────────────────────────────────
    recent = db.get_recent_events(60)
    if recent:
        log_rows = []
        for e in recent:
            ts_local = datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).astimezone(TZ)
            ts_str   = ts_local.strftime("%m-%d %H:%M:%S")
            cls      = "fc" if e["status"] == "ok" else "high"
            icon     = "✓" if e["status"] == "ok" else "✗"
            detail   = html_mod.escape(e["detail"] or "")
            for_date = f' <span class="summary-label">({e["for_date"]})</span>' if e.get("for_date") else ""
            log_rows.append(
                f'<tr>'
                f'<td class="left" style="white-space:nowrap;color:#888">{ts_str}</td>'
                f'<td class="left" style="padding:0 8px"><span class="{cls}">{icon}</span></td>'
                f'<td class="left" style="color:#888">{html_mod.escape(e["api"])}.{html_mod.escape(e["action"])}</td>'
                f'<td class="left">{detail}{for_date}</td>'
                f'</tr>'
            )
        parts.append(
            '<div class="periods" style="margin-bottom:16px">'
            '<h2>Recent Events</h2>'
            '<table><tbody>' + "".join(log_rows) + '</tbody></table>'
            '</div>'
        )

    # ── Log file tail ────────────────────────────────────────────────────────
    if LOG_PATH.exists():
        try:
            lines = LOG_PATH.read_text(errors="replace").splitlines()[-80:]
            log_text = html_mod.escape("\n".join(lines))
            parts.append(
                '<div class="periods">'
                f'<h2>Log file — {html_mod.escape(str(LOG_PATH))} (last 80 lines)</h2>'
                f'<pre style="margin:0;white-space:pre-wrap;color:#aaa;font-size:11px">{log_text}</pre>'
                '</div>'
            )
        except Exception as exc:
            parts.append(f'<p class="no-data">Could not read log file: {html_mod.escape(str(exc))}</p>')
    else:
        parts.append(
            '<div class="periods"><h2>Log file</h2>'
            f'<p class="no-data">No log file yet at {html_mod.escape(str(LOG_PATH))}. '
            'It will be created on the next <code>./aems run</code>.</p></div>'
        )

    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M %Z")
    parts.append(f'<div class="footer">Page auto-refreshes every 5 minutes · {now_str}</div>')
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class AEMSHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # suppress per-request access logs

    def _send(self, body: str, status: int = 200, content_type: str = "text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path   = parsed.path.rstrip("/") or "/"

        today_s = datetime.now(TZ).date().isoformat()

        if path == "/":
            self.send_response(302)
            self.send_header("Location", f"/schedule/{today_s}")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            return

        if path == "/status":
            self._send(_page("Status", _render_status()))
            return

        if path.startswith("/schedule/"):
            target = path[len("/schedule/"):]
            try:
                date.fromisoformat(target)
            except ValueError:
                self._send("<h1>Bad date</h1>", 400)
                return
            title = f"Schedule {target}"
            body  = _render_schedule(target)
            self._send(_page(title, body))
            return

        self._send("<h1>Not found</h1>", 404)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="AEMS web UI")
    parser.add_argument("--port", type=int, default=8080, help="Port to listen on (default 8080)")
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind to (default 0.0.0.0)")
    args = parser.parse_args()

    db.init_db()
    server = HTTPServer((args.host, args.port), AEMSHandler)
    print(f"AEMS web UI listening on http://{args.host}:{args.port}/")
    print(f"Open http://localhost:{args.port}/ in your browser.")
    print("Ctrl-C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
