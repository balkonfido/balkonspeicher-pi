#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""db_maintenance.py – telemetry.db schlank halten (monatlich per Timer).

run_log speichert jede Minute die komplette Ausgabezeile und ist der Hauptgrund für die Größe
der Datenbank. Die Messwerte stehen ohnehin in power_samples / soc_samples / meter_daily.
Für Einträge älter als --days (Standard 90 Tage):
  - ZUERST werden alle betroffenen Zeilen in ein gepacktes Archiv geschrieben
    (src/data/archive/run_log_bis_JJJJ-MM-TT.csv.gz) – es geht nichts verloren,
  - dann werden Logzeilen OHNE Tagesertrag gelöscht (vor dem 24.11.2026 sind das alle),
  - bei den übrigen wird nur der Text geleert (ts und daily_kwh bleiben erhalten).
Danach wird die Datei mit VACUUM verdichtet (nur bei genug freiem Platz).
Alle anderen Tabellen bleiben unverändert.

Zusätzlich: alte VS-Code-Server-Versionen in ~/.vscode-server aufräumen (je ~600 MB).
Behalten wird nur die zuletzt benutzte Version (laut lru.json) und das neueste
code-…-Programm. Ist VS Code gerade verbunden, wird nichts angefasst.

Aufruf:
  db_maintenance.py              ausdünnen + verdichten
  db_maintenance.py --dry-run    nur anzeigen, was passieren würde
  db_maintenance.py --days 180   Logtext länger behalten
  db_maintenance.py --no-vscode  VS-Code-Reste nicht aufräumen
