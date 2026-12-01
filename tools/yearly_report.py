#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""yearly_report.py – Solix-Jahresbericht als Excel per E-Mail (GMX), am 1. Januar.

Nutzt dieselben Daten und Rechenregeln wie monthly_report.py (pro Tag eigene Messung oder Anker).
Zusätzlich wird der SoC für Tage ohne Minutenwerte aus den Logzeilen gelesen (run_log + Archiv),
damit Vollladungen, Tage voll/leer und Ø Ladezustand fürs ganze Jahr stimmen.

Excel: Übersicht (Jahreswerte, Rekorde, Vorjahr), Monate, Tage, Akku, Info.
Einstellungen wie beim Monatsbericht (/etc/solix/report.env, Telegram aus /etc/telegram/notify.env).

Aufruf:
  yearly_report.py                 Vorjahr erstellen + senden
  yearly_report.py --year 2026     bestimmtes Jahr
  yearly_report.py --dry-run       nur Datei erzeugen + Zusammenfassung zeigen
"""

import argparse
import csv
import datetime as dt
import glob
import gzip
import os
import re
import sqlite3
import statistics
import sys
import traceback
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import monthly_report as mr  # noqa: E402  (lädt report.env, Strompreis usw.)

SOC_RE = re.compile(r"^\S+\s+(\d+)\s*%")


# ====================================================================== Daten
def soc_series(con, db_path: str, first: dt.date, last: dt.date) -> dict:
    """{ts: soc} für das Jahr aus Archiv, run_log und power_samples (power_samples gewinnt). SoC 0 = Fehler."""
    t0, t1 = mr._ts(first), mr._ts(last + dt.timedelta(days=1))
    out: dict = {}
    for f in sorted(glob.glob(os.path.join(os.path.dirname(db_path), "archive", "run_log_bis_*.csv.gz"))):
        try:
            with gzip.open(f, "rt", encoding="utf-8", newline="") as fh:
                r = csv.reader(fh, delimiter=";")
                next(r, None)
                for row in r:
                    if len(row) >= 4 and row[0].isdigit() and t0 <= int(row[0]) < t1:
                        m = SOC_RE.match(row[3])
                        if m and int(m.group(1)) > 0:
                            out[int(row[0])] = float(m.group(1))
        except OSError:
            pass
    if mr._table_exists(con, "run_log"):
        for ts, line in con.execute("SELECT ts, line FROM run_log WHERE ts>=? AND ts<? AND line IS NOT NULL",
                                    (t0, t1)):
            m = SOC_RE.match(line or "")
            if m and int(m.group(1)) > 0:
                out[ts] = float(m.group(1))
    if mr._table_exists(con, "power_samples"):
        for ts, soc in con.execute("SELECT ts, soc FROM power_samples WHERE ts>=? AND ts<? AND soc>0", (t0, t1)):
            out[ts] = float(soc)
    return out


def soc_by_day(series: dict) -> tuple[dict, dict]:
    """Je Tag (min, max, Ø) und Vollladungen je Tag (SoC >= 99 nach < 95)."""
    days: dict = {}
    full: dict = {}
    high = None
    for ts in sorted(series):
        s = series[ts]
        d = dt.date.fromtimestamp(ts)
        days.setdefault(d, []).append(s)
        if s >= 99 and high is False:
            full[d] = full.get(d, 0) + 1
        if s >= 99:
            high = True
        elif s < 95:
            high = False
    stats = {d: (min(v), max(v), sum(v) / len(v)) for d, v in days.items() if len(v) >= 60}
    return stats, full


def build_year(con, db_path: str, y: int) -> dict:
    mr.battery_capacity(con)
    first, last = dt.date(y, 1, 1), dt.date(y, 12, 31)
    months = [mr.load_days(con, *mr.month_bounds(y, m)) for m in range(1, 13)]
    stats, full = soc_by_day(soc_series(con, db_path, first, last))
    for days in months:
        for d in days:
            st = stats.get(d["day"])
            if st and d.get("soc_min") is None:
                d["soc_min"], d["soc_max"], d["soc_avg"] = st
            d["full"] = full.get(d["day"], 0)
    all_days = [d for m in months for d in m]
    year = mr.aggregate(all_days)
    magg = [mr.aggregate(m) for m in months]
    for a, days in zip(magg, months):
        a["full"] = sum(d["full"] for d in days)
        a["soc_from"] = None
    year["full"] = sum(d["full"] for d in all_days)
    year["no_grid_days"] = sum(1 for d in all_days if d.get("imp") is not None and d["src"] != "–"
                               and d["imp"] < 0.05)
    soc_days = [d for d in all_days if d.get("soc_min") is not None]
    year["soc_first"] = soc_days[0]["day"] if soc_days else None

    prev = mr.aggregate([d for m in range(1, 13) for d in mr.load_days(con, *mr.month_bounds(y - 1, m))])

    # Ersparnis seit Inbetriebnahme bis Jahresende + Amortisation
    start = dt.date.fromisoformat(mr.INBETRIEB) if mr.INBETRIEB else mr.first_data_day(con)
    total = None
    if start and start <= last:
        total = (mr.aggregate(mr.load_days(con, start, last))["spar"] or 0.0)
    amort = None
    if mr.KAUFPREIS and total is not None:
        per_day = (year["spar"] or 0) / max(1, year["n_data"])
        rest = max(0.0, mr.KAUFPREIS - total)
        eta = (last + dt.timedelta(days=rest / per_day)) if per_day > 0 and rest > 0 else None
        amort = dict(bisher=total, rest=rest, eta=eta, quote=total / mr.KAUFPREIS)

    # Akku übers Jahr
    bat = mr.load_battery(con, first, last)
    eps = mr.capacity_episodes(con)
    cap_trend = {}
    for e in eps:
        if e["end"].year == y:
            cap_trend.setdefault(e["end"].month, []).append(e["cap"])
    return dict(y=y, first=first, last=last, months=months, magg=magg, year=year, prev=prev,
                days=all_days, start=start, total=total, amort=amort, bat=bat,
                cap_trend={m: (statistics.median(v), len(v)) for m, v in cap_trend.items()})


# ====================================================================== Excel
def build_excel(D: dict, path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.chart.series import SeriesLabel
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.drawing.line import LineProperties
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    C_SOLAR, C_AKKU, C_EINSP, C_NETZ = "F2A600", "00B894", "F47230", "257DE0"
    C_GRAU, C_TEXT, C_KOPF, C_ZEBRA = "9C9C9C", "191919", "2F3B4C", "F4F6F8"
    FMT_KWH, FMT_PCT, FMT_EUR = '0.00', '0%', '#,##0.00 "€"'
    y, Y, P = D["y"], D["year"], D["prev"]

    def font(**kw):
        kw.setdefault("name", "Arial")
        kw.setdefault("color", C_TEXT)
        return Font(**kw)

    thin = Side(style="thin", color="D9DDE3")
    head_fill, sec_fill, zebra = (PatternFill("solid", fgColor=c) for c in (C_KOPF, "E8ECF1", C_ZEBRA))

    def header(ws, row, labels, widths=None):
        for j, lab in enumerate(labels, 1):
            c = ws.cell(row=row, column=j, value=lab)
            c.font = font(bold=True, color="FFFFFF")
            c.fill = head_fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[row].height = 30
        for j, w in enumerate(widths or [], 1):
            ws.column_dimensions[get_column_letter(j)].width = w

    def style_chart(ch, title, ytitle=None, w=17, h=7.5):
        ch.title = title
        ch.title.overlay = False
        ch.roundedCorners = False
        ch.legend.position = "b"
        ch.legend.overlay = False
        ch.x_axis.delete = False
        ch.y_axis.delete = False
        ch.y_axis.majorGridlines.spPr = GraphicalProperties(ln=LineProperties(solidFill="E5E5E5"))
        ch.x_axis.majorTickMark = "none"
        ch.y_axis.majorTickMark = "none"
        ch.y_axis.spPr = GraphicalProperties(ln=LineProperties(noFill=True))
        ch.y_axis.number_format = "0"
        if ytitle:
            ch.y_axis.title = ytitle
            ch.y_axis.title.overlay = False
        ch.height, ch.width = h, w

    def bars(ch, colors, names):
        for s, c, t in zip(ch.series, colors, names):
            s.graphicalProperties.solidFill = c
            s.graphicalProperties.line.solidFill = "FFFFFF"
            s.graphicalProperties.line.width = 12700
            s.tx = SeriesLabel(v=t)

    def lines(ch, colors, names, dashed=()):
        for i, (s, c, t) in enumerate(zip(ch.series, colors, names)):
            s.graphicalProperties.line.solidFill = c
            s.graphicalProperties.line.width = 28575 if len(ch.series) < 3 else 19050
            if i in dashed:
                s.graphicalProperties.line.dashStyle = "dash"
            s.smooth = False
            s.marker.symbol = "none"
            s.tx = SeriesLabel(v=t)

    wb = Workbook()

    # ------------------------------------------------------------ Monate
    wm = wb.active
    wm.title = "Monate"
    mcols = [("Monat", None, 9), ("PV\nkWh", "pv", 9), ("→ Haus direkt\nkWh", "direct", 11),
             ("→ Akku\nkWh", "chg", 9), ("→ Netz\nkWh", "exp", 9), ("Haus-\nverbrauch kWh", "cons", 11),
             ("aus Solar\nkWh", "solar_used", 10), ("aus Netz\nkWh", "imp", 9), ("Autarkie", "autarkie", 9),
             ("Eigen-\nverbrauch", "eigenquote", 9), ("Ersparnis\n€", "spar", 10), ("Ø SoC\n%", "soc_avg", 7),
             ("Tage\nvoll", "tage_voll", 6), ("Tage\nleer", "tage_leer", 6), ("Voll-\nladungen", "full", 8),
             ("Voll-\nzyklen", "zyklen", 7), ("Ersparnis\nkumuliert €", "cum", 11),
             ("Tage eigen /\nAnker / fehlend", "src", 14)]
    header(wm, 1, [c[0] for c in mcols], [c[2] for c in mcols])
    fm = {"autarkie": FMT_PCT, "eigenquote": FMT_PCT, "spar": FMT_EUR, "cum": FMT_EUR, "soc_avg": "0",
          "tage_voll": "0", "tage_leer": "0", "full": "0", "zyklen": "0.0"}
    cum = (D["total"] or 0) - (Y["spar"] or 0) if D["total"] is not None else None
    for i, a in enumerate(D["magg"]):
        r = i + 2
        wm.cell(row=r, column=1, value=mr.MON_KURZ[i])
        if cum is not None and a["n_data"]:
            cum += a["spar"] or 0
        for j, (_, k, _) in enumerate(mcols[1:], 2):
            if k == "cum":
                v = cum if a["n_data"] else None
            elif k == "src":
                v = f"{a['n_own']} / {a['n_anker'] + a['n_gap']} / {a['n_none']}"
            else:
                v = a.get(k) if a["n_data"] else None
            c = wm.cell(row=r, column=j, value=round(v, 4) if isinstance(v, float) else v)
            c.number_format = fm.get(k, FMT_KWH)
        for j in range(1, len(mcols) + 1):
            c = wm.cell(row=r, column=j)
            c.font = font()
            c.border = Border(bottom=thin)
            if i % 2:
                c.fill = zebra
    wm.cell(row=14, column=1, value=str(y)).font = font(bold=True)
    for j, (_, k, _) in enumerate(mcols[1:], 2):
        if k in ("cum", "src"):
            continue
        v = Y.get(k)
        if v is not None:
            c = wm.cell(row=14, column=j, value=round(v, 4) if isinstance(v, float) else v)
            c.number_format = fm.get(k, FMT_KWH)
            c.font = font(bold=True)
    for j in range(1, len(mcols) + 1):
        wm.cell(row=14, column=j).border = Border(top=Side(style="medium", color=C_KOPF))
    wm.freeze_panes = "B2"
    cats = Reference(wm, min_col=1, min_row=2, max_row=13)

    def mref(k):
        j = [c[1] for c in mcols].index(k) + 1
        return Reference(wm, min_col=j, min_row=1, max_row=13)

    def chart_pv():
        ch = BarChart()
        ch.type, ch.grouping, ch.overlap, ch.gapWidth = "col", "stacked", 100, 50
        for k in ("direct", "chg", "exp"):
            ch.add_data(mref(k), titles_from_data=True)
        ch.set_categories(cats)
        style_chart(ch, f"PV-Erzeugung je Monat {y}", "kWh")
        bars(ch, [C_SOLAR, C_AKKU, C_EINSP], ["direkt ins Haus", "in den Akku", "ins Netz"])
        return ch

    def chart_cons():
        ch = BarChart()
        ch.type, ch.grouping, ch.overlap, ch.gapWidth = "col", "stacked", 100, 50
        for k in ("solar_used", "imp"):
            ch.add_data(mref(k), titles_from_data=True)
        ch.set_categories(cats)
        style_chart(ch, f"Hausverbrauch je Monat {y}", "kWh")
        bars(ch, [C_SOLAR, C_NETZ], ["aus Solar", "aus dem Netz"])
        return ch

    wm.add_chart(chart_pv(), "A17")
    wm.add_chart(chart_cons(), "K17")
    ch = LineChart()
    ch.add_data(mref("autarkie"), titles_from_data=True)
    ch.add_data(mref("eigenquote"), titles_from_data=True)
    ch.set_categories(cats)
    style_chart(ch, f"Autarkie und Eigenverbrauch je Monat {y}")
    ch.y_axis.scaling.min, ch.y_axis.scaling.max = 0, 1
    ch.y_axis.number_format = "0%"
    lines(ch, [C_NETZ, C_EINSP], ["Autarkiegrad", "Eigenverbrauchsquote"])
    wm.add_chart(ch, "A33")
    ch = LineChart()
    ch.add_data(mref("cum"), titles_from_data=True)
    ch.set_categories(cats)
    style_chart(ch, "Ersparnis seit Inbetriebnahme", "€")
    ch.y_axis.scaling.min = 0
    lines(ch, [C_NETZ], ["Ersparnis kumuliert"])
    wm.add_chart(ch, "K33")

    # ------------------------------------------------------------ Tage
    wt = wb.create_sheet("Tage")
    tcols = [("Datum", None, 11), ("Tag", None, 5), ("Quelle", None, 10), ("PV\nkWh", "pv", 8),
             ("Haus-\nverbrauch kWh", "cons", 10), ("aus Netz\nkWh", "imp", 8), ("→ Netz\nkWh", "exp", 8),
             ("Autarkie", "autarkie", 8), ("Akku\nentladen kWh", "dis", 9), ("SoC min\n%", "soc_min", 7),
             ("SoC max\n%", "soc_max", 7), ("Voll-\nladung", "full", 6)]
    header(wt, 1, [c[0] for c in tcols], [c[2] for c in tcols])
    ft = {"autarkie": FMT_PCT, "soc_min": "0", "soc_max": "0", "full": "0"}
    for i, d in enumerate(D["days"], 2):
        wt.cell(row=i, column=1, value=d["day"]).number_format = "DD.MM.YYYY"
        wt.cell(row=i, column=2, value=mr.WT[d["day"].weekday()])
        wt.cell(row=i, column=3, value=d["src"])
        for j, (_, k, _) in enumerate(tcols[3:], 4):
            v = d.get(k)
            if k == "full" and not v:
                v = None
            c = wt.cell(row=i, column=j, value=round(v, 4) if isinstance(v, float) else v)
            c.number_format = ft.get(k, FMT_KWH)
        grey = d["src"] == "–"
        for j in range(1, len(tcols) + 1):
            c = wt.cell(row=i, column=j)
            c.font = font(color=C_GRAU if grey else C_TEXT)
            c.border = Border(bottom=thin)
    wt.freeze_panes = "D2"
    wt.auto_filter.ref = f"A1:{get_column_letter(len(tcols))}{len(D['days']) + 1}"
    n = len(D["days"])
    ch = LineChart()
    ch.add_data(Reference(wt, min_col=4, min_row=1, max_row=n + 1), titles_from_data=True)
    ch.add_data(Reference(wt, min_col=5, min_row=1, max_row=n + 1), titles_from_data=True)
    ch.set_categories(Reference(wt, min_col=1, min_row=2, max_row=n + 1))
    ch.x_axis.number_format = "MMM"
    style_chart(ch, f"PV-Erzeugung und Hausverbrauch je Tag {y}", "kWh", w=26, h=9)
    lines(ch, [C_SOLAR, C_NETZ], ["PV-Erzeugung", "Hausverbrauch"])
    wt.add_chart(ch, "N2")

    # ------------------------------------------------------------ Übersicht
    wo = wb.create_sheet("Übersicht", 0)
    wo.sheet_view.showGridLines = False
    for col, w in zip("ABCDE", (38, 18, 18, 9, 3)):
        wo.column_dimensions[col].width = w
    wo["A1"] = f"Solix Jahresbericht {y}"
    wo["A1"].font = font(bold=True, size=16)
    src = (f"Datenbasis: {Y['n_own']} Tage eigene Messung, {Y['n_anker']} Tage Anker-Cloud"
           + (f", {Y['n_gap']} lückenhaft" if Y["n_gap"] else "")
           + (f", {Y['n_none']} Tage ohne Daten" if Y["n_none"] else ""))
    wo["A2"] = src
    wo["A2"].font = font(color="666666", size=9)
    header(wo, 4, ["Kennzahl", str(y), f"Vorjahr\n({y - 1})", "Einheit"])

    best_m = max(((i, a) for i, a in enumerate(D["magg"]) if a["n_data"] and a["pv"] is not None),
                 key=lambda t: t[1]["pv"], default=None)
    worst_m = min(((i, a) for i, a in enumerate(D["magg"]) if a["n_data"] >= 20 and a["pv"] is not None),
                  key=lambda t: t[1]["pv"], default=None)
    aut_m = max(((i, a) for i, a in enumerate(D["magg"]) if a["n_data"] >= 20 and a["autarkie"] is not None),
                key=lambda t: t[1]["autarkie"], default=None)

    def mtxt(t, key, fmt):
        return None if not t else f"{mr.MON_KURZ[t[0]]} ({t[1][key]:{fmt}})".replace(".", ",")

    def dtxt(dd, key, fmt):
        return None if not dd else f"{dd[key]:{fmt}}".replace(".", ",") + f" ({dd['day']:%d.%m.})"

    soc_note = (f"ab {Y['soc_first']:%d.%m.}" if Y.get("soc_first") and Y["soc_first"] > D["first"] else "")
    rows = [
        ("Erzeugung", None),
        ("PV-Erzeugung", Y["pv"], P.get("pv"), FMT_KWH, "kWh"),
        ("   davon direkt ins Haus", Y["direct"], P.get("direct"), FMT_KWH, "kWh"),
        ("   davon in den Akku", Y["chg"], P.get("chg"), FMT_KWH, "kWh"),
        ("   davon ins Netz", Y["exp"], P.get("exp"), FMT_KWH, "kWh"),
        ("Spezifischer Ertrag", Y["kwh_kwp"], P.get("kwh_kwp"), "0", "kWh/kWp"),
        ("Ø Erzeugung pro Tag", Y["pv_avg"], P.get("pv_avg"), FMT_KWH, "kWh"),
        ("Verbrauch", None),
        ("Hausverbrauch", Y["cons"], P.get("cons"), FMT_KWH, "kWh"),
        ("   aus Solar (direkt + Akku)", Y["solar_used"], P.get("solar_used"), FMT_KWH, "kWh"),
        ("   aus dem Netz", Y["imp"], P.get("imp"), FMT_KWH, "kWh"),
        ("Tage ganz ohne Netzbezug", Y["no_grid_days"], None, "0", "Tage"),
        ("Quoten", None),
        ("Autarkiegrad", Y["autarkie"], P.get("autarkie"), FMT_PCT, ""),
        ("Eigenverbrauchsquote", Y["eigenquote"], P.get("eigenquote"), FMT_PCT, ""),
        ("Akku", None),
        ("Geladen", Y["chg"], P.get("chg"), FMT_KWH, "kWh"),
        ("Entladen", Y["dis"], P.get("dis"), FMT_KWH, "kWh"),
        ("Vollzyklen", Y["zyklen"], P.get("zyklen"), "0", ""),
        ("Vollladungen (SoC ≥ 99 %)" + (f" {soc_note}" if soc_note else ""), Y["full"], None, "0", ""),
        (f"Tage voll geladen (≥ {mr.SOC_VOLL} %)", Y["tage_voll"], P.get("tage_voll"), "0", "Tage"),
        (f"Tage leer (≤ {mr.SOC_LEER} %)", Y["tage_leer"], P.get("tage_leer"), "0", "Tage"),
        ("Ø Ladezustand", Y["soc_avg"], P.get("soc_avg"), "0", "%"),
        ("Geld und Umwelt", None),
        ("Ersparnis im Jahr", Y["spar"], P.get("spar"), FMT_EUR, ""),
        ("Ersparnis seit Inbetriebnahme", D["total"], None, FMT_EUR, ""),
        ("CO₂ eingespart", Y["co2"], P.get("co2"), "0.0", "kg"),
        ("Rekorde", None),
        ("Bester Monat (PV)", mtxt(best_m, "pv", ".0f"), None, None, "kWh"),
        ("Schwächster Monat (PV)", mtxt(worst_m, "pv", ".0f"), None, None, "kWh"),
        ("Höchste Autarkie", mtxt(aut_m, "autarkie", ".0%"), None, None, ""),
        ("Bester Tag", dtxt(Y["best"], "pv", ".2f"), None, None, "kWh"),
        ("Höchste PV-Leistung", dtxt(Y["peak"], "peak", ".0f"), None, None, "W"),
    ]
    r = 5
    for row in rows:
        if row[1] is None and len(row) == 2:
            c = wo.cell(row=r, column=1, value=row[0])
            c.font = font(bold=True, color=C_KOPF)
            for j in range(1, 5):
                wo.cell(row=r, column=j).fill = sec_fill
            r += 1
            continue
        label, v, pv_, fmt, unit = row
        wo.cell(row=r, column=1, value=label).font = font()
        for j, val in ((2, v), (3, pv_ if P.get("n_data") else None)):
            val = round(val, 4) if isinstance(val, float) else val
            c = wo.cell(row=r, column=j, value=val if val is not None else "–")
            c.font = font(bold=(j == 2), color=C_TEXT if val is not None else C_GRAU)
            c.alignment = Alignment(horizontal="right")
            if fmt and val is not None:
                c.number_format = fmt
        wo.cell(row=r, column=4, value=unit).font = font(color="666666")
        for j in range(1, 5):
            wo.cell(row=r, column=j).border = Border(bottom=thin)
        r += 1
    if D["amort"]:
        A = D["amort"]
        r += 1
        wo.cell(row=r, column=1, value="Amortisation").font = font(bold=True, color=C_KOPF)
        for j in range(1, 5):
            wo.cell(row=r, column=j).fill = sec_fill
        r += 1
        for label, v, fmt in (("Kaufpreis", mr.KAUFPREIS, FMT_EUR), ("Bisher gespart", A["bisher"], FMT_EUR),
                              ("Davon zurückverdient", A["quote"], FMT_PCT), ("Noch offen", A["rest"], FMT_EUR),
                              ("Voraussichtlich abbezahlt", A["eta"].strftime("%m/%Y") if A["eta"] else
                               ("erreicht ✓" if A["rest"] == 0 else "–"), None)):
            wo.cell(row=r, column=1, value=label).font = font()
            c = wo.cell(row=r, column=2, value=v)
            c.font = font(bold=True)
            c.alignment = Alignment(horizontal="right")
            if fmt:
                c.number_format = fmt
            for j in range(1, 5):
                wo.cell(row=r, column=j).border = Border(bottom=thin)
            r += 1
    r += 1
    wo.cell(row=r, column=1, value=f"Ersparnis = Solarstrom selbst genutzt × {mr._de(mr.STROMPREIS, '.2f')} €/kWh. "
                                   "Details im Blatt „Info“.").font = font(color="666666", size=9)
    c1 = chart_pv()
    c1.width, c1.height = 18, 8.5
    wo.add_chart(c1, "F4")
    c2 = chart_cons()
    c2.width, c2.height = 18, 8.5
    wo.add_chart(c2, "F22")

    # ------------------------------------------------------------ Akku
    wa = wb.create_sheet("Akku")
    wa.sheet_view.showGridLines = False
    wa.column_dimensions["A"].width = 44
    for col in "BCDEFG":
        wa.column_dimensions[col].width = 14
    wa["A1"] = f"Akku {y}"
    wa["A1"].font = font(bold=True, size=16)

    def kv(row, label, v, fmt=None, note=None, bold=True):
        wa.cell(row=row, column=1, value=label).font = font()
        c = wa.cell(row=row, column=2, value="–" if v is None else (round(v, 4) if isinstance(v, float) else v))
        c.font = font(bold=bold, color=C_TEXT if v is not None else C_GRAU)
        c.alignment = Alignment(horizontal="left" if isinstance(v, str) else "right")
        if fmt and v is not None:
            c.number_format = fmt
        if note:
            wa.cell(row=row, column=3, value=note).font = font(color="666666", size=9)
        for j in (1, 2):
            wa.cell(row=row, column=j).border = Border(bottom=thin)

    def sec(row, title):
        c = wa.cell(row=row, column=1, value=title)
        c.font = font(bold=True, color=C_KOPF)
        for j in range(1, 8):
            wa.cell(row=row, column=j).fill = sec_fill
        return row + 1

    r = sec(3, "Jahr")
    kv(r, "Nutzbare Kapazität (Nenn)", mr.AKKU_KWH, '0.0" kWh"', mr.CAP_NOTE if mr.AKKU_KWH else None); r += 1
    kv(r, "Vollzyklen im Jahr", Y["zyklen"], "0", "entladen ÷ Nennkapazität"); r += 1
    B = D["bat"]
    C = B.get("counters") if B else None
    if C and C["end"].get("discharged_kwh"):
        kv(r, "Vollzyklen seit Inbetriebnahme", C.get("cycles_total"), "0",
           f"Lebenszeit-Zähler: {C['end']['discharged_kwh']:.0f} kWh entladen"); r += 1
        kv(r, "Wirkungsgrad Akkuzellen (gesamt)", C.get("cell_eff_total"), "0.0%"); r += 1
    kv(r, "Vollladungen", Y["full"], "0", f"SoC-Daten {soc_note}" if soc_note else None); r += 1
    r += 1
    r = sec(r, "Gemessene Kapazität je Monat")
    if D["cap_trend"]:
        for m in sorted(D["cap_trend"]):
            cap, nn = D["cap_trend"][m]
            kv(r, f"   {mr.MONATE[m - 1]}", cap, '0.00" kWh"',
               f"{nn} Entladephase(n)" + (f", {cap / mr.AKKU_KWH:.0%} der Nennkapazität" if mr.AKKU_KWH else ""))
            r += 1
    else:
        kv(r, "   noch keine Messung", None, None, "Entladephasen mit ≥ 30 % SoC am Stück ohne Laden"); r += 1
    r += 1
    r = sec(r, "Einheiten (Akku-Details per MQTT)")
    if B:
        wa.cell(row=r, column=1, value=f"Messungen {B['since']:%d.%m.} – {B['until']:%d.%m.%Y}").font = \
            font(color="666666", size=9)
        r += 1
        for j, h in enumerate(["Einheit", "SoH Ende", "Temp. min", "Temp. max", "Temp. Ø"], 1):
            c = wa.cell(row=r, column=j, value=h)
            c.font = font(bold=True)
        r += 1
        for u in B["units"]:
            wa.cell(row=r, column=1, value=u["name"]).font = font()
            vals = ("n. v." if u["name"] == "Haupteinheit" else
                    (None if u["soh_end"] is None else u["soh_end"] / 100), u["tmin"], u["tmax"], u["tavg"])
            for j, (v, f_) in enumerate(zip(vals, (FMT_PCT, '0" °C"', '0" °C"', '0.0" °C"')), 2):
                c = wa.cell(row=r, column=j, value="–" if v is None else v)
                c.font = font()
                if isinstance(v, (int, float)):
                    c.number_format = f_
            r += 1
        r += 1
        r = sec(r, "Firmware")
        for k, lab in (("sw_version", "Haupteinheit"), ("sw_controller", "Controller"), ("sw_expansion", "Zusatzakkus")):
            v = (B.get("firmware") or {}).get(k)
            kv(r, lab, v[0] if v else None, None, f"seit {v[1][8:10]}.{v[1][5:7]}.{v[1][:4]}" if v else None)
            r += 1
        for day, lab, old_v, new_v in [c_ for c_ in B.get("fw_changes", []) if c_[0][:4] == str(y)]:
            kv(r, f"Update {day[8:10]}.{day[5:7]}.", f"{lab}: {old_v} → {new_v}")
            r += 1
    else:
        kv(r, "keine Akku-Details", None, None, "werden seit 27.11.2026 per MQTT erfasst")

    # ------------------------------------------------------------ Info
    wi = wb.create_sheet("Info")
    wi.column_dimensions["A"].width = 30
    wi.column_dimensions["B"].width = 95
    info = [
        ("Rechenweg", "wie im Monatsbericht: pro Tag eigene Messung (≥ 95 % erfasst) oder Anker-Tageswerte"),
        ("Ersparnis", f"Solarstrom selbst genutzt × {mr.STROMPREIS:.2f} €/kWh"),
        ("Ersparnis zählt ab", f"{D['start']:%d.%m.%Y}" if D["start"] else "–"),
        ("SoC", "aus Minutenwerten (power_samples) und für ältere Tage aus den Logzeilen (run_log + Archiv); "
                "SoC 0 wird als Messfehler ignoriert"),
        ("Vollladung", "SoC erreicht ≥ 99 %, nachdem er unter 95 % war"),
        ("Tage ohne Netzbezug", "Netzbezug am Tag unter 0,05 kWh"),
        ("Vollzyklen", "Akku entladen ÷ Nennkapazität" + (f" ({mr.AKKU_KWH:.1f} kWh)" if mr.AKKU_KWH else "")),
        ("Erstellt", f"{dt.datetime.now():%d.%m.%Y %H:%M} auf dem Solix-Pi"),
    ]
    for i, (k, v) in enumerate(info, 1):
        wi.cell(row=i, column=1, value=k).font = font(bold=True)
        c = wi.cell(row=i, column=2, value=v)
        c.font = font()
        c.alignment = Alignment(wrap_text=True, vertical="top")

    for ws in wb.worksheets:
        ws.sheet_properties.tabColor = {"Übersicht": C_SOLAR, "Monate": C_NETZ, "Tage": C_AKKU,
                                        "Akku": C_EINSP}.get(ws.title)
    wb.active = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


# ====================================================================== Mail
def summary_lines(D: dict) -> list:
    Y, P = D["year"], D["prev"]
    de, pct = mr._de, (lambda v: "–" if v is None else f"{v * 100:.0f} %")
    out = [("PV-Erzeugung", f"{de(Y['pv'], '.0f')} kWh"),
           ("Hausverbrauch", f"{de(Y['cons'], '.0f')} kWh"),
           ("aus Solar / aus dem Netz", f"{de(Y['solar_used'], '.0f')} / {de(Y['imp'], '.0f')} kWh"),
           ("Autarkiegrad", pct(Y["autarkie"])),
           ("Eigenverbrauchsquote", pct(Y["eigenquote"])),
           ("Ersparnis im Jahr", f"{de(Y['spar'], '.2f')} €")]
    if D["total"] is not None:
        out.append(("Ersparnis seit Inbetriebnahme", f"{de(D['total'], '.2f')} €"))
    out.append(("CO₂ eingespart", f"{de(Y['co2'], '.0f')} kg"))
    if Y["best"]:
        out.append(("Bester Tag", f"{Y['best']['day']:%d.%m.} mit {de(Y['best']['pv'], '.2f')} kWh"))
    out.append(("Akku", f"{de(Y['zyklen'], '.0f')} Vollzyklen · {Y['full']} Vollladungen"))
    if P.get("n_data") and P.get("pv"):
        out.append(("PV ggü. Vorjahr", f"{(Y['pv'] / P['pv'] - 1) * 100:+.0f} %"))
    if D["amort"]:
        a = D["amort"]
        out.append(("Amortisation", f"{a['quote'] * 100:.0f} % zurückverdient"
                    + (f", voraussichtlich {a['eta']:%m/%Y}" if a["eta"] else "")))
    return out


def build_mail(D: dict, xlsx: Path) -> EmailMessage:
    user = os.getenv("MAIL_USER", "").strip()
    sender = os.getenv("MAIL_FROM", "").strip() or user
    to = [a.strip() for a in (os.getenv("MAIL_TO", "") or user).split(",") if a.strip()]
    y, Y = D["y"], D["year"]
    lines = summary_lines(D)
    quelle = f"{Y['n_own']} Tage eigene Messung, {Y['n_anker']} Tage Anker-Cloud, {Y['n_none']} Tage ohne Daten"
    text = [f"Solix Jahresbericht {y}", ""] + [f"{k}: {v}" for k, v in lines] + [
        "", f"Datenbasis: {quelle}", "Alle Details und Diagramme in der Excel-Datei im Anhang."]
    rows = "".join(f'<tr><td style="padding:6px 16px 6px 0;color:#555">{k}</td>'
                   f'<td style="padding:6px 0;font-weight:bold;text-align:right">{v}</td></tr>' for k, v in lines)
    html = f"""<!DOCTYPE html><html><body style="font-family:Arial,Helvetica,sans-serif;color:#191919;margin:0;padding:16px">
