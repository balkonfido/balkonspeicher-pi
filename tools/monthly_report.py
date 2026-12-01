#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monthly_report.py – Solix-Monatsbericht als Excel per E-Mail (GMX).

Liest ausschliesslich die telemetry.db. Pro Tag wird EINE Quelle verwendet:
  1. eigene Messung (power_samples, Netz aus meter_daily/Shelly 3EM), wenn der Tag zu
     mind. 95 % erfasst ist,
  2. sonst die Anker-Tageswerte (Tabelle anker_daily, siehe anker_energy_sync.py),
  3. sonst eigene Messung trotz Luecken (markiert), sonst leer.
Die Quelle steht im Blatt "Tage" bei jedem Tag dabei.

Excel-Inhalt: Übersicht (Kennzahlen + Vormonat/Vorjahresmonat), Tage, Diagramme (Monat),
Jahr JJJJ (alle Monate des Jahres, wird jeden Monat neu erzeugt), Info (Rechenweg/Parameter).

Umgebungsvariablen (/etc/solix/report.env):
  MAIL_USER, MAIL_PASSWORD   GMX-Zugang (vollständige Adresse + Passwort)
  MAIL_TO                    Empfänger, mehrere mit Komma (Default: MAIL_USER)
  MAIL_FROM                  Absender (Default: MAIL_USER)
  SMTP_HOST / SMTP_PORT      Default mail.gmx.net / 587 (STARTTLS)
  STROMPREIS                 €/kWh (Default 0.39)
  EINSPEISEVERGUETUNG        €/kWh (Default 0)
  KAUFPREIS                  € (optional, für Amortisation)
  INBETRIEB                  YYYY-MM-DD (optional, Beginn der Ersparnis-Summe)
  AKKU_KWH                   nutzbare Akkukapazität (optional, für Vollzyklen)
  CO2_KG_PRO_KWH             Default 0.363 (Umweltbundesamt 2024, wie Anker)
  REPORT_DIR                 Ablage der Excel-Dateien
Telegram bei Fehler/Erfolg: BOT_TOKEN, CHAT_ID (/etc/telegram/notify.env)

Aufruf:
  monthly_report.py                       Vormonat erstellen + senden
  monthly_report.py --month 2026-10       bestimmten Monat
  monthly_report.py --dry-run             nur Datei erzeugen + Zusammenfassung zeigen
  monthly_report.py --test-mail           kurze Testmail (prüft GMX-Zugang)
