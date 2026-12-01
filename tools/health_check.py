#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""health_check.py – Solix-Waechter mit Telegram-Warnungen.

Laeuft per systemd-Timer alle 15 Minuten (:02/:17/:32/:47), liest nur die DB + Systemwerte und meldet:
  - solix-main schreibt keine Daten mehr (Absturz, Haenger, Neustart-Schleife)
  - Anker-Cloud liefert keine Daten
  - Shelly 3EM (Netz) nicht erreichbar
  - Shelly-Anzeige (Virtual Components) / Wall Display nicht erreichbar
  - Akku-Details per MQTT kommen nicht mehr (erst aktiv, sobald es Akkuwerte gibt)
  - Akkuwerte unplausibel (SoC/Temperatur/SoH ausserhalb sinnvoller Grenzen)
  - Firmware der Solarbank hat sich geaendert (einmalige Info)
  - letztes USB-Backup aelter als 35 Tage (Erinnerung woechentlich)
  - Akku-SoC unter Grenzwert (standardmaessig AUS, per SOC_ALERT_BELOW aktivierbar)
  - systemd-Dienst im Zustand "failed"
  - SD-Karte fast voll, CPU zu heiss

Pro Problem genau EINE Meldung (Erinnerung alle REMIND_H Stunden) und eine Entwarnung,
sobald es behoben ist. Der Zustand liegt in STATE_DIR/state.json.

Umgebungsvariablen:
  BOT_TOKEN, CHAT_ID       Telegram (wie beim Tageszitat, /etc/telegram/notify.env)
  SOC_ALERT_BELOW          SoC-Grenze in %  (Default 0 = aus)
  REMIND_H                 Erinnerung bei andauerndem Problem (Default 12)
  STATE_DIR                Default /var/lib/solix-health (systemd StateDirectory)

Aufruf:
  health_check.py              pruefen + ggf. senden
  health_check.py --dry-run    nur anzeigen (kein Senden, Zustand bleibt unveraendert)
  health_check.py --test       Testnachricht senden
