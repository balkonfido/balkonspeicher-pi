#!/usr/bin/env python3
# src/services/energy_store.py
#
# Puffer + Persistenz fuer die Telemetrie (SQLite).
#
# - SocStore puffert SoC-Samples und Logzeilen im RAM (max. 1 Eintrag/Minute)
#   und schreibt sie gesammelt in EINER Transaktion in die DB.
# - Seit v2 wird der Store direkt von main.py befuellt (SoC + Logzeile).
#   Der separate Collector unten (run()) ist nur noch als Fallback enthalten;
#   der Dienst solix-energy-store.service wird nicht mehr benoetigt.
#
# Aenderungen ggue. v1:
# - flush() wird alle FLUSH_EVERY_MIN Minuten (an der Uhr ausgerichtet, z.B.
#   :09, :19 ... :59) aufgerufen statt nur stuendlich -> E-Paper sieht frische Daten.
# - Flush beim Beenden (SIGTERM/systemd und Ctrl+C) mit DEMSELBEN Store
#   (vorher wurde ein neuer, leerer Store geflusht -> Datenverlust).
# - load_today_daily_kwh(): Tagesertrag nach Neustart wiederherstellen.
# - flush_hourly() bleibt als Alias erhalten (Kompatibilitaet).
# v3: Tabellen battery_samples (Akku je Einheit per MQTT, alle 10 min) und
#     device_daily (Lebenszeit-Zaehler + Firmware je Tag).
# v3.1: battery_samples zusaetzlich mit Lebenszeit-Zaehlern (Kapazitaetsmessung), Migration automatisch.

import os
import time
import signal
import sqlite3
import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

# DB-Pfad: unveraendert, damit E-Paper-Skript & Co. weiter funktionieren.
# Optional per Umgebungsvariable SOLIX_DB_PATH ueberschreibbar.
DB_PATH = os.getenv(
    "SOLIX_DB_PATH",
    "/home/solix_pi/projects/solix_monitor/src/data/telemetry.db",
)
DB_REL_PATH = DB_PATH  # Alias fuer alten Code (war schon immer ein absoluter Pfad)

SECONDS_PER_MIN = 60
FLUSH_EVERY_MIN = 10      # alle 10 Minuten auf die SD schreiben (an :x9 ausgerichtet)
SQLITE_TIMEOUT_S = 10.0   # warten statt "database is locked", falls E-Paper gerade liest


@dataclass
class MinuteSoc:
    ts_minute: int  # Unixsekunde, auf Minute gerundet (:00)
    soc: float      # 0..100


@dataclass
class MinutePower:
    """Strukturierte Messwerte einer Minute (alle Leistungen in W)."""
    ts_minute: int
    soc: Optional[float] = None          # Akku-SoC 0..100
    pv: Optional[int] = None             # PV gesamt
    home_load: Optional[int] = None      # Abgabe Solarbank -> Haus (Cloud: to_home_load)
    battery: Optional[int] = None        # Akku: + Laden / - Entladen
    grid: Optional[int] = None           # Netz (Shelly EM): + Bezug / - Einspeisung
    consumption: Optional[int] = None    # Hausverbrauch = home_load + grid


POWER_COLUMNS = ("soc", "pv", "home_load", "battery", "grid", "consumption")

# Akku-Detailwerte per MQTT (alle 10 min): je Einheit SoC/Temperatur, SoH der Zusatzakkus
BATTERY_COLUMNS = (
    "soc_total", "soc_main", "soc_exp1", "soc_exp2",
    "temp_main", "temp_exp1", "temp_exp2",
    "soh_exp1", "soh_exp2", "main_soh_raw",
    "heating_w", "wifi_signal",
    "charged_kwh", "discharged_kwh",   # Lebenszeit-Zaehler, fuer die Kapazitaetsmessung
)
# Lebenszeit-Zaehler (kWh) + Firmware je Tag (letzter Stand des Tages)
DEVICE_COLUMNS = (
    "charged_kwh", "discharged_kwh", "output_kwh", "pv_yield_kwh", "home_consumption_kwh",
    "grid_import_kwh", "grid_export_kwh",
    "sw_version", "sw_controller", "sw_expansion", "expansion_packs",
)


