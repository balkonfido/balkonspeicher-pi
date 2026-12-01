#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""daily_summary.py – Solix-Tageszusammenfassung per Telegram.

Liest ausschliesslich die SQLite-DB (telemetry.db) und schickt eine kurze Bilanz:
  - PV-Ertrag (Anker-Statistik + eigene Rechnung) inkl. Vergleich zum Vortag
  - Akku: SoC min / max / aktuell
  - Netz: Bezug / Einspeisung (saldiert, aus dem Shelly 3EM)
  - Spitzenleistung PV, Durchschnitt Hausverbrauch
  - NEU: PV-Prognose fuer morgen (Open-Meteo, Einstrahlung auf Modulebene) mit
    Selbstkalibrierung: Prognose vs. tatsaechlicher Anker-Ertrag der letzten Tage
    (Tabelle pv_forecast, 1 Zeile pro Tag)

Umgebungsvariablen (wie beim Tageszitat):
  BOT_TOKEN   Telegram Bot Token
  CHAT_ID     Ziel-Chat-ID
PV-Anlage/Standort/Wettermodell: siehe tools/pv_forecast.py (gemeinsam mit dem E-Paper)

Aufruf:
  python3 daily_summary.py                 # heute, senden
  python3 daily_summary.py --dry-run       # nur anzeigen, nichts senden
  python3 daily_summary.py --date 2026-11-23 --dry-run
