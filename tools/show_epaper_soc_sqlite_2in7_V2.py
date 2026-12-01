#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Waveshare 2.7" e-Paper HAT – V2 (Monochrom) – Landscape 264x176
SoC-24h-Dashboard (SQLite) + 4-Button-Handling (KEY1..KEY4)

- KEY1: Tagesuebersicht: Kopf mit PV heute, SoC/Temperatur je Akku-Einheit und Gesamt-SoC;
        PV-Prognose (Umriss) vs. Ist (Streifen) je Stunde, SoC-Verlauf,
        Netz/Hausverbrauch heute (auch stuendliches Auto-Update)
- KEY2: PV-Prognose der eigenen Anlage (erwartete Leistung je Stunde in W, kWh, beste Zeit)
        bis 15 Uhr fuer heute, danach fuer morgen. Quelle/Kalibrierung: tools/pv_forecast.py
- KEY3: Kurzdruck = System (CPU, RAM, SD, Datenalter, Wächter, letztes Backup)
        Langdruck (>=2s) = Dienste (läuft/ausgefallen, nächste Timer-Läufe inkl. Anker-Sync und
        Monatsbericht, Backup, Fehler 24 h)
- KEY4: Kurzdruck = Bild anzeigen (--key4-image), Langdruck (>=2s) = Reboot

Hinweis: Das Display ist 1-bit (schwarz/weiß). „Grau“ wird über Muster simuliert.

v3 (Aufräumen):
- Tagesertrag wird nur noch aus dem aktuellen Tagesfenster gelesen
  (vorher stand kurz nach Mitternacht noch der Wert von gestern da).
- Kein epd.Clear() mehr vor jedem Bild (display() ist bereits ein Voll-Refresh)
  -> weniger Flackern, schneller, schont das Panel.
- Doppelte Funktionsdefinitionen + toter Code entfernt.
- KEY2: Σ-Sonnenstunden nur noch über das angezeigte 24h-Fenster.
- HEALTH_UNITS: solix-energy-store.service entfernt (Aufgabe übernimmt solix-main).
- SQLite-Zugriffe über einen gemeinsamen Helfer (read-only, mit Timeout).

v4:
- KEY1 neu: Tagesuebersicht (Prognose vs. Ist, SoC-Linie, Tageswerte); altes SoC-24h-Raster entfernt.
  Prognose wird hoechstens einmal pro Stunde abgerufen (Cache im RAM).
- KEY3 neu: Seiten "System" und "Dienste" als gut lesbare Listen; Probleme invertiert hervorgehoben.
- KEY2 zeigt statt Wolken-Heuristik + Sonnenscheindauer die erwartete PV-Leistung
  (Einstrahlung auf die Modulebene, gleicher Standort/Kalibrierfaktor wie die Tagesbilanz).
- Keine Abhaengigkeit mehr von requests/urllib3.

v5:
- KEY1-Kopf neu: links "PV heute" (Tageswert, "von … kWh"), Mitte SoC + Temperatur je Einheit
  (Haupt, Akku 1, Akku 2 – aus battery_samples, per MQTT von solix-main), rechts gross der
  Gesamt-SoC. Titel "Solarbank" entfaellt, Diagramm 5 px tiefer.
