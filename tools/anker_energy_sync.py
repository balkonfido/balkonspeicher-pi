#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""anker_energy_sync.py – Anker-Cloud-Tageswerte in die telemetry.db holen (Tabelle anker_daily).

Wozu: Der Monatsbericht rechnet mit den EIGENEN Messwerten (power_samples, meter_daily).
Die Anker-Tageswerte dienen nur
  - fuer die Vergangenheit (bevor wir minutengenau geloggt haben, also vor dem 24.11.2026),
  - als Ersatz fuer Tage, an denen der Pi aus war / Luecken hatte,
  - als Vergleich (Spalte im Bericht).

Pro Tag 3 Abfragen (Solar, Hausverbrauch, Akku). Die Anker-Bibliothek drosselt selbst,
falls die Cloud zu viele Anfragen meldet. Der Login nutzt den gespeicherten Token
(src/api/authcache) – derselbe wie bei solix-main, es entsteht kein zweiter Login.

Aufruf:
  anker_energy_sync.py                       letzte 3 Tage (bis gestern) holen/aktualisieren
  anker_energy_sync.py --backfill 2026-01-01 alle fehlenden Tage ab Datum bis gestern
  anker_energy_sync.py --day 2026-10-12      genau einen Tag (immer neu)
  anker_energy_sync.py ... --dry-run         nur anzeigen, nichts speichern