<div style="max-width:520px">
<div style="border-left:6px solid #F2A600;padding:4px 0 4px 12px;margin-bottom:12px">
<div style="font-size:13px;color:#666">Solix Jahresbericht</div>
<div style="font-size:22px;font-weight:bold">{y}</div></div>
<table style="border-collapse:collapse;font-size:15px;width:100%">{rows}</table>
<p style="font-size:12px;color:#666;margin-top:16px">Datenbasis: {quelle}.<br>
Monate, Tage, Akku und Diagramme in der Excel-Datei im Anhang.</p>
</div></body></html>"""
    msg = EmailMessage()
    msg["Subject"] = f"☀️ Solix Jahresbericht {y}"
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content("\n".join(text))
    msg.add_alternative(html, subtype="html")
    msg.add_attachment(xlsx.read_bytes(), maintype="application",
                       subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=xlsx.name)
    return msg


# ====================================================================== main
def main() -> None:
    p = argparse.ArgumentParser(description="Solix-Jahresbericht (Excel per E-Mail)")
    p.add_argument("--db-path", default=mr.DB_DEFAULT)
    p.add_argument("--year", type=int, help="Jahr (Default: Vorjahr)")
    p.add_argument("--out", help="Ausgabedatei (Default: REPORT_DIR/Solix_Jahr_JJJJ.xlsx)")
    p.add_argument("--dry-run", action="store_true", help="nur Datei erzeugen, nichts senden")
    a = p.parse_args()
    y = a.year or dt.date.today().year - 1
    out = Path(a.out) if a.out else mr.REPORT_DIR / f"Solix_Jahr_{y}.xlsx"
    try:
        con = sqlite3.connect(f"file:{a.db_path}?mode=ro", uri=True, timeout=30)
        try:
            D = build_year(con, a.db_path, y)
        finally:
            con.close()
        if not D["year"]["n_data"]:
            raise RuntimeError(f"keine Daten für {y}")
        build_excel(D, out)
        print(f"📄 {out}")
        for k, v in summary_lines(D):
            print(f"  {k:<30} {v}")
        Y = D["year"]
        print(f"  Datenbasis: {Y['n_own']} eigen, {Y['n_anker']} Anker, {Y['n_gap']} lückenhaft, {Y['n_none']} ohne")
        if a.dry_run:
            print("(dry-run – nichts gesendet)")
            return
        mr.send_mail(build_mail(D, out))
        print(f"✅ Mail gesendet an {os.getenv('MAIL_TO') or os.getenv('MAIL_USER')}")
        mr.send_telegram(f"📊 Solix-Jahresbericht {y} per Mail verschickt.\n"
                         f"PV {mr._de(Y['pv'], '.0f')} kWh · Autarkie {mr._de((Y['autarkie'] or 0) * 100, '.0f')} % · "
                         f"Ersparnis {mr._de(Y['spar'], '.2f')} €")
    except Exception as e:
        traceback.print_exc()
        if not a.dry_run:
            mr.send_telegram(f"❌ Solix-Jahresbericht {y} fehlgeschlagen:\n{type(e).__name__}: {e}\n\n"
                             f"Details: journalctl -u solix-yearly-report")
        sys.exit(1)


if __name__ == "__main__":
    main()