"""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DB_PATH = os.getenv("SOLIX_DB_PATH", "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db")
STATE_DIR = Path(os.getenv("STATE_DIR", "/var/lib/solix-health"))
SOC_ALERT_BELOW = float(os.getenv("SOC_ALERT_BELOW", "0"))  # 0 = aus (Standard)
REMIND_S = float(os.getenv("REMIND_H", "12")) * 3600

# Die DB wird alle 10 min geschrieben -> Daten sind normal bis ~10 min alt.
STALE_S = 25 * 60          # aelter = solix-main schreibt nicht mehr
CLOUD_STALE_S = 25 * 60    # run_log frisch, aber keine Messwerte -> Cloud-Problem
WINDOW_MIN = 15            # Fenster fuer Shelly-Pruefungen (letzte N Minuten)
BATTERY_STALE_S = 45 * 60  # Akkuwerte per MQTT kommen alle 10 min (+10 min DB-Schreibintervall)
BACKUP_LOG = "/var/log/solix-usb-backup.log"
BACKUP_MAX_DAYS = 35       # Erinnerung, wenn das letzte erfolgreiche USB-Backup aelter ist
BACKUP_REMIND_S = 7 * 86400
# Plausibilitaet der Akkuwerte (falsch zugeordnete MQTT-Felder nach Firmware-/Bibliotheks-Update)
PLAUS_TEMP = (-20.0, 70.0)
PLAUS_SOH = (50.0, 100.0)
PLAUS_SOC_SPREAD = 25.0    # %-Punkte Unterschied zwischen den Einheiten
FW_STATE = "firmware.json"
DISK_ALERT_PCT = 90
CPU_ALERT_C = 75.0
# Dauerdienste + die Einmal-Dienste der Timer (ein fehlgeschlagener Lauf bleibt "failed" bis zum
# naechsten erfolgreichen Lauf)
WATCH_UNITS = ["solix-main.service", "solix-epaper-daemon.service",
               "solix-anker-sync.service", "solix-monthly-report.service",
               "solix-db-maintenance.service", "solix-cloud-backup.service",
               "solix-yearly-report.service"]


@dataclass
class Check:
    key: str
    problem: bool
    title: str
    detail: str = ""
    remind_s: Optional[float] = None   # eigenes Erinnerungsintervall (None = REMIND_H)


# ---------------------------------------------------------------- Helfer
def _db() -> Optional[sqlite3.Connection]:
    if not os.path.isfile(DB_PATH):
        return None
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)


def _one(con, sql, params=()):
    try:
        return con.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None


def _all(con, sql, params=()):
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _age_min(ts: Optional[int], now: float) -> str:
    return "nie" if ts is None else f"vor {int((now - ts) // 60)} min"


# ---------------------------------------------------------------- Pruefungen
def run_checks(now: float) -> list[Check]:
    checks: list[Check] = []
    con = _db()
    if con is None:
        return [Check("db", True, "Datenbank fehlt", DB_PATH)]
    try:
        last_log = (_one(con, "SELECT MAX(ts) FROM run_log") or [None])[0]
        last_pow = (_one(con, "SELECT MAX(ts) FROM power_samples") or [None])[0]

        # 1) solix-main schreibt ueberhaupt noch?
        main_down = last_log is None or now - last_log > STALE_S
        checks.append(Check("main_stale", main_down, "solix-main schreibt keine Daten",
                            f"Letzter Eintrag {_age_min(last_log, now)}"))

        # 2) Anker-Cloud: Log laeuft, aber keine Messwerte
        cloud_down = (not main_down) and (last_pow is None or now - last_pow > CLOUD_STALE_S)
        last_err = _one(con, "SELECT line FROM run_log ORDER BY ts DESC LIMIT 1")
        checks.append(Check("cloud", cloud_down, "Anker-Cloud liefert keine Daten",
                            f"Letzte Messung {_age_min(last_pow, now)}"
                            + (f"\n{last_err[0][:150]}" if cloud_down and last_err else "")))

        # Pruefungen auf den letzten Minuten (nur sinnvoll, wenn Daten frisch sind)
        fresh = not main_down and not cloud_down
        since = int(now) - WINDOW_MIN * 60 - 10 * 60  # +10 min wegen DB-Schreibintervall

        # 3) Shelly 3EM: grid ist NULL in allen Messungen des Fensters
        rows = _all(con, "SELECT grid FROM power_samples WHERE ts >= ?", (since,))
        missing = sum(r[0] is None for r in rows)
        em_down = fresh and len(rows) >= 5 and missing == len(rows)
        checks.append(Check("shelly_em", em_down, "Shelly 3EM (Netz) nicht erreichbar",
                            f"{missing} von {len(rows)} Messungen ohne Netzwert"))

        # 4) Shelly-Anzeige / Wall Display: Fehler in den meisten Logzeilen
        # Logzeile ohne den Akku-Anhang " | Akku …" (seit main v2.4) auswerten
        lines = [(r[0] or "").split(" | ")[0] for r in _all(con, "SELECT line FROM run_log WHERE ts >= ?", (since,))]
        data_lines = [ln for ln in lines if "Fehler im Loop" not in ln and "Warte auf" not in ln]
        n = len(data_lines)
        vc_err = sum("Teil-Fehler" in ln for ln in data_lines)
        wd_err = sum(ln.rstrip().endswith(" X") for ln in data_lines)
        checks.append(Check("shelly_vc", fresh and n >= 5 and vc_err >= 0.8 * n,
                            "Shelly-Anzeige (Virtual Components) gestört",
                            f"{vc_err} von {n} Minuten mit Sendefehler"))
        checks.append(Check("wall_display", fresh and n >= 5 and wd_err >= 0.8 * n,
                            "Wall Display nicht erreichbar", f"{wd_err} von {n} Minuten ohne Antwort"))

        # 4b) Akku-Details per MQTT: nur pruefen, wenn es die Tabelle schon mit Daten gibt
        has_bat = _one(con, "SELECT name FROM sqlite_master WHERE type='table' AND name='battery_samples'")
        last_bat = (_one(con, "SELECT MAX(ts) FROM battery_samples") or [None])[0] if has_bat else None
        if last_bat is not None:
            bat_stale = (not main_down) and now - last_bat > BATTERY_STALE_S
            checks.append(Check("battery_mqtt", bat_stale, "Akku-Details (MQTT) kommen nicht mehr",
                                f"Letzte Akkuwerte {_age_min(last_bat, now)}"))
            if not bat_stale:
                checks.append(_plausibility(con))

        # 5) SoC
        if SOC_ALERT_BELOW > 0:
            r = _one(con, "SELECT soc, ts FROM soc_samples ORDER BY ts DESC LIMIT 1")
            low = bool(r and r[0] is not None and now - r[1] < STALE_S and r[0] < SOC_ALERT_BELOW)
            checks.append(Check("soc_low", low, f"Akku unter {SOC_ALERT_BELOW:.0f} %",
                                f"SoC {r[0]:.0f} %" if r else ""))
    finally:
        con.close()

    # 6) systemd-Dienste
    for unit in WATCH_UNITS:
        try:
            st = subprocess.run(["systemctl", "is-active", unit], capture_output=True,
                                text=True, timeout=5).stdout.strip()
        except Exception:
            st = "unknown"
        checks.append(Check(f"unit:{unit}", st == "failed", f"Dienst {unit} ist ausgefallen",
                            f"Status: {st}"))

    # 7) SD-Karte
    try:
        du = shutil.disk_usage("/")
        pct = 100 * (du.total - du.free) / du.total
        checks.append(Check("disk", pct >= DISK_ALERT_PCT, "SD-Karte fast voll",
                            f"{pct:.0f} % belegt, {du.free / 1024**3:.1f} GiB frei"))
    except Exception:
        pass

    # 8) CPU-Temperatur
    try:
        temp = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000.0
        checks.append(Check("cpu_temp", temp >= CPU_ALERT_C, "Raspberry Pi zu heiß", f"CPU {temp:.1f} °C"))
    except Exception:
        pass

    # 9) USB-Backup zu alt (nur, wenn es ein Protokoll gibt)
    last_ok = last_backup_ok()
    if last_ok is not None:
        days = (now - last_ok) / 86400
        old_b = days > BACKUP_MAX_DAYS
        d = int(days)
        checks.append(Check("backup_old", old_b, f"USB-Backup älter als {BACKUP_MAX_DAYS} Tage",
                            "Letztes erfolgreiches Backup "
                            + ("heute" if d == 0 else "vor 1 Tag" if d == 1 else f"vor {d} Tagen")
                            + (" – bitte Backup-Pi.cmd starten" if old_b else ""),
                            remind_s=BACKUP_REMIND_S))

    return checks


def _plausibility(con) -> Check:
    """Letzte Akkuwerte auf Plausibilitaet pruefen."""
    r = _one(con, "SELECT soc_total, soc_main, soc_exp1, soc_exp2, temp_main, temp_exp1, temp_exp2, "
                  "soh_exp1, soh_exp2 FROM battery_samples ORDER BY ts DESC LIMIT 1")
    probs = []
    if r:
        names = ("SoC gesamt", "SoC Haupt", "SoC Akku 1", "SoC Akku 2", "Temp. Haupt", "Temp. Akku 1",
                 "Temp. Akku 2", "SoH Akku 1", "SoH Akku 2")
        for i, (name, v) in enumerate(zip(names, r)):
            if v is None:
                continue
            lo, hi = (0.0, 100.0) if i < 4 else (PLAUS_TEMP if i < 7 else PLAUS_SOH)
            if not lo <= v <= hi:
                probs.append(f"{name} {v:g} (erwartet {lo:g}–{hi:g})")
        socs = [v for v in r[1:4] if v is not None]
        if len(socs) >= 2 and max(socs) - min(socs) > PLAUS_SOC_SPREAD:
            probs.append(f"SoC der Einheiten {'/'.join(f'{v:g}' for v in socs)} % – mehr als "
                         f"{PLAUS_SOC_SPREAD:g} %-Punkte Unterschied")
    return Check("battery_plausible", bool(probs), "Akkuwerte unplausibel (Firmware-Update?)",
                 "\n".join(probs) + ("\nBitte tools/mqtt_probe.py laufen lassen." if probs else ""))


def last_backup_ok() -> Optional[float]:
    """Zeitpunkt (Unix) des letzten erfolgreichen USB-Backups laut Protokoll, sonst None."""
    try:
        with open(BACKUP_LOG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-2000:]
    except OSError:
        return None
    for line in reversed(lines):
        if "Fertig in" in line:
            try:
                return time.mktime(time.strptime(line[1:20], "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                continue
    return None


def firmware_news(state_dir: Path) -> tuple[list[str], Optional[dict]]:
    """Meldung, wenn sich ein Firmware-Stand der Solarbank geaendert hat (einmalig je Aenderung)."""
    con = _db()
    if con is None:
        return [], None
    try:
        has = _one(con, "SELECT name FROM sqlite_master WHERE type='table' AND name='device_daily'")
        r = _one(con, "SELECT sw_version, sw_controller, sw_expansion FROM device_daily "
                      "WHERE sw_version IS NOT NULL ORDER BY day DESC LIMIT 1") if has else None
    finally:
        con.close()
    if not r:
        return [], None
    cur = dict(zip(("Haupteinheit", "Controller", "Zusatzakkus"), r))
    path = state_dir / FW_STATE
    try:
        old = json.loads(path.read_text())
    except Exception:
        old = None
    msgs = []
    if old:
        changes = [f"{k}: {old.get(k)} → {v}" for k, v in cur.items() if v and old.get(k) and old.get(k) != v]
        if changes:
            msgs.append("🔄 Solarbank-Firmware aktualisiert\n" + "\n".join(changes)
                        + "\n\nBitte einmal tools/mqtt_probe.py laufen lassen und prüfen, "
                          "ob SoC, Temperatur und SoH noch stimmen.")
    return msgs, (cur if cur != old else None)


def save_firmware(state_dir: Path, cur: dict) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / FW_STATE).write_text(json.dumps(cur))


# ---------------------------------------------------------------- Zustand + Meldungen
def load_state() -> dict:
    try:
        return json.loads((STATE_DIR / "state.json").read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / "state.json.tmp"
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_DIR / "state.json")


def _dauer(sec: float) -> str:
    m = int(sec // 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


def evaluate(checks: list[Check], state: dict, now: float) -> tuple[list[str], dict]:
    """Ermittelt zu sendende Meldungen und den neuen Zustand."""
    msgs: list[str] = []
    new_state = dict(state)
    for c in checks:
        entry = new_state.get(c.key)
        if c.problem:
            if entry is None:
                entry = {"since": now, "notified": 0, "title": c.title}
            if now - entry["notified"] >= (c.remind_s or REMIND_S):
                prefix = "⚠️" if entry["notified"] == 0 else "⏰ Weiterhin:"
                msgs.append(f"{prefix} {c.title}\n{c.detail}".strip())
                entry["notified"] = now
            new_state[c.key] = entry
        elif entry is not None:
            if entry.get("notified"):
                msgs.append(f"✅ Behoben: {entry.get('title', c.title)} (Dauer {_dauer(now - entry['since'])})")
            del new_state[c.key]
    return msgs, new_state


def send_telegram(text: str) -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    chat_id = os.getenv("CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("BOT_TOKEN oder CHAT_ID fehlt (Umgebungsvariablen)")
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20) as r:
        if r.status != 200:
            raise RuntimeError(f"Telegram HTTP {r.status}")


def main() -> None:
    p = argparse.ArgumentParser(description="Solix-Waechter mit Telegram-Warnungen")
    p.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts senden/speichern")
    p.add_argument("--test", action="store_true", help="Testnachricht senden")
    args = p.parse_args()

    if args.test:
        send_telegram("🧪 Solix-Wächter: Testnachricht – Warnungen kommen hier an.")
        print("✅ Testnachricht gesendet")
        return

    now = time.time()
    checks = run_checks(now)
    problems = [c for c in checks if c.problem]
    # Normalbetrieb: eine Zeile. Details nur bei Problemen oder mit --dry-run.
    if args.dry_run or problems:
        for c in checks:
            if args.dry_run or c.problem:
                print(f"{'PROBLEM' if c.problem else 'ok':<8} {c.key:<34} "
                      f"{c.detail.splitlines()[0] if c.detail else ''}")
    if not problems:
        print(f"Wächter: alles ok ({len(checks)} Prüfungen)")

    old_state = load_state()
    msgs, new_state = evaluate(checks, old_state, now)
    fw_new = None
    try:
        fw_msgs, fw_new = firmware_news(STATE_DIR)
        msgs += fw_msgs
    except Exception as e:
        print(f"Firmware-Prüfung fehlgeschlagen: {e}")
    if args.dry_run:
        for m in msgs:
            print("\n[würde senden]\n" + m)
        return

    if msgs:
        text = "🛰 Solix-Wächter\n\n" + "\n\n".join(msgs)
        try:
            send_telegram(text)
            print(f"Gesendet: {len(msgs)} Meldung(en)")
        except Exception as e:
            # Zustand NICHT speichern -> beim naechsten Lauf erneut versuchen
            print(f"Senden fehlgeschlagen: {e}")
            raise SystemExit(1)
    # nur schreiben, wenn sich etwas geaendert hat (schont die SD-Karte: sonst 12x pro Stunde)
    if new_state != old_state:
        save_state(new_state)
    if fw_new:
        save_firmware(STATE_DIR, fw_new)   # erst nach erfolgreichem Senden merken


if __name__ == "__main__":
    main()