@dataclass
class MeterDay:
    """Netz-Energie eines Tages aus den Zaehlerstaenden des Shelly EM (Wh)."""
    day: str                                  # 'YYYY-MM-DD' (lokal)
    import_wh: float                          # Netzbezug heute
    export_wh: float                          # Einspeisung heute
    last_import_total: Optional[float] = None # letzter gelesener Zaehlerstand Bezug
    last_export_total: Optional[float] = None # letzter gelesener Zaehlerstand Einspeisung
    updated_ts: int = 0


@dataclass
class MinuteLog:
    ts_minute: int                      # Minuten-Zeitstempel (Sek., immer :00)
    line: str                           # formatierte Ausgabezeile
    daily_kwh: Optional[float] = None   # Tagesertrag (von main.py berechnet)


class SocStore:
    """Minuetliche Samples im RAM; periodischer Flush in SQLite."""

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        # dict statt list: gleiche Minute ueberschreibt automatisch (O(1))
        self._pending: dict[int, MinuteSoc] = {}
        self._pending_log: dict[int, MinuteLog] = {}
        self._pending_power: dict[int, MinutePower] = {}
        self._pending_meter: dict[str, MeterDay] = {}
        self._pending_pv: dict[str, tuple] = {}   # day -> (anker_kwh, own_kwh, ts)
        self._pending_battery: dict[int, dict] = {}   # ts_minute -> BATTERY_COLUMNS
        self._pending_device: dict[str, dict] = {}    # day -> DEVICE_COLUMNS
        self._ensure_db()

    # ------------------------------------------------------------------ DB
    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=SQLITE_TIMEOUT_S)

    def _ensure_db(self) -> None:
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        con = self._connect()
        try:
            cur = con.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS soc_samples(
                  ts  INTEGER PRIMARY KEY,  -- Minuten-Zeitstempel (Sek., immer :00)
                  soc REAL                  -- SoC der Minute (0..100)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS run_log(
                  ts   INTEGER PRIMARY KEY, -- Minuten-Zeitstempel (Sek., immer :00)
                  line TEXT                 -- formatierte Ausgabezeile
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS power_samples(
                  ts          INTEGER PRIMARY KEY, -- Minuten-Zeitstempel (Sek., immer :00)
                  soc         REAL,                -- Akku-SoC %
                  pv          INTEGER,             -- PV gesamt W
                  home_load   INTEGER,             -- Solarbank -> Haus W
                  battery     INTEGER,             -- Akku W (+ Laden / - Entladen)
                  grid        INTEGER,             -- Netz W (+ Bezug / - Einspeisung)
                  consumption INTEGER              -- Hausverbrauch W
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS meter_daily(
                  day               TEXT PRIMARY KEY, -- 'YYYY-MM-DD' (lokal)
                  import_wh         REAL,             -- Netzbezug des Tages (Wh)
                  export_wh         REAL,             -- Einspeisung des Tages (Wh)
                  last_import_total REAL,             -- letzter Zaehlerstand Bezug (Wh)
                  last_export_total REAL,             -- letzter Zaehlerstand Einspeisung (Wh)
                  updated_ts        INTEGER
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_pv(
                  day          TEXT PRIMARY KEY, -- 'YYYY-MM-DD' (lokal)
                  pv_anker_kwh REAL,             -- PV-Tagesertrag laut Anker-Cloud-Statistik
                  pv_own_kwh   REAL,             -- PV-Tagesertrag eigene Integration (main.py)
                  updated_ts   INTEGER
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS battery_samples(
                  ts           INTEGER PRIMARY KEY, -- Minuten-Zeitstempel (alle 10 min, per MQTT)
                  soc_total    REAL,  -- Gesamt-SoC %
                  soc_main     REAL,  -- SoC Haupteinheit %
                  soc_exp1     REAL,  -- SoC Zusatzakku 1 %
                  soc_exp2     REAL,  -- SoC Zusatzakku 2 %
                  temp_main    REAL,  -- Temperatur Haupteinheit °C
                  temp_exp1    REAL,  -- Temperatur Zusatzakku 1 °C
                  temp_exp2    REAL,  -- Temperatur Zusatzakku 2 °C
                  soh_exp1     REAL,  -- SoH Zusatzakku 1 %
                  soh_exp2     REAL,  -- SoH Zusatzakku 2 %
                  main_soh_raw REAL,  -- Rohwert 'battery_soh' der Haupteinheit (Bedeutung unklar)
                  heating_w    REAL,  -- Akku-Heizleistung W
                  wifi_signal  REAL,  -- WLAN-Signal der Solarbank
                  charged_kwh    REAL,  -- Lebenszeit-Zaehler geladen (kWh)
                  discharged_kwh REAL   -- Lebenszeit-Zaehler entladen (kWh)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS device_daily(
                  day                  TEXT PRIMARY KEY, -- 'YYYY-MM-DD' (lokal), letzter Stand des Tages
                  charged_kwh          REAL,  -- Lebenszeit: in den Akku geladen
                  discharged_kwh       REAL,  -- Lebenszeit: aus dem Akku entladen
                  output_kwh           REAL,  -- Lebenszeit: Ausgabe ans Haus
                  pv_yield_kwh         REAL,  -- Lebenszeit: PV-Ertrag
                  home_consumption_kwh REAL,  -- Lebenszeit: Hausverbrauch (laut Solarbank)
                  grid_import_kwh      REAL,  -- Lebenszeit: Netzbezug (laut Solarbank)
                  grid_export_kwh      REAL,  -- Lebenszeit: Einspeisung (laut Solarbank)
                  sw_version           TEXT,  -- Firmware Haupteinheit
                  sw_controller        TEXT,  -- Firmware Controller
                  sw_expansion         TEXT,  -- Firmware Zusatzakkus
                  expansion_packs      INTEGER,
                  updated_ts           INTEGER
                );
                """
            )
            # Migration battery_samples: Zaehlerspalten ergaenzen (Tabelle gibt es seit v3 ohne sie)
            cur.execute("PRAGMA table_info(battery_samples);")
            have = {row[1] for row in cur.fetchall()}
            for col in ("charged_kwh", "discharged_kwh"):
                if col not in have:
                    cur.execute(f"ALTER TABLE battery_samples ADD COLUMN {col} REAL;")
            # Migration: daily_kwh nur ergaenzen, falls noch nicht vorhanden
            cur.execute("PRAGMA table_info(run_log);")
            if "daily_kwh" not in {row[1] for row in cur.fetchall()}:
                cur.execute("ALTER TABLE run_log ADD COLUMN daily_kwh REAL;")
            con.commit()
        finally:
            con.close()

    # ------------------------------------------------------------ Puffer
    @staticmethod
    def minute_bucket(ts: int) -> int:
        return int(ts) - (int(ts) % SECONDS_PER_MIN)

    def add_minute_soc(self, ts: int, soc_pct: float) -> None:
        """Genau 1 Eintrag/Minute; gleiche Minute ueberschreibt."""
        b = self.minute_bucket(ts)
        self._pending[b] = MinuteSoc(b, float(soc_pct))

    def add_minute_log(self, ts: int, line: str, daily_kwh: Optional[float] = None) -> None:
        """Genau 1 Logzeile/Minute; gleiche Minute ueberschreibt."""
        b = self.minute_bucket(ts)
        self._pending_log[b] = MinuteLog(b, line, daily_kwh)

    def add_minute_power(self, ts: int, **values) -> None:
        """Strukturierte Messwerte (Keys siehe POWER_COLUMNS); gleiche Minute ueberschreibt."""
        unknown = set(values) - set(POWER_COLUMNS)
        if unknown:
            raise ValueError(f"Unbekannte Messwerte: {sorted(unknown)}")
        b = self.minute_bucket(ts)
        self._pending_power[b] = MinutePower(b, **values)

    def set_meter_day(self, md: MeterDay) -> None:
        """Aktuellen Tagesstand der Netzzaehler puffern (eine Zeile pro Tag)."""
        self._pending_meter[md.day] = md

    def set_daily_pv(self, day: str, anker_kwh: Optional[float], own_kwh: Optional[float],
                     ts: Optional[int] = None) -> None:
        """PV-Tagesertrag Anker vs. eigene Rechnung puffern (eine Zeile pro Tag)."""
        self._pending_pv[day] = (anker_kwh, own_kwh, int(ts if ts is not None else time.time()))

    def add_battery_sample(self, ts: int, **values) -> None:
        """Akku-Detailwerte (Keys siehe BATTERY_COLUMNS); gleiche Minute ueberschreibt."""
        unknown = set(values) - set(BATTERY_COLUMNS)
        if unknown:
            raise ValueError(f"Unbekannte Akkuwerte: {sorted(unknown)}")
        self._pending_battery[self.minute_bucket(ts)] = values

    def set_device_day(self, day: str, **values) -> None:
        """Lebenszeit-Zaehler + Firmware fuer 'day' puffern (Keys siehe DEVICE_COLUMNS)."""
        unknown = set(values) - set(DEVICE_COLUMNS)
        if unknown:
            raise ValueError(f"Unbekannte Geraetewerte: {sorted(unknown)}")
        self._pending_device[day] = values

    @property
    def pending_count(self) -> int:
        return (len(self._pending) + len(self._pending_log) + len(self._pending_power)
                + len(self._pending_meter) + len(self._pending_pv)
                + len(self._pending_battery) + len(self._pending_device))

    @staticmethod
    def flush_due(now: Optional[float] = None) -> bool:
        """True in der letzten Minute jedes FLUSH_EVERY_MIN-Blocks (z.B. :09, :19 ... :59).
        So liegen beim stuendlichen E-Paper-Update (:00) immer frische Daten vor."""
        minute = datetime.fromtimestamp(now if now is not None else time.time()).minute
        return minute % FLUSH_EVERY_MIN == FLUSH_EVERY_MIN - 1

    def flush(self) -> int:
        """Pendings in EINER Transaktion schreiben. Gibt Anzahl geschriebener Zeilen zurueck.
        Bei Fehler bleiben die Daten im Puffer und werden beim naechsten Mal erneut versucht."""
        if not (self._pending or self._pending_log or self._pending_power
                or self._pending_meter or self._pending_pv
                or self._pending_battery or self._pending_device):
            return 0
        bat_rows = [(ts, *(v.get(c) for c in BATTERY_COLUMNS)) for ts, v in self._pending_battery.items()]
        now_ts = int(time.time())
        dev_rows = [(day, *(v.get(c) for c in DEVICE_COLUMNS), now_ts) for day, v in self._pending_device.items()]
        pv_rows = [(day, a, o, ts) for day, (a, o, ts) in self._pending_pv.items()]
        meter_rows = [(m.day, m.import_wh, m.export_wh, m.last_import_total,
                       m.last_export_total, m.updated_ts) for m in self._pending_meter.values()]
        soc_rows = [(m.ts_minute, m.soc) for m in self._pending.values()]
        log_rows = [(m.ts_minute, m.line, m.daily_kwh) for m in self._pending_log.values()]
        power_rows = [(m.ts_minute, *(getattr(m, c) for c in POWER_COLUMNS))
                      for m in self._pending_power.values()]
        con = self._connect()
        try:
            with con:  # commit bei Erfolg, rollback bei Exception
                if soc_rows:
                    con.executemany(
                        """
                        INSERT INTO soc_samples(ts, soc) VALUES(?, ?)
                        ON CONFLICT(ts) DO UPDATE SET soc=excluded.soc;
                        """,
                        soc_rows,
                    )
                if log_rows:
                    con.executemany(
                        """
                        INSERT INTO run_log(ts, line, daily_kwh) VALUES(?, ?, ?)
                        ON CONFLICT(ts) DO UPDATE SET
                            line=excluded.line,
                            daily_kwh=excluded.daily_kwh;
                        """,
                        log_rows,
                    )
                if power_rows:
                    cols = ", ".join(POWER_COLUMNS)
                    marks = ", ".join("?" * (len(POWER_COLUMNS) + 1))
                    updates = ", ".join(f"{c}=excluded.{c}" for c in POWER_COLUMNS)
                    con.executemany(
                        f"INSERT INTO power_samples(ts, {cols}) VALUES({marks}) "
                        f"ON CONFLICT(ts) DO UPDATE SET {updates};",
                        power_rows,
                    )
                if meter_rows:
                    con.executemany(
                        """
                        INSERT INTO meter_daily(day, import_wh, export_wh,
                                                last_import_total, last_export_total, updated_ts)
                        VALUES(?, ?, ?, ?, ?, ?)
                        ON CONFLICT(day) DO UPDATE SET
                            import_wh=excluded.import_wh,
                            export_wh=excluded.export_wh,
                            last_import_total=excluded.last_import_total,
                            last_export_total=excluded.last_export_total,
                            updated_ts=excluded.updated_ts;
                        """,
                        meter_rows,
                    )
                if pv_rows:
                    # COALESCE: ein fehlender Anker-Wert ueberschreibt keinen vorhandenen
                    con.executemany(
                        """
                        INSERT INTO daily_pv(day, pv_anker_kwh, pv_own_kwh, updated_ts)
                        VALUES(?, ?, ?, ?)
                        ON CONFLICT(day) DO UPDATE SET
                            pv_anker_kwh=COALESCE(excluded.pv_anker_kwh, daily_pv.pv_anker_kwh),
                            pv_own_kwh=COALESCE(excluded.pv_own_kwh, daily_pv.pv_own_kwh),
                            updated_ts=excluded.updated_ts;
                        """,
                        pv_rows,
                    )
                if bat_rows:
                    cols = ", ".join(BATTERY_COLUMNS)
                    marks = ", ".join("?" * (len(BATTERY_COLUMNS) + 1))
                    updates = ", ".join(f"{c}=excluded.{c}" for c in BATTERY_COLUMNS)
                    con.executemany(
                        f"INSERT INTO battery_samples(ts, {cols}) VALUES({marks}) "
                        f"ON CONFLICT(ts) DO UPDATE SET {updates};",
                        bat_rows,
                    )
                if dev_rows:
                    cols = ", ".join(DEVICE_COLUMNS)
                    marks = ", ".join("?" * (len(DEVICE_COLUMNS) + 2))
                    # COALESCE: ein fehlender Wert ueberschreibt keinen vorhandenen
                    updates = ", ".join(f"{c}=COALESCE(excluded.{c}, device_daily.{c})" for c in DEVICE_COLUMNS)
                    con.executemany(
                        f"INSERT INTO device_daily(day, {cols}, updated_ts) VALUES({marks}) "
                        f"ON CONFLICT(day) DO UPDATE SET {updates}, updated_ts=excluded.updated_ts;",
                        dev_rows,
                    )
        finally:
            con.close()
        # erst NACH erfolgreichem Commit leeren
        self._pending.clear()
        self._pending_log.clear()
        self._pending_power.clear()
        self._pending_meter.clear()
        self._pending_pv.clear()
        self._pending_battery.clear()
        self._pending_device.clear()
        return (len(soc_rows) + len(log_rows) + len(power_rows) + len(meter_rows) + len(pv_rows)
                + len(bat_rows) + len(dev_rows))

    # Alias fuer alten Code
    flush_hourly = flush

    # ------------------------------------------------------------ Lesen
    def load_meter_day(self, day: Optional[str] = None) -> Optional[MeterDay]:
        """Netzzaehler-Stand fuer 'day' (YYYY-MM-DD) – oder, mit day=None, den juengsten
        gespeicherten Tag (fuer den Zaehler-Startwert nach einem Neustart). Puffer zuerst."""
        if day is not None and day in self._pending_meter:
            return self._pending_meter[day]
        if day is None and self._pending_meter:
            return max(self._pending_meter.values(), key=lambda m: m.updated_ts)
        sql = ("SELECT day, import_wh, export_wh, last_import_total, last_export_total, updated_ts "
               "FROM meter_daily ")
        sql += "WHERE day = ?" if day is not None else "ORDER BY updated_ts DESC LIMIT 1"
        try:
            con = self._connect()
            try:
                row = con.execute(sql, (day,) if day is not None else ()).fetchone()
            finally:
                con.close()
        except Exception:
            return None
        if not row:
            return None
        return MeterDay(row[0], float(row[1] or 0.0), float(row[2] or 0.0),
                        row[3], row[4], int(row[5] or 0))

    def load_today_daily_kwh(self, day_start_ts: int) -> Optional[float]:
        """Letzter gespeicherter Tagesertrag seit day_start_ts (inkl. Puffer), sonst None."""
        best_ts, best_val = -1, None
        for m in self._pending_log.values():
            if m.ts_minute >= day_start_ts and m.daily_kwh is not None and m.ts_minute > best_ts:
                best_ts, best_val = m.ts_minute, m.daily_kwh
        if best_val is not None:
            return float(best_val)
        try:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT daily_kwh FROM run_log "
                    "WHERE ts >= ? AND daily_kwh IS NOT NULL ORDER BY ts DESC LIMIT 1",
                    (int(day_start_ts),),
                ).fetchone()
            finally:
                con.close()
            return float(row[0]) if row else None
        except Exception:
            return None


# =============================================================================
# Fallback: eigenstaendiger SoC-Collector (wird normalerweise NICHT mehr benoetigt,
# da main.py den SoC selbst speichert). Nur starten, wenn main.py nicht laeuft!
# =============================================================================
async def _fetch_soc(api) -> Optional[float]:
    try:
        await api.update_sites()
        if not api.sites:
            return None
        site = next(iter(api.sites.values()))
        raw = (site.get("solarbank_info") or {}).get("total_battery_power")
        if raw in (None, ""):
            return None
        return round(float(raw) * 100)
    except Exception:
        return None


async def run() -> None:
    from aiohttp import ClientSession, TCPConnector
    from src.config import c_EMAIL, c_PASSWORD
    from src.api.api import AnkerSolixApi

    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Using DB at: {DB_PATH}", flush=True)
    store = SocStore(DB_PATH)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    try:
        async with ClientSession(connector=TCPConnector(force_close=True), trust_env=False) as session:
            api = AnkerSolixApi(c_EMAIL, c_PASSWORD, "DE", session)
            while not stop.is_set():
                soc = await _fetch_soc(api)
                if soc is not None:
                    store.add_minute_soc(int(time.time()), soc)
                if store.flush_due():
                    try:
                        store.flush()
                    except Exception as e:
                        print(f"Flush fehlgeschlagen (wird wiederholt): {e}", flush=True)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=60 - (time.time() % 60))
                except asyncio.TimeoutError:
                    pass
    finally:
        n = store.flush()
        print(f"Collector gestoppt, letzter Flush: {n} Zeilen.", flush=True)


if __name__ == "__main__":
    asyncio.run(run())