"""

import argparse
import asyncio
import datetime as dt
import os
import sqlite3
from typing import Optional

DB_DEFAULT = os.getenv("SOLIX_DB_PATH", "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db")

WOCHENTAGE = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]

# PV-Prognose: gemeinsames Modul mit dem E-Paper (Standort, Anlage, Modell, Kalibrierung)
import pv_forecast as pvf  # noqa: E402  (liegt im selben Ordner tools/)


# ---------------------------------------------------------------- DB-Helfer
def _q(con: sqlite3.Connection, sql: str, params: tuple = ()) -> Optional[tuple]:
    try:
        return con.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None  # z.B. Tabelle existiert (noch) nicht


def _day_window(day: dt.date) -> tuple[int, int]:
    start = dt.datetime(day.year, day.month, day.day)
    return int(start.timestamp()), int((start + dt.timedelta(days=1)).timestamp())


def load_day(con: sqlite3.Connection, day: dt.date) -> dict:
    """Alle Kennzahlen eines Tages; fehlende Werte sind None."""
    t0, t1 = _day_window(day)
    d = {"day": day}

    r = _q(con, "SELECT pv_anker_kwh, pv_own_kwh FROM daily_pv WHERE day = ?", (day.isoformat(),))
    d["pv_anker"], d["pv_own"] = (r if r else (None, None))
    if d["pv_own"] is None:  # Fallback: letzter Tagesertrag aus run_log
        r = _q(con, "SELECT daily_kwh FROM run_log WHERE ts >= ? AND ts < ? AND daily_kwh IS NOT NULL "
                    "ORDER BY ts DESC LIMIT 1", (t0, t1))
        d["pv_own"] = r[0] if r else None

    r = _q(con, "SELECT MIN(soc), MAX(soc), COUNT(*) FROM soc_samples WHERE ts >= ? AND ts < ?", (t0, t1))
    d["soc_min"], d["soc_max"], d["soc_n"] = (r if r and r[2] else (None, None, 0))
    r = _q(con, "SELECT soc, ts FROM soc_samples WHERE ts >= ? AND ts < ? ORDER BY ts DESC LIMIT 1", (t0, t1))
    d["soc_last"], d["soc_last_ts"] = (r if r else (None, None))

    r = _q(con, "SELECT import_wh, export_wh FROM meter_daily WHERE day = ?", (day.isoformat(),))
    d["grid_imp_kwh"], d["grid_exp_kwh"] = ((r[0] / 1000.0, r[1] / 1000.0) if r else (None, None))

    r = _q(con, "SELECT MAX(pv), AVG(consumption), COUNT(*) FROM power_samples WHERE ts >= ? AND ts < ?",
           (t0, t1))
    d["pv_peak_w"], d["cons_avg_w"], d["power_n"] = (r if r and r[2] else (None, None, 0))
    return d


def forecast_tomorrow(db_path: str, today: dict, save: bool) -> dict:
    """Prognose fuer morgen erstellen, heutigen Istwert fuer die Kalibrierung nachtragen."""
    day = today["day"]
    tomorrow = day + dt.timedelta(days=1)
    res = {"ok": False, "today_pred": None, "today_actual": best_pv(today)}

    gti = pvf.clean(pvf.fetch_gti(tomorrow))
    if save:
        con = sqlite3.connect(db_path, timeout=10)
        pvf.ensure_table(con)
    else:  # --dry-run: nur lesen, nichts anlegen
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        r = _q(con, "SELECT predicted_kwh FROM pv_forecast WHERE day = ?", (day.isoformat(),))
        res["today_pred"] = r[0] if r else None
        if save and today["pv_anker"] is not None:
            con.execute("UPDATE pv_forecast SET actual_kwh = ? WHERE day = ?",
                        (today["pv_anker"], day.isoformat()))
        factor, n, source = pvf.calibration_factor(con, tomorrow)
        if gti:
            raw = pvf.raw_kwh(gti)
            res.update(ok=True, raw=raw, factor=factor, calib_days=n, calib_source=source,
                       predicted=raw * factor, window=pvf.best_window(gti))
            if save:
                con.execute(
                    "INSERT INTO pv_forecast(day, raw_kwh, factor, predicted_kwh, created_ts) "
                    "VALUES(?, ?, ?, ?, strftime('%s','now')) ON CONFLICT(day) DO UPDATE SET "
                    "raw_kwh=excluded.raw_kwh, factor=excluded.factor, "
                    "predicted_kwh=excluded.predicted_kwh, created_ts=excluded.created_ts",
                    (tomorrow.isoformat(), raw, factor, raw * factor),
                )
        if save:
            con.commit()
    finally:
        con.close()
    return res


def forecast_lines(fc: dict) -> list[str]:
    lines = []
    if fc.get("ok"):
        pred = fc["predicted"]
        txt = f"🌤 Morgen: ca. {_kwh(pred)} erwartet"
        if pred < 0.15:
            txt = f"☁️ Morgen: kaum Sonne (ca. {_kwh(pred)})"
        elif fc.get("window"):
            a, b = fc["window"]
            txt += f" · beste Zeit {a}–{b} Uhr"
        lines.append(txt)
        if fc.get("calib_source") == "start":
            lines.append(f"     (lernt noch: {fc['calib_days']}/{pvf.CALIB_MIN_DAYS} Tage Vergleichsdaten)")
    else:
        lines.append("🌤 Morgen: Prognose gerade nicht verfügbar")
    if fc.get("today_pred") is not None and fc.get("today_actual") is not None:
        lines.append(f"     Prognose für heute war {_kwh(fc['today_pred'])}, "
                     f"tatsächlich {_kwh(fc['today_actual'])}")
    return lines


# ---------------------------------------------------------------- Text
def _num(v: float, fmt: str = ".2f") -> str:
    """Zahl im deutschen Format (Komma)."""
    return format(v, fmt).replace(".", ",")


def _kwh(v: Optional[float]) -> str:
    return f"{_num(v)} kWh" if v is not None else "–"


def _delta(today: Optional[float], yesterday: Optional[float]) -> str:
    if today is None or yesterday is None:
        return ""
    diff = today - yesterday
    arrow = "▲" if diff > 0.005 else ("▼" if diff < -0.005 else "＝")
    return f" ({arrow} {_num(diff, '+.2f')} ggü. gestern)"


def best_pv(d: dict) -> Optional[float]:
    return d["pv_anker"] if d["pv_anker"] is not None else d["pv_own"]


def build_message(today: dict, yesterday: dict, forecast: Optional[dict] = None) -> str:
    day: dt.date = today["day"]
    lines = [f"☀️ Solix-Tagesbilanz {WOCHENTAGE[day.weekday()]}, {day:%d.%m.%Y}", ""]

    # PV
    pv = best_pv(today)
    lines.append(f"🔆 PV-Ertrag: {_kwh(pv)}{_delta(pv, best_pv(yesterday))}")
    if today["pv_anker"] is not None and today["pv_own"] is not None:
        lines.append(f"     Anker {_kwh(today['pv_anker'])} · eigene Rechnung {_kwh(today['pv_own'])}")
    if today["pv_peak_w"]:
        lines.append(f"     Spitze: {int(today['pv_peak_w'])} W")

    # Akku
    if today["soc_n"]:
        jetzt = f"{today['soc_last']:.0f} %" if today["soc_last"] is not None else "–"
        lines.append(f"🔋 Akku: min {today['soc_min']:.0f} % · max {today['soc_max']:.0f} % · jetzt {jetzt}")
    else:
        lines.append("🔋 Akku: keine Daten")

    # Netz
    if today["grid_imp_kwh"] is not None:
        lines.append(f"🔌 Netz: Bezug {_kwh(today['grid_imp_kwh'])}"
                     f"{_delta(today['grid_imp_kwh'], yesterday['grid_imp_kwh'])}")
        lines.append(f"     Einspeisung {_kwh(today['grid_exp_kwh'])}")
    else:
        lines.append("🔌 Netz: noch keine Daten")

    # Haus
    if today["cons_avg_w"] is not None:
        lines.append(f"🏠 Hausverbrauch Ø {today['cons_avg_w']:.0f} W")

    # Prognose morgen
    if forecast is not None:
        lines.append("")
        lines.extend(forecast_lines(forecast))

    # Datenqualitaet: fehlen viele Minuten, Hinweis geben
    t0, t1 = _day_window(day)
    expected = max(1, int((min(t1, dt.datetime.now().timestamp()) - t0) // 60))
    if today["power_n"] and today["power_n"] < 0.9 * expected:
        lines.append("")
        lines.append(f"ℹ️ Datenlücken: {today['power_n']} von {expected} Minuten erfasst")

    return "\n".join(lines)


# ---------------------------------------------------------------- Senden
async def send_telegram(text: str) -> None:
    from telegram import Bot  # erst hier importieren, damit --dry-run ohne Lib geht

    token = os.getenv("BOT_TOKEN", "").strip()
    chat_id = os.getenv("CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("BOT_TOKEN oder CHAT_ID fehlt (Umgebungsvariablen)")
    await Bot(token=token).send_message(chat_id=chat_id, text=text)


def main() -> None:
    p = argparse.ArgumentParser(description="Solix-Tageszusammenfassung per Telegram")
    p.add_argument("--db-path", default=DB_DEFAULT)
    p.add_argument("--date", default=None, help="Tag YYYY-MM-DD (Default: heute)")
    p.add_argument("--dry-run", action="store_true",
                   help="Nur ausgeben, nicht senden, nichts speichern")
    p.add_argument("--no-forecast", action="store_true", help="Ohne PV-Prognose")
    args = p.parse_args()

    day = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
    con = sqlite3.connect(f"file:{args.db_path}?mode=ro", uri=True, timeout=10)
    try:
        today, yesterday = load_day(con, day), load_day(con, day - dt.timedelta(days=1))
    finally:
        con.close()

    forecast = None
    if not args.no_forecast:
        # gespeichert wird nur im echten Lauf fuer heute (nicht bei --dry-run / --date)
        save = not args.dry_run and day == dt.date.today()
        try:
            forecast = forecast_tomorrow(args.db_path, today, save=save)
        except Exception as e:  # Prognose darf die Tagesbilanz nie verhindern
            print(f"Prognose fehlgeschlagen: {e}", flush=True)
            forecast = {"ok": False}

    text = build_message(today, yesterday, forecast)

    print(text, flush=True)
    if not args.dry_run:
        asyncio.run(send_telegram(text))
        print("✅ Telegram-Nachricht gesendet", flush=True)


if __name__ == "__main__":
    main()