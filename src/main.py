#!/usr/bin/env python3
# src/main.py – Solix Voll-Monitoring (Anker Cloud + Shelly) v2
#
# Aenderungen ggue. v1:
# - Takt exakt an der vollen Minute (kein Drift mehr -> keine fehlenden Minuten).
# - SoC wird hier direkt in soc_samples gespeichert -> solix-energy-store.service
#   (zweiter Cloud-Login) wird nicht mehr benoetigt.
# - DB-Flush alle 10 min (:09, :19 ... :59) + sauberer Flush bei SIGTERM/Ctrl+C.
# - Tagesertrag wird nach Neustart aus der DB wiederhergestellt.
# - Tagesertrag-Integration: Trapez-Regel, Luecken > MAX_GAP_S werden nicht
#   hochgerechnet (vorher: Cloud-Ausfall -> kWh "aus dem Nichts").
# - VC-IDs aus config.py statt hart codiert; SoC gerundet statt abgeschnitten.
# - Shelly + Wall Display laufen parallel; keine nackten except: mehr.
# v2.1: Strukturierte Messwerte je Minute in Tabelle power_samples.
# v2.2: Netzbezug/Einspeisung pro Tag (Tabelle meter_daily): 3EM saldiert aus
#       Gesamtleistung, einphasiger EM aus Zaehlerstaenden,
#       verpasste Minute nach Zyklus-Ueberlauf wird sofort nachgeholt.
# v2.3: PV-Tagesertrag laut Anker-Cloud alle 5 min als Vergleichswert (Tabelle daily_pv).
# v2.4: Akku-Details per MQTT (gleiches Konto, eine dauerhafte Verbindung): alle 10 min
#       60 s Echtzeitdaten anfordern -> SoC/Temperatur je Einheit, SoH Zusatzakkus,
#       Lebenszeit-Zaehler, Firmware (Tabellen battery_samples, device_daily).
#       Abgeschottet: Fehler im MQTT-Teil beeinflussen die Minutenabfrage nie.
#       v2.4.1: Energiezaehler zusaetzlich alle 10 min (fuer die Kapazitaetsmessung).

import asyncio
import json
import os
import signal
import sys
import time
from datetime import datetime, date
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout, TCPConnector

