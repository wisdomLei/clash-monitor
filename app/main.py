#!/usr/bin/env python3
"""Clash/mihomo per-device, per-domain traffic monitor.

Polls the mihomo external controller (/connections) every POLL_INTERVAL seconds,
stores per-connection deltas into SQLite (WAL) and serves a small SSR UI + JSON API.
"""
import json
import math
import os
import sqlite3
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from proxy_filter import should_record

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
TZ = ZoneInfo("Asia/Shanghai")
MIHOMO_API = os.environ.get("MIHOMO_API", "http://127.0.0.1:9090").rstrip("/")
MIHOMO_SECRET = os.environ.get("MIHOMO_SECRET", "")
DB_PATH = os.environ.get("DB_PATH", "/data/monitor.db")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "30"))
RAW_RETENTION_DAYS = int(os.environ.get("RAW_RETENTION_DAYS", "30"))
# Samples only cover proxied traffic by default; set to 1 to also record DIRECT.
RECORD_DIRECT = os.environ.get("RECORD_DIRECT", "0").strip().lower() in ("1", "true", "yes", "on")

RANGES = {"today": "今天", "yesterday": "昨天", "7d": "近 7 天", "30d": "近 30 天"}
RANGE_COLUMNS = {
    "today": ("今日上传", "今日下载"),
    "yesterday": ("昨日上传", "昨日下载"),
    "7d": ("近 7 天上传", "近 7 天下载"),
    "30d": ("近 30 天上传", "近 30 天下载"),
}

templates = Jinja2Templates(directory=os.path.join(APP_DIR, "templates"))


def fmt_bytes(n):
    n = float(n or 0)
    if n < 1024:
        return f"{n:.0f} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024 or unit == "TB":
            return f"{n:.2f} {unit}"
    return f"{n:.2f} PB"


def fmt_ts(ts):
    if not ts:
        return ""
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["bytes"] = fmt_bytes
templates.env.filters["num"] = lambda n: f"{int(n or 0):,}"
templates.env.filters["ts"] = fmt_ts

# ------------------------------------------------------------------ charts ---
# Charts are plain server-rendered inline SVG: no build step, no CDN.
# Download is the primary series, upload the secondary one.

CHART_DOWN = "#4C8DFF"
CHART_UP = "#22C55E"


