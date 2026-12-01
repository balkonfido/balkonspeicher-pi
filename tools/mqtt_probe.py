#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mqtt_probe.py – einmaliger MQTT-Test: Was schickt die Solarbank wirklich?

Verbindet sich mit dem Anker-MQTT-Server (gleiches Konto, gespeicherter Token wie solix-main),
bittet die Solarbank für kurze Zeit um Echtzeitdaten ("realtime trigger"), sammelt alle Felder
und zeigt sie an. Schreibt NICHTS in die Datenbank und ändert keine Einstellungen.

Ergebnis zusätzlich als JSON in ~/mqtt_probe_JJJJMMTT_HHMM.json (Seriennummern gekürzt).

Aufruf (mit dem Python aus .venv, wie solix-main):
  .venv/bin/python tools/mqtt_probe.py            # 75 s sammeln
  .venv/bin/python tools/mqtt_probe.py --sek 120  # länger sammeln
"""

import argparse
import asyncio
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _mask(key: str, val):
    """Seriennummern kürzen (nur die letzten 4 Zeichen zeigen)."""
    if isinstance(val, str) and ("sn" in key.lower()) and len(val) > 6:
        return "…" + val[-4:]
    return val


async def run(seconds: int) -> int:
    from aiohttp import ClientSession, TCPConnector
    from src import config as cfg
    from src.api.api import AnkerSolixApi

    async with ClientSession(connector=TCPConnector(force_close=True), trust_env=False) as session:
        solix = AnkerSolixApi(cfg.c_EMAIL, cfg.c_PASSWORD, "DE", session)
        await solix.update_sites()
        await solix.update_device_details()

        devs = {sn: d for sn, d in (solix.devices or {}).items()}
        print("Geräte im Konto:")
        for sn, d in devs.items():
            print(f"  {d.get('device_pn') or d.get('product_code') or '?':<7} {d.get('type', '?'):<12} "
                  f"…{sn[-4:]}  {d.get('name') or d.get('alias') or ''}  "
                  f"Firmware {d.get('sw_version') or '–'}  MQTT {'ja' if d.get('mqtt_supported') else 'nein'}")
        sb = next(((sn, d) for sn, d in devs.items() if d.get("type") == "solarbank"), None)
        if not sb:
            print("❌ Keine Solarbank gefunden.")
            return 1
        sn, dev = sb

        mq = await solix.startMqttSession()
        if not mq:
            print("❌ Keine Verbindung zum Anker-MQTT-Server.")
            return 1
        print(f"\n✅ MQTT verbunden ({mq.host}:{mq.port})")

        counts: dict = {}

        def on_msg(session, topic, message, data, model, device_sn, valueupdate, *a, **k):
            counts[topic] = counts.get(topic, 0) + 1

        mq.message_callback(func=on_msg)
        prefix = mq.get_topic_prefix(dev)
        mq.subscribe(f"{prefix}#")
        mq.realtime_trigger(dev, timeout=max(30, seconds))
        print(f"Echtzeitdaten angefordert, sammle {seconds} s …", flush=True)

        for i in range(seconds):
            await asyncio.sleep(1)
            if i % 15 == 14:
                print(f"  {i + 1:>3} s: {sum(counts.values())} Nachrichten, "
                      f"{len(mq.mqtt_data.get(sn) or {})} Felder", flush=True)

        data = dict(mq.mqtt_data.get(sn) or {})
        solix.stopMqttSession()

    if not data:
        print("\n⚠️ Keine Daten empfangen. Läuft die Solarbank / ist sie online?")
        return 1

    data.pop("topics", None)
    print(f"\n=== {len(data)} Felder von {dev.get('device_pn')} …{sn[-4:]} "
          f"({sum(counts.values())} Nachrichten) ===")
    interesting = ("soc", "soh", "temp", "sw_", "error", "cycle", "energy", "expansion", "heating", "min_soc")
    for key in sorted(data):
        mark = "★" if any(w in key for w in interesting) else " "
        print(f" {mark} {key:<32} {_mask(key, data[key])}")

    out = Path.home() / f"mqtt_probe_{dt.datetime.now():%Y%m%d_%H%M}.json"
    out.write_text(json.dumps({
        "model": dev.get("device_pn"),
        "cloud_sw_version": dev.get("sw_version"),
        "messages_per_topic": {t.split('/')[-1] or t: c for t, c in counts.items()},
        "fields": {k: _mask(k, v) for k, v in sorted(data.items())},
    }, indent=1, ensure_ascii=False, default=str))
    print(f"\n★ = für Akku-Auswertung interessant.  Gespeichert: {out}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description="MQTT-Test der Solarbank (liest nur)")
    p.add_argument("--sek", type=int, default=75, help="Sammelzeit in Sekunden (Default 75)")
    args = p.parse_args()
    sys.exit(asyncio.run(run(max(20, args.sek))))


if __name__ == "__main__":
    main()