#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pv_forecast.py – gemeinsame PV-Prognose fuer Tagesbilanz (daily_summary.py) und E-Paper (KEY2).

Datenquelle: Open-Meteo, Variable global_tilted_irradiance = Einstrahlung direkt auf die
Modulebene (W/m², Mittel der VORANGEGANGENEN Stunde). Daraus:
  Leistung [W] = GTI / 1000 W/m² × Wp × Performance-Ratio × Kalibrierfaktor
Der Kalibrierfaktor wird aus der Tabelle pv_forecast gelernt (Prognose vs. Anker-Istwert).

Einstellungen (Umgebungsvariablen ueberschreiben die Defaults):
  PV_LAT / PV_LON   Standort (Default: Mitte Deutschlands – bitte eigenen Standort setzen)
  PV_WP             Modulleistung gesamt in Wp (Default 1000 = 2 × 500 Wp)
  PV_TILT           Neigung: 0 = flach, 90 = senkrecht (Default 35, Annahme)
  PV_AZIMUTH        Ausrichtung: 0 = Sued, -90 = Ost, 90 = West (Default 45 = Suedwest)
  PV_MODEL          Wettermodell (Default meteoswiss_icon_seamless); "" = Open-Meteo-Automatik,
                    Alternative z.B. dwd_icon_d2 (siehe --compare-models)

Kommandozeile (zum Testen auf dem Pi):
  python3 tools/pv_forecast.py                    Prognose heute + morgen anzeigen
  python3 tools/pv_forecast.py --compare-models   Wettermodelle fuer morgen vergleichen
