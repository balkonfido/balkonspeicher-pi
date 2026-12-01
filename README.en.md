# balkonspeicher-pi

[Deutsche Version](README.md)

Raspberry Pi monitor for a balcony solar storage system – built and tested with an
**Anker SOLIX Solarbank 2 E1600 AC** with two BP1600 expansion batteries, a **Shelly 3EM** and a
**Waveshare 2.7" e-paper display**. Code comments and outputs are in German.

> **Unofficial hobby project.** Not affiliated with Anker, Shelly or Waveshare. The Solarbank is accessed
> **read-only** through the unofficial Anker cloud interface (*anker-solix-api* library). Anker may change
> this interface at any time. Use at your own risk, no warranty.
> "Anker", "SOLIX" and "Solarbank" are trademarks of Anker Innovations Ltd.

**Hobby project, no support:** the code is shared as it runs on my system – as a template to take and
adapt. I'm unable to answer questions, bug reports or feature requests.

## Features
- **Per-minute data** from the Solarbank and Shelly 3EM in SQLite (PV, battery, grid, house load)
- **Battery details via MQTT**: SoC and temperature per unit, SoH of expansion packs, lifetime counters, firmware
- **E-paper display** with 4 keys: daily overview, PV forecast, system/services, custom picture
- **PV forecast** (Open-Meteo, plane-of-array irradiance, self-calibrating)
- **Daily summary** via Telegram, **monthly and yearly report** as Excel via e-mail
- **Watchdog** with Telegram alerts (services, data flow, battery plausibility, firmware, backup)
- **Measured battery capacity** from discharge phases (ageing trend)
- **Backups**: USB clone of the SD card, daily encrypted database copy to a WebDAV cloud
- SD-card friendly: buffered writes, monthly database maintenance

## Requirements
- Raspberry Pi (tested with 1 GB RAM), Raspberry Pi OS, Python 3.11+
- Anker account with the Solarbank; optional Shelly 3EM, Shelly with Virtual Components / Wall Display
- optional: Waveshare 2.7" e-Paper HAT V2, Telegram bot, SMTP mail account, WebDAV cloud

## Installation (short)
1. Create user `solix_pi`, clone to `/home/solix_pi/projects/solix_monitor`
   (scripts and units assume this path – adjust otherwise).
2. `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
3. `cp src/config.example.py src/config.py` and enter your IP addresses/IDs.
4. Credentials go to `/etc/solix/*.env` and `/etc/telegram/notify.env` (templates in `config/`),
   permissions `640 root:solix_pi` or root only.
5. Set your location for the PV forecast: `PV_LAT`, `PV_LON`, `PV_WP`, `PV_TILT`, `PV_AZIMUTH`.
6. Copy the units from `systemd/` to `/etc/systemd/system/`, `daemon-reload`, enable the timers.

## Security
- Never commit credentials – they belong in `/etc/...env` only (see `.gitignore`).
- `src/api/authcache/` holds the Anker login token – never share it.
- The database reveals when someone is at home – backups are therefore encrypted.

## License
MIT – see [LICENSE](LICENSE). Third-party software: see [THIRD_PARTY.md](THIRD_PARTY.md).
Thanks to Thomas Luther for *anker-solix-api*.