# Projektwurzel + src in den Suchpfad (egal ob "python src/main.py" oder "python -m src.main")
_SRC_DIR = Path(__file__).resolve().parent
for _p in (str(_SRC_DIR.parent), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src import config as cfg  # noqa: E402
from src.services.energy_store import SocStore, MeterDay, DB_PATH  # noqa: E402

try:
    from src.api.api import AnkerSolixApi  # noqa: E402
except ImportError as e:
    print(f"FEHLER: Anker-API konnte nicht geladen werden ({e}).", flush=True)
    sys.exit(1)

# --- KONFIGURATION (aus config.py; Fallbacks fuer Werte, die dort noch fehlen) ---
EMAIL = cfg.c_EMAIL
PASSWORD = cfg.c_PASSWORD
SHELLY_IP = cfg.c_SHELLY_IP
SHELLY_EM_IP = cfg.c_SHELLY_EM_IP
SHELLY_EM_IMPORT_POSITIVE = cfg.c_SHELLY_EM_IMPORT_POSITIVE
WALL_IP = cfg.c_WALL_IP
BUTTON_ID_WD = cfg.c_BUTTON_ID_WD

VC_SOC_ID = cfg.c_VC_SOC_ID                      # Number:200
VC_PV_GES_ID = cfg.c_VC_PV_GES_ID                # Number:201
VC_AKKU_WATT_ID = cfg.c_VC_AKKU_WATT_ID          # Number:202
VC_HAUSLAST_ID = cfg.c_VC_HAUSLAST_ID            # Number:203
VC_NETZBEZUG_ID = cfg.c_VC_NETZBEZUG_ID          # Number:204 (signiert)
VC_HAUSVERBRAUCH_ID = cfg.c_VC_HAUSVERBRAUCH_ID  # Number:205
VC_TAGESERTRAG_ID = getattr(cfg, "c_VC_TAGESERTRAG_ID", 206)  # Number:206 (kWh)
VC_STATUS_TEXT_ID = getattr(cfg, "c_VC_STATUS_TEXT_ID", 200)  # Text:200
VC_MODUS_ENUM_ID = getattr(cfg, "c_VC_MODUS_ENUM_ID", 200)    # Enum:200
WD_TEXT_ID = getattr(cfg, "c_WD_TEXT_ID", 200)                # Text:200 auf dem Wall Display
# Shelly-EM-Kanaele fuer Netz: None = alle (wie bisher), z.B. [0] = nur Kanal 1
SHELLY_EM_CHANNELS = getattr(cfg, "c_SHELLY_EM_CHANNELS", None)
# Netz-kWh saldiert aus Gesamtleistung integrieren? None = automatisch (3EM -> ja, EM -> Zaehler)
GRID_SALDIERT = getattr(cfg, "c_GRID_SALDIERT", None)

POLL_PERIOD_S = 60
MAX_GAP_S = 180          # groessere Luecken werden beim Tagesertrag nicht integriert
ANKER_ENERGY_EVERY_MIN = 5    # Anker-Energiestatistik alle 5 min abfragen (:02, :07, ...)
ANKER_ENERGY_TIMEOUT_S = 30
HTTP_TIMEOUT = ClientTimeout(total=3)

# Akku-Details per MQTT
MQTT_EVERY_S = 600        # alle 10 min Echtzeitdaten anfordern
MQTT_TRIGGER_S = 60       # ... jeweils fuer 60 s (danach sendet die Solarbank von selbst nicht mehr)
MQTT_RETRY_S = 1800       # nach Verbindungsabbruch/Fehler: neuer Versuch fruehestens nach 30 min
MQTT_RETRY_FIRST_S = 300  # solange noch nie verbunden: alle 5 min versuchen
MQTT_STALE_S = 1800       # aelter -> in der Logzeile "Akku –"
MQTT_STEP_TIMEOUT_S = 45  # Obergrenze fuer einen MQTT-Schritt pro Minute


def log(msg: str) -> None:
    print(msg, flush=True)  # flush: sofort im journal sichtbar


# --- HILFSFUNKTIONEN ---------------------------------------------------------
async def send_to_shelly(session: ClientSession, type_prefix: str, comp_id: int, wert) -> bool:
    """Sendet Daten an Shelly Gen2/3 Virtual Components via RPC (max. 2 Versuche)."""
    endpoint = type_prefix.capitalize()
    val = f"%22{quote(wert, safe='')}%22" if isinstance(wert, str) else wert
    url = f"http://{SHELLY_IP}/rpc/{endpoint}.Set?id={comp_id}&value={val}"

    for versuch in range(2):
        try:
            async with session.get(url, timeout=HTTP_TIMEOUT) as resp:
                if resp.status == 200:
                    return True
                text = await resp.text()
                log(f"SHELLY-FEHLER {endpoint}:{comp_id} Wert={wert} HTTP={resp.status} Antwort={text}")
                return False
        except Exception as e:
            if versuch == 0:
                await asyncio.sleep(0.5)
                continue
            log(f"SHELLY-FEHLER {endpoint}:{comp_id} Wert={wert} Exception={type(e).__name__}: {e}")
    return False


async def set_wd_soc_name(session: ClientSession, soc: int, pv_w: int,
                          wall_ip: str = WALL_IP, button_id: int = BUTTON_ID_WD) -> bool:
    """(Derzeit ungenutzt) Setzt den Namen des virtuellen Buttons, z.B. 'SoC 20%(25W)'."""
    cfg_enc = quote(json.dumps({"name": f"SoC {soc}%({pv_w}W)"}, ensure_ascii=False), safe="")
    url = f"http://{wall_ip}/rpc/Button.SetConfig?id={button_id}&config={cfg_enc}"
    try:
        async with session.get(url, timeout=HTTP_TIMEOUT) as resp:
            return resp.status == 200
    except Exception:
        return False


async def set_wd_text(session: ClientSession, text: str,
                      wall_ip: str = WALL_IP, text_id: int = WD_TEXT_ID) -> bool:
    """Setzt Text:<id> auf dem Shelly Wall Display."""
    url = f"http://{wall_ip}/rpc/Text.Set?id={text_id}&value=%22{quote(text, safe='')}%22"
    try:
        async with session.get(url, timeout=HTTP_TIMEOUT) as resp:
            return resp.status == 200
    except Exception:
        return False


async def shelly_gen1_read(session: ClientSession, ip: str) -> Optional[dict]:
    """Liest http://<ip>/status (Shelly Gen1 EM/3EM).

    Rueckgabe: {"power": W signiert (Rohwert), "import_wh": Zaehler Bezug, "export_wh": Zaehler
    Einspeisung} – Zaehler sind None, wenn nicht lesbar. None bei Fehler/Timeout.
    Kanaele: alle (wie bisher) oder nur SHELLY_EM_CHANNELS, falls in config.py gesetzt.
    """
    try:
        async with session.get(f"http://{ip}/status", timeout=HTTP_TIMEOUT) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
    except Exception:
        return None

    emeters = data.get("emeters")
    emeters = emeters if isinstance(emeters, list) else []
    if SHELLY_EM_CHANNELS is not None:
        emeters = [emeters[i] for i in SHELLY_EM_CHANNELS if i < len(emeters)]

    def _sum(key: str) -> Optional[float]:
        try:
            return sum(float(ch[key]) for ch in emeters) if emeters else None
        except (KeyError, TypeError, ValueError):
            return None

    total_power = data.get("total_power")
    if SHELLY_EM_CHANNELS is None and isinstance(total_power, (int, float)):
        power = float(total_power)
    else:
        power = _sum("power")
    if power is None:
        return None

    imp, exp = _sum("total"), _sum("total_returned")
    if not SHELLY_EM_IMPORT_POSITIVE:  # Klemme verdreht -> Zaehler tauschen
        imp, exp = exp, imp
    # 3EM: Phasen-Zaehler sind NICHT saldiert (L1 speist ein, L3 bezieht -> beides wird gezaehlt).
    # Dann wird stattdessen die saldierte Gesamtleistung integriert (wie der Stromzaehler).
    saldiert = GRID_SALDIERT if GRID_SALDIERT is not None else (
        SHELLY_EM_CHANNELS is None and isinstance(total_power, (int, float)))
    return {"power": int(round(power)), "import_wh": imp, "export_wh": exp, "saldiert": saldiert}


def _num(value, default: float = 0.0) -> float:
    """Robust nach float wandeln (Cloud liefert oft Strings / None / '')."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _day_start_ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day).timestamp())


def _seconds_to_next_minute() -> float:
    return POLL_PERIOD_S - (time.time() % POLL_PERIOD_S)


# --- TAGESERTRAG -------------------------------------------------------------
class DailyEnergy:
    """Integriert PV-Leistung (W) zu Tagesenergie (kWh), Trapez-Regel, Reset um Mitternacht."""

    def __init__(self, start_kwh: float = 0.0):
        self.day = date.today()
        self.kwh = start_kwh
        self._last_ts: Optional[float] = None
        self._last_w: Optional[float] = None

    def add(self, pv_w: float, now_ts: Optional[float] = None) -> float:
        now_ts = time.time() if now_ts is None else now_ts
        today = date.fromtimestamp(now_ts)
        pv_w = max(0.0, pv_w)

        if today != self.day:  # Tageswechsel
            self.day = today
            self.kwh = 0.0
            self._last_ts = None

        if self._last_ts is not None:
            dt_s = now_ts - self._last_ts
            if 0 < dt_s <= MAX_GAP_S:
                self.kwh += ((self._last_w + pv_w) / 2.0) * dt_s / 3_600_000.0
            # dt > MAX_GAP_S: Luecke (Cloud/Netz weg) -> nicht hochrechnen

        self._last_ts = now_ts
        self._last_w = pv_w
        return self.kwh


# --- NETZ-ENERGIE AUS ZAEHLERSTAENDEN ---------------------------------------
class GridEnergy:
    """Netzbezug/Einspeisung pro Tag.

    Zwei Verfahren (automatisch gewaehlt, siehe shelly_gen1_read):
    - saldiert (Shelly 3EM): signierte Gesamtleistung je Minute integrieren – wie ein
      saldierender Stromzaehler. Phasen-Zaehler waeren hier falsch (L1 speist, L3 bezieht).
    - Zaehler (Shelly EM einphasig): Zuwaechse der Zaehlerstaende summieren; der letzte
      Stand wird gespeichert, so zaehlt auch Energie waehrend eines Neustarts mit.
    Zaehler-Reset am Shelly (kleinerer Wert) wird erkannt.
    """
    MAX_STEP_WH = 20_000.0  # Plausibilitaetsgrenze pro Schritt

    def __init__(self, store: SocStore):
        self.store = store
        self.day = date.today().isoformat()
        today = store.load_meter_day(self.day)
        if today:
            self.imp, self.exp = today.import_wh, today.export_wh
            self.last = (today.last_import_total, today.last_export_total)
        else:
            self.imp = self.exp = 0.0
            prev = store.load_meter_day(None)  # juengster Tag (z.B. gestern)
            self.last = (prev.last_import_total, prev.last_export_total) if prev else (None, None)
        self._p_ts: Optional[float] = None   # fuer saldierte Integration
        self._p_w: Optional[float] = None

    @classmethod
    def _delta(cls, last: Optional[float], cur: Optional[float]) -> float:
        if last is None or cur is None:
            return 0.0
        d = cur - last
        if d < 0:  # Zaehler wurde zurueckgesetzt -> ab 0 neu gezaehlt
            return cur if cur <= cls.MAX_STEP_WH else 0.0
        return d if d <= cls.MAX_STEP_WH else 0.0

    def add(self, import_total: Optional[float], export_total: Optional[float],
            now_ts: Optional[float] = None, *, power_w: Optional[float] = None,
            saldiert: bool = False) -> MeterDay:
        """power_w: Netzleistung, + = Bezug / - = Einspeisung (nur fuer saldiert noetig)."""
        now_ts = time.time() if now_ts is None else now_ts
        day = date.fromtimestamp(now_ts).isoformat()
        if day != self.day:  # Tageswechsel
            self.day, self.imp, self.exp = day, 0.0, 0.0

        if saldiert:
            if power_w is not None:
                if self._p_ts is not None and 0 < now_ts - self._p_ts <= MAX_GAP_S:
                    h = (now_ts - self._p_ts) / 3600.0
                    a, b = self._p_w, float(power_w)
                    # Bezug- und Einspeiseanteil getrennt (Trapez), korrekt auch bei Vorzeichenwechsel
                    self.imp += (max(0.0, a) + max(0.0, b)) / 2.0 * h
                    self.exp += (max(0.0, -a) + max(0.0, -b)) / 2.0 * h
                self._p_ts, self._p_w = now_ts, float(power_w)
        else:
            self.imp += self._delta(self.last[0], import_total)
            self.exp += self._delta(self.last[1], export_total)
        self.last = (import_total if import_total is not None else self.last[0],
                     export_total if export_total is not None else self.last[1])
        md = MeterDay(self.day, self.imp, self.exp, self.last[0], self.last[1], int(now_ts))
        self.store.set_meter_day(md)
        return md

    @property
    def text(self) -> str:
        return f"+{self.imp / 1000:.2f}/-{self.exp / 1000:.2f}"


# --- PV-TAGESERTRAG LAUT ANKER-CLOUD -----------------------------------------
async def fetch_anker_pv_today(solix: AnkerSolixApi) -> Optional[float]:
    """PV-Tagesertrag (kWh) aus der Anker-Energiestatistik; None, wenn (noch) nicht verfuegbar.
    Die Cloud aktualisiert diese Statistik mit einigen Minuten Verzoegerung."""
    await asyncio.wait_for(solix.update_device_energy(), timeout=ANKER_ENERGY_TIMEOUT_S)
    site = next(iter(solix.sites.values()), {}) if solix.sites else {}
    today = (site.get("energy_details") or {}).get("today") or {}
    if today.get("date") != date.today().isoformat():
        return None  # z.B. kurz nach Mitternacht liefert die Cloud noch den Vortag
    try:
        return float(today.get("solar_production"))
    except (TypeError, ValueError):
        return None


# --- AKKU-DETAILS PER MQTT ---------------------------------------------------
def _f(v) -> Optional[float]:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _s(v) -> Optional[str]:
    return None if v in (None, "") else str(v)


class BatteryMonitor:
    """Haelt EINE MQTT-Verbindung zum Anker-Server (gleiches Konto wie die Cloud-Abfrage).

    Alle MQTT_EVERY_S wird die Solarbank fuer MQTT_TRIGGER_S um Echtzeitdaten gebeten;
    im naechsten Minutenzyklus wird der Stand uebernommen und gespeichert.
    Die Bibliothek reconnectet selbst; ist die Verbindung trotzdem weg, wird nach
    MQTT_RETRY_S neu aufgebaut. Die Werte der Cloud-Abfrage bleiben unberuehrt
    (eigener Nachrichten-Callback, keine Uebernahme in den Geraete-Cache).
    """

    def __init__(self, solix: AnkerSolixApi, store: SocStore):
        self.solix, self.store = solix, store
        self.sn: Optional[str] = None
        self.dev: Optional[dict] = None
        self.connected_once = False
        self.next_connect = 0.0
        self.next_trigger = 0.0
        self.trigger_ts: Optional[float] = None
        self.trigger_count = 0
        self.msg_count = 0
        self.last: dict = {}
        self.last_ts: Optional[float] = None

    def _on_message(self, session, topic, message, data, model, device_sn, valueupdate, *a, **k):
        if device_sn and device_sn == self.sn:
            self.msg_count += 1

    def _session(self):
        mq = self.solix.mqttsession
        return mq if mq is not None and mq.is_connected() else None

    async def _connect(self, now: float) -> None:
        self.next_connect = now + (MQTT_RETRY_S if self.connected_once else MQTT_RETRY_FIRST_S)
        if self.solix.mqttsession is not None:
            self.solix.stopMqttSession()
        await self.solix.update_device_details()
        sb = next(((sn, d) for sn, d in (self.solix.devices or {}).items() if d.get("type") == "solarbank"), None)
        if not sb:
            raise RuntimeError("keine Solarbank im Konto gefunden")
        self.sn, self.dev = sb
        mq = await self.solix.startMqttSession(message_callback=self._on_message)
        if mq is None or not mq.is_connected():
            raise RuntimeError("keine Verbindung zum Anker-MQTT-Server")
        mq.subscribe(f"{mq.get_topic_prefix(self.dev)}#")
        self.connected_once = True
        self.next_connect = now + MQTT_RETRY_S   # bei spaeterem Abbruch fruehestens nach 30 min neu
        self.next_trigger = now
        self.trigger_ts = None
        log(f"MQTT verbunden ({mq.host}) – Akku-Details alle {MQTT_EVERY_S // 60} min")

    def _snapshot(self, mq, now: float) -> None:
        if self.msg_count <= self.trigger_count:
            log("MQTT: keine Antwort der Solarbank auf die Anforderung")
            return
        d = dict(mq.mqtt_data.get(self.sn) or {})
        vals = {
            "soc_total": _f(d.get("battery_soc")),
            "soc_main": _f(d.get("main_battery_soc")),
            "soc_exp1": _f(d.get("exp_1_soc")),
            "soc_exp2": _f(d.get("exp_2_soc")),
            "temp_main": _f(d.get("temperature")),
            "temp_exp1": _f(d.get("exp_1_temperature")),
            "temp_exp2": _f(d.get("exp_2_temperature")),
            "soh_exp1": _f(d.get("exp_1_soh")),
            "soh_exp2": _f(d.get("exp_2_soh")),
            "main_soh_raw": _f(d.get("battery_soh")),
            "heating_w": _f(d.get("heating_power")),
            "wifi_signal": _f(d.get("wifi_signal")),
            "charged_kwh": _f(d.get("charged_energy")),
            "discharged_kwh": _f(d.get("discharged_energy")),
        }
        if all(v is None for v in vals.values()):
            log("MQTT: Antwort ohne Akkuwerte")
            return
        self.store.add_battery_sample(int(now), **vals)
        packs = _f(d.get("expansion_packs"))
        self.store.set_device_day(
            date.fromtimestamp(now).isoformat(),
            charged_kwh=_f(d.get("charged_energy")),
            discharged_kwh=_f(d.get("discharged_energy")),
            output_kwh=_f(d.get("output_energy")),
            pv_yield_kwh=_f(d.get("pv_yield")),
            home_consumption_kwh=_f(d.get("home_consumption")),
            grid_import_kwh=_f(d.get("grid_import_energy")),
            grid_export_kwh=_f(d.get("grid_export_energy")),
            sw_version=_s(d.get("sw_version")),
            sw_controller=_s(d.get("sw_controller?") or d.get("sw_controller")),
            sw_expansion=_s(d.get("sw_expansion")),
            expansion_packs=None if packs is None else int(packs),
        )
        self.last, self.last_ts = vals, now

    async def tick(self, now: float) -> None:
        """Einmal pro Minute aufrufen. Wirft nie (Fehler werden geloggt)."""
        try:
            mq = self._session()
            if mq is None:
                if now < self.next_connect:
                    return
                await self._connect(now)
                mq = self._session()
                if mq is None:
                    return
            if self.trigger_ts is not None and now - self.trigger_ts >= MQTT_TRIGGER_S - 10:
                self.trigger_ts = None
                self._snapshot(mq, now)
            if now >= self.next_trigger:
                self.trigger_count = self.msg_count
                mq.realtime_trigger(self.dev, timeout=MQTT_TRIGGER_S)
                self.trigger_ts = now
                self.next_trigger = now + MQTT_EVERY_S
        except Exception as e:
            log(f"MQTT/Akku-Details: {type(e).__name__}: {e}")

    def stop(self) -> None:
        try:
            if self.solix.mqttsession is not None:
                self.solix.stopMqttSession()
        except Exception:
            pass

    def text(self, now: Optional[float] = None) -> str:
        now = time.time() if now is None else now
        v = self.last
        if not v or self.last_ts is None or now - self.last_ts > MQTT_STALE_S:
            return "Akku –"

        def i(x):
            return "–" if x is None else f"{x:.0f}"
        return (f"Akku {i(v['soc_main'])}/{i(v['soc_exp1'])}/{i(v['soc_exp2'])}% "
                f"{i(v['temp_main'])}/{i(v['temp_exp1'])}/{i(v['temp_exp2'])}°C")


# --- HAUPTLOGIK --------------------------------------------------------------
async def run_cycle(session: ClientSession, solix: AnkerSolixApi,
                    store: SocStore, energy: DailyEnergy, grid: GridEnergy,
                    battery: Optional["BatteryMonitor"] = None) -> None:
    await solix.update_sites()
    now = int(time.time())

    if not solix.sites:
        msg = f"{datetime.now():%H:%M:%S} - Warte auf Anker Daten..."
        log(msg)
        store.add_minute_log(now, msg)
        return

    site = next(iter(solix.sites.values()))
    sb_info = site.get("solarbank_info") or {}
    zeit = datetime.now().strftime("%H:%M:%S")

    # --- Cloud-Daten ---
    soc_raw = sb_info.get("total_battery_power")
    soc_prozent: Optional[int] = None if soc_raw in (None, "") else int(round(_num(soc_raw) * 100))

    pv_ges = int(round(_num(sb_info.get("total_photovoltaic_power"))))
    pv_einzel = "/".join(str(sb_info.get(f"solar_power_{i}", 0)) for i in range(1, 5))

    out_watt = int(round(_num(sb_info.get("to_home_load"))))  # Haus (Cloud)
    charge = _num(sb_info.get("total_charging_power"))
    disch = _num(sb_info.get("battery_discharge_power"))
    le_leistung = int(round(charge if charge > 0 else -disch))

    tages_kwh = energy.add(pv_ges, now)

    # --- Shelly-EM: Netzbezug (signiert) ---
    em = await shelly_gen1_read(session, SHELLY_EM_IP)
    netz_raw = em["power"] if em else None
    netz_text = f"{netz_raw:+d}W" if netz_raw is not None else "—"
    if em:
        import_w = netz_raw if SHELLY_EM_IMPORT_POSITIVE else -netz_raw
        grid.add(em["import_wh"], em["export_wh"], now, power_w=import_w, saldiert=em.get("saldiert", False))
    hausverbrauch_w = out_watt + netz_raw if netz_raw is not None else out_watt

    # --- Modus/Status ---
    if site.get("scene_mode", 0) == 3:
        shelly_enum_val, anzeige_txt = "anker_workmode_1", "Benutzerdefinierter Modus"
    else:
        shelly_enum_val, anzeige_txt = "anker_workmode_0", "Eigenverbrauch"
    status_txt = "Online" if site.get("data_valid") else "Offline"

    # --- Senden an Shelly (parallel) ---
    tasks = []
    if soc_prozent is not None:
        tasks.append(send_to_shelly(session, "Number", VC_SOC_ID, soc_prozent))
    tasks += [
        send_to_shelly(session, "Number", VC_PV_GES_ID, pv_ges),
        send_to_shelly(session, "Number", VC_AKKU_WATT_ID, le_leistung),
        send_to_shelly(session, "Number", VC_HAUSLAST_ID, out_watt),
        send_to_shelly(session, "Text", VC_STATUS_TEXT_ID, status_txt),
        send_to_shelly(session, "Enum", VC_MODUS_ENUM_ID, shelly_enum_val),
        send_to_shelly(session, "Number", VC_TAGESERTRAG_ID, round(tages_kwh, 2)),
        send_to_shelly(session, "Number", VC_HAUSVERBRAUCH_ID, hausverbrauch_w),
    ]
    if netz_raw is not None:
        tasks.append(send_to_shelly(session, "Number", VC_NETZBEZUG_ID, netz_raw))

    soc_txt = f"{soc_prozent}%" if soc_prozent is not None else "—"
    wd_text = f"SoC {soc_txt}\nPV {pv_ges}W\nHV {hausverbrauch_w}W\nPVt {tages_kwh:.2f}kWh"

    *results, wd_ok = await asyncio.gather(*tasks, set_wd_text(session, wd_text))
    if all(results):
        shelly_status = "OK"
    else:
        shelly_status = f"Teil-Fehler{[i for i, ok in enumerate(results) if not ok]}"

    # --- Ausgabe ---
    line = (
        f"{zeit:<9} "
        f"{soc_txt:<4} "
        f"{pv_ges:<4}W "
        f"{pv_einzel:<11} "
        f"{out_watt:<4}W "
        f"{le_leistung:<5}W "
        f"{netz_text:<9} "
        f"{f'{hausverbrauch_w}W':<13} "
        f"{tages_kwh:>6.3f} "
        f"{grid.text:<12} "
        f"{anzeige_txt:<18} "
        f"{shelly_status} "
        f"{'OK' if wd_ok else 'X'}"
    )
    if battery is not None:
        line += f" | {battery.text(now)}"
    log(line)

    if soc_prozent is not None:
        store.add_minute_soc(now, soc_prozent)
    store.add_minute_log(now, line, tages_kwh)
    store.add_minute_power(
        now,
        soc=soc_prozent,
        pv=pv_ges,
        home_load=out_watt,
        battery=le_leistung,
        grid=netz_raw,               # None, wenn Shelly EM nicht erreichbar
        consumption=hausverbrauch_w,
    )


async def monitor() -> None:
    store = SocStore(DB_PATH)
    log(f"DB: {DB_PATH}")

    # Tagesertrag nach Neustart wiederherstellen
    restored = store.load_today_daily_kwh(_day_start_ts(date.today())) or 0.0
    energy = DailyEnergy(start_kwh=restored)
    if restored:
        log(f"Tagesertrag wiederhergestellt: {restored:.3f} kWh")
    grid = GridEnergy(store)
    log(f"Netz heute bisher (Bezug/Einspeisung kWh): {grid.text}")

    # Sauber beenden bei SIGTERM (systemd stop/restart, Reboot) und Ctrl+C
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    header = (
        f"{'Zeit':<9} {'SoC':<4} {'PV-Ges':<6} {'PV1-4':<11} {'Haus':<5} {'AkkuW':<6} "
        f"{'Netzbezug':<9} {'Hausverbrauch':<13} {'PV kWh':<6} {'Netz kWh+/-':<12} "
        f"{'Modus (Anker)':<18} Shelly WD | Akku SoC H/E1/E2 · °C"
    )
    log("\nERFOLG: Voll-Monitoring (Anker & Shelly) gestartet...\n" + header + "\n" + "-" * len(header))

    try:
        async with ClientSession(connector=TCPConnector(force_close=True), trust_env=False) as session:
            solix = AnkerSolixApi(EMAIL, PASSWORD, "DE", session)
            anker_due = True  # Anker-Energiestatistik gleich beim ersten Durchlauf holen
            battery = BatteryMonitor(solix, store)
            battery.next_connect = time.time() + 30   # erst nach dem ersten Cloud-Durchlauf verbinden

            while not stop.is_set():
                cycle_start = time.time()
                try:
                    await run_cycle(session, solix, store, energy, grid, battery)
                except Exception as e:
                    err = f"{datetime.now():%H:%M:%S} Fehler im Loop: {type(e).__name__}: {e}"
                    log(err)
                    store.add_minute_log(int(time.time()), err)

                # Akku-Details per MQTT (abgeschottet, mit Zeitlimit)
                try:
                    await asyncio.wait_for(battery.tick(time.time()), timeout=MQTT_STEP_TIMEOUT_S)
                except asyncio.TimeoutError:
                    log("MQTT/Akku-Details: Zeitlimit ueberschritten")

                # PV-Tagesertrag laut Anker (Vergleichswert), beim Start und alle 5 min
                if anker_due or datetime.now().minute % ANKER_ENERGY_EVERY_MIN == 2:
                    anker_due = False
                    try:
                        anker_kwh = await fetch_anker_pv_today(solix)
                        store.set_daily_pv(date.today().isoformat(), anker_kwh, round(energy.kwh, 3))
                        if anker_kwh is not None:
                            log(f"PV heute: Anker {anker_kwh:.3f} kWh | eigene Rechnung {energy.kwh:.3f} kWh")
                        else:
                            log("PV heute: Anker-Statistik noch nicht verfuegbar")
                    except Exception as e:
                        log(f"Anker-Energiestatistik fehlgeschlagen: {type(e).__name__}: {e}")

                if store.flush_due():
                    try:
                        store.flush()
                    except Exception as e:
                        log(f"DB-Flush fehlgeschlagen (wird wiederholt): {e}")

                # bis zur naechsten vollen Minute NACH Zyklusbeginn warten. Lief der Zyklus
                # ueber die Minutengrenze, geht es sofort weiter (Minute wird nachgeholt).
                next_minute = cycle_start - (cycle_start % POLL_PERIOD_S) + POLL_PERIOD_S
                try:
                    await asyncio.wait_for(stop.wait(), timeout=max(0.0, next_minute - time.time()))
                except asyncio.TimeoutError:
                    pass
    finally:
        try:
            battery.stop()  # noqa: F821 – existiert, sobald die Session lief
        except NameError:
            pass
        try:
            n = store.flush()
            log(f"Monitor beendet, letzter DB-Flush: {n} Zeilen.")
        except Exception as e:
            log(f"Letzter DB-Flush fehlgeschlagen: {e}")


if __name__ == "__main__":
    try:
        asyncio.run(monitor())
    except KeyboardInterrupt:
        pass