"""

import argparse
import datetime as dt
import json
import os
import sqlite3
import urllib.parse
import urllib.request
from typing import Optional

PV_LAT = float(os.getenv("PV_LAT", "51.16"))       # Beispiel: Mitte Deutschlands – PV_LAT/PV_LON setzen!
PV_LON = float(os.getenv("PV_LON", "10.45"))
PV_WP = float(os.getenv("PV_WP", "1000"))          # 2 x 500 Wp
PV_TILT = float(os.getenv("PV_TILT", "35"))        # Annahme – Kalibrierung gleicht aus
PV_AZIMUTH = float(os.getenv("PV_AZIMUTH", "45"))  # Suedwest
# Modellvergleich 25.11.2026 fuer Beispielort (morgen, unkalibriert): ICON-D2 0,43 · CH2 0,46 ·
# seamless 0,46 · CH1 0,47 (nur 33 h) · ICON-EU 0,26 · ECMWF 0,72 kWh -> feine Modelle einig.
# MeteoSchweiz seamless: CH1 (~1 km) fuer die naechsten Stunden, dann CH2 (~2 km). Leer = Automatik.
PV_MODEL = os.getenv("PV_MODEL", "meteoswiss_icon_seamless").strip()
PV_TZ = "Europe/Berlin"

PERF_RATIO = 0.85           # Grundverluste (Temperatur, Kabel, Wechselrichter)
CALIB_DAYS = 14             # Kalibrierung ueber die letzten N Tage (gleitend)
CALIB_MIN_RAW_KWH = 0.3     # sehr dunkle Tage nicht zur Kalibrierung nutzen
CALIB_MIN_DAYS = 3          # vorher: zuletzt gelernter Faktor bzw. 1.0
CALIB_LIMITS = (0.3, 1.5)

DB_DEFAULT = os.getenv("SOLIX_DB_PATH", "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db")

COMPARE_MODELS = [
    "",                          # Open-Meteo-Automatik (best_match)
    "dwd_icon_d2",               # DWD, ~2 km, 2 Tage
    "dwd_icon_eu",               # DWD, ~7 km, 5 Tage
    "meteoswiss_icon_ch1",       # MeteoSchweiz, ~1 km, 33 h
    "meteoswiss_icon_ch2",       # MeteoSchweiz, ~2 km, 120 h
    "meteoswiss_icon_seamless",  # MeteoSchweiz kombiniert
    "ecmwf_ifs025",              # ECMWF, ~25 km
]


# ---------------------------------------------------------------- Abruf
def fetch_gti(day: dt.date, model: Optional[str] = None, timeout: int = 20
              ) -> list[tuple[int, Optional[float]]]:
    """Stuendliche Einstrahlung auf die Modulebene fuer 'day'.
    Rueckgabe: [(Stunde als Endzeit 0..23, W/m² oder None)], leer bei Fehler."""
    model = PV_MODEL if model is None else model
    params = {
        "latitude": PV_LAT, "longitude": PV_LON,
        "hourly": "global_tilted_irradiance",
        "tilt": PV_TILT, "azimuth": PV_AZIMUTH,
        "timezone": PV_TZ,
        "start_date": day.isoformat(), "end_date": day.isoformat(),
    }
    if model:
        params["models"] = model
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            h = json.load(r).get("hourly") or {}
    except Exception:
        return []
    out = []
    for t, v in zip(h.get("time") or [], h.get("global_tilted_irradiance") or []):
        try:
            hour = dt.datetime.fromisoformat(t).hour
        except (TypeError, ValueError):
            continue
        out.append((hour, None if v is None else max(0.0, float(v))))
    return out


def clean(gti: list[tuple[int, Optional[float]]]) -> list[tuple[int, float]]:
    """Fehlende Werte (Modell reicht nicht so weit) als 0 behandeln."""
    return [(h, v or 0.0) for h, v in gti]


# ---------------------------------------------------------------- Rechnen
def raw_kwh(gti: list[tuple[int, float]]) -> float:
    """Unkalibrierter Tagesertrag: Σ W/m²·h / 1000 W/m² × kWp × Performance-Ratio."""
    return sum(v for _, v in gti) / 1000.0 * (PV_WP / 1000.0) * PERF_RATIO


def hourly_power_w(gti: list[tuple[int, float]], factor: float = 1.0) -> list[tuple[int, float]]:
    """Erwartete mittlere PV-Leistung je Stunde in W (Label h = Stunde h-1 bis h)."""
    return [(h, v / 1000.0 * PV_WP * PERF_RATIO * factor) for h, v in gti]


def best_window(gti: list[tuple[int, float]], share: float = 0.6) -> Optional[tuple[int, int]]:
    """Zusammenhaengendes Fenster um die sonnigste Stunde mit >= share des Maximums."""
    if not gti:
        return None
    peak_i = max(range(len(gti)), key=lambda i: gti[i][1])
    peak = gti[peak_i][1]
    if peak <= 0:
        return None
    lo = hi = peak_i
    while lo > 0 and gti[lo - 1][1] >= share * peak:
        lo -= 1
    while hi < len(gti) - 1 and gti[hi + 1][1] >= share * peak:
        hi += 1
    return gti[lo][0] - 1, gti[hi][0]


# ---------------------------------------------------------------- Kalibrierung (DB)
def ensure_table(con: sqlite3.Connection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS pv_forecast(
          day           TEXT PRIMARY KEY, -- Prognosetag 'YYYY-MM-DD'
          raw_kwh       REAL,             -- unkalibrierte Prognose
          factor        REAL,             -- verwendeter Kalibrierfaktor
          predicted_kwh REAL,             -- gemeldete Prognose (raw * factor)
          actual_kwh    REAL,             -- tatsaechlicher Ertrag (Anker), abends nachgetragen
          created_ts    INTEGER
        );
        """
    )