"""

import argparse
import datetime as dt
import os
import smtplib
import sqlite3
import ssl
import statistics
import sys
import traceback
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

def _load_env_files() -> None:
    """KEY=VALUE-Dateien einlesen (wie config.py). Bereits gesetzte Variablen haben Vorrang,
    dadurch funktioniert das Skript auch ohne systemd direkt in der Konsole."""
    for f in (os.getenv("REPORT_ENV_FILE", "/etc/solix/report.env"), "/etc/telegram/notify.env"):
        try:
            for line in Path(f).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                os.environ.setdefault(k.strip(), v)
        except OSError:
            pass  # Datei fehlt / nicht lesbar -> nur Umgebungsvariablen


_load_env_files()

DB_DEFAULT = os.getenv("SOLIX_DB_PATH", "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db")
REPORT_DIR = Path(os.getenv("REPORT_DIR", "/home/solix_pi/projects/solix_monitor/reports"))


def _envf(name: str, default: Optional[float]) -> Optional[float]:
    v = os.getenv(name, "").strip().replace(",", ".")
    try:
        return float(v) if v else default
    except ValueError:
        return default


STROMPREIS = _envf("STROMPREIS", 0.39)
VERGUETUNG = _envf("EINSPEISEVERGUETUNG", 0.0)
KAUFPREIS = _envf("KAUFPREIS", None)
AKKU_KWH = _envf("AKKU_KWH", None)
CO2 = _envf("CO2_KG_PRO_KWH", 0.363)
INBETRIEB = os.getenv("INBETRIEB", "").strip() or None
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pv_forecast as _pvf
    ANLAGE_KWP = _pvf.PV_WP / 1000.0
except Exception:
    ANLAGE_KWP = _envf("PV_WP", 1000.0) / 1000.0

COVERAGE_MIN = 0.95      # ab diesem Erfassungsgrad gilt ein Tag als "eigen" vollständig
SOC_VOLL, SOC_LEER = 98, 10
MONATE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August",
          "September", "Oktober", "November", "Dezember"]
MON_KURZ = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]
WT = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


# ====================================================================== Daten
def _ts(d: dt.date) -> int:
    return int(dt.datetime(d.year, d.month, d.day).timestamp())


def _days(first: dt.date, last: dt.date) -> list[dt.date]:
    return [first + dt.timedelta(days=i) for i in range((last - first).days + 1)]


def _table_exists(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _own(con, first: dt.date, last: dt.date) -> dict:
    """Eigene Minutenwerte je Tag (W-Summen / 60000 = kWh)."""
    out: dict = {}
    if not _table_exists(con, "power_samples"):
        return out
    t0, t1 = _ts(first), _ts(last + dt.timedelta(days=1))
    q = """SELECT date(ts,'unixepoch','localtime') d, COUNT(*),
                  SUM(CASE WHEN pv>0 THEN pv ELSE 0 END),
                  SUM(CASE WHEN consumption>0 THEN consumption ELSE 0 END),
                  SUM(CASE WHEN grid>0 THEN grid ELSE 0 END),
                  SUM(CASE WHEN grid<0 THEN -grid ELSE 0 END), COUNT(grid),
                  SUM(CASE WHEN battery>0 THEN battery ELSE 0 END),
                  SUM(CASE WHEN battery<0 THEN -battery ELSE 0 END),
                  MAX(pv), MIN(CASE WHEN soc>0 THEN soc END), MAX(soc),
                  AVG(CASE WHEN soc>0 THEN soc END)  -- SoC 0 = Messfehler (Cloud beim Neustart)
           FROM power_samples WHERE ts>=? AND ts<? GROUP BY d"""
    for (d, n, pv, cons, imp, exp_, n_grid, chg, dis, peak, smin, smax, savg) in con.execute(q, (t0, t1)):
        out[d] = dict(n=n, pv=pv / 60000, cons=cons / 60000, imp=imp / 60000, exp=exp_ / 60000,
                      n_grid=n_grid, chg=chg / 60000, dis=dis / 60000, peak=peak,
                      soc_min=smin, soc_max=smax, soc_avg=savg, base=None)
    # Grundlast: Median des Hausverbrauchs 0–5 Uhr
    night: dict = {}
    q = """SELECT date(ts,'unixepoch','localtime'), consumption FROM power_samples
           WHERE ts>=? AND ts<? AND consumption IS NOT NULL
             AND CAST(strftime('%H',ts,'unixepoch','localtime') AS INTEGER) < 5"""
    for d, c in con.execute(q, (t0, t1)):
        night.setdefault(d, []).append(c)
    for d, vals in night.items():
        if d in out and len(vals) >= 60:
            out[d]["base"] = statistics.median(vals)
    return out


def _rows(con, table: str, cols: str, first: dt.date, last: dt.date) -> dict:
    if not _table_exists(con, table):
        return {}
    return {r[0]: r[1:] for r in con.execute(
        f"SELECT day, {cols} FROM {table} WHERE day>=? AND day<=?", (first.isoformat(), last.isoformat()))}


def _pos(x):
    return None if x is None else max(x, 0.0)


def load_days(con, first: dt.date, last: dt.date) -> list[dict]:
    own = _own(con, first, last)
    meter = _rows(con, "meter_daily", "import_wh, export_wh", first, last)
    anker = _rows(con, "anker_daily", "solar_kwh, home_usage_kwh, grid_to_home_kwh, solar_to_grid_kwh, "
                  "solar_to_home_kwh, battery_charge_kwh, solar_to_battery_kwh, battery_discharge_kwh, "
                  "battery_to_home_kwh", first, last)
    prog = _rows(con, "pv_forecast", "predicted_kwh", first, last)
    days = []
    for day in _days(first, last):
        ds = day.isoformat()
        exp_min = (_ts(day + dt.timedelta(days=1)) - _ts(day)) / 60
        o = own.get(ds)
        cov = (o["n"] / exp_min) if o else 0.0
        a = anker.get(ds)
        # Anker liefert vor der Inbetriebnahme nur Nullen -> wie "keine Daten" behandeln
        a_ok = a is not None and a[0] is not None and any(v for v in a if v)
        r = dict(day=day, cov=cov, anker_pv=a[0] if a_ok else None,
                 prog=(prog.get(ds) or (None,))[0], peak=None, base=None,
                 soc_min=None, soc_max=None, soc_avg=None)

        if o and (cov >= COVERAGE_MIN or not a_ok):
            r["src"] = "eigen" if cov >= COVERAGE_MIN else f"eigen ({cov:.0%})"
            r.update(pv=o["pv"], cons=o["cons"], chg=o["chg"], dis=o["dis"],
                     peak=o["peak"], base=o["base"], soc_min=o["soc_min"], soc_max=o["soc_max"],
                     soc_avg=o["soc_avg"])
            m = meter.get(ds)
            if m and cov >= COVERAGE_MIN and m[0] is not None:
                r["imp"], r["exp"] = m[0] / 1000, (m[1] or 0) / 1000
            else:
                r["imp"], r["exp"] = o["imp"], o["exp"]
        elif a_ok:
            sol, home, g2h, s2g, s2h, chg, s2b, dis, b2h = a
            r["src"] = "Anker"
            r["pv"] = sol
            r["imp"], r["exp"] = g2h, s2g
            r["cons"] = home if home is not None else (
                None if s2h is None or g2h is None else s2h + (b2h or 0) + g2h)
            r["chg"] = chg if chg is not None else s2b
            r["dis"] = dis if dis is not None else b2h
            if o:  # Zusatzwerte trotzdem aus eigener Messung, soweit vorhanden
                r.update(peak=o["peak"], soc_min=o["soc_min"], soc_max=o["soc_max"], soc_avg=o["soc_avg"])
        else:
            r.update(src="–", pv=None, cons=None, imp=None, exp=None, chg=None, dis=None)

        pv, cons, imp, exp_, chg = r["pv"], r["cons"], r["imp"], r["exp"], r["chg"]
        r["solar_used"] = _pos(cons - imp) if cons is not None and imp is not None else None
        r["self_use"] = _pos(pv - exp_) if pv is not None and exp_ is not None else None
        r["direct"] = (_pos(pv - (chg or 0) - exp_) if pv is not None and exp_ is not None else None)
        r["autarkie"] = (r["solar_used"] / cons) if r["solar_used"] is not None and cons else None
        r["eigenquote"] = (r["self_use"] / pv) if r["self_use"] is not None and pv else None
        days.append(r)
    return days


def _s(days, key):
    vals = [d[key] for d in days if d.get(key) is not None]
    return sum(vals) if vals else None


def aggregate(days: list[dict]) -> dict:
    data = [d for d in days if d["src"] != "–"]
    a = {k: _s(data, k) for k in ("pv", "cons", "imp", "exp", "chg", "dis", "solar_used", "self_use", "direct")}
    a["n_days"] = len(days)
    a["n_data"] = len(data)
    a["n_own"] = sum(1 for d in days if d["src"] == "eigen")
    a["n_anker"] = sum(1 for d in days if d["src"] == "Anker")
    a["n_gap"] = sum(1 for d in days if d["src"].startswith("eigen ("))
    a["n_none"] = len(days) - len(data)
    a["autarkie"] = (a["solar_used"] / a["cons"]) if a["solar_used"] is not None and a["cons"] else None
    a["eigenquote"] = (a["self_use"] / a["pv"]) if a["self_use"] is not None and a["pv"] else None
    a["spar"] = None if a["solar_used"] is None else a["solar_used"] * STROMPREIS + (a["exp"] or 0) * VERGUETUNG
    a["co2"] = None if a["pv"] is None else a["pv"] * CO2
    a["kwh_kwp"] = None if a["pv"] is None else a["pv"] / ANLAGE_KWP
    a["pv_avg"] = None if a["pv"] is None or not a["n_data"] else a["pv"] / a["n_data"]
    a["bat_eff"] = (a["dis"] / a["chg"]) if a["dis"] is not None and a["chg"] else None
    a["zyklen"] = (a["dis"] / AKKU_KWH) if a["dis"] is not None and AKKU_KWH else None
    pvdays = [d for d in data if d.get("pv") is not None]
    a["best"] = max(pvdays, key=lambda d: d["pv"]) if pvdays else None
    a["worst"] = min(pvdays, key=lambda d: d["pv"]) if pvdays else None
    peaks = [d for d in days if d.get("peak") is not None]
    a["peak"] = max(peaks, key=lambda d: d["peak"]) if peaks else None
    bases = [d["base"] for d in days if d.get("base") is not None]
    a["base"] = statistics.mean(bases) if bases else None
    socs = [d for d in days if d.get("soc_min") is not None]
    a["soc_avg"] = statistics.mean(d["soc_avg"] for d in socs) if socs else None
    a["tage_voll"] = sum(1 for d in socs if d["soc_max"] >= SOC_VOLL) if socs else None
    a["tage_leer"] = sum(1 for d in socs if d["soc_min"] <= SOC_LEER) if socs else None
    fc = [d for d in data if d.get("prog") is not None and d.get("pv") is not None]
    a["prog_sum"] = sum(d["prog"] for d in fc) if fc else None
    a["prog_ist"] = sum(d["pv"] for d in fc) if fc else None
    a["prog_mape"] = (statistics.mean(abs(d["prog"] - d["pv"]) / d["pv"] for d in fc if d["pv"] > 0.05)
                      if [d for d in fc if d["pv"] > 0.05] else None)
    a["prog_n"] = len(fc)
    return a


def month_bounds(y: int, m: int) -> tuple[dt.date, dt.date]:
    first = dt.date(y, m, 1)
    nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
    return first, nxt - dt.timedelta(days=1)


def first_data_day(con) -> Optional[dt.date]:
    cands = []
    for table, where in (("anker_daily", "solar_kwh > 0 OR home_usage_kwh > 0"),
                         ("meter_daily", "1"), ("daily_pv", "1")):
        if _table_exists(con, table):
            r = con.execute(f"SELECT MIN(day) FROM {table} WHERE {where}").fetchone()
            if r and r[0]:
                cands.append(dt.date.fromisoformat(r[0]))
    if _table_exists(con, "power_samples"):
        r = con.execute("SELECT MIN(ts) FROM power_samples").fetchone()
        if r and r[0]:
            cands.append(dt.date.fromtimestamp(r[0]))
    return min(cands) if cands else None


# ---------------------------------------------------------------------- Akku (MQTT)
UNIT_CAP_KWH = 1.6            # Solarbank 2 AC und BP1600: je 1,6 kWh
BAT_UNITS = (("Haupteinheit", "soc_main", "temp_main", None),
             ("Zusatzakku 1", "soc_exp1", "temp_exp1", "soh_exp1"),
             ("Zusatzakku 2", "soc_exp2", "temp_exp2", "soh_exp2"))
CAP_NOTE = "aus AKKU_KWH"


def battery_capacity(con) -> None:
    """AKKU_KWH setzen, falls nicht vorgegeben: 1,6 kWh × (1 + Zusatzakkus laut Solarbank)."""
    global AKKU_KWH, CAP_NOTE
    if AKKU_KWH or not _table_exists(con, "device_daily"):
        return
    r = con.execute("SELECT expansion_packs FROM device_daily WHERE expansion_packs IS NOT NULL "
                    "ORDER BY day DESC LIMIT 1").fetchone()
    if r and r[0] is not None:
        AKKU_KWH = UNIT_CAP_KWH * (1 + int(r[0]))
        CAP_NOTE = f"{1 + int(r[0])} × {UNIT_CAP_KWH:.1f} kWh (laut Solarbank {int(r[0])} Zusatzakkus)"


def _stats(vals):
    v = [x for x in vals if x is not None]
    return (min(v), max(v), sum(v) / len(v)) if v else (None, None, None)


CAP_MIN_DSOC = 30          # Entladephase muss mind. 30 %-Punkte SoC umfassen (1-%-Raster -> <= ~3 % Fehler)
CAP_MAX_CHARGE_KWH = 0.02  # waehrend der Phase darf praktisch nicht geladen werden
CAP_MAX_GAP_S = 1800       # Luecken > 30 min beenden eine Phase


def capacity_episodes(con) -> list[dict]:
    """Entladephasen aus battery_samples: Kapazitaet = entladene Energie / SoC-Abnahme.
    Nutzt die Lebenszeit-Zaehler der Solarbank (seit main v2.4.1 alle 10 min gespeichert)."""
    if not _table_exists(con, "battery_samples"):
        return []
    cols = {r[1] for r in con.execute("PRAGMA table_info(battery_samples)")}
    if "discharged_kwh" not in cols:
        return []
    S = con.execute("SELECT ts, soc_total, charged_kwh, discharged_kwh FROM battery_samples "
                    "WHERE soc_total IS NOT NULL AND charged_kwh IS NOT NULL AND discharged_kwh IS NOT NULL "
                    "ORDER BY ts").fetchall()
    eps, i, n = [], 0, len(S)
    while i < n - 1:
        j = i
        while (j + 1 < n and S[j + 1][1] <= S[j][1] and S[j + 1][2] - S[i][2] <= CAP_MAX_CHARGE_KWH
               and S[j + 1][0] - S[j][0] <= CAP_MAX_GAP_S):
            j += 1
        dsoc = S[i][1] - S[j][1]
        e = S[j][3] - S[i][3]
        if dsoc >= CAP_MIN_DSOC and e > 0:
            eps.append(dict(start=dt.datetime.fromtimestamp(S[i][0]), end=dt.datetime.fromtimestamp(S[j][0]),
                            soc_from=S[i][1], soc_to=S[j][1], kwh=e, cap=e / (dsoc / 100.0)))
        i = max(j, i + 1)
    return eps


def load_battery(con, first: dt.date, last: dt.date) -> Optional[dict]:
    """Akku-Auswertung des Monats aus battery_samples, device_daily und power_samples."""
    if not _table_exists(con, "battery_samples"):
        return None
    t0, t1 = _ts(first), _ts(last + dt.timedelta(days=1))
    cols = ("ts", "soc_total", "soc_main", "soc_exp1", "soc_exp2", "temp_main", "temp_exp1",
            "temp_exp2", "soh_exp1", "soh_exp2", "heating_w")
    S = [dict(zip(cols, r)) for r in con.execute(
        f"SELECT {', '.join(cols)} FROM battery_samples WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1))]
    if not S:
        return None
    B: dict = {"n": len(S), "since": dt.datetime.fromtimestamp(S[0]["ts"]),
               "until": dt.datetime.fromtimestamp(S[-1]["ts"])}

    units = []
    for name, ks, kt, kh in BAT_UNITS:
        tmin, tmax, tavg = _stats(x[kt] for x in S)
        smin, smax, _ = _stats(x[ks] for x in S)
        sohs = [x[kh] for x in S if kh and x[kh] is not None]
        units.append(dict(name=name, tmin=tmin, tmax=tmax, tavg=tavg, smin=smin, smax=smax,
                          soh_start=sohs[0] if sohs else None, soh_end=sohs[-1] if sohs else None,
                          soh_min=min(sohs) if sohs else None))
    B["units"] = units

    def spread(x, keys):
        v = [x[k] for k in keys if x[k] is not None]
        return max(v) - min(v) if len(v) >= 2 else None
    tsp = [spread(x, ("temp_main", "temp_exp1", "temp_exp2")) for x in S]
    ssp = [spread(x, ("soc_main", "soc_exp1", "soc_exp2")) for x in S]
    B["temp_spread_max"] = max((v for v in tsp if v is not None), default=None)
    B["soc_spread_max"] = max((v for v in ssp if v is not None), default=None)
    B["heating_h"] = sum(1 for x in S if (x["heating_w"] or 0) > 0) * 10 / 60
    B["n_temp_spread"] = sum(1 for v in tsp if v is not None and v > 5)
    B["n_soc_spread"] = sum(1 for v in ssp if v is not None and v > 10)
    B["n_cold"] = sum(1 for x in S if any((x[k] is not None and x[k] < 0) for k in ("temp_main", "temp_exp1", "temp_exp2")))
    B["n_hot"] = sum(1 for x in S if any((x[k] is not None and x[k] > 45) for k in ("temp_main", "temp_exp1", "temp_exp2")))

    # Tageswerte
    daily: dict = {}
    for x in S:
        daily.setdefault(dt.date.fromtimestamp(x["ts"]), []).append(x)
    B["daily"] = []
    for day in sorted(daily):
        xs = daily[day]
        row = {"day": day, "heating_h": sum(1 for x in xs if (x["heating_w"] or 0) > 0) * 10 / 60}
        for _, ks, kt, _ in BAT_UNITS:
            row[kt + "_min"], row[kt + "_max"], row[kt + "_avg"] = _stats(x[kt] for x in xs)
        row["soc_min"], row["soc_max"], _ = _stats(x["soc_total"] for x in xs if (x["soc_total"] or 0) > 0)
        B["daily"].append(row)

    # Lebenszeit-Zaehler: Stand vor dem Monat (letzter Tag davor) und am Monatsende
    B["counters"] = None
    if _table_exists(con, "device_daily"):
        dcols = ("day", "charged_kwh", "discharged_kwh", "output_kwh", "pv_yield_kwh",
                 "sw_version", "sw_controller", "sw_expansion")
        rows = [dict(zip(dcols, r)) for r in con.execute(
            f"SELECT {', '.join(dcols)} FROM device_daily WHERE day<=? ORDER BY day", (last.isoformat(),))]
        before = [r for r in rows if r["day"] < first.isoformat()]
        inside = [r for r in rows if r["day"] >= first.isoformat()]
        if inside:
            a, e = (before[-1] if before else inside[0]), inside[-1]

            def d(k):
                return None if a[k] is None or e[k] is None else e[k] - a[k]
            soc0, soc1 = S[0]["soc_total"], S[-1]["soc_total"]
            dE = ((soc1 - soc0) / 100 * AKKU_KWH) if (AKKU_KWH and soc0 is not None and soc1 is not None) else 0.0
            c = dict(start_day=a["day"], from_month_start=bool(before), end=e,
                     chg=d("charged_kwh"), dis=d("discharged_kwh"), out=d("output_kwh"), pv=d("pv_yield_kwh"),
                     dE=dE)
            c["cell_eff"] = ((c["dis"] + dE) / c["chg"]) if c["chg"] and c["chg"] > 0.5 and c["dis"] is not None else None
            c["cell_eff_total"] = (e["discharged_kwh"] / e["charged_kwh"]) if e["charged_kwh"] else None
            c["sys_eff"] = ((c["out"] + dE) / c["pv"]) if c["pv"] and c["pv"] > 0.5 and c["out"] is not None else None
            c["cycles_month"] = (c["dis"] / AKKU_KWH) if AKKU_KWH and c["dis"] is not None else None
            c["cycles_total"] = (e["discharged_kwh"] / AKKU_KWH) if AKKU_KWH and e["discharged_kwh"] else None
            B["counters"] = c
        # Firmware-Stände und -Wechsel
        fw, changes = {}, []
        for r in rows:
            for k, lab in (("sw_version", "Haupteinheit"), ("sw_controller", "Controller"),
                           ("sw_expansion", "Zusatzakkus")):
                v = r[k]
                if v is None:
                    continue
                if k in fw and fw[k][0] != v:
                    changes.append((r["day"], lab, fw[k][0], v))
                if k not in fw or fw[k][0] != v:
                    fw[k] = (v, r["day"])
        B["firmware"] = fw
        B["fw_changes"] = changes

    # Vollladungen: SoC (minuetlich) steigt auf >= 99 %, nachdem er unter 95 % war
    n_full, high = 0, None
    if _table_exists(con, "power_samples"):
        for (soc,) in con.execute("SELECT soc FROM power_samples WHERE ts>=? AND ts<? AND soc IS NOT NULL "
                                  "ORDER BY ts", (t0, t1)):
            if soc >= 99 and high is False:
                n_full += 1
            if soc >= 99:
                high = True
            elif soc < 95:
                high = False
    B["full_charges"] = n_full

    # Gemessene Kapazitaet: Median der Entladephasen im Monat + Verlauf je Monat (alle Daten)
    eps = capacity_episodes(con)
    month_eps = [e for e in eps if first <= e["end"].date() <= last]
    B["cap_eps"] = month_eps
    B["cap"] = statistics.median([e["cap"] for e in month_eps]) if month_eps else None
    trend: dict = {}
    for e in eps:
        if e["end"].date() <= last:
            trend.setdefault((e["end"].year, e["end"].month), []).append(e["cap"])
    B["cap_trend"] = [(ym, statistics.median(v), len(v)) for ym, v in sorted(trend.items())]
    return B


def build_data(con, y: int, m: int) -> dict:
    first, last = month_bounds(y, m)
    days = load_days(con, first, last)
    cur = aggregate(days)
    py, pm = (y, m - 1) if m > 1 else (y - 1, 12)
    prev = aggregate(load_days(con, *month_bounds(py, pm)))
    prev_year = aggregate(load_days(con, *month_bounds(y - 1, m)))

    # Jahr: alle 12 Monate (zukuenftige leer)
    year = []
    for mm in range(1, 13):
        if (y, mm) > (y, m):
            year.append(None)
            continue
        year.append(aggregate(load_days(con, *month_bounds(y, mm))))

    # Ersparnis kumuliert seit Inbetriebnahme bis Monatsende des jeweiligen Monats
    start = dt.date.fromisoformat(INBETRIEB) if INBETRIEB else first_data_day(con)
    cum, total = [], 0.0
    if start and start <= last:
        # alles vor dem aktuellen Jahr
        if start < dt.date(y, 1, 1):
            total = aggregate(load_days(con, start, dt.date(y - 1, 12, 31)))["spar"] or 0.0
        for mm in range(1, 13):
            if mm > m:
                cum.append(None)
                continue
            mf, ml = month_bounds(y, mm)
            if ml < start:
                cum.append(None)
                continue
            agg = year[mm - 1] if mf >= start else aggregate(load_days(con, start, ml))
            total += agg["spar"] or 0.0
            cum.append(total)
    else:
        cum = [None] * 12

    # Amortisation: Tempo = Ersparnis der letzten 365 Tage (bzw. seit Start)
    amort = None
    if KAUFPREIS and start:
        w0 = max(start, last - dt.timedelta(days=364))
        last12 = aggregate(load_days(con, w0, last))
        per_day = (last12["spar"] or 0) / max(1, (last - w0).days + 1)
        bisher = total
        rest = max(0.0, KAUFPREIS - bisher)
        eta = (last + dt.timedelta(days=rest / per_day)) if per_day > 0 and rest > 0 else None
        amort = dict(bisher=bisher, rest=rest, eta=eta, quote=bisher / KAUFPREIS)
    return dict(y=y, m=m, first=first, last=last, days=days, cur=cur, prev=prev,
                prev_year=prev_year, year=year, cum=cum, start=start, amort=amort,
                bat=load_battery(con, first, last))


# ====================================================================== Excel
def build_excel(D: dict, path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.chart.layout import Layout, ManualLayout  # noqa: F401
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.drawing.line import LineProperties
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    # Farben (validiert: Paare CVD-sicher, s. Info-Blatt)
    C_SOLAR, C_AKKU, C_EINSP, C_NETZ = "F2A600", "00B894", "F47230", "257DE0"
    C_GRAU, C_TEXT, C_KOPF, C_ZEBRA = "9C9C9C", "191919", "2F3B4C", "F4F6F8"
    F = "Arial"

    def font(**kw):
        kw.setdefault("name", F)
        kw.setdefault("color", C_TEXT)
        return Font(**kw)

    thin = Side(style="thin", color="D9DDE3")
    head_fill = PatternFill("solid", fgColor=C_KOPF)
    sec_fill = PatternFill("solid", fgColor="E8ECF1")
    zebra = PatternFill("solid", fgColor=C_ZEBRA)
    FMT_KWH, FMT_PCT, FMT_EUR, FMT_W = '0.00', '0%', '#,##0.00 "€"', '#,##0'

    y, m, cur = D["y"], D["m"], D["cur"]
    mname = f"{MONATE[m - 1]} {y}"
    wb = Workbook()

    def style_chart(ch, title, ytitle=None):
        ch.title = title
        ch.title.overlay = False
        ch.roundedCorners = False
        ch.visible_cells_only = False   # Kategorien stehen in einer ausgeblendeten Hilfsspalte
        ch.legend.position = "b"
        ch.legend.overlay = False
        ch.x_axis.delete = False
        ch.y_axis.delete = False
        ch.y_axis.majorGridlines.spPr = GraphicalProperties(ln=LineProperties(solidFill="E5E5E5"))
        ch.x_axis.majorTickMark = "none"
        ch.y_axis.majorTickMark = "none"
        ch.y_axis.spPr = GraphicalProperties(ln=LineProperties(noFill=True))
        if ytitle:
            ch.y_axis.title = ytitle
            ch.y_axis.title.overlay = False
        ch.height, ch.width = 7.5, 17

    def bars(ch, colors):
        for s, c in zip(ch.series, colors):
            s.graphicalProperties.solidFill = c
            s.graphicalProperties.line.solidFill = "FFFFFF"   # 2px-Abstand zwischen Segmenten
            s.graphicalProperties.line.width = 12700

    def lines(ch, colors, dashed=()):
        for i, (s, c) in enumerate(zip(ch.series, colors)):
            s.graphicalProperties.line.solidFill = c
            s.graphicalProperties.line.width = 28575
            if i in dashed:
                s.graphicalProperties.line.dashStyle = "dash"
            s.smooth = False
            s.marker.symbol = "none"

    def header(ws, row, labels, widths=None):
        for j, lab in enumerate(labels, 1):
            c = ws.cell(row=row, column=j, value=lab)
            c.font = font(bold=True, color="FFFFFF")
            c.fill = head_fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[row].height = 30
        if widths:
            for j, w in enumerate(widths, 1):
                ws.column_dimensions[get_column_letter(j)].width = w

    # ------------------------------------------------------------ Blatt "Tage"
    wt = wb.active
    wt.title = "Tage"
    cols = [("Datum", None, 12), ("Tag", None, 5), ("Quelle", None, 11),
            ("PV-Erzeugung\nkWh", "pv", 12), ("→ Haus direkt\nkWh", "direct", 12),
            ("→ Akku\nkWh", "chg", 10), ("→ Netz\nkWh", "exp", 10),
            ("Hausverbrauch\nkWh", "cons", 13), ("aus Solar\nkWh", "solar_used", 11),
            ("aus Netz\nkWh", "imp", 10), ("Autarkie", "autarkie", 10), ("Eigen-\nverbrauch", "eigenquote", 10),
            ("Akku entladen\nkWh", "dis", 12), ("PV-Spitze\nW", "peak", 10), ("Grundlast\nW", "base", 10),
            ("SoC min\n%", "soc_min", 9), ("SoC max\n%", "soc_max", 9),
            ("Prognose\nkWh", "prog", 10), ("PV laut Anker\nkWh", "anker_pv", 12)]
    header(wt, 1, [c[0] for c in cols], [c[2] for c in cols])
    fmts = {"autarkie": FMT_PCT, "eigenquote": FMT_PCT, "peak": FMT_W, "base": FMT_W,
            "soc_min": '0', "soc_max": '0'}
    for i, d in enumerate(D["days"], 2):
        wt.cell(row=i, column=1, value=d["day"]).number_format = "DD.MM.YYYY"
        wt.cell(row=i, column=2, value=WT[d["day"].weekday()])
        wt.cell(row=i, column=3, value=d["src"])
        for j, (_, key, _) in enumerate(cols[3:], 4):
            v = d.get(key)
            c = wt.cell(row=i, column=j, value=None if v is None else round(v, 4))
            c.number_format = fmts.get(key, FMT_KWH)
        for j in range(1, len(cols) + 1):
            c = wt.cell(row=i, column=j)
            c.font = font(color=C_GRAU if d["src"] == "–" else C_TEXT)
            c.border = Border(bottom=thin)
            if i % 2:
                c.fill = zebra
    n = len(D["days"])
    tr = n + 2
    wt.cell(row=tr, column=1, value="Summe / Monat").font = font(bold=True)
    sums = {"pv": cur["pv"], "direct": cur["direct"], "chg": cur["chg"], "exp": cur["exp"], "cons": cur["cons"],
            "solar_used": cur["solar_used"], "imp": cur["imp"], "autarkie": cur["autarkie"],
            "eigenquote": cur["eigenquote"], "dis": cur["dis"], "prog": cur["prog_sum"]}
    for j, (_, key, _) in enumerate(cols[3:], 4):
        if key in sums and sums[key] is not None:
            c = wt.cell(row=tr, column=j, value=round(sums[key], 4))
            c.number_format = fmts.get(key, FMT_KWH)
            c.font = font(bold=True)
    for j in range(1, len(cols) + 1):
        wt.cell(row=tr, column=j).border = Border(top=Side(style="medium", color=C_KOPF))
    wt.freeze_panes = "D2"
    wt.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{n + 1}"
    # Hilfsspalte fuer Diagramm-Kategorien (Tag des Monats)
    hc = len(cols) + 2
    wt.cell(row=1, column=hc, value="Tag").font = font(color=C_GRAU)
    for i, d in enumerate(D["days"], 2):
        wt.cell(row=i, column=hc, value=str(d["day"].day)).font = font(color=C_GRAU)
    wt.column_dimensions[get_column_letter(hc)].hidden = True
    cats = Reference(wt, min_col=hc, min_row=2, max_row=n + 1)

    def ref(col_key, ws=wt, maxr=n + 1):
        j = [c[1] for c in cols].index(col_key) + 1
        return Reference(ws, min_col=j, min_row=1, max_row=maxr)

    # ------------------------------------------------------------ Diagramme (Monat)
    def chart_pv_days():
        ch = BarChart()
        ch.type, ch.grouping, ch.overlap, ch.gapWidth = "col", "stacked", 100, 40
        for k in ("direct", "chg", "exp"):
            ch.add_data(ref(k), titles_from_data=True)
        ch.set_categories(cats)
        style_chart(ch, f"PV-Erzeugung je Tag – {mname}", "kWh")
        bars(ch, [C_SOLAR, C_AKKU, C_EINSP])
        for s, t in zip(ch.series, ["direkt ins Haus", "in den Akku", "ins Netz"]):
            from openpyxl.chart.series import SeriesLabel
            s.tx = SeriesLabel(v=t)
        return ch

    def chart_cons_days():
        from openpyxl.chart.series import SeriesLabel
        ch = BarChart()
        ch.type, ch.grouping, ch.overlap, ch.gapWidth = "col", "stacked", 100, 40
        ch.add_data(ref("solar_used"), titles_from_data=True)
        ch.add_data(ref("imp"), titles_from_data=True)
        ch.set_categories(cats)
        style_chart(ch, f"Hausverbrauch je Tag – {mname}", "kWh")
        bars(ch, [C_SOLAR, C_NETZ])
        for s, t in zip(ch.series, ["aus Solar (direkt + Akku)", "aus dem Netz"]):
            s.tx = SeriesLabel(v=t)
        return ch

    def chart_quote_days():
        from openpyxl.chart.series import SeriesLabel
        ch = LineChart()
        ch.add_data(ref("autarkie"), titles_from_data=True)
        ch.add_data(ref("eigenquote"), titles_from_data=True)
        ch.set_categories(cats)
        style_chart(ch, f"Autarkie und Eigenverbrauch je Tag – {mname}")
        ch.y_axis.scaling.min, ch.y_axis.scaling.max = 0, 1
        ch.y_axis.number_format = "0%"
        lines(ch, [C_NETZ, C_EINSP])
        for s, t in zip(ch.series, ["Autarkiegrad", "Eigenverbrauchsquote"]):
            s.tx = SeriesLabel(v=t)
        return ch

    def chart_prog_days():
        from openpyxl.chart.series import SeriesLabel
        ch = BarChart()
        ch.type, ch.grouping, ch.gapWidth = "col", "clustered", 60
        ch.add_data(ref("prog"), titles_from_data=True)
        ch.add_data(ref("pv"), titles_from_data=True)
        ch.set_categories(cats)
        style_chart(ch, f"PV-Prognose und tatsächliche Erzeugung – {mname}", "kWh")
        bars(ch, [C_NETZ, C_SOLAR])
        for s, t in zip(ch.series, ["Prognose", "tatsächlich"]):
            s.tx = SeriesLabel(v=t)
        return ch

    wd = wb.create_sheet("Diagramme")
    wd.sheet_view.showGridLines = False
    wd["A1"] = f"Diagramme {mname}"
    wd["A1"].font = font(bold=True, size=14)
    wd.add_chart(chart_pv_days(), "A3")
    wd.add_chart(chart_cons_days(), "A19")
    wd.add_chart(chart_quote_days(), "A35")
    if cur["prog_n"]:
        wd.add_chart(chart_prog_days(), "A51")

    # ------------------------------------------------------------ Blatt "Jahr"
    wy = wb.create_sheet(f"Jahr {y}")
    ycols = [("Monat", None, 10), ("PV-Erzeugung\nkWh", "pv", 12), ("→ Haus direkt\nkWh", "direct", 12),
             ("→ Akku\nkWh", "chg", 10), ("→ Netz\nkWh", "exp", 10), ("Hausverbrauch\nkWh", "cons", 13),
             ("aus Solar\nkWh", "solar_used", 11), ("aus Netz\nkWh", "imp", 10), ("Autarkie", "autarkie", 10),
             ("Eigen-\nverbrauch", "eigenquote", 10), ("Ersparnis\n€", "spar", 11), ("CO₂ gespart\nkg", "co2", 11),
             ("Ersparnis\nkumuliert €", "cum", 13), ("Kaufpreis\n€", "kauf", 10),
             ("Tage eigen /\nAnker / fehlend", "src", 15)]
    header(wy, 1, [c[0] for c in ycols], [c[2] for c in ycols])
    yfmt = {"autarkie": FMT_PCT, "eigenquote": FMT_PCT, "spar": FMT_EUR, "cum": FMT_EUR,
            "kauf": FMT_EUR, "co2": '0.0'}
    for mm in range(1, 13):
        r = mm + 1
        a = D["year"][mm - 1]
        wy.cell(row=r, column=1, value=MON_KURZ[mm - 1])
        for j, (_, key, _) in enumerate(ycols[1:], 2):
            v = None
            if key == "cum":
                v = D["cum"][mm - 1]
            elif key == "kauf":
                v = KAUFPREIS
            elif a is not None and key == "src":
                v = f"{a['n_own']} / {a['n_anker'] + a['n_gap']} / {a['n_none']}" if a["n_data"] else None
            elif a is not None:
                v = a.get(key)
            c = wy.cell(row=r, column=j, value=round(v, 4) if isinstance(v, float) else v)
            c.number_format = yfmt.get(key, FMT_KWH)
        for j in range(1, len(ycols) + 1):
            c = wy.cell(row=r, column=j)
            c.font = font(bold=(mm == m))
            c.border = Border(bottom=thin)
            if mm % 2:
                c.fill = zebra
    yt = aggregate([d for mm in range(1, m + 1) for d in load_days_cached(D, mm)])
    wy.cell(row=14, column=1, value=f"{y} bisher").font = font(bold=True)
    for j, (_, key, _) in enumerate(ycols[1:], 2):
        v = yt.get(key) if key not in ("cum", "kauf", "src") else None
        if v is not None:
            c = wy.cell(row=14, column=j, value=round(v, 4))
            c.number_format = yfmt.get(key, FMT_KWH)
            c.font = font(bold=True)
    for j in range(1, len(ycols) + 1):
        wy.cell(row=14, column=j).border = Border(top=Side(style="medium", color=C_KOPF))
    wy.freeze_panes = "B2"
    ycats = Reference(wy, min_col=1, min_row=2, max_row=13)

    def yref(key):
        j = [c[1] for c in ycols].index(key) + 1
        return Reference(wy, min_col=j, min_row=1, max_row=13)

    from openpyxl.chart.series import SeriesLabel

    def ychart_bar(keys, names, colors, title):
        ch = BarChart()
        ch.type, ch.grouping, ch.overlap, ch.gapWidth = "col", "stacked", 100, 50
        for k in keys:
            ch.add_data(yref(k), titles_from_data=True)
        ch.set_categories(ycats)
        style_chart(ch, title, "kWh")
        bars(ch, colors)
        for s, t in zip(ch.series, names):
            s.tx = SeriesLabel(v=t)
        return ch

    wy.add_chart(ychart_bar(["direct", "chg", "exp"], ["direkt ins Haus", "in den Akku", "ins Netz"],
                            [C_SOLAR, C_AKKU, C_EINSP], f"PV-Erzeugung je Monat {y}"), "A17")
    wy.add_chart(ychart_bar(["solar_used", "imp"], ["aus Solar", "aus dem Netz"], [C_SOLAR, C_NETZ],
                            f"Hausverbrauch je Monat {y}"), "J17")
    ch = LineChart()
    ch.add_data(yref("autarkie"), titles_from_data=True)
    ch.add_data(yref("eigenquote"), titles_from_data=True)
    ch.set_categories(ycats)
    style_chart(ch, f"Autarkie und Eigenverbrauch je Monat {y}")
    ch.y_axis.scaling.min, ch.y_axis.scaling.max = 0, 1
    ch.y_axis.number_format = "0%"
    lines(ch, [C_NETZ, C_EINSP])
    for s, t in zip(ch.series, ["Autarkiegrad", "Eigenverbrauchsquote"]):
        s.tx = SeriesLabel(v=t)
    wy.add_chart(ch, "A33")
    ch = LineChart()
    ch.add_data(yref("cum"), titles_from_data=True)
    names = ["Ersparnis kumuliert"]
    if KAUFPREIS:
        ch.add_data(yref("kauf"), titles_from_data=True)
        names.append("Kaufpreis")
    ch.set_categories(ycats)
    style_chart(ch, "Ersparnis seit Inbetriebnahme", "€")
    ch.y_axis.scaling.min = 0
    lines(ch, [C_NETZ, C_GRAU], dashed=(1,))
    for s, t in zip(ch.series, names):
        s.tx = SeriesLabel(v=t)
    wy.add_chart(ch, "J33")

    # ------------------------------------------------------------ Blatt "Übersicht"
    wo = wb.create_sheet("Übersicht", 0)
    wo.sheet_view.showGridLines = False
    for col, w in zip("ABCDEF", (34, 14, 14, 14, 8, 3)):
        wo.column_dimensions[col].width = w
    wo["A1"] = f"Solix Monatsbericht {mname}"
    wo["A1"].font = font(bold=True, size=16)
    src = (f"Datenbasis: {cur['n_own']} Tage eigene Messung, {cur['n_anker']} Tage Anker-Cloud"
           + (f", {cur['n_gap']} Tage lückenhaft" if cur["n_gap"] else "")
           + (f", {cur['n_none']} Tage ohne Daten" if cur["n_none"] else ""))
    wo["A2"] = src
    wo["A2"].font = font(color="666666", size=9)
    pm = m - 1 or 12
    header(wo, 4, ["Kennzahl", mname, f"Vormonat\n({MON_KURZ[pm - 1]})",
                   f"Vorjahr\n({MON_KURZ[m - 1]} {y - 1})", "Einheit"])
    P, PY = D["prev"], D["prev_year"]

    def val(a, key):
        if a is None or not a.get("n_data"):
            return None
        v = a.get(key)
        return v

    def day_txt(dd, key, fmt):
        return None if not dd else f"{dd[key]:{fmt}} ({dd['day']:%d.%m.})"

    rows = [
        ("Erzeugung", None),
        ("PV-Erzeugung", "pv", FMT_KWH, "kWh"),
        ("   davon direkt ins Haus", "direct", FMT_KWH, "kWh"),
        ("   davon in den Akku", "chg", FMT_KWH, "kWh"),
        ("   davon ins Netz (Einspeisung)", "exp", FMT_KWH, "kWh"),
        ("Ø Erzeugung pro Tag", "pv_avg", FMT_KWH, "kWh"),
        ("Spezifischer Ertrag", "kwh_kwp", '0.0', "kWh/kWp"),
        ("Verbrauch", None),
        ("Hausverbrauch", "cons", FMT_KWH, "kWh"),
        ("   aus Solar (direkt + Akku)", "solar_used", FMT_KWH, "kWh"),
        ("   aus dem Netz (Netzbezug)", "imp", FMT_KWH, "kWh"),
        ("Grundlast (Ø nachts 0–5 Uhr)", "base", FMT_W, "W"),
        ("Quoten", None),
        ("Autarkiegrad (Selbstversorgung)", "autarkie", FMT_PCT, ""),
        ("Eigenverbrauchsquote", "eigenquote", FMT_PCT, ""),
        ("Akku", None),
        ("Geladen", "chg", FMT_KWH, "kWh"),
        ("Entladen", "dis", FMT_KWH, "kWh"),
        ("Wirkungsgrad (entladen / geladen)", "bat_eff", FMT_PCT, ""),
        ("Vollzyklen", "zyklen", '0.0', ""),
        ("Ø Ladezustand", "soc_avg", '0', "%"),
        (f"Tage voll geladen (≥ {SOC_VOLL} %)", "tage_voll", '0', "Tage"),
        (f"Tage leer (≤ {SOC_LEER} %)", "tage_leer", '0', "Tage"),
        ("Geld und Umwelt", None),
        ("Ersparnis", "spar", FMT_EUR, ""),
        ("CO₂ eingespart", "co2", '0.0', "kg"),
        ("Rekorde und Prognose", None),
        ("Bester Tag", "best", None, "kWh"),
        ("Schwächster Tag", "worst", None, "kWh"),
        ("Höchste PV-Leistung", "peak", None, "W"),
        ("Prognose (Summe der Tage mit Prognose)", "prog_sum", FMT_KWH, "kWh"),
        ("   tatsächlich an diesen Tagen", "prog_ist", FMT_KWH, "kWh"),
        ("   Ø Abweichung pro Tag", "prog_mape", FMT_PCT, ""),
    ]
    r = 5
    for row in rows:
        if row[1] is None:
            c = wo.cell(row=r, column=1, value=row[0])
            c.font = font(bold=True, color=C_KOPF)
            for j in range(1, 6):
                wo.cell(row=r, column=j).fill = sec_fill
            r += 1
            continue
        label, key, fmt, unit = row
        wo.cell(row=r, column=1, value=label).font = font()
        for j, a in enumerate((cur, P, PY), 2):
            if key in ("best", "worst"):
                v = day_txt(a.get(key) if a and a.get("n_data") else None, "pv", ".2f")
            elif key == "peak":
                v = day_txt(a.get(key) if a and a.get("n_data") else None, "peak", ".0f")
            else:
                v = val(a, key)
                v = round(v, 4) if isinstance(v, float) else v
            c = wo.cell(row=r, column=j, value=v if v is not None else "–")
            c.font = font(bold=(j == 2), color=C_TEXT if v is not None else C_GRAU)
            c.alignment = Alignment(horizontal="right")
            if fmt and v is not None:
                c.number_format = fmt
        wo.cell(row=r, column=5, value=unit).font = font(color="666666")
        for j in range(1, 6):
            wo.cell(row=r, column=j).border = Border(bottom=thin)
        r += 1
    if D["amort"]:
        A = D["amort"]
        r += 1
        wo.cell(row=r, column=1, value="Amortisation").font = font(bold=True, color=C_KOPF)
        for j in range(1, 6):
            wo.cell(row=r, column=j).fill = sec_fill
        r += 1
        for label, v, fmt in (("Kaufpreis", KAUFPREIS, FMT_EUR), ("Bisher gespart", A["bisher"], FMT_EUR),
                              ("Davon zurückverdient", A["quote"], FMT_PCT), ("Noch offen", A["rest"], FMT_EUR),
                              ("Voraussichtlich abbezahlt", A["eta"].strftime("%m/%Y") if A["eta"] else
                               ("erreicht ✓" if A["rest"] == 0 else "–"), None)):
            wo.cell(row=r, column=1, value=label).font = font()
            c = wo.cell(row=r, column=2, value=v)
            c.font = font(bold=True)
            c.alignment = Alignment(horizontal="right")
            if fmt:
                c.number_format = fmt
            for j in range(1, 6):
                wo.cell(row=r, column=j).border = Border(bottom=thin)
            r += 1
    r += 1
    note = (f"Ersparnis = Solarstrom selbst genutzt × {STROMPREIS:.2f} €/kWh"
            + (f" + Einspeisung × {VERGUETUNG:.3f} €/kWh" if VERGUETUNG else "")
            + f". CO₂ = PV-Erzeugung × {CO2} kg/kWh. Details im Blatt „Info“.")
    wo.cell(row=r, column=1, value=note).font = font(color="666666", size=9)
    # die zwei wichtigsten Diagramme direkt auf die Übersicht
    c1 = chart_pv_days()
    c1.width, c1.height = 18, 8.5
    wo.add_chart(c1, "G4")
    c2 = chart_cons_days()
    c2.width, c2.height = 18, 8.5
    wo.add_chart(c2, "G22")

    # ------------------------------------------------------------ Blatt "Akku"
    wa = wb.create_sheet("Akku")
    wa.sheet_view.showGridLines = False
    for col, w in zip("ABCDEFGHIJ", (46, 14, 13, 12, 12, 12, 12, 12, 12, 12)):
        wa.column_dimensions[col].width = w
    wa["A1"] = f"Akku {mname}"
    wa["A1"].font = font(bold=True, size=16)
    Bt = D.get("bat")
    if not Bt:
        wa["A3"] = ("Für diesen Monat liegen noch keine Akku-Details vor. "
                    "Sie werden seit dem 27.11.2026 alle 10 Minuten per MQTT erfasst.")
        wa["A3"].font = font(color="666666")
    else:
        wa["A2"] = (f"{Bt['n']} Messungen per MQTT (alle 10 min) vom {Bt['since']:%d.%m. %H:%M} "
                    f"bis {Bt['until']:%d.%m. %H:%M}")
        wa["A2"].font = font(color="666666", size=9)

        def sec(row, title, ncols):
            c = wa.cell(row=row, column=1, value=title)
            c.font = font(bold=True, color=C_KOPF)
            for j in range(1, ncols + 1):
                wa.cell(row=row, column=j).fill = sec_fill
            return row + 1

        def put(row, col, v, fmt=None, bold=False, grey=False):
            c = wa.cell(row=row, column=col, value=("–" if v is None else (round(v, 4) if isinstance(v, float) else v)))
            c.font = font(bold=bold, color=C_GRAU if (v is None or grey) else C_TEXT)
            if fmt and v is not None:
                c.number_format = fmt
            if col > 1:
                # Zahlen rechtsbuendig, Texte linksbuendig (laufen sonst nach links ab)
                c.alignment = Alignment(horizontal="left" if isinstance(v, str) else "right")
            c.border = Border(bottom=thin)
            return c

        r = 4
        r = sec(r, "Einheiten", 9)
        for j, h in enumerate(["Einheit", "SoH Anfang", "SoH Ende", "SoC min", "SoC max",
                               "Temp. min", "Temp. max", "Temp. Ø", "Spanne"], 1):
            c = wa.cell(row=r, column=j, value=h)
            c.font = font(bold=True)
            c.alignment = Alignment(horizontal="left" if j == 1 else "right")
        r += 1
        for u in Bt["units"]:
            put(r, 1, u["name"])
            if u["name"] == "Haupteinheit":
                put(r, 2, "n. v.", grey=True)
                put(r, 3, "n. v.", grey=True)
            else:
                put(r, 2, None if u["soh_start"] is None else u["soh_start"] / 100, FMT_PCT)
                put(r, 3, None if u["soh_end"] is None else u["soh_end"] / 100, FMT_PCT, bold=True)
            put(r, 4, None if u["smin"] is None else u["smin"] / 100, FMT_PCT)
            put(r, 5, None if u["smax"] is None else u["smax"] / 100, FMT_PCT)
            put(r, 6, u["tmin"], '0" °C"')
            put(r, 7, u["tmax"], '0" °C"')
            put(r, 8, u["tavg"], '0.0" °C"')
            put(r, 9, None if u["tmin"] is None else u["tmax"] - u["tmin"], '0" K"')
            r += 1
        c = wa.cell(row=r, column=1, value="n. v. = SoH der Haupteinheit liefert die Solarbank 2 AC nicht verlässlich")
        c.font = font(color="666666", size=9)
        r += 2

        C = Bt.get("counters")
        r = sec(r, "Zyklen und Wirkungsgrad", 9)

        def kv(label, v, fmt=None, note=None):
            nonlocal r
            put(r, 1, label)
            put(r, 2, v, fmt, bold=True)
            if note:
                n_ = wa.cell(row=r, column=3, value=note)
                n_.font = font(color="666666", size=9)
            r += 1

        def rating(e):
            if e is None:
                return None
            return ("auffällig niedrig (< 80 %)" if e < 0.80 else
                    "normal (80–88 %)" if e <= 0.88 else "gut (> 88 %)")
        kv("Nutzbare Kapazität", AKKU_KWH, '0.0" kWh"', CAP_NOTE if AKKU_KWH else "nicht bekannt")
        if C:
            src_txt = ("Vormonatsende" if C["from_month_start"] else f"Beginn der Aufzeichnung ({C['start_day'][8:10]}.{C['start_day'][5:7]}.)")
            kv("In den Akku geladen", C["chg"], '0.00" kWh"', f"ab {src_txt}")
            kv("Aus dem Akku entladen", C["dis"], '0.00" kWh"')
            kv("Vollzyklen im Monat", C["cycles_month"], '0.0',
               None if C["from_month_start"] else f"nur ab {src_txt} – ganzer Monat siehe Übersicht")
            kv("Vollzyklen seit Inbetriebnahme", C["cycles_total"], '0',
               f"aus dem Lebenszeit-Zähler: {C['end']['discharged_kwh']:.0f} kWh entladen" if C["end"]["discharged_kwh"] else None)
            kv("Wirkungsgrad Akkuzellen (Monat)", C["cell_eff"], '0.0%',
               "entladen ÷ geladen, korrigiert um die SoC-Änderung – typisch 94–97 %")
            kv("Wirkungsgrad Akkuzellen (gesamt)", C["cell_eff_total"], '0.0%')
            kv("Wirkungsgrad Solarbank PV → Haus", C["sys_eff"], '0.0%',
               rating(C["sys_eff"]) and f"{rating(C['sys_eff'])} – Ausgabe ans Haus ÷ PV-Ertrag, korrigiert um die SoC-Änderung; gilt, solange nicht aus dem Netz geladen wird")
        else:
            kv("Lebenszeit-Zähler", None, None, "noch keine Zählerstände")
        kv("Vollladungen (SoC ≥ 99 %)", Bt["full_charges"], '0')
        r += 1

        r = sec(r, "Gemessene Kapazität (ganzes System)", 9)
        if Bt.get("cap") is not None:
            kv("Nutzbare Kapazität gemessen", Bt["cap"], '0.00" kWh"',
               f"Median aus {len(Bt['cap_eps'])} Entladephase(n) mit ≥ {CAP_MIN_DSOC} % SoC am Stück")
            kv("im Verhältnis zur Nennkapazität", (Bt["cap"] / AKKU_KWH) if AKKU_KWH else None, '0%',
               "ersetzt näherungsweise den SoH der Haupteinheit – zeigt die Alterung aller drei Einheiten")
            for e_ in Bt["cap_eps"][-6:]:
                ende = f"{e_['end']:%H:%M}" if e_["end"].date() == e_["start"].date() else f"{e_['end']:%d.%m. %H:%M}"
                kv(f"   {e_['start']:%d.%m. %H:%M} – {ende}", e_["cap"], '0.00" kWh"',
                   f"{e_['soc_from']:.0f} → {e_['soc_to']:.0f} %, {e_['kwh']:.2f} kWh entladen")
        else:
            kv("Nutzbare Kapazität gemessen", None, None,
               f"noch keine passende Entladephase (mind. {CAP_MIN_DSOC} % SoC am Stück ohne Laden)")
        if len(Bt.get("cap_trend") or []) >= 1:
            for (yy, mm_), cap_m, n_ in Bt["cap_trend"][-12:]:
                kv(f"   Verlauf {MON_KURZ[mm_ - 1]} {yy}", cap_m, '0.00" kWh"', f"{n_} Phase(n)")
        kv("Stunden mit Akku-Heizung", Bt["heating_h"], '0.0" h"')
        kv("Größter Temperaturunterschied zwischen Einheiten", Bt["temp_spread_max"], '0" K"')
        kv("Größter SoC-Unterschied zwischen Einheiten", None if Bt["soc_spread_max"] is None else Bt["soc_spread_max"] / 100, FMT_PCT)
        r += 1

        r = sec(r, "Firmware", 9)
        for k, lab in (("sw_version", "Haupteinheit"), ("sw_controller", "Controller"), ("sw_expansion", "Zusatzakkus")):
            v = (Bt.get("firmware") or {}).get(k)
            kv(lab, v[0] if v else None, None, f"gesehen seit {v[1][8:10]}.{v[1][5:7]}.{v[1][:4]}" if v else None)
        chg_in_month = [c_ for c_ in Bt.get("fw_changes", []) if c_[0] >= D["first"].isoformat()]
        if chg_in_month:
            for day, lab, old_v, new_v in chg_in_month:
                kv(f"Update {day[8:10]}.{day[5:7]}.", f"{lab}: {old_v} → {new_v}")
        else:
            kv("Updates im Monat", "keine")
        r += 1

        r = sec(r, "Fehler und Auffälligkeiten", 9)
        kv("Fehlercodes", "nicht verfügbar – die Solarbank 2 AC meldet per MQTT keine Fehlercodes")
        kv("Messungen mit > 5 K Temperaturunterschied", Bt["n_temp_spread"], '0', "Einheiten unterschiedlich warm")
        kv("Messungen mit > 10 % SoC-Unterschied", Bt["n_soc_spread"], '0', "Einheiten unterschiedlich voll")
        kv("Messungen unter 0 °C", Bt["n_cold"], '0')
        kv("Messungen über 45 °C", Bt["n_hot"], '0')
        r += 1

        # Tageswerte + Diagramm
        r = sec(r, "Tageswerte", 9)
        hdr = ["Datum", "Haupt Ø °C", "Akku 1 Ø °C", "Akku 2 Ø °C", "min °C", "max °C",
               "SoC min", "SoC max", "Heizung h"]
        for j, h in enumerate(hdr, 1):
            c = wa.cell(row=r, column=j, value=h)
            c.font = font(bold=True)
            c.alignment = Alignment(horizontal="left" if j == 1 else "right")
        hr = r
        r += 1
        for drow in Bt["daily"]:
            mins = [drow[k + "_min"] for _, _, k, _ in BAT_UNITS if drow[k + "_min"] is not None]
            maxs = [drow[k + "_max"] for _, _, k, _ in BAT_UNITS if drow[k + "_max"] is not None]
            put(r, 1, drow["day"], "DD.MM.YYYY")
            put(r, 2, drow["temp_main_avg"], '0.0')
            put(r, 3, drow["temp_exp1_avg"], '0.0')
            put(r, 4, drow["temp_exp2_avg"], '0.0')
            put(r, 5, min(mins) if mins else None, '0')
            put(r, 6, max(maxs) if maxs else None, '0')
            put(r, 7, None if drow["soc_min"] is None else drow["soc_min"] / 100, FMT_PCT)
            put(r, 8, None if drow["soc_max"] is None else drow["soc_max"] / 100, FMT_PCT)
            put(r, 9, drow["heating_h"], '0.0')
            r += 1
        if len(Bt["daily"]) >= 2:
            from openpyxl.chart.series import SeriesLabel
            ch = LineChart()
            for j in (2, 3, 4):
                ch.add_data(Reference(wa, min_col=j, min_row=hr, max_row=r - 1), titles_from_data=True)
            ch.set_categories(Reference(wa, min_col=1, min_row=hr + 1, max_row=r - 1))
            ch.x_axis.number_format = "DD.MM."
            style_chart(ch, f"Temperatur je Einheit (Tages-Ø) – {mname}", "°C")
            lines(ch, [C_NETZ, C_EINSP, C_AKKU])
            for s_, t in zip(ch.series, ["Haupteinheit", "Zusatzakku 1", "Zusatzakku 2"]):
                s_.tx = SeriesLabel(v=t)
            wa.add_chart(ch, "K4")

    # ------------------------------------------------------------ Blatt "Info"
    wi = wb.create_sheet("Info")
    wi.column_dimensions["A"].width = 30
    wi.column_dimensions["B"].width = 95
    info = [
        ("So wird gerechnet", None),
        ("Autarkiegrad", "Anteil des Hausverbrauchs, der aus Solarstrom kam = (Hausverbrauch − Netzbezug) / Hausverbrauch"),
        ("Eigenverbrauchsquote", "Anteil der PV-Erzeugung, der selbst genutzt wurde = (PV − Einspeisung) / PV"),
        ("→ Haus direkt", "PV − Akku-Ladung − Einspeisung (Näherung: der Akku lädt nur aus PV)"),
        ("aus Solar", "Hausverbrauch − Netzbezug (direkt + über den Akku)"),
        ("Ersparnis", f"Solarstrom selbst genutzt × Strompreis ({STROMPREIS:.2f} €/kWh)"
                      + (f" + Einspeisung × {VERGUETUNG:.3f} €/kWh" if VERGUETUNG else "")),
        ("CO₂", f"PV-Erzeugung × {CO2} kg/kWh (Umweltbundesamt 2024, wie in der Anker-App)"),
        ("Grundlast", "Median des Hausverbrauchs zwischen 0 und 5 Uhr, Ø über die Tage des Monats"),
        ("Vollzyklen", "Akku entladen / nutzbare Kapazität" + (f" ({AKKU_KWH:.1f} kWh, {CAP_NOTE})" if AKKU_KWH else
                                                              " – Kapazität nicht bekannt (AKKU_KWH)")),
        ("Akku-Details", "SoC, Temperatur und SoH je Einheit per MQTT direkt von der Solarbank (alle 10 min, "
                         "seit 27.11.2026). Zyklen und Zellen-Wirkungsgrad aus den Lebenszeit-Zählern der Solarbank."),
        ("Gemessene Kapazität", f"Entladephasen mit mind. {CAP_MIN_DSOC} %-Punkten SoC-Abnahme ohne Laden: "
                                "entladene Energie (Zähler der Solarbank) ÷ SoC-Abnahme. Median der Phasen des Monats."),
        ("Spezifischer Ertrag", f"PV-Erzeugung / Anlagenleistung ({ANLAGE_KWP:.2f} kWp)"),
        ("Datenquellen", None),
        ("eigen", f"Minutenwerte des Pi (power_samples), Netz aus dem Shelly 3EM – Tag zu ≥ {COVERAGE_MIN:.0%} erfasst"),
        ("Anker", "Tageswerte aus der Anker-Cloud (anker_daily) – für die Zeit vor dem 24.11.2026 und für Ausfalltage"),
        ("eigen (xx %)", "nur teilweise erfasst und keine Anker-Werte vorhanden – Werte zu niedrig"),
        ("–", "keine Daten"),
        ("Parameter (/etc/solix/report.env)", None),
        ("Strompreis", f"{STROMPREIS:.2f} €/kWh"),
        ("Einspeisevergütung", f"{VERGUETUNG:.3f} €/kWh"),
        ("Kaufpreis", f"{KAUFPREIS:.2f} €" if KAUFPREIS else "nicht eingestellt"),
        ("Ersparnis zählt ab", f"{D['start']:%d.%m.%Y}" if D["start"] else "–"),
        ("Erstellt", f"{dt.datetime.now():%d.%m.%Y %H:%M} auf dem Solix-Pi"),
    ]
    rr = 1
    for k, v in info:
        if v is None:
            rr += 1 if rr > 1 else 0
            c = wi.cell(row=rr, column=1, value=k)
            c.font = font(bold=True, color=C_KOPF)
        else:
            wi.cell(row=rr, column=1, value=k).font = font(bold=True)
            c = wi.cell(row=rr, column=2, value=v)
            c.font = font()
            c.alignment = Alignment(wrap_text=True, vertical="top")
        rr += 1

    for ws in wb.worksheets:
        ws.sheet_properties.tabColor = {"Übersicht": C_SOLAR, "Tage": C_NETZ, "Diagramme": C_AKKU,
                                        "Akku": C_EINSP}.get(ws.title)
    wb.active = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


_DAY_CACHE: dict = {}


def load_days_cached(D: dict, mm: int) -> list[dict]:
    return _DAY_CACHE.get((D["y"], mm), [])


# ====================================================================== Mail
def _de(v, fmt=".1f"):
    return "–" if v is None else f"{v:{fmt}}".replace(".", ",")


def summary_lines(D: dict) -> list[tuple[str, str]]:
    c = D["cur"]
    pct = lambda v: "–" if v is None else f"{v * 100:.0f} %"  # noqa: E731
    out = [
        ("PV-Erzeugung", f"{_de(c['pv'])} kWh"),
        ("Hausverbrauch", f"{_de(c['cons'])} kWh"),
        ("aus Solar / aus dem Netz", f"{_de(c['solar_used'])} / {_de(c['imp'])} kWh"),
        ("Einspeisung", f"{_de(c['exp'])} kWh"),
        ("Autarkiegrad", pct(c["autarkie"])),
        ("Eigenverbrauchsquote", pct(c["eigenquote"])),
        ("Ersparnis", f"{_de(c['spar'], '.2f')} €"),
        ("CO₂ eingespart", f"{_de(c['co2'])} kg"),
    ]
    if c["best"]:
        out.append(("Bester Tag", f"{c['best']['day']:%d.%m.} mit {_de(c['best']['pv'], '.2f')} kWh"))
    B = D.get("bat")
    if B:
        sohs = [u["soh_end"] for u in B["units"] if u["soh_end"] is not None]
        parts = []
        if sohs:
            parts.append("SoH " + "/".join(f"{v:.0f}" for v in sohs) + " %")
        if B.get("cap") is not None:
            parts.append(f"Kapazität {B['cap']:.2f} kWh".replace(".", ","))
        if B.get("counters") and B["counters"].get("cycles_total"):
            parts.append(f"{B['counters']['cycles_total']:.0f} Vollzyklen gesamt")
        tmax = [u["tmax"] for u in B["units"] if u["tmax"] is not None]
        tmin = [u["tmin"] for u in B["units"] if u["tmin"] is not None]
        if tmax:
            parts.append(f"{min(tmin):.0f}–{max(tmax):.0f} °C")
        if parts:
            out.append(("Akku", " · ".join(parts)))
    p = D["prev"]
    if p.get("n_data") and p.get("pv") and c.get("pv") is not None:
        out.append(("PV ggü. Vormonat", f"{(c['pv'] / p['pv'] - 1) * 100:+.0f} %"))
    if D["amort"]:
        a = D["amort"]
        out.append(("Amortisation", f"{a['quote'] * 100:.0f} % zurückverdient"
                    + (f", voraussichtlich {a['eta']:%m/%Y}" if a["eta"] else "")))
    return out


def build_mail(D: dict, xlsx: Path) -> EmailMessage:
    user = os.getenv("MAIL_USER", "").strip()
    sender = os.getenv("MAIL_FROM", "").strip() or user
    to = [a.strip() for a in (os.getenv("MAIL_TO", "") or user).split(",") if a.strip()]
    mname = f"{MONATE[D['m'] - 1]} {D['y']}"
    c = D["cur"]
    lines = summary_lines(D)
    quelle = (f"{c['n_own']} Tage eigene Messung, {c['n_anker']} Tage Anker-Cloud"
              + (f", {c['n_gap']} Tage lückenhaft" if c["n_gap"] else "")
              + (f", {c['n_none']} Tage ohne Daten" if c["n_none"] else ""))

    text = [f"Solix Monatsbericht {mname}", ""] + [f"{k}: {v}" for k, v in lines] + [
        "", f"Datenbasis: {quelle}", "Alle Details und Diagramme in der Excel-Datei im Anhang."]
    rows = "".join(
        f'<tr><td style="padding:6px 16px 6px 0;color:#555">{k}</td>'
        f'<td style="padding:6px 0;font-weight:bold;text-align:right">{v}</td></tr>' for k, v in lines)
    html = f"""<!DOCTYPE html><html><body style="font-family:Arial,Helvetica,sans-serif;color:#191919;margin:0;padding:16px">