"""

import os
import sys
import time
import math
import sqlite3
import argparse
import datetime as dt
import subprocess
from typing import List, Tuple, Optional, Any

from PIL import Image, ImageDraw, ImageFont

# ===== PV-Prognose (gemeinsam mit der Tagesbilanz, liegt im selben Ordner tools/) =====
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pv_forecast as pvf  # noqa: E402


# =========================
# Waveshare LIB einbinden (robust unter sudo)
# =========================
_CANDIDATE_LIBDIRS = [
    '/home/solix_pi/e-Paper/RaspberryPi_JetsonNano/python/lib',
    '/root/e-Paper/RaspberryPi_JetsonNano/python/lib',
    os.path.expanduser('~/e-Paper/RaspberryPi_JetsonNano/python/lib'),
]
for _p in _CANDIDATE_LIBDIRS:
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
        break

_epd_available = True
_epd_variant = None
try:
    from waveshare_epd import epd2in7_V2 as epd_driver
    _epd_variant = 'epd2in7_V2'
except Exception:
    try:
        from waveshare_epd import epd2in7 as epd_driver
        _epd_variant = 'epd2in7'
    except Exception:
        _epd_available = False

# =========================
# GPIO
# =========================
_gpio_available = True
try:
    import RPi.GPIO as GPIO
except Exception:
    _gpio_available = False


# =========================
# Panel & Darstellung
# =========================
WIDTH, HEIGHT = 264, 176  # Landscape
ROTATE_DEG_DEFAULT = 90
STEP_S = 3600  # 1h Raster

TITLE = "Solarbank"
SUBTITLE = "SoC 24h"
AVG_LABEL = "Ø"

# =========================
# Datenquelle
# =========================
DB_DEFAULT = "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db"
TABLE_DEFAULT = "soc_samples"

# --- KEY4: Standard-Bildpfad für Kurzdruck ---
KEY4_IMAGE_DEFAULT = "/home/solix_pi/projects/solix_monitor/assets/key4.jpg"


# =========================
# Fonts
# =========================
def load_font(size: int, bold: bool = False):
    try:
        path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _text_w(d: ImageDraw.ImageDraw, text: str, font) -> float:
    try:
        return d.textlength(text, font=font)
    except Exception:
        l, _, r, _ = d.textbbox((0, 0), text, font=font)
        return r - l


# =========================
# Zeitfenster Mitternacht→Mitternacht
# =========================
def midnight_window_for_today() -> Tuple[int, int]:
    now = dt.datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + dt.timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def midnight_window_for_ts(ts: int) -> Tuple[int, int]:
    d = dt.datetime.fromtimestamp(ts)
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + dt.timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


# =========================
# SQLite-Helfer (read-only)
# =========================
def _db_query(db_path: str, sql: str, params: tuple = (), *, one: bool = False) -> Any:
    """Führt eine Leseabfrage aus. Gibt bei Fehler/fehlender DB None (one) bzw. [] zurück."""
    if not db_path or not os.path.isfile(db_path):
        return None if one else []
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        cur = con.execute(sql, params)
        return cur.fetchone() if one else (cur.fetchall() or [])
    except Exception:
        return None if one else []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def load_daily_energy_from_run_log(db_path: str, day_start_ts: Optional[int] = None) -> Optional[float]:
    """Neuester Tagesertrag aus run_log – nur aus dem Tag ab day_start_ts (Default: heute 00:00).
    None, wenn für diesen Tag noch nichts gespeichert ist."""
    if day_start_ts is None:
        day_start_ts, _ = midnight_window_for_today()
    row = _db_query(
        db_path,
        "SELECT daily_kwh FROM run_log WHERE ts >= ? AND daily_kwh IS NOT NULL ORDER BY ts DESC LIMIT 1",
        (int(day_start_ts),),
        one=True,
    )
    try:
        return float(row[0]) if row else None
    except Exception:
        return None


# =========================
# KEY1: Tagesuebersicht (PV Prognose vs. Ist, SoC-Verlauf, Tageswerte)
# =========================
_FC_CACHE: dict = {}


def forecast_today_w(db_path: str) -> dict:
    """Prognose fuer heute {Stunde(Endzeit): W}, hoechstens 1 Abruf pro Stunde (Cache im RAM)."""
    now = dt.datetime.now()
    key = (now.date(), now.hour)
    if key not in _FC_CACHE:
        _FC_CACHE.clear()
        try:
            gti = pvf.clean(pvf.fetch_gti(now.date()))
            factor, _n, _src = pvf.current_factor(db_path, now.date())
            _FC_CACHE[key] = dict(pvf.hourly_power_w(gti, factor)) if gti else {}
        except Exception:
            _FC_CACHE[key] = {}
    return _FC_CACHE[key]


def load_overview(db_path: str) -> dict:
    """Alle Werte fuer KEY1 aus der DB (nur lesend) + Prognose."""
    start_ts, _end = midnight_window_for_today()
    today = dt.date.today().isoformat()
    ov: dict = {}

    rows = _db_query(db_path, "SELECT ts, soc FROM soc_samples WHERE ts >= ? AND soc > 0 ORDER BY ts", (start_ts,))
    ov["soc"] = [((int(ts) - start_ts) / 3600.0, max(0.0, min(100.0, float(s)))) for ts, s in rows
                 if s is not None]
    ov["soc_now"] = ov["soc"][-1][1] if ov["soc"] else None

    # tatsaechliche PV je Stunde (Mittelwert), Schluessel = Endzeit der Stunde wie bei der Prognose
    rows = _db_query(
        db_path,
        "SELECT CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) AS h, AVG(pv) "
        "FROM power_samples WHERE ts >= ? AND pv IS NOT NULL GROUP BY h", (start_ts,))
    ov["actual"] = {int(h) + 1: float(w) for h, w in rows}

    r = _db_query(db_path, "SELECT pv_anker_kwh, pv_own_kwh FROM daily_pv WHERE day = ?", (today,), one=True)
    pv = (r[0] if r and r[0] is not None else (r[1] if r else None))
    ov["pv_kwh"] = pv if pv is not None else load_daily_energy_from_run_log(db_path, day_start_ts=start_ts)

    r = _db_query(db_path, "SELECT import_wh, export_wh FROM meter_daily WHERE day = ?", (today,), one=True)
    ov["grid"] = (r[0] / 1000.0, r[1] / 1000.0) if r else None
    r = _db_query(db_path, "SELECT AVG(consumption) FROM power_samples WHERE ts >= ? AND consumption IS NOT NULL",
                  (start_ts,), one=True)
    ov["haus_w"] = r[0] if r and r[0] is not None else None

    # Akku je Einheit (per MQTT von solix-main, alle 10 min) – nur wenn hoechstens 40 min alt
    r = _db_query(db_path, "SELECT ts, soc_main, soc_exp1, soc_exp2, temp_main, temp_exp1, temp_exp2 "
                           "FROM battery_samples ORDER BY ts DESC LIMIT 1", one=True)
    ov["battery"] = {}
    if r and r[0] is not None and time.time() - r[0] <= 40 * 60:
        ov["battery"] = dict(zip(("soc_main", "soc_exp1", "soc_exp2", "temp_main", "temp_exp1", "temp_exp2"), r[1:]))

    ov["forecast"] = forecast_today_w(db_path)
    return ov


def _de(v: float, nd: int = 2) -> str:
    return f"{v:.{nd}f}".replace(".", ",")


def draw_overview(ov: dict) -> Image.Image:
    """Zeichnet KEY1 im Querformat (264x176)."""
    img = Image.new("1", (WIDTH, HEIGHT), 1)
    d = ImageDraw.Draw(img)
    d.fontmode = "1"          # keine Kantenglaettung -> scharfe Pixel-Schrift auf dem 1-bit-Display
    B = 0
    now = dt.datetime.now()
    now_h = now.hour + now.minute / 60.0

    def tw(t, f):
        return _text_w(d, t, f)

    # --- Kopf: PV heute | SoC + Temperatur je Einheit | Gesamt-SoC ---
    f_lab, f_pv = load_font(9), load_font(14, True)
    f_big, f_s = load_font(20, True), load_font(12, True)  # f_s: Hinweistext im Diagramm

    fc = ov["forecast"] or {}
    fc_kwh = sum(fc.values()) / 1000.0 if fc else None
    pv_txt = _de(ov["pv_kwh"]) if ov["pv_kwh"] is not None else "–"
    d.text((4, 0), "PV heute", font=f_lab, fill=B)
    d.text((4, 10), pv_txt, font=f_pv, fill=B)
    d.text((4, 26), f"von {_de(fc_kwh, 1)} kWh" if fc_kwh is not None else "kWh", font=f_lab, fill=B)

    f_ulab, f_uval, f_utmp = load_font(9), load_font(12, True), load_font(10)  # Einheiten-Bloecke
    bat = ov.get("battery") or {}
    units = (("Haupt", "soc_main", "temp_main"), ("Akku 1", "soc_exp1", "temp_exp1"),
             ("Akku 2", "soc_exp2", "temp_exp2"))
    bx0, bw = 65, 41
    for i, (lab, ks, kt) in enumerate(units):
        cx = bx0 + i * bw + bw / 2
        soc_v, tmp_v = bat.get(ks), bat.get(kt)
        t1 = f"{soc_v:.0f}%" if soc_v is not None else "–"
        t2 = f"{tmp_v:.0f}°C" if tmp_v is not None else "–"
        d.text((cx - tw(lab, f_ulab) / 2, 0), lab, font=f_ulab, fill=B)
        d.text((cx - tw(t1, f_uval) / 2, 10), t1, font=f_uval, fill=B)
        d.text((cx - tw(t2, f_utmp) / 2, 24), t2, font=f_utmp, fill=B)
    for xs_ in (bx0 - 3, bx0 + 3 * bw + 1):          # feine Trennlinien
        for yy in range(2, 35, 3):
            d.point((xs_, yy), fill=B)

    lab = "SoC gesamt"
    d.text((WIDTH - 4 - tw(lab, f_lab), 0), lab, font=f_lab, fill=B)
    soc_txt = f"{ov['soc_now']:.0f}%" if ov["soc_now"] is not None else "–%"
    d.text((WIDTH - 4 - tw(soc_txt, f_big), 9), soc_txt, font=f_big, fill=B)

    # --- Diagramm 0–24 h ---
    x0, x1, y0, y1 = 28, WIDTH - 37, 43, HEIGHT - 42
    peak = max(list(fc.values()) + list(ov["actual"].values()) + [1.0])
    # "runde" Skala, kleinste passende Stufe (Mitte bleibt glatt beschriftbar)
    ymax = next((v for v in (100, 200, 400, 600, 800, 1000, 1200, 1600, 2000) if v >= peak * 1.03), 2400)

    def X(t):
        return x0 + t / 24.0 * (x1 - x0)

    def YW(w):
        return y1 - min(w, ymax) / ymax * (y1 - y0)

    def YS(s):
        return y1 - s / 100.0 * (y1 - y0)

    d.rectangle([x0, y0, x1, y1], outline=B)

    for h, w in fc.items():                       # Prognose: Umriss
        if w >= 1:
            d.rectangle([X(h - 1) + 1, YW(w), X(h) - 1, y1], outline=B, width=1)
    for h, w in ov["actual"].items():             # Ist: Streifen bis "jetzt"
        xa, xb = X(h - 1) + 1, min(X(h), X(now_h)) - 1
        if xb > xa and w >= 1:
            for xx in range(int(xa), int(xb) + 1, 2):
                d.line([(xx, YW(w)), (xx, y1)], fill=B)

    for xx in range(x0 + 1, x1, 6):               # Hilfslinie 50 %
        d.point((xx, YS(50)), fill=B)

    if len(ov["soc"]) >= 2:                       # SoC-Linie
        pts = [(X(t), YS(s)) for t, s in ov["soc"]]
        d.line(pts, fill=B, width=3)
        ex, ey = pts[-1]
        d.ellipse((ex - 3, ey - 3, ex + 3, ey + 3), fill=1, outline=B)
    elif not ov["soc"]:
        msg = "Noch keine Daten für heute"
        d.text(((x0 + x1) / 2 - tw(msg, f_s) / 2, y0 + 4), msg, font=f_s, fill=B)

    xn = X(now_h)                                 # jetzt
    for yy in range(y0 + 1, y1, 4):
        d.line([(xn, yy), (xn, yy + 1)], fill=B)

    f = load_font(10, True)
    for w in (0, ymax / 2, ymax):
        t = f"{w:.0f}"
        d.text((x0 - 3 - tw(t, f), YW(w) - 6), t, font=f, fill=B)
    d.text((3, y0 + 11), "W", font=f, fill=B)
    for s in (0, 50, 100):
        d.text((x1 + 3, YS(s) - 6), f"{s}%", font=f, fill=B)
    for t in (0, 6, 12, 18, 24):
        lab = f"{t}"
        d.text((X(t) - tw(lab, f) / 2, y1 + 2), lab, font=f, fill=B)

    # Legende
    ly = y1 + 13
    d.rectangle([x0, ly + 2, x0 + 7, ly + 8], outline=B)
    d.text((x0 + 10, ly), "Prognose", font=f, fill=B)
    lx = x0 + 74
    for xx in range(lx, lx + 8, 2):
        d.line([(xx, ly + 2), (xx, ly + 8)], fill=B)
    d.text((lx + 11, ly), "PV ist", font=f, fill=B)
    lx2 = lx + 58
    d.line([(lx2, ly + 5), (lx2 + 10, ly + 5)], fill=B, width=3)
    d.text((lx2 + 13, ly), "SoC", font=f, fill=B)

    # --- Fussbalken ---
    f_b = load_font(11, True)
    d.rectangle([0, HEIGHT - 15, WIDTH, HEIGHT], fill=B)
    parts = []
    if ov["grid"]:
        parts.append(f"Netz +{_de(ov['grid'][0])}/-{_de(ov['grid'][1])}")
    if ov["haus_w"] is not None:
        parts.append(f"Haus Ø {ov['haus_w']:.0f} W")
    d.text((4, HEIGHT - 14), " · ".join(parts), font=f_b, fill=1)
    uhr = now.strftime("%H:%M")
    d.text((WIDTH - 4 - tw(uhr, f_b), HEIGHT - 14), uhr, font=f_b, fill=1)
    return img

# =========================
# KEY2: PV-Prognose (erwartete Leistung der eigenen Anlage)
# =========================
def make_pv_forecast_image(rotate_deg: int, db_path: str) -> Image.Image:
    """Erwartete PV-Leistung je Stunde (W) fuer heute (bis 15 Uhr) bzw. morgen.
    Quelle: Open-Meteo, Einstrahlung auf die Modulebene, kalibriert wie die Tagesbilanz."""
    W, H = WIDTH, HEIGHT
    img = Image.new("1", (W, H), 1)
    d = ImageDraw.Draw(img)
    d.fontmode = "1"          # scharfe Pixel-Schrift (wie KEY1)
    BLACK = 0

    now = dt.datetime.now()
    day = now.date() if now.hour < 15 else now.date() + dt.timedelta(days=1)
    is_today = day == now.date()
    label = "Heute" if is_today else "Morgen"

    gti = pvf.clean(pvf.fetch_gti(day))
    factor, _n, src = pvf.current_factor(db_path, day)

    f_title = load_font(13, True)
    f_sub = load_font(10)
    f_axis = load_font(10)

    if not gti:
        d.text((8, 6), f"PV-Prognose {label}", font=f_title, fill=BLACK)
        d.text((8, H // 2 - 6), "Keine Prognosedaten (Open-Meteo)", font=f_sub, fill=BLACK)
        return img.rotate(rotate_deg, expand=True)

    power = dict(pvf.hourly_power_w(gti, factor))      # Stunde (Endzeit) -> W
    kwh = pvf.raw_kwh(gti) * factor
    peak = max(power.values()) if power else 0.0
    win = pvf.best_window(gti)

    # --- Kopfzeilen ---
    def de(v: float) -> str:  # Zahl mit Komma
        return f"{v:.1f}".replace(".", ",")

    title = f"{label} ca. {de(kwh)} kWh"
    if is_today:
        rest = sum(p for h, p in power.items() if h > now.hour) / 1000.0
        title += f" (noch {de(rest)})"
    d.text((6, 2), title, font=f_title, fill=BLACK)
    parts = [f"max {peak:.0f} W"]
    if win and peak >= 20:
        parts.append(f"beste Zeit {win[0]}–{win[1]} Uhr")
    parts.append("unkalibriert" if src == "start" else f"Faktor {factor:.2f}".replace(".", ","))
    d.text((6, 19), " · ".join(parts), font=f_sub, fill=BLACK)

    # --- Plotbereich: 05–21 Uhr ---
    x0, x1 = 6, W - 34
    y0, y1 = 35, H - 16
    t0, t1 = 5, 21
    step = 50 if peak < 300 else 100
    ymax = max(step, math.ceil(max(peak * 1.15, 1) / step) * step)

    def X(t: float) -> int:
        return int(round(x0 + (t - t0) / (t1 - t0) * (x1 - x0)))

    def Y(w: float) -> int:
        return int(round(y1 - min(w, ymax) / ymax * (y1 - y0)))

    d.rectangle([x0, y0, x1, y1], outline=BLACK, width=1)

    # Balken je Stunde (Wert gilt fuer Stunde h-1..h), "grau" = senkrechte Streifen
    for h, p in sorted(power.items()):
        a, b = max(h - 1, t0), min(h, t1)
        if b <= a or p < 1:
            continue
        xa, xb, yt = X(a) + 1, X(b) - 1, Y(p)
        for xx in range(xa, xb + 1, 2):
            d.line([(xx, yt), (xx, y1)], fill=BLACK, width=1)
        d.line([(xa, yt), (xb, yt)], fill=BLACK, width=2)

    # Hilfslinie bei 50 % + Achsenbeschriftung rechts
    ymid = Y(ymax / 2)
    xx = x0 + 1
    while xx < x1:
        d.line([(xx, ymid), (min(xx + 3, x1 - 1), ymid)], fill=BLACK, width=1)
        xx += 7
    for val, yy in ((ymax, y0), (ymax / 2, ymid), (0, y1)):
        d.text((x1 + 3, yy - 6), f"{val:.0f}", font=f_axis, fill=BLACK)
    d.text((x1 + 3, y0 + 8), "W", font=f_axis, fill=BLACK)

    # Zeitachse
    for t in (6, 9, 12, 15, 18, 21):
        xt = X(t)
        d.line([(xt, y1), (xt, y1 + 3)], fill=BLACK, width=1)
        lab = f"{t}"
        d.text((xt - _text_w(d, lab, f_axis) / 2, y1 + 3), lab, font=f_axis, fill=BLACK)

    # "jetzt"-Markierung (gestrichelt)
    if is_today and t0 < now.hour + now.minute / 60 < t1:
        xn = X(now.hour + now.minute / 60)
        for yy in range(y0 + 1, y1, 4):
            d.line([(xn, yy), (xn, min(yy + 1, y1))], fill=BLACK, width=1)

    return img.rotate(rotate_deg, expand=True)

# =========================
# KEY3: System (kurz) und Dienste (lang)
# =========================
HEALTH_STATE = "/var/lib/solix-health/state.json"
BACKUP_LOG = "/var/log/solix-usb-backup.log"
TIMERS = [  # (Anzeige, Timer-Unit, Wortform, zugehöriger Dienst – "failed" wird hervorgehoben)
    ("Wächter", "solix-health.timer", "nächster", "solix-health.service"),
    ("Tagesbilanz", "solix-daily-summary.timer", "nächste", "solix-daily-summary.service"),
    ("Tageszitat", "pi-daily-quote.timer", "nächstes", None),
    ("Anker-Sync", "solix-anker-sync.timer", "nächster", "solix-anker-sync.service"),
    ("Monatsbericht", "solix-monthly-report.timer", "nächster", "solix-monthly-report.service"),
]


def read_cpu_temp_c() -> Optional[float]:
    for p in ('/sys/class/thermal/thermal_zone0/temp', '/sys/class/hwmon/hwmon0/temp1_input'):
        try:
            with open(p, 'r') as f:
                iv = int(f.read().strip())
            return iv / 1000.0 if iv > 1000 else float(iv)
        except Exception:
            continue
    return None


def read_ram_pct() -> Optional[float]:
    mem = {}
    try:
        with open('/proc/meminfo', 'r') as f:
            for line in f:
                k, _, v = line.partition(':')
                mem[k.strip()] = int(v.split()[0])
        total, avail = mem.get('MemTotal', 0), mem.get('MemAvailable', 0)
        return 100.0 * (total - avail) / total if total else None
    except Exception:
        return None


def read_uptime_txt() -> str:
    try:
        with open('/proc/uptime', 'r') as f:
            s = int(float(f.read().split()[0]))
    except Exception:
        return ""
    d_, h_, m_ = s // 86400, (s % 86400) // 3600, (s % 3600) // 60
    return f"läuft seit {d_} T {h_} h" if d_ else f"läuft seit {h_} h {m_} min"


def read_ip() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # UDP: es wird nichts gesendet, nur die Route bestimmt
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "–"


def _ago(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 60:
        return f"vor {m} min"
    if m < 48 * 60:
        return f"vor {m // 60} h"
    return f"vor {m // 1440} Tagen"


def last_backup() -> Optional[Tuple[dt.datetime, bool]]:
    """(Zeitpunkt, erfolgreich?) des letzten USB-Backups aus dem Backup-Protokoll."""
    try:
        with open(BACKUP_LOG, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()[-400:]
    except Exception:
        return None
    for line in reversed(lines):
        ok = "Fertig in" in line
        if ok or "FEHLER:" in line:
            try:
                return dt.datetime.strptime(line[1:20], "%Y-%m-%d %H:%M:%S"), ok
            except ValueError:
                continue
    return None


def watchdog_state() -> Optional[List[str]]:
    """Titel der aktuell offenen Probleme laut Wächter ([] = alles ok, None = unbekannt)."""
    import json
    try:
        with open(HEALTH_STATE, 'r') as f:
            st = json.load(f)
        return [v.get("title", k) for k, v in st.items()]
    except FileNotFoundError:
        return []          # Wächter hat noch nie ein Problem gespeichert
    except Exception:
        return None


def systemd_unit_status(unit: str) -> str:
    try:
        r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=5)
        return (r.stdout or "").strip() or "unknown"
    except Exception:
        return "unknown"


def timer_next(unit: str) -> Optional[dt.datetime]:
    """Naechster Lauf eines systemd-Timers (lokale Zeit) oder None."""
    try:
        r = subprocess.run(["systemctl", "show", unit, "-p", "NextElapseUSecRealtime", "--value"],
                           capture_output=True, text=True, timeout=5)
        parts = (r.stdout or "").split()   # z.B. "Wed 2026-11-25 10:07:00 CET"
        return dt.datetime.strptime(f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M:%S") if len(parts) >= 3 else None
    except Exception:
        return None


def journal_errors_24h() -> Optional[int]:
    try:
        r = subprocess.run(["journalctl", "-p", "err", "--since", "-24h", "-q", "--no-pager", "-o", "cat"],
                           capture_output=True, text=True, timeout=15)
        return sum(1 for ln in (r.stdout or "").splitlines() if ln.strip())
    except Exception:
        return None


def format_bytes(num: int) -> str:
    n = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}".replace(".", ",")
        n /= 1024.0
    return "–"


def _draw_rows_page(title: str, right: str, rows: List[Tuple[str, str, bool]],
                    foot_left: str, foot_right: str = "") -> Image.Image:
    """Einheitliche Listen-Seite: Label links, Wert rechts (fett); Problemzeilen invertiert."""
    img = Image.new("1", (WIDTH, HEIGHT), 1)
    d = ImageDraw.Draw(img)
    d.fontmode = "1"
    B = 0
    f_t, f_r, f_l, f_v, f_f = (load_font(15, True), load_font(11, True), load_font(11),
                               load_font(12, True), load_font(11, True))
    d.text((6, 2), title, font=f_t, fill=B)
    d.text((WIDTH - 6 - _text_w(d, right, f_r), 6), right, font=f_r, fill=B)
    d.line([(6, 23), (WIDTH - 6, 23)], fill=B)
    y = 28
    # 7 Zeilen passen mit 19 px Abstand; bei mehr Zeilen enger setzen (min. 15 px)
    step = 19 if len(rows) <= 7 else max(15, (HEIGHT - 16 - y) // len(rows))
    for label, value, problem in rows:
        fg = B
        if problem:
            d.rectangle([4, y - 1, WIDTH - 4, y + step - 3], fill=B)
            fg = 1
        d.text((8, y + 1), label, font=f_l, fill=fg)
        max_w = WIDTH - 16 - _text_w(d, label, f_l) - 8
        if _text_w(d, value, f_v) > max_w:
            while value and _text_w(d, value + "…", f_v) > max_w:
                value = value[:-1]
            value = value.rstrip() + "…"
        d.text((WIDTH - 8 - _text_w(d, value, f_v), y), value, font=f_v, fill=fg)
        y += step
    d.rectangle([0, HEIGHT - 15, WIDTH, HEIGHT], fill=B)
    d.text((4, HEIGHT - 14), foot_left, font=f_f, fill=1)
    if foot_right:
        d.text((WIDTH - 4 - _text_w(d, foot_right, f_f), HEIGHT - 14), foot_right, font=f_f, fill=1)
    return img


def _backup_txt(prefix: str = "") -> Tuple[str, bool]:
    b = last_backup()
    if not b:
        return "noch keins", False
    when, ok = b
    days = (dt.date.today() - when.date()).days
    age = "heute" if days == 0 else ("vor 1 Tag" if days == 1 else f"vor {days} Tagen")
    return f"{prefix}{when:%d.%m.} {'✓' if ok else '✗'} {age}".strip(), (not ok) or days > 40


def make_system_status_image(rotate_deg: int, db_path: str = DB_DEFAULT) -> Image.Image:
    import shutil
    now = time.time()
    rows: List[Tuple[str, str, bool]] = []

    temp = read_cpu_temp_c()
    load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
    rows.append(("CPU", (f"{temp:.0f} °C · " if temp is not None else "") + f"Last {load1:.2f}".replace(".", ","),
                 temp is not None and temp >= 75))
    ram = read_ram_pct()
    rows.append(("RAM", f"{ram:.0f} % belegt" if ram is not None else "–", ram is not None and ram >= 90))
    try:
        du = shutil.disk_usage("/")
        pct = 100.0 * (du.total - du.free) / du.total
        rows.append(("SD-Karte", f"{pct:.0f} % · {du.free / 1024 ** 3:.0f} GB frei", pct >= 90))
    except Exception:
        rows.append(("SD-Karte", "–", False))

    r = _db_query(db_path, "SELECT MAX(ts) FROM run_log", one=True)
    last = r[0] if r and r[0] is not None else None
    if last is None:
        rows.append(("Daten", "keine", True))
    else:
        stale = now - last > 25 * 60
        rows.append(("Daten", f"{_ago(now - last)} {'✗' if stale else '✓'}", stale))

    probs = watchdog_state()
    if probs is None:
        rows.append(("Wächter", "unbekannt", False))
    elif not probs:
        rows.append(("Wächter", "alles ok ✓", False))
    else:
        txt = probs[0] if len(probs) == 1 else f"{len(probs)} Probleme"
        rows.append(("Wächter", txt, True))

    btxt, bprob = _backup_txt()
    rows.append(("Backup", btxt, bprob))

    img = _draw_rows_page("System", read_uptime_txt(), rows, f"IP {read_ip()}", dt.datetime.now().strftime("%H:%M"))
    return img.rotate(rotate_deg, expand=True)


def make_services_image(rotate_deg: int, db_path: str = DB_DEFAULT) -> Image.Image:
    rows: List[Tuple[str, str, bool]] = []
    for label, unit in (("Monitoring", "solix-main.service"), ("E-Paper", "solix-epaper-daemon.service")):
        st = systemd_unit_status(unit)
        txt = {"active": "● läuft", "activating": "● startet", "failed": "✗ ausgefallen",
               "inactive": "✗ gestoppt"}.get(st, st)
        rows.append((label, txt, st not in ("active", "activating")))

    today = dt.date.today()
    for label, unit, word, service in TIMERS:
        nxt = timer_next(unit)
        if nxt is None:
            rows.append((label, "✗ kein Timer", True))
            continue
        if nxt.date() == today:
            txt = f"{word} {nxt:%H:%M}"
        elif nxt.date() == today + dt.timedelta(days=1):
            txt = f"morgen {nxt:%H:%M}"
        else:
            txt = f"{nxt:%d.%m. %H:%M}"
        failed = bool(service) and systemd_unit_status(service) == "failed"
        rows.append((label, f"✗ Fehler · {txt}" if failed else txt, failed))

    btxt, bprob = _backup_txt()
    rows.append(("USB-Backup", btxt, bprob))

    errs = journal_errors_24h()
    right = f"Fehler 24 h: {errs}" if errs is not None else "Fehler 24 h: –"

    size = format_bytes(os.path.getsize(db_path)) if os.path.isfile(db_path) else "–"
    r = _db_query(db_path, "SELECT MAX(ts) FROM run_log", one=True)
    last = f"{dt.datetime.fromtimestamp(r[0]):%H:%M}" if r and r[0] is not None else "–"
    img = _draw_rows_page("Dienste", right, rows, f"DB {size} · letzter Eintrag {last}")
    return img.rotate(rotate_deg, expand=True)

# =========================
# KEY4: Bild anzeigen
# =========================
def make_fullscreen_image_from_file(img_path: str, rotate_deg: int, *, dither: bool = True, bg: int = 1) -> Image.Image:
    W, H = WIDTH, HEIGHT
    blank = Image.new("1", (W, H), 1)
    try:
        if not img_path or not os.path.isfile(img_path):
            return blank.rotate(rotate_deg, expand=True)

        im = Image.open(img_path)
        iw, ih = im.size

        # Falls Ausrichtung nicht zu Landscape passt: drehen
        if (W >= H and iw < ih) or (W < H and iw >= ih):
            im = im.rotate(90, expand=True)
            iw, ih = im.size

        scale = min(W / iw, H / ih)
        nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
        im = im.resize((nw, nh), Image.LANCZOS)

        if dither:
            bw = im.convert('1')  # Floyd–Steinberg
        else:
            bw = im.convert('L').point(lambda x: 0 if x < 128 else 255, '1')

        canvas = Image.new('1', (W, H), 255 if bg else 0)
        canvas.paste(bw, ((W - nw) // 2, (H - nh) // 2))
        return canvas.rotate(rotate_deg, expand=True)

    except Exception:
        return blank.rotate(rotate_deg, expand=True)


# =========================
# Display I/O
# =========================
def show_image_on_panel(img, *, sleep_after: bool = True, out_path: Optional[str] = None):
    """Zeigt ein Bild an. Ohne Panel: PNG-Vorschau. Kein Clear() – display() ist ein Voll-Refresh."""
    if not _epd_available:
        out = out_path or f"/tmp/epaper_demo_2in7_{os.geteuid()}.png"
        img.save(out)
        print(f"[Preview] PNG gespeichert: {out}", flush=True)
        return

    epd = epd_driver.EPD()
    epd.init()
    try:
        epd.display(epd.getbuffer(img))
        print("[Disp] Anzeige aktualisiert.", flush=True)
    finally:
        if sleep_after:
            time.sleep(2)
            epd.sleep()


# =========================
# Timer
# =========================
def seconds_until_next_hour() -> int:
    now = dt.datetime.now()
    next_hour = now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
    return max(1, int((next_hour - now).total_seconds()))


# =========================
# Dashboard (KEY1 + stuendliches Auto-Update)
# =========================
def build_dashboard_image(args) -> Image.Image:
    """KEY1-Tagesuebersicht aus der DB rendern und fuers Panel drehen."""
    return draw_overview(load_overview(args.db_path)).rotate(args.rotate, expand=True)


def build_reboot_image(rotate_deg: int) -> Image.Image:
    info_img = Image.new("1", (WIDTH, HEIGHT), 1)
    d = ImageDraw.Draw(info_img)
    f = load_font(16, True)
    msg = "Reboot … bitte warten"
    d.text(((WIDTH - _text_w(d, msg, f)) // 2, (HEIGHT - 16) // 2), msg, fill=0, font=f)
    return info_img.rotate(rotate_deg, expand=True)


# =========================
# Daemon mit 4-Buttons (Polling) + Long-Press KEY3/KEY4
# =========================
LONG_PRESS_S = 2.0


def run_daemon(args):
    use_gpio = not args.no_gpio and _gpio_available
    if not use_gpio:
        print("[Daemon] " + ("GPIO bewusst deaktiviert (--no-gpio)." if args.no_gpio
                             else "RPi.GPIO nicht verfügbar – Button-Feature deaktiviert."), flush=True)
    else:
        try:
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            pins = {1: args.btn1_pin, 2: args.btn2_pin, 3: args.btn3_pin, 4: args.btn4_pin}
            for k, pin in pins.items():
                GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
                state = "HIGH" if GPIO.input(pin) else "LOW"
                print(f"[Daemon] KEY{k} auf GPIO{pin} aktiv (Pegel: {state}, Modus: Polling).", flush=True)
            print("[Daemon] Tasten: KEY1..KEY4 im Polling-Modus (10ms). KEY3/KEY4 lang ≥2s.", flush=True)
        except Exception as e:
            print(f"[Daemon] GPIO-Setup fehlgeschlagen ({e}). Deaktiviere GPIO.", flush=True)
            use_gpio = False

    def safe_show(label: str, builder):
        try:
            show_image_on_panel(builder(), sleep_after=True)
        except Exception as e:
            print(f"[{label}] Fehler: {e}", flush=True)

    # Initialbild: Dashboard
    safe_show("Start", lambda: build_dashboard_image(args))

    last_levels = {1: 1, 2: 1}
    down_since: dict = {3: None, 4: None}
    try:
        while True:
            wait_s = seconds_until_next_hour() if args.align_hour else max(10, int(args.interval_min) * 60)
            align_txt = "volle Stunde" if args.align_hour else f"{args.interval_min} min"
            print(f"[Daemon] Warte auf Auto-Update ({align_txt}): {wait_s}s – Tasten werden live verarbeitet.", flush=True)

            start_wait = time.time()
            while time.time() - start_wait < wait_s:
                if not use_gpio:
                    time.sleep(0.2)
                    continue

                time.sleep(0.01)
                lv = {
                    1: GPIO.input(args.btn1_pin),
                    2: GPIO.input(args.btn2_pin),
                    3: GPIO.input(args.btn3_pin),
                    4: GPIO.input(args.btn4_pin),
                }

                # --- KEY3/KEY4: Entscheidung beim Loslassen (kurz/lang) ---
                held = {}
                for k in (3, 4):
                    if lv[k] == 0:
                        if down_since[k] is None:
                            down_since[k] = time.time()
                    elif down_since[k] is not None:
                        held[k] = time.time() - down_since[k]
                        down_since[k] = None

                if 3 in held:
                    if held[3] >= LONG_PRESS_S:
                        print("[KEY3] Langdruck – Service Health + Logs …", flush=True)
                        safe_show("KEY3", lambda: make_services_image(args.rotate, args.db_path))
                    else:
                        print("[KEY3] Kurzdruck – Systemstatus …", flush=True)
                        safe_show("KEY3", lambda: make_system_status_image(args.rotate, args.db_path))

                if 4 in held:
                    if held[4] >= LONG_PRESS_S:
                        print("[KEY4] Langdruck – Reboot wird ausgeführt …", flush=True)
                        try:
                            show_image_on_panel(build_reboot_image(args.rotate), sleep_after=False)
                        except Exception:
                            pass
                        time.sleep(0.2)
                        # systemd stoppt alle Dienste sauber (solix-main flusht dabei die DB)
                        subprocess.Popen(["/sbin/reboot"])  # benötigt root
                        return
                    print("[KEY4] Kurzdruck – Bildanzeige …", flush=True)
                    safe_show("KEY4", lambda: make_fullscreen_image_from_file(
                        args.key4_image, args.rotate, dither=(args.key4_dither == "fs")))

                # --- KEY1/KEY2: fallende Flanke ---
                falling = [k for k in (1, 2) if last_levels[k] == 1 and lv[k] == 0]
                last_levels = {1: lv[1], 2: lv[2]}
                if not falling:
                    continue

                if falling[0] == 1:
                    print("[KEY1] Manuelle SoC-Aktualisierung …", flush=True)
                    safe_show("KEY1", lambda: build_dashboard_image(args))
                else:
                    print("[KEY2] PV-Prognose anzeigen …", flush=True)
                    safe_show("KEY2", lambda: make_pv_forecast_image(args.rotate, args.db_path))

            # Auto-Update
            print("[Daemon] Auto-Update …", flush=True)
            safe_show("Auto", lambda: build_dashboard_image(args))

    except KeyboardInterrupt:
        print("Daemon beendet (STRG+C).", flush=True)
    finally:
        if _gpio_available:
            try:
                GPIO.cleanup()
            except Exception:
                pass


# =========================
# Einzellauf
# =========================
def single_run(args):
    img = build_dashboard_image(args)

    if args.preview or not _epd_available:
        out = args.out or f"/tmp/epaper_demo_2in7_{os.geteuid()}.png"
        img.save(out)
        print(f"[Vorschau] PNG gespeichert: {out}")
        if not _epd_available:
            print("Hinweis: waveshare_epd nicht gefunden – nur Vorschau erzeugt.")
        return

    try:
        show_image_on_panel(img, sleep_after=True)
        print(f"Angezeigt ({_epd_variant}) und Display in Sleep versetzt.")
    except KeyboardInterrupt:
        print("Abbruch durch Benutzer.")
    except Exception as e:
        print(f"Fehler bei der Display-Ausgabe: {e}")


# =========================
# main
# =========================
def main():
    p = argparse.ArgumentParser(description='Waveshare 2.7" ePaper V2 – SoC + PV-Prognose (KEY2) + Systemstatus (KEY3) + Bild/Reboot (KEY4)')

    p.add_argument("--source", choices=["db", "demo"], default="db", help="Datenquelle (db oder demo)")
    p.add_argument("--db-path", dest="db_path", default=DB_DEFAULT, help="Pfad zur SQLite-DB")
    p.add_argument("--table", default=TABLE_DEFAULT, help="Tabellenname (Standard soc_samples)")
    p.add_argument("--align-by", dest="align_by", choices=["today", "last"], default="today", help="Tagesfenster ausrichten")
    p.add_argument("--soc", type=int, default=None, help="Aktueller SoC 0..100 (überschreibt DB)")
    p.add_argument("--preview", action="store_true", help="Nur PNG-Vorschau (keine HW-Ausgabe)")
    p.add_argument("--out", default=None, help="Pfad für PNG-Vorschau")
    p.add_argument("--rotate", type=int, choices=[90, 270], default=ROTATE_DEG_DEFAULT, help="Rotation")
    p.add_argument("--bold-strength", dest="bold_strength", type=int, default=1, help="Pseudo-Bold 0..3")
    p.add_argument("--seed", type=int, default=None, help="Seed für Demo-Kurve")
    p.add_argument("--debug", action="store_true", help="Debug-Prints aktivieren")

    p.add_argument("--daemon", action="store_true", help="Dauermodus: periodische Aktualisierung + 4 Tasten")
    p.add_argument("--interval-min", dest="interval_min", type=int, default=60, help="Update-Intervall in Minuten (Standard 60)")
    p.add_argument("--align-hour", dest="align_hour", action="store_true", default=True, help="Auf volle Stunde ausrichten (Default aktiv)")
    p.add_argument("--no-gpio", dest="no_gpio", action="store_true", help="GPIO deaktivieren (z.B. für Preview)")

    # Button-Pins
    p.add_argument("--btn1-pin", dest="btn1_pin", type=int, default=5, help="GPIO-Pin für KEY1 (Waveshare KEY1=GPIO5)")
    p.add_argument("--btn2-pin", dest="btn2_pin", type=int, default=6, help="GPIO-Pin für KEY2 (Waveshare KEY2=GPIO6)")
    p.add_argument("--btn3-pin", dest="btn3_pin", type=int, default=13, help="GPIO-Pin für KEY3 (Waveshare KEY3=GPIO13)")
    p.add_argument("--btn4-pin", dest="btn4_pin", type=int, default=19, help="GPIO-Pin für KEY4 (Waveshare KEY4=GPIO19)")

    # Wetter
    # Standort/Modell kommen aus tools/pv_forecast.py (gemeinsam mit der Tagesbilanz).
    # Die Optionen bleiben fuer Kompatibilitaet; nur wenn angegeben, ueberschreiben sie.
    p.add_argument("--lat", type=float, default=None, help="Breitengrad (Default: pv_forecast.py)")
    p.add_argument("--lon", type=float, default=None, help="Längengrad (Default: pv_forecast.py)")
    p.add_argument("--tz", default="Europe/Berlin", help="(ungenutzt, Kompatibilität)")
    p.add_argument("--sun-models", dest="sun_models", default=None, help="Open-Meteo-Modell, z.B. dwd_icon_d2")

    p.add_argument("--key4-image", dest="key4_image", default=KEY4_IMAGE_DEFAULT, help="Pfad zur Bilddatei für KEY4-Kurzdruck")
    p.add_argument("--key4-dither", dest="key4_dither", choices=["fs", "none"], default="fs", help="Dithering ('fs' oder 'none')")

    args = p.parse_args()
    if args.lat is not None:
        pvf.PV_LAT = args.lat
    if args.lon is not None:
        pvf.PV_LON = args.lon
    if args.sun_models:
        pvf.PV_MODEL = args.sun_models

    print(f"[Start] waveshare_epd verfügbar: {_epd_available} ({_epd_variant})", flush=True)
    print(f"[Start] RPi.GPIO verfügbar: {_gpio_available}", flush=True)

    if args.daemon:
        run_daemon(args)
    else:
        single_run(args)


if __name__ == "__main__":
    main()