def y_axis(maxval, nticks=4):
    """Return (ymax, ticks) with ticks as [{pct, label}] from 0 to ymax.

    Steps are chosen inside binary units (B/K/M/G/T) so the labels read as
    round numbers, e.g. 0 / 6M / 12M / 18M / 24M.
    """
    maxval = float(maxval or 0)
    units = [(1024 ** 4, "T"), (1024 ** 3, "G"), (1024 ** 2, "M"), (1024, "K"), (1, "B")]
    unit, uname = 1.0, "B"
    for u, n in units:
        if maxval >= u:
            unit, uname = float(u), n
            break
    raw = (maxval / unit) / nticks if maxval > 0 else 1.0
    exp = math.floor(math.log10(raw)) if raw > 0 else 0
    base = 10.0 ** exp
    f = raw / base
    for m in (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        if f <= m + 1e-9:
            step_units = m * base
            break
    else:
        step_units = 10.0 * base
    ticks = []
    for i in range(nticks + 1):
        v = step_units * i
        ticks.append({
            "pct": round(i * 100.0 / nticks, 3),
            "label": f"{v:g}{uname}",
        })
    return step_units * unit * nticks, ticks


def h_chart(items, max_rows=8, merge=True):
    """Build horizontal stacked-bar data.

    items: [{label, full, up, down}] already sorted by total desc.
    Bars are percentages of the largest bar so the SVG can be 100% wide.
    """
    items = list(items)
    if merge and len(items) > max_rows and max_rows >= 2:
        head, rest = items[:max_rows], items[max_rows:]
        items = head + [{
            "label": f"其他 {len(rest)} 台",
            "full": f"其他 {len(rest)} 台",
            "up": sum(int(r["up"] or 0) for r in rest),
            "down": sum(int(r["down"] or 0) for r in rest),
        }]
    else:
        items = items[:max_rows]
    mx = max([(int(r["up"] or 0) + int(r["down"] or 0)) for r in items] + [1])
    rows = []
    for r in items:
        up, down = int(r["up"] or 0), int(r["down"] or 0)
        rows.append({
            "label": r.get("label", ""), "full": r.get("full", r.get("label", "")),
            "up": up, "down": down, "total": up + down,
            "down_pct": round(down * 100.0 / mx, 3),
            "up_pct": round(up * 100.0 / mx, 3),
        })
    return {"rows": rows}


def daily_series(days, ip=None):
    """Per-day totals for the last `days` days, oldest first.

    Complete past days come from the `daily` rollup; today (and any day not
    rolled up yet) comes from raw `samples`, so nothing is counted twice.
    """
    now = datetime.now(TZ)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_day = (today - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    start_ts = int((today - timedelta(days=days - 1)).timestamp())
    con = connect()
    try:
        if ip:
            daily_rows = con.execute(
                "SELECT day, SUM(up) up, SUM(down) down FROM daily"
                " WHERE day>=? AND client_ip=? GROUP BY day", (start_day, ip)
            ).fetchall()
            sample_rows = con.execute(
                "SELECT date(ts,'unixepoch','+8 hours') day, SUM(up) up, SUM(down) down"
                " FROM samples WHERE ts>=? AND client_ip=? GROUP BY day", (start_ts, ip)
            ).fetchall()
        else:
            daily_rows = con.execute(
                "SELECT day, SUM(up) up, SUM(down) down FROM daily"
                " WHERE day>=? GROUP BY day", (start_day,)
            ).fetchall()
            sample_rows = con.execute(
                "SELECT date(ts,'unixepoch','+8 hours') day, SUM(up) up, SUM(down) down"
                " FROM samples WHERE ts>=? GROUP BY day", (start_ts,)
            ).fetchall()
    finally:
        con.close()
    daily = {r["day"]: (r["up"] or 0, r["down"] or 0) for r in daily_rows}
    samp = {r["day"]: (r["up"] or 0, r["down"] or 0) for r in sample_rows}
    today_str = today.strftime("%Y-%m-%d")
    out = []
    for i in range(days - 1, -1, -1):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        if d < today_str and d in daily:
            up, down = daily[d]
        else:
            up, down = samp.get(d, (0, 0))
        out.append((d, up, down))
    return out


def v_chart(series):
    """Vertical stacked daily bars (download bottom, upload on top)."""
    n = len(series) or 1
    if n <= 7:
        label_step = 1
    elif n <= 14:
        label_step = 2
    elif n <= 31:
        label_step = 5
    else:
        label_step = 7
    ymax, ticks = y_axis(max((u + d) for _, u, d in series) if series else 0)
    today_str = datetime.now(TZ).strftime("%Y-%m-%d")
    slot = 100.0 / n
    w = slot * 0.62
    bars = []
    for i, (day, up, down) in enumerate(series):
        cx = (i + 0.5) * slot
        down_h = (down or 0) * 100.0 / ymax
        up_h = (up or 0) * 100.0 / ymax
        down_y = 100.0 - down_h
        bars.append({
            "day": day,
            "up": up or 0, "down": down or 0,
            "x": round(cx - w / 2.0, 3), "w": round(w, 3), "cx": round(cx, 3),
            "down_y": round(down_y, 3), "down_h": round(down_h, 3),
            "up_y": round(down_y - up_h, 3), "up_h": round(up_h, 3),
            "xlabel": "今天" if day == today_str else day[5:],
            "show": (n - 1 - i) % label_step == 0,
        })
    return {"bars": bars, "ticks": ticks, "ymax": ymax}


# ---------------------------------------------------------------- database ---

def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=10000")
    return con


INIT_SQL = """
CREATE TABLE IF NOT EXISTS samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  client_ip TEXT,
  host TEXT,
  rule TEXT,
  chain TEXT,
  up INTEGER NOT NULL DEFAULT 0,
  down INTEGER NOT NULL DEFAULT 0,
  network TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE INDEX IF NOT EXISTS idx_samples_client_ts ON samples(client_ip, ts);
CREATE INDEX IF NOT EXISTS idx_samples_host ON samples(host);
CREATE TABLE IF NOT EXISTS devices (
  ip TEXT PRIMARY KEY,
  alias TEXT,
  mac TEXT,
  first_seen INTEGER,
  last_seen INTEGER
);
CREATE TABLE IF NOT EXISTS daily (
  client_ip TEXT NOT NULL,
  host TEXT NOT NULL,
  day TEXT NOT NULL,
  up INTEGER NOT NULL DEFAULT 0,
  down INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (client_ip, host, day)
);
CREATE INDEX IF NOT EXISTS idx_daily_day ON daily(day);
"""


def init_db():
    con = connect()
    try:
        con.executescript(INIT_SQL)
        con.commit()
    finally:
        con.close()


def bounds(rng):
    """Epoch-second [start, end) for a range name, in Asia/Shanghai days."""
    now = datetime.now(TZ)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if rng == "yesterday":
        start, end = today - timedelta(days=1), today
    elif rng == "7d":
        start, end = today - timedelta(days=6), now
    elif rng == "30d":
        start, end = today - timedelta(days=29), now
    else:
        start, end = today, now
    return int(start.timestamp()), int(end.timestamp())


def norm_range(rng):
    return rng if rng in RANGES else "today"


# ------------------------------------------------------------------ poller ---

STATUS = {"last_ok": None, "last_error": None, "samples": 0, "connections": 0}


class Poller(threading.Thread):
    """Diffs the mihomo connection table against the previous snapshot."""

    def __init__(self):
        super().__init__(daemon=True, name="poller")
        self.prev = {}
        self.ready = False

    def run(self):
        while True:
            t0 = time.time()
            try:
                self.poll_once()
                STATUS["last_ok"] = int(time.time())
                STATUS["last_error"] = None
            except Exception as exc:  # keep polling
                STATUS["last_error"] = f"{type(exc).__name__}: {exc}"
                print(f"[poller] {STATUS['last_error']}", flush=True)
            time.sleep(max(1.0, POLL_INTERVAL - (time.time() - t0)))

    def fetch(self):
        req = urllib.request.Request(
            MIHOMO_API + "/connections",
            headers={
                "Authorization": "Bearer " + MIHOMO_SECRET,
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def poll_once(self):
        payload = self.fetch()
        conns = payload.get("connections") or []
        STATUS["connections"] = len(conns)
        now = int(time.time())
        rows = []
        newprev = {}
        seen_ips = set()

        for c in conns:
            cid = c.get("id")
            if not cid:
                continue
            md = c.get("metadata") or {}
            up = int(c.get("upload") or 0)
            down = int(c.get("download") or 0)
            src = (md.get("sourceIP") or "").strip()
            if src:
                seen_ips.add(src)
            newprev[cid] = (up, down)
            if not self.ready:
                # first poll after (re)start: baseline only, never re-count
                continue
            prev = self.prev.get(cid)
            if prev is None:
                d_up, d_down = up, down
            else:
                d_up, d_down = max(0, up - prev[0]), max(0, down - prev[1])
            if d_up or d_down:
                host = (md.get("host") or "").strip() or (md.get("destinationIP") or "").strip() or "unknown"
                chains = c.get("chains") or []
                chain = " > ".join(chains) if isinstance(chains, list) else str(chains)
                if not should_record(chain, RECORD_DIRECT):
                    # DIRECT (or missing chains) never used a proxy node, so it
                    # is left out of the per-device/per-domain traffic totals.
                    continue
                rows.append((
                    now,
                    src,
                    host,
                    (c.get("rule") or "").strip(),
                    chain,
                    d_up,
                    d_down,
                    (md.get("network") or "").strip(),
                ))

        self.prev = newprev
        if self.ready:
            with connect() as con:
                if rows:
                    con.executemany(
                        "INSERT INTO samples (ts, client_ip, host, rule, chain, up, down, network)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        rows,
                    )
                    STATUS["samples"] += len(rows)
                if seen_ips:
                    con.executemany(
                        "INSERT INTO devices(ip, first_seen, last_seen) VALUES(?,?,?)"
                        " ON CONFLICT(ip) DO UPDATE SET last_seen=excluded.last_seen",
                        [(ip, now, now) for ip in seen_ips],
                    )
        self.ready = True


# -------------------------------------------------------------- aggregator ---

class Aggregator(threading.Thread):
    """Nightly: roll complete days into `daily`, then drop raw samples > 30d."""

    def __init__(self):
        super().__init__(daemon=True, name="aggregator")
        self.last_day = None

    def run(self):
        while True:
            try:
                now = datetime.now(TZ)
                today = now.strftime("%Y-%m-%d")
                if now.hour >= 3 and self.last_day != today:
                    self.aggregate()
                    self.last_day = today
            except Exception:
                traceback.print_exc()
            time.sleep(600)

    def aggregate(self):
        con = connect()
        try:
            today = datetime.now(TZ).strftime("%Y-%m-%d")
            rows = con.execute(
                "SELECT date(ts,'unixepoch','+8 hours') day, client_ip, host,"
                " SUM(up) up, SUM(down) down FROM samples"
                " GROUP BY day, client_ip, host"
            ).fetchall()
            by_day = {}
            for r in rows:
                if r["day"] < today:
                    by_day.setdefault(r["day"], []).append(
                        (r["client_ip"] or "", r["host"] or "", r["up"], r["down"])
                    )
            for day, items in by_day.items():
                con.execute("DELETE FROM daily WHERE day=?", (day,))
                con.executemany(
                    "INSERT INTO daily (client_ip, host, day, up, down) VALUES (?,?,?,?,?)",
                    [(ip, host, day, up, down) for ip, host, up, down in items],
                )
            cutoff = int((datetime.now(TZ) - timedelta(days=RAW_RETENTION_DAYS)).timestamp())
            con.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            con.commit()
            print(f"[aggregator] days={sorted(by_day)} raw_cutoff={cutoff}", flush=True)
        finally:
            con.close()


# -------------------------------------------------------------------- web ---

app = FastAPI(title="Clash 流量监控")
poller = Poller()
aggregator = Aggregator()


@app.get("/favicon.svg", include_in_schema=False)
def favicon_svg():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.svg"), media_type="image/svg+xml")


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.ico"), media_type="image/x-icon")


@app.on_event("startup")
def _startup():
    init_db()
    poller.start()
    aggregator.start()


def _devices(rng):
    r_start, r_end = bounds(rng)
    t_start, t_end = bounds("today")
    w_start, _ = bounds("7d")
    con = connect()
    try:
        devs = {}
        for r in con.execute("SELECT ip, alias, mac, first_seen, last_seen FROM devices"):
            devs[r["ip"]] = {
                "ip": r["ip"], "alias": r["alias"] or "", "mac": r["mac"] or "",
                "last_seen": r["last_seen"], "up": 0, "down": 0,
                "today_up": 0, "today_down": 0, "week_up": 0, "week_down": 0,
            }

        def ensure(ip):
            return devs.setdefault(ip, {
                "ip": ip, "alias": "", "mac": "", "last_seen": None,
                "up": 0, "down": 0, "today_up": 0, "today_down": 0,
                "week_up": 0, "week_down": 0,
            })

        for r in con.execute(
            "SELECT client_ip ip, SUM(up) u, SUM(down) d FROM samples"
            " WHERE ts>=? AND ts<? GROUP BY client_ip", (r_start, r_end)):
            if r["ip"]:
                d = ensure(r["ip"]); d["up"], d["down"] = r["u"], r["d"]
        for r in con.execute(
            "SELECT client_ip ip, SUM(up) u, SUM(down) d FROM samples"
            " WHERE ts>=? AND ts<? GROUP BY client_ip", (t_start, t_end)):
            if r["ip"]:
                d = ensure(r["ip"]); d["today_up"], d["today_down"] = r["u"], r["d"]
        for r in con.execute(
            "SELECT client_ip ip, SUM(up) u, SUM(down) d FROM samples"
            " WHERE ts>=? GROUP BY client_ip", (w_start,)):
            if r["ip"]:
                d = ensure(r["ip"]); d["week_up"], d["week_down"] = r["u"], r["d"]
    finally:
        con.close()
    out = sorted(devs.values(), key=lambda d: d["up"] + d["down"], reverse=True)
    return out


def _totals(devices):
    t = {"up": 0, "down": 0, "today_up": 0, "today_down": 0, "week_up": 0, "week_down": 0}
    for d in devices:
        for k in t:
            t[k] += d[k]
    return t


@app.get("/", response_class=HTMLResponse)
def index(request: Request, rng: str = Query("today", alias="range")):
    rng = norm_range(rng)
    devices = _devices(rng)
    totals = _totals(devices)
    dev_chart = h_chart([
        {
            "label": d["alias"] or d["ip"],
            "full": (f"{d['alias']} · {d['ip']}" if d["alias"] else d["ip"]),
            "up": d["up"], "down": d["down"],
        }
        for d in devices
    ], max_rows=8, merge=True)
    trend_days = 30 if rng == "30d" else 14
    trend = v_chart(daily_series(trend_days))
    return templates.TemplateResponse(request=request, name="index.html", context={
        "rng": rng, "ranges": RANGES, "ranges_label": RANGES[rng],
        "up_label": RANGE_COLUMNS[rng][0], "down_label": RANGE_COLUMNS[rng][1],
        "devices": devices, "totals": totals, "base_url": "/",
        "dev_chart": dev_chart, "trend": trend, "trend_days": trend_days,
        "last_ok": STATUS["last_ok"], "last_error": STATUS["last_error"],
    })


@app.get("/device/{ip}", response_class=HTMLResponse)
def device_page(request: Request, ip: str, rng: str = Query("today", alias="range")):
    rng = norm_range(rng)
    start, end = bounds(rng)
    con = connect()
    try:
        dev = con.execute("SELECT * FROM devices WHERE ip=?", (ip,)).fetchone()
        rows = con.execute(
            "SELECT host, SUM(up) up, SUM(down) down FROM samples"
            " WHERE client_ip=? AND ts>=? AND ts<?"
            " GROUP BY host ORDER BY (SUM(up)+SUM(down)) DESC LIMIT 50",
            (ip, start, end),
        ).fetchall()
        tot = con.execute(
            "SELECT COALESCE(SUM(up),0) up, COALESCE(SUM(down),0) down FROM samples"
            " WHERE client_ip=? AND ts>=? AND ts<?", (ip, start, end),
        ).fetchone()
    finally:
        con.close()
    trend_days = 30 if rng == "30d" else 7
    trend = v_chart(daily_series(trend_days, ip=ip))
    host_chart = h_chart([
        {"label": r["host"], "full": r["host"], "up": r["up"], "down": r["down"]}
        for r in rows
    ], max_rows=10, merge=False)
    return templates.TemplateResponse(request=request, name="device.html", context={
        "rng": rng, "ranges": RANGES, "ranges_label": RANGES[rng],
        "up_label": RANGE_COLUMNS[rng][0], "down_label": RANGE_COLUMNS[rng][1],
        "ip": ip, "dev": dev, "rows": rows, "tot": tot,
        "base_url": f"/device/{ip}", "trend": trend, "trend_days": trend_days,
        "host_chart": host_chart,
        "last_ok": STATUS["last_ok"], "last_error": STATUS["last_error"],
    })


@app.post("/device/{ip}/alias")
def set_alias(ip: str, alias: str = Form("")):
    now = int(time.time())
    with connect() as con:
        con.execute(
            "INSERT INTO devices(ip, alias, first_seen, last_seen) VALUES(?,?,?,?)"
            " ON CONFLICT(ip) DO UPDATE SET alias=excluded.alias",
            (ip, alias.strip(), now, now),
        )
    return RedirectResponse(url=f"/device/{ip}", status_code=303)


@app.get("/domains", response_class=HTMLResponse)
def domains_page(request: Request, rng: str = Query("today", alias="range")):
    rng = norm_range(rng)
    start, end = bounds(rng)
    con = connect()
    try:
        rows = con.execute(
            "SELECT host, SUM(up) up, SUM(down) down, COUNT(DISTINCT client_ip) devs"
            " FROM samples WHERE ts>=? AND ts<?"
            " GROUP BY host ORDER BY (SUM(up)+SUM(down)) DESC LIMIT 100",
            (start, end),
        ).fetchall()
        tot = con.execute(
            "SELECT COALESCE(SUM(up),0) up, COALESCE(SUM(down),0) down FROM samples"
            " WHERE ts>=? AND ts<?", (start, end),
        ).fetchone()
    finally:
        con.close()
    host_chart = h_chart([
        {"label": r["host"], "full": r["host"], "up": r["up"], "down": r["down"]}
        for r in rows
    ], max_rows=10, merge=False)
    return templates.TemplateResponse(request=request, name="domains.html", context={
        "rng": rng, "ranges": RANGES, "ranges_label": RANGES[rng],
        "up_label": RANGE_COLUMNS[rng][0], "down_label": RANGE_COLUMNS[rng][1],
        "rows": rows, "tot": tot, "base_url": "/domains", "host_chart": host_chart,
        "last_ok": STATUS["last_ok"], "last_error": STATUS["last_error"],
    })


@app.get("/host/{host:path}", response_class=HTMLResponse)
def host_page(request: Request, host: str, rng: str = Query("today", alias="range")):
    rng = norm_range(rng)
    start, end = bounds(rng)
    t30_start, _ = bounds("30d")
    con = connect()
    try:
        tot = con.execute(
            "SELECT COALESCE(SUM(up),0) up, COALESCE(SUM(down),0) down FROM samples"
            " WHERE host=? AND ts>=? AND ts<?", (host, start, end),
        ).fetchone()
        per_dev = con.execute(
            "SELECT client_ip ip, SUM(up) up, SUM(down) down FROM samples"
            " WHERE host=? AND ts>=? AND ts<?"
            " GROUP BY client_ip ORDER BY (SUM(up)+SUM(down)) DESC",
            (host, start, end),
        ).fetchall()
        aliases = {r["ip"]: (r["alias"] or "") for r in con.execute("SELECT ip, alias FROM devices")}
        trend = con.execute(
            "SELECT date(ts,'unixepoch','+8 hours') day, SUM(up) up, SUM(down) down"
            " FROM samples WHERE host=? AND ts>=? GROUP BY day ORDER BY day",
            (host, t30_start),
        ).fetchall()
    finally:
        con.close()
    # fill missing days so the trend reads as 30 continuous bars
    data = {r["day"]: (r["up"], r["down"]) for r in trend}
    now = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    days = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(29, -1, -1)]
    bars = []
    top = max([u + d for u, d in data.values()] + [1])
    for d in days:
        u, dn = data.get(d, (0, 0))
        bars.append({
            "day": d, "up": u, "down": dn,
            "up_pct": round(u * 100.0 / top, 1),
            "down_pct": round(dn * 100.0 / top, 1),
        })
    return templates.TemplateResponse(request=request, name="host.html", context={
        "rng": rng, "ranges": RANGES, "ranges_label": RANGES[rng],
        "up_label": RANGE_COLUMNS[rng][0], "down_label": RANGE_COLUMNS[rng][1],
        "host": host, "tot": tot, "per_dev": per_dev, "aliases": aliases,
        "bars": bars, "base_url": "/host/" + host,
        "last_ok": STATUS["last_ok"], "last_error": STATUS["last_error"],
    })


@app.get("/api/summary")
def api_summary(rng: str = Query("today", alias="range")):
    rng = norm_range(rng)
    start, end = bounds(rng)
    con = connect()
    try:
        tot = con.execute(
            "SELECT COALESCE(SUM(up),0) up, COALESCE(SUM(down),0) down FROM samples"
            " WHERE ts>=? AND ts<?", (start, end),
        ).fetchone()
        rows = con.execute(
            "SELECT client_ip ip, SUM(up) up, SUM(down) down FROM samples"
            " WHERE ts>=? AND ts<? GROUP BY client_ip"
            " ORDER BY (SUM(up)+SUM(down)) DESC", (start, end),
        ).fetchall()
        aliases = {r["ip"]: (r["alias"] or "") for r in con.execute("SELECT ip, alias FROM devices")}
    finally:
        con.close()
    return JSONResponse({
        "range": rng,
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "total_up": tot["up"],
        "total_down": tot["down"],
        "devices": [
            {"ip": r["ip"], "alias": aliases.get(r["ip"], ""),
             "up": r["up"], "down": r["down"], "total": r["up"] + r["down"]}
            for r in rows
        ],
    })


@app.get("/api/health")
def api_health():
    con = connect()
    try:
        n = con.execute("SELECT COUNT(*) c FROM samples").fetchone()["c"]
    finally:
        con.close()
    return JSONResponse({
        "ok": STATUS["last_error"] is None,
        "last_ok": STATUS["last_ok"],
        "last_error": STATUS["last_error"],
        "connections": STATUS["connections"],
        "samples": n,
        "poll_interval": POLL_INTERVAL,
    })