<div style="max-width:520px">
<div style="border-left:6px solid #F2A600;padding:4px 0 4px 12px;margin-bottom:12px">
<div style="font-size:13px;color:#666">Solix Monatsbericht</div>
<div style="font-size:22px;font-weight:bold">{mname}</div></div>
<table style="border-collapse:collapse;font-size:15px;width:100%">{rows}</table>
<p style="font-size:12px;color:#666;margin-top:16px">Datenbasis: {quelle}.<br>
Alle Details, Tageswerte und Diagramme (Monat und Jahresbilanz {D['y']}) in der Excel-Datei im Anhang.</p>
</div></body></html>"""

    msg = EmailMessage()
    msg["Subject"] = f"☀️ Solix Monatsbericht {mname}"
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content("\n".join(text))
    msg.add_alternative(html, subtype="html")
    msg.add_attachment(xlsx.read_bytes(), maintype="application",
                       subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=xlsx.name)
    return msg


def send_mail(msg: EmailMessage) -> None:
    user = os.getenv("MAIL_USER", "").strip()
    pw = os.getenv("MAIL_PASSWORD", "")
    if not user or not pw:
        raise RuntimeError("MAIL_USER oder MAIL_PASSWORD fehlt (/etc/solix/report.env)")
    host = os.getenv("SMTP_HOST", "mail.gmx.net")
    port = int(os.getenv("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as s:
            s.login(user, pw)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls(context=ctx)
            s.login(user, pw)
            s.send_message(msg)


def send_telegram(text: str) -> None:
    token, chat = os.getenv("BOT_TOKEN", "").strip(), os.getenv("CHAT_ID", "").strip()
    if not token or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20)
    except Exception as e:
        print(f"Telegram fehlgeschlagen: {e}", flush=True)


# ====================================================================== main
def main() -> None:
    p = argparse.ArgumentParser(description="Solix-Monatsbericht (Excel per E-Mail)")
    p.add_argument("--db-path", default=DB_DEFAULT)
    p.add_argument("--month", help="YYYY-MM (Default: Vormonat)")
    p.add_argument("--out", help="Ausgabedatei (Default: REPORT_DIR/Solix_YYYY-MM.xlsx)")
    p.add_argument("--dry-run", action="store_true", help="nur Datei erzeugen, nichts senden")
    p.add_argument("--test-mail", action="store_true", help="kurze Testmail ohne Anhang senden")
    args = p.parse_args()

    if args.test_mail:
        msg = EmailMessage()
        user = os.getenv("MAIL_USER", "").strip()
        msg["Subject"], msg["From"] = "Solix Testmail", os.getenv("MAIL_FROM", "").strip() or user
        msg["To"] = os.getenv("MAIL_TO", "").strip() or user
        msg.set_content("Der Solix-Pi kann Mails verschicken. ✓")
        send_mail(msg)
        print(f"✅ Testmail an {msg['To']} gesendet")
        return

    if args.month:
        y, m = map(int, args.month.split("-"))
    else:
        t = dt.date.today().replace(day=1) - dt.timedelta(days=1)
        y, m = t.year, t.month
    mname = f"{MONATE[m - 1]} {y}"
    out = Path(args.out) if args.out else REPORT_DIR / f"Solix_{y}-{m:02d}.xlsx"

    try:
        con = sqlite3.connect(f"file:{args.db_path}?mode=ro", uri=True, timeout=30)
        try:
            battery_capacity(con)
            for mm in range(1, m + 1):
                _DAY_CACHE[(y, mm)] = load_days(con, *month_bounds(y, mm))
            D = build_data(con, y, m)
        finally:
            con.close()
        if not D["cur"]["n_data"]:
            raise RuntimeError(f"keine Daten für {mname}")
        build_excel(D, out)
        print(f"📄 {out}")
        for k, v in summary_lines(D):
            print(f"  {k:<28} {v}")
        c = D["cur"]
        print(f"  Datenbasis: {c['n_own']} eigen, {c['n_anker']} Anker, {c['n_gap']} lückenhaft, {c['n_none']} ohne")
        if args.dry_run:
            print("(dry-run – nichts gesendet)")
            return
        send_mail(build_mail(D, out))
        print(f"✅ Mail gesendet an {os.getenv('MAIL_TO') or os.getenv('MAIL_USER')}")
        send_telegram(f"📊 Solix-Monatsbericht {mname} per Mail verschickt.\n"
                      f"PV {_de(c['pv'])} kWh · Autarkie {_de((c['autarkie'] or 0) * 100, '.0f')} % · "
                      f"Ersparnis {_de(c['spar'], '.2f')} €")
    except Exception as e:
        traceback.print_exc()
        if not args.dry_run:
            send_telegram(f"❌ Solix-Monatsbericht {mname} fehlgeschlagen:\n{type(e).__name__}: {e}\n\n"
                          f"Details: journalctl -u solix-monthly-report")
        sys.exit(1)


if __name__ == "__main__":
    main()