"""

import argparse
import asyncio
import datetime as dt
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

DB_DEFAULT = os.getenv("SOLIX_DB_PATH", "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db")

COLUMNS = [
    "solar_kwh",            # PV-Erzeugung
    "home_usage_kwh",       # Hausverbrauch (laut Anker)
    "grid_to_home_kwh",     # Netzbezug
    "solar_to_grid_kwh",    # Einspeisung
    "solar_to_home_kwh",    # PV direkt ins Haus
    "solar_to_battery_kwh", # PV in den Akku
    "battery_charge_kwh",   # Akku geladen
    "battery_discharge_kwh",  # Akku entladen
    "battery_to_home_kwh",  # Akku ins Haus
]


def ensure_table(con: sqlite3.Connection) -> None:
    cols = ",\n  ".join(f"{c} REAL" for c in COLUMNS)
    con.execute(f"""
        CREATE TABLE IF NOT EXISTS anker_daily(
          day TEXT PRIMARY KEY,      -- 'YYYY-MM-DD' (lokal)
          {cols},
          raw TEXT,                  -- Rohantwort (JSON, gekuerzt) fuer spaetere Auswertungen
          updated_ts INTEGER
        )""")
    con.commit()


def _f(v) -> Optional[float]:
    try:
        return None if v in (None, "") else round(float(v), 3)
    except (TypeError, ValueError):
        return None


def _day_value(resp: dict, day: str) -> Optional[float]:
    for item in resp.get("power") or []:
        if item.get("time") == day:
            return _f(item.get("value"))
    return None


async def fetch_day(solix, site_id: str, sn: str, day: dt.date) -> dict:
    d = dt.datetime(day.year, day.month, day.day)
    ds = day.isoformat()

    async def q(dev_type: str) -> dict:
        return await solix.energy_analysis(siteId=site_id, deviceSn=sn, rangeType="week",
                                           startDay=d, endDay=d, devType=dev_type) or {}

    sol = await q("solar_production")
    home = await q("home_usage")
    bank = await q("solarbank")
    row = {
        "solar_kwh": _day_value(sol, ds),
        "home_usage_kwh": _day_value(home, ds),
        "grid_to_home_kwh": _f(home.get("grid_to_home_total")),
        "solar_to_grid_kwh": _f(sol.get("solar_to_grid_total")),
        "solar_to_home_kwh": _f(sol.get("solar_to_home_total")),
        "solar_to_battery_kwh": _f(sol.get("solar_to_battery_total")),
        "battery_charge_kwh": _f(sol.get("charge_total")),
        "battery_discharge_kwh": _day_value(bank, ds),
        "battery_to_home_kwh": _f(bank.get("battery_to_home_total")),
    }
    keep = ("power", "charge_total", "discharge_total", "solar_to_grid_total", "solar_to_home_total",
            "solar_to_battery_total", "grid_to_home_total", "battery_to_home_total",
            "grid_to_battery_total", "home_usage_total", "solar_total", "power_unit", "charge_unit")
    raw = {k: {f: r.get(f) for f in keep if r.get(f) not in (None, "", [])}
           for k, r in (("solar", sol), ("home", home), ("bank", bank))}
    row["raw"] = json.dumps(raw, separators=(",", ":"))
    return row


def save_row(con: sqlite3.Connection, day: dt.date, row: dict) -> None:
    cols = COLUMNS + ["raw"]
    con.execute(
        f"INSERT OR REPLACE INTO anker_daily(day, {', '.join(cols)}, updated_ts) "
        f"VALUES (?, {', '.join('?' for _ in cols)}, ?)",
        (day.isoformat(), *[row.get(c) for c in cols], int(time.time())))
    con.commit()


def _pick_ids(solix) -> tuple[str, str]:
    site_id = next(iter(solix.sites or {}), None)
    if not site_id:
        raise RuntimeError("Keine Anker-Anlage (site) gefunden")
    site = solix.sites[site_id]
    sn = next((s for s, d in (solix.devices or {}).items() if d.get("type") == "solarbank"), None)
    if not sn:
        lst = (site.get("solarbank_info") or {}).get("solarbank_list") or []
        sn = (lst[0] if lst else {}).get("device_sn") or ""
    return site_id, sn


def _fmt(row: dict) -> str:
    def v(k):
        x = row.get(k)
        return "–" if x is None else f"{x:.2f}"
    return (f"PV {v('solar_kwh')} | Haus {v('home_usage_kwh')} | Netz+ {v('grid_to_home_kwh')} "
            f"| Netz- {v('solar_to_grid_kwh')} | Akku +{v('battery_charge_kwh')}/-{v('battery_discharge_kwh')} kWh")


async def run(days: list[dt.date], db_path: str, dry_run: bool) -> int:
    from aiohttp import ClientSession, TCPConnector
    from src import config as cfg
    from src.api.api import AnkerSolixApi

    con = sqlite3.connect(db_path, timeout=30)
    ensure_table(con)
    ok = 0
    try:
        async with ClientSession(connector=TCPConnector(force_close=True), trust_env=False) as session:
            solix = AnkerSolixApi(cfg.c_EMAIL, cfg.c_PASSWORD, "DE", session)
            await solix.update_sites()
            site_id, sn = _pick_ids(solix)
            print(f"Anlage {site_id[:8]}…, Solarbank {sn[-6:] if sn else '?'} – {len(days)} Tag(e)", flush=True)
            for i, day in enumerate(days, 1):
                try:
                    row = await fetch_day(solix, site_id, sn, day)
                except Exception as e:  # einzelner Tag darf den Rest nicht verhindern
                    print(f"{day}  FEHLER {type(e).__name__}: {e}", flush=True)
                    continue
                print(f"{day}  {_fmt(row)}  ({i}/{len(days)})", flush=True)
                if not dry_run:
                    save_row(con, day, row)
                ok += 1
    finally:
        con.close()
    return ok


def main() -> None:
    p = argparse.ArgumentParser(description="Anker-Tageswerte in telemetry.db (anker_daily)")
    p.add_argument("--db-path", default=DB_DEFAULT)
    p.add_argument("--backfill", metavar="YYYY-MM-DD", help="fehlende Tage ab Datum bis gestern holen")
    p.add_argument("--force", action="store_true", help="mit --backfill: auch vorhandene Tage neu holen")
    p.add_argument("--day", metavar="YYYY-MM-DD", help="genau diesen Tag holen")
    p.add_argument("--last", type=int, default=3, help="Standard: so viele Tage bis gestern (Default 3)")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    yesterday = dt.date.today() - dt.timedelta(days=1)
    if args.day:
        days = [dt.date.fromisoformat(args.day)]
    elif args.backfill:
        start = dt.date.fromisoformat(args.backfill)
        days = [start + dt.timedelta(days=i) for i in range((yesterday - start).days + 1)]
        if not args.force:
            con = sqlite3.connect(args.db_path, timeout=30)
            ensure_table(con)
            have = {r[0] for r in con.execute("SELECT day FROM anker_daily WHERE solar_kwh IS NOT NULL")}
            con.close()
            days = [d for d in days if d.isoformat() not in have]
    else:
        days = [yesterday - dt.timedelta(days=i) for i in range(args.last - 1, -1, -1)]

    if not days:
        print("Nichts zu tun – alle Tage vorhanden.")
        return
    ok = asyncio.run(run(days, args.db_path, args.dry_run))
    print(f"Fertig: {ok}/{len(days)} Tage{' (dry-run, nichts gespeichert)' if args.dry_run else ''}.")
    if ok == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()