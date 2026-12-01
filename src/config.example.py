# Beispiel-Konfiguration – kopieren nach src/config.py und anpassen.
# src/config.py steht in .gitignore und wird nie hochgeladen.

# --- KONFIGURATION ---
# Zugangsdaten stehen NICHT mehr hier, sondern in einer geschuetzten Datei:
#   /etc/solix/solix.env   (Rechte 640, Besitzer root, Gruppe solix_pi)
# Inhalt:
#   ANKER_EMAIL=deine@mail.de
#   ANKER_PASSWORD=dein-passwort
# Anderer Pfad moeglich ueber die Umgebungsvariable SOLIX_ENV_FILE.
# Bereits gesetzte Umgebungsvariablen (z.B. per systemd EnvironmentFile) haben Vorrang.
import os
from pathlib import Path

ENV_FILE = Path(os.getenv("SOLIX_ENV_FILE", "/etc/solix/solix.env"))


def _load_env_file(path: Path) -> None:
    """Liest KEY=VALUE-Zeilen (Kommentare, 'export ', Anfuehrungszeichen erlaubt)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError):
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"{name} fehlt. Bitte in {ENV_FILE} eintragen "
            f"(lesbar fuer diesen Benutzer?) oder als Umgebungsvariable setzen."
        )
    return value


_load_env_file(ENV_FILE)

c_EMAIL = _require("ANKER_EMAIL")
c_PASSWORD = _require("ANKER_PASSWORD")

c_SHELLY_IP = "192.168.1.XXX"   # <- anpassen      # Gen2/Pro mit Virtual Components

# Shelly Smart-Meter (Gen1, 3EM) – fuer Netzbezug
c_SHELLY_EM_IP = "192.168.1.XXX"   # <- anpassen

# Polarity: Bei DIR ist +W = Import, -W = Export
c_SHELLY_EM_IMPORT_POSITIVE = True

# Wall Display (virtueller Button existiert bereits)
c_WALL_IP = "192.168.1.XXX"   # <- anpassen
c_BUTTON_ID_WD = 200  # vorhandene Button-ID

# Virtuelle Komponenten IDs
c_VC_SOC_ID            = 200
c_VC_PV_GES_ID         = 201
c_VC_AKKU_WATT_ID      = 202
c_VC_HAUSLAST_ID       = 203
c_VC_NETZBEZUG_ID      = 204   # Netzbezug (signiert)
c_VC_HAUSVERBRAUCH_ID  = 205   # Hausverbrauch
c_VC_TAGESERTRAG_ID    = 206   # Tagesertrag PV (kWh)