def calibration_factor(con: sqlite3.Connection, before: dt.date) -> tuple[float, int, str]:
    """Faktor = Σ Ist / Σ Roh der letzten CALIB_DAYS Tage (Tage mit Roh >= CALIB_MIN_RAW_KWH).
    Zu wenig Daten (z.B. trübe Wochen): zuletzt gelernter Faktor, sonst 1.0.
    Rueckgabe: (Faktor, genutzte Tage, Quelle 'gelernt'|'zuletzt'|'start')."""
    start = (before - dt.timedelta(days=CALIB_DAYS)).isoformat()
    try:
        rows = con.execute(
            "SELECT raw_kwh, actual_kwh FROM pv_forecast WHERE day >= ? AND day < ? "
            "AND actual_kwh IS NOT NULL AND raw_kwh >= ?",
            (start, before.isoformat(), CALIB_MIN_RAW_KWH),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    if len(rows) >= CALIB_MIN_DAYS:
        f = sum(a for _, a in rows) / sum(r for r, _ in rows)
        return max(CALIB_LIMITS[0], min(CALIB_LIMITS[1], f)), len(rows), "gelernt"
    # Rueckfall: zuletzt tatsaechlich gelernter Faktor (nicht der Startwert 1.0)
    try:
        r = con.execute(
            "SELECT factor FROM pv_forecast WHERE day < ? AND factor IS NOT NULL "
            "AND factor != 1.0 ORDER BY day DESC LIMIT 1", (before.isoformat(),)
        ).fetchone()
    except sqlite3.Error:
        r = None
    if r:
        return float(r[0]), len(rows), "zuletzt"
    return 1.0, len(rows), "start"


def current_factor(db_path: str = DB_DEFAULT, day: Optional[dt.date] = None) -> tuple[float, int, str]:
    """Faktor fuer 'day' nur lesend bestimmen (fuer das E-Paper)."""
    day = day or dt.date.today()
    if not os.path.isfile(db_path):
        return 1.0, 0, "start"
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        return calibration_factor(con, day)
    finally:
        con.close()


# ---------------------------------------------------------------- Kommandozeile
def _fmt(v: float) -> str:
    return f"{v:.2f}".replace(".", ",")


def main() -> None:
    p = argparse.ArgumentParser(description="PV-Prognose (Open-Meteo, Modulebene)")
    p.add_argument("--compare-models", action="store_true", help="Wettermodelle fuer morgen vergleichen")
    p.add_argument("--db-path", default=DB_DEFAULT)
    args = p.parse_args()

    print(f"Standort {PV_LAT:.2f}/{PV_LON:.2f} · {PV_WP:.0f} Wp · Neigung {PV_TILT:.0f}° · "
          f"Azimut {PV_AZIMUTH:.0f}° · Modell: {PV_MODEL or 'Automatik'}")
    factor, n, src = current_factor(args.db_path)
    print(f"Kalibrierfaktor: {factor:.2f} ({src}, {n} Vergleichstage)\n")

    if args.compare_models:
        tomorrow = dt.date.today() + dt.timedelta(days=1)
        print(f"Vergleich fuer morgen ({tomorrow:%d.%m.}), unkalibriert:")
        print(f"  {'Modell':<26} {'kWh':>6}  {'Spitze':>7}  {'beste Zeit':<11} Stunden")
        for m in COMPARE_MODELS:
            g = fetch_gti(tomorrow, model=m)
            name = m or "Automatik (best_match)"
            if not g:
                print(f"  {name:<26} {'–':>6}  nicht verfuegbar")
                continue
            missing = sum(v is None for _, v in g)
            c = clean(g)
            w = best_window(c)
            peak = max((p for _, p in hourly_power_w(c)), default=0)
            print(f"  {name:<26} {_fmt(raw_kwh(c)):>6}  {peak:>5.0f} W  "
                  f"{(f'{w[0]}–{w[1]} Uhr' if w else '–'):<11} "
                  f"{24 - missing}/24{' (unvollstaendig)' if missing else ''}")
        return

    for label, day in (("Heute", dt.date.today()), ("Morgen", dt.date.today() + dt.timedelta(days=1))):
        g = clean(fetch_gti(day))
        if not g:
            print(f"{label}: keine Daten")
            continue
        w = best_window(g)
        print(f"{label}: {_fmt(raw_kwh(g) * factor)} kWh"
              + (f" · beste Zeit {w[0]}–{w[1]} Uhr" if w else ""))
        print("  " + " ".join(f"{h:02d}:{p:.0f}W" for h, p in hourly_power_w(g, factor) if p >= 1))


if __name__ == "__main__":
    main()