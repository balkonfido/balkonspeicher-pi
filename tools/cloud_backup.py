#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cloud_backup.py – tägliche, verschlüsselte Kopie der telemetry.db in die GMX Cloud (WebDAV).

Ablauf:
  1. konsistente Kopie der Datenbank im Arbeitsspeicher (SQLite-Backup, solix-main läuft weiter)
  2. mit 7-Zip (AES-256, auch Dateinamen verschlüsselt) in /dev/shm packen – RAM, nicht SD-Karte
  3. hochladen nach  /Solix-Backup/taeglich/telemetry_JJJJ-MM-TT.7z
     am 1. des Monats zusätzlich  /Solix-Backup/monatlich/telemetry_JJJJ-MM.7z  (Stand Vormonatsende)
  4. Größe in der Cloud prüfen, alte Kopien löschen (Standard: 7 Tage, 12 Monate)

Einstellungen in /etc/solix/cloud.env (640 root:solix_pi):
  CLOUD_USER         GMX-Adresse des Cloud-Kontos
  CLOUD_PASSWORD     GMX-App-Passwort für die Cloud
  BACKUP_PASSWORT    Kennwort für die 7z-Dateien (zusätzlich im Passwort-Manager aufbewahren!)
  optional: CLOUD_WEBDAV_URL (Default https://webdav.mc.gmx.net), CLOUD_FOLDER (Default /Solix-Backup)

Wiederherstellen unter Windows: .7z aus der GMX Cloud herunterladen, mit 7-Zip öffnen, Kennwort eingeben.

Aufruf:
  cloud_backup.py               sichern + aufräumen
  cloud_backup.py --dry-run     nur Archiv bauen und Größe zeigen (nichts hochladen)
  cloud_backup.py --list        Kopien in der Cloud anzeigen
  cloud_backup.py --test        neueste Kopie herunterladen und mit dem Kennwort prüfen (7z t)
"""

import argparse
import base64
import datetime as dt
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _load_env() -> None:
    f = os.getenv("CLOUD_ENV_FILE", "/etc/solix/cloud.env")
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
        pass


_load_env()
DB_DEFAULT = os.getenv("SOLIX_DB_PATH", "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db")
WEBDAV = os.getenv("CLOUD_WEBDAV_URL", "https://webdav.mc.gmx.net").rstrip("/")
FOLDER = os.getenv("CLOUD_FOLDER", "/Solix-Backup").rstrip("/")
RAMDIR = "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir()


def mb(n: float) -> str:
    return f"{n / 1024 / 1024:.1f} MB".replace(".", ",")


# ---------------------------------------------------------------- WebDAV
class Dav:
    def __init__(self, user: str, pw: str):
        self.auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()

    def req(self, method: str, path: str, data=None, headers=None, timeout=300):
        r = urllib.request.Request(WEBDAV + urllib.parse.quote(path), data=data, method=method)
        r.add_header("Authorization", self.auth)
        for k, v in (headers or {}).items():
            r.add_header(k, v)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def mkdir(self, path: str) -> None:
        st, _ = self.req("MKCOL", path + "/")
        if st not in (201, 405):
            raise RuntimeError(f"Ordner {path} anlegen: HTTP {st}")

    def put(self, path: str, data: bytes) -> None:
        st, _ = self.req("PUT", path, data, {"Content-Type": "application/octet-stream"})
        if st not in (200, 201, 204):
            raise RuntimeError(f"Hochladen {path}: HTTP {st}")

    def listdir(self, path: str) -> dict:
        """{dateiname: groesse} eines Ordners (Depth 1)."""
        body = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                b'<d:getcontentlength/></d:prop></d:propfind>')
        st, resp = self.req("PROPFIND", path + "/", body, {"Depth": "1", "Content-Type": "application/xml"})
        if st == 404:
            return {}
        if st not in (200, 207):
            raise RuntimeError(f"Ordner {path} lesen: HTTP {st}")
        out = {}
        txt = resp.decode("utf-8", "replace")
        for block in re.findall(r"<(?:\w+:)?response\b.*?</(?:\w+:)?response>", txt, re.S):
            href = re.search(r"<(?:\w+:)?href>(.*?)</(?:\w+:)?href>", block, re.S)
            size = re.search(r"<(?:\w+:)?getcontentlength>(\d+)<", block)
            if href and size:
                name = urllib.parse.unquote(href.group(1)).rstrip("/").rsplit("/", 1)[-1]
                out[name] = int(size.group(1))
        return out

    def delete(self, path: str) -> None:
        st, _ = self.req("DELETE", path)
        if st not in (200, 204, 404):
            raise RuntimeError(f"Löschen {path}: HTTP {st}")


# ---------------------------------------------------------------- Archiv
def snapshot_bytes(db_path: str) -> bytes:
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
        ok = mem.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"Integritätsprüfung der Kopie: {ok}")
        return mem.serialize()
    finally:
        src.close()
        mem.close()


def make_archive(db_bytes: bytes, out: str, password: str) -> None:
    """7z (AES-256, Kopf verschlüsselt). Datenbank kommt über stdin – keine Klartext-Datei."""
    if not shutil.which("7z"):
        raise RuntimeError("7z nicht installiert (sudo apt install 7zip)")
    if os.path.exists(out):
        os.remove(out)
    p = subprocess.run(["7z", "a", "-t7z", "-mx=7", "-mhe=on", f"-p{password}", "-sitelemetry.db", out],
                       input=db_bytes, capture_output=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("7z: " + (p.stderr or p.stdout).decode("utf-8", "replace").strip()[-300:])


def test_archive(path: str, password: str) -> None:
    p = subprocess.run(["7z", "t", f"-p{password}", path], capture_output=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("Prüfung der Kopie fehlgeschlagen: " +
                           (p.stderr or p.stdout).decode("utf-8", "replace").strip()[-300:])


def prune(dav: Dav, folder: str, prefix: str, keep: int) -> list:
    files = sorted(n for n in dav.listdir(folder) if n.startswith(prefix) and n.endswith(".7z"))
    old = files[:-keep] if keep > 0 else []
    for n in old:
        dav.delete(f"{folder}/{n}")
    return old


# ---------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description="telemetry.db verschlüsselt in die GMX Cloud sichern")
    ap.add_argument("--db-path", default=DB_DEFAULT)
    ap.add_argument("--keep-days", type=int, default=7)
    ap.add_argument("--keep-months", type=int, default=12)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--test", action="store_true")
    a = ap.parse_args()

    user, pw = os.getenv("CLOUD_USER", "").strip(), os.getenv("CLOUD_PASSWORD", "")
    secret = os.getenv("BACKUP_PASSWORT", "")
    if not secret or len(secret) < 12:
        sys.exit("BACKUP_PASSWORT fehlt oder ist kürzer als 12 Zeichen (/etc/solix/cloud.env)")
    if not a.dry_run and (not user or not pw):
        sys.exit("CLOUD_USER oder CLOUD_PASSWORD fehlt (/etc/solix/cloud.env)")
    dav = Dav(user, pw)
    daily, monthly = f"{FOLDER}/taeglich", f"{FOLDER}/monatlich"

    if a.list:
        for f in (daily, monthly):
            files = dav.listdir(f)
            print(f"{f}: {len(files)} Dateien, {mb(sum(files.values()))}")
            for n in sorted(files):
                print(f"   {n}  {mb(files[n])}")
        return

    if a.test:
        files = sorted(n for n in dav.listdir(daily) if n.endswith(".7z"))
        if not files:
            sys.exit("Keine Kopie in der Cloud gefunden")
        st, data = dav.req("GET", f"{daily}/{files[-1]}")
        if st != 200:
            sys.exit(f"Herunterladen: HTTP {st}")
        tmp = os.path.join(RAMDIR, "solix_restore_test.7z")
        try:
            Path(tmp).write_bytes(data)
            test_archive(tmp, secret)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        print(f"✅ {files[-1]} ({mb(len(data))}) heruntergeladen, Kennwort passt, Inhalt fehlerfrei")
        return

    t0 = time.time()
    today = dt.date.today()
    db = snapshot_bytes(a.db_path)
    arch = os.path.join(RAMDIR, f"telemetry_{today}.7z")
    try:
        make_archive(db, arch, secret)
        test_archive(arch, secret)
        data = Path(arch).read_bytes()
    finally:
        if os.path.exists(arch):
            os.remove(arch)
    print(f"Archiv: Datenbank {mb(len(db))} → {mb(len(data))} verschlüsselt (geprüft)")
    if a.dry_run:
        print("(dry-run – nichts hochgeladen)")
        return

    dav.mkdir(FOLDER)
    dav.mkdir(daily)
    dav.mkdir(monthly)
    name = f"telemetry_{today}.7z"
    dav.put(f"{daily}/{name}", data)
    size = dav.listdir(daily).get(name)
    if size != len(data):
        raise RuntimeError(f"Größe in der Cloud stimmt nicht ({size} statt {len(data)} Bytes)")
    print(f"✅ hochgeladen: {daily}/{name}")
    if today.day == 1:
        prev = today - dt.timedelta(days=1)
        mname = f"telemetry_{prev:%Y-%m}.7z"
        dav.put(f"{monthly}/{mname}", data)
        print(f"✅ Monatsstand: {monthly}/{mname}")
    gone = prune(dav, daily, "telemetry_", a.keep_days) + prune(dav, monthly, "telemetry_", a.keep_months)
    if gone:
        print("Gelöscht: " + ", ".join(gone))
    print(f"Fertig in {time.time() - t0:.0f} s")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"❌ {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)