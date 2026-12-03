# balkonspeicher-pi

[English version](README.en.md)

Raspberry-Pi-Monitor für einen Balkonkraftwerk-Speicher – entwickelt und getestet mit einer
**Anker SOLIX Solarbank 2 E1600 AC** mit zwei Zusatzakkus BP1600, einem **Shelly 3EM** und einem
**Waveshare 2,7" E-Paper-Display**.

> **Inoffizielles Hobbyprojekt.** Nicht von Anker, Shelly oder Waveshare. Der Zugriff auf die Solarbank
> erfolgt **nur lesend** über die inoffizielle Anker-Cloud-Schnittstelle (Bibliothek *anker-solix-api*).
> Anker kann diese Schnittstelle jederzeit ändern. Nutzung auf eigene Verantwortung, ohne Gewähr.
> „Anker“, „SOLIX“ und „Solarbank“ sind Marken der Anker Innovations Ltd.

**Hobbyprojekt ohne Support:** Der Code wird so bereitgestellt, wie er bei mir läuft – als Vorlage zum
Mitnehmen und Anpassen. Fragen, Fehlermeldungen und Änderungswünsche kann ich leider nicht beantworten.

![Raspberry Pi mit E-Paper-Display](assets/Bild%20Raspi.jpg)

## Funktionen
- **Minutenwerte** von Solarbank und Shelly 3EM in einer SQLite-Datenbank (PV, Akku, Netz, Hausverbrauch)
- **Akku-Details per MQTT**: SoC und Temperatur je Einheit, SoH der Zusatzakkus, Lebenszeit-Zähler, Firmware
- **E-Paper-Display** mit 4 Tasten: Tagesübersicht, PV-Prognose, System/Dienste, eigenes Bild
- **PV-Prognose** (Open-Meteo, Einstrahlung auf Modulebene, selbstkalibrierend)
- **Tagesbilanz** per Telegram, **Monats- und Jahresbericht** als Excel per E-Mail
- **Wächter** mit Telegram-Warnungen (Dienste, Datenfluss, Akkuplausibilität, Firmware, Backup)
- **Gemessene Akkukapazität** aus Entladephasen (Alterungstrend)
- **Backups**: USB-Klon der SD-Karte, tägliche verschlüsselte Datenbankkopie in eine WebDAV-Cloud
- Schonend für die SD-Karte: gepuffertes Schreiben, monatliche Datenbank-Wartung

## Voraussetzungen
- Raspberry Pi (getestet mit 1 GB RAM), Raspberry Pi OS, Python 3.11+
- Anker-Konto mit der Solarbank, optional Shelly 3EM, Shelly mit Virtual Components / Wall Display
- optional: Waveshare 2,7" E-Paper HAT V2, Telegram-Bot, E-Mail-Konto mit SMTP, WebDAV-Cloud

## Installation (Kurzfassung)
1. Benutzer `solix_pi` anlegen und das Repo nach `/home/solix_pi/projects/solix_monitor` klonen
   (die Pfade in Skripten und Units gehen davon aus – sonst anpassen).
2. `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
3. `cp src/config.example.py src/config.py` und IP-Adressen/IDs eintragen.
4. Zugangsdaten nach `/etc/solix/*.env` bzw. `/etc/telegram/notify.env` (Vorlagen in `config/`),
   Rechte `640 root:solix_pi` bzw. nur root.
5. Standort für die PV-Prognose setzen: `PV_LAT`, `PV_LON`, `PV_WP`, `PV_TILT`, `PV_AZIMUTH`
   (siehe `tools/pv_forecast.py`).
6. systemd-Units aus `systemd/` nach `/etc/systemd/system/` kopieren, `daemon-reload`, Timer aktivieren.
7. Details: `tools/install_monatsbericht.txt`, `tools/install_cloud_backup.txt`.

## Sicherheit
- Zugangsdaten gehören **nie** ins Repo – nur in `/etc/...env` (siehe `.gitignore`).
- `src/api/authcache/` enthält den Anker-Login-Token – niemals weitergeben.
- Die Datenbank zeigt, wann jemand zu Hause ist – Backups deshalb verschlüsselt.

## Lizenz
MIT – siehe [LICENSE](LICENSE). Fremdsoftware: siehe [THIRD_PARTY.md](THIRD_PARTY.md).
Dank an Thomas Luther für *anker-solix-api*.