"""

import glob
import json

import argparse
import csv
import datetime as dt
import gzip
import os
import shutil
import sqlite3
import sys
import time

DB_DEFAULT = os.getenv("SOLIX_DB_PATH", "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db")


def mb(n: float) -> str:
    return f"{n / 1024 / 1024:.1f} MB".replace(".", ",")


def dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def vscode_running() -> bool:
    """Läuft irgendein VS-Code-Server-Prozess? Dann nichts anfassen."""
    for cmd in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(cmd, "rb") as f:
                args = f.read().split(b"\0")[:2]   # Programm (+ bei "sh x" das Skript)
            if any(b"/.vscode-server/" in a for a in args):
                return True
        except OSError:
            pass
    return False


def vscode_cleanup(dry_run: bool) -> None:
    base = os.path.expanduser("~/.vscode-server")
    servers = os.path.join(base, "cli", "servers")
    if not os.path.isdir(base):
        return
    if vscode_running():
        print("VS Code: gerade verbunden – Aufräumen übersprungen.")
        return
    dirs = [d for d in glob.glob(os.path.join(servers, "Stable-*")) if os.path.isdir(d)]
    keep = None
    try:
        with open(os.path.join(servers, "lru.json"), encoding="utf-8") as f:
            for name in json.load(f):
                cand = os.path.join(servers, name)
                if cand in dirs:
                    keep = cand
                    break
    except (OSError, ValueError):
        pass
    if keep is None and dirs:
        keep = max(dirs, key=os.path.getmtime)
    old_dirs = [d for d in dirs if d != keep]
    clis = [f for f in glob.glob(os.path.join(base, "code-*")) if os.path.isfile(f)]
    newest_cli = max(clis, key=os.path.getmtime) if clis else None
    old_clis = [f for f in clis if f != newest_cli]
    if not old_dirs and not old_clis:
        print("VS Code: nichts aufzuräumen.")
        return
    freed = sum(dir_size(d) for d in old_dirs) + sum(os.path.getsize(f) for f in old_clis)
    print(f"VS Code: {len(old_dirs)} alte Server-Versionen, {len(old_clis)} alte code-Programme "
          f"({mb(freed)}); behalten: {os.path.basename(keep) if keep else '–'}")
    if dry_run:
        print("(dry-run – VS Code unverändert)")
        return
    for d in old_dirs:
        shutil.rmtree(d, ignore_errors=True)
    for f in old_clis:
        try:
            os.remove(f)
        except OSError:
            pass
    print(f"VS Code: {mb(freed)} freigegeben.")


def main() -> None:
    p = argparse.ArgumentParser(description="telemetry.db ausdünnen und verdichten")
    p.add_argument("--db-path", default=DB_DEFAULT)
    p.add_argument("--days", type=int, default=90, help="Logtext jünger als so viele Tage bleibt (Default 90)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-vacuum", action="store_true", help="nicht verdichten")
    p.add_argument("--no-vscode", action="store_true", help="VS-Code-Reste nicht aufräumen")
    args = p.parse_args()
    try:
        db_maintenance(args)
    finally:
        if not args.no_vscode:
            try:
                vscode_cleanup(args.dry_run)
            except Exception as e:  # Aufräumen darf die Wartung nie scheitern lassen
                print(f"VS Code: Aufräumen fehlgeschlagen ({e})")


def db_maintenance(args) -> None:
    if not os.path.isfile(args.db_path):
        print(f"Datenbank fehlt: {args.db_path}")
        sys.exit(1)
    size0 = os.path.getsize(args.db_path)
    cutoff = int(time.time()) - args.days * 86400

    con = sqlite3.connect(args.db_path, timeout=60)
    try:
        n_del = con.execute("SELECT COUNT(*) FROM run_log WHERE ts < ? AND daily_kwh IS NULL",
                            (cutoff,)).fetchone()[0]
        n_clr = con.execute("SELECT COUNT(*) FROM run_log WHERE ts < ? AND daily_kwh IS NOT NULL "
                            "AND line IS NOT NULL", (cutoff,)).fetchone()[0]
        print(f"DB {mb(size0)} · Logzeilen älter als {args.days} Tage: {n_del} löschen, {n_clr} Text leeren "
              f"(vorher Archiv als .csv.gz)")
        if args.dry_run:
            print("(dry-run – nichts geändert)")
            return
        if n_del or n_clr:
            arch_dir = os.path.join(os.path.dirname(args.db_path), "archive")
            os.makedirs(arch_dir, exist_ok=True)
            arch = os.path.join(arch_dir, f"run_log_bis_{dt.date.fromtimestamp(cutoff):%Y-%m-%d}.csv.gz")
            n_arch = 0
            # erst vollstaendig schreiben, dann loeschen (Abbruch -> DB unveraendert)
            with gzip.open(arch + ".tmp", "wt", encoding="utf-8", newline="") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["ts", "zeit", "daily_kwh", "line"])
                for ts, line, kwh in con.execute(
                        "SELECT ts, line, daily_kwh FROM run_log WHERE ts < ? AND line IS NOT NULL ORDER BY ts",
                        (cutoff,)):
                    w.writerow([ts, dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"), kwh, line])
                    n_arch += 1
            os.replace(arch + ".tmp", arch)
            print(f"Archiv: {arch} ({n_arch} Zeilen, {mb(os.path.getsize(arch))})")
        with con:
            con.execute("DELETE FROM run_log WHERE ts < ? AND daily_kwh IS NULL", (cutoff,))
            con.execute("UPDATE run_log SET line = NULL WHERE ts < ? AND daily_kwh IS NOT NULL "
                        "AND line IS NOT NULL", (cutoff,))
        if args.no_vacuum:
            print("Ausgedünnt (ohne Verdichten).")
            return
        free = shutil.disk_usage(os.path.dirname(args.db_path)).free
        if free < 2 * size0 + 100 * 1024 * 1024:
            print(f"Zu wenig freier Platz für VACUUM ({mb(free)} frei) – übersprungen.")
            return
        con.execute("VACUUM")
    finally:
        con.close()
    print(f"Fertig: {mb(size0)} → {mb(os.path.getsize(args.db_path))}")


if __name__ == "__main__":
    main()