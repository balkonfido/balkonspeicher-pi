#!/bin/bash
set -uo pipefail

DEST="${1:-sda}"
PROJECT=/home/solix_pi/projects/solix_monitor
DB="$PROJECT/src/data/telemetry.db"
SNAP="$PROJECT/src/data/telemetry_backup.db"
ENV_FILE=/etc/telegram/notify.env
LOG=/var/log/solix-usb-backup.log
HOST="$(hostname)"

log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

notify() {
    # Telegram-Nachricht; Fehler beim Senden brechen das Skript nicht ab
    local text="$1"
    if [[ -r "$ENV_FILE" ]]; then
        set -a; . "$ENV_FILE"; set +a
    fi
    if [[ -z "${BOT_TOKEN:-}" || -z "${CHAT_ID:-}" ]]; then
        log "Telegram nicht konfiguriert – Nachricht waere: $text"
        return 0
    fi
    curl -s --max-time 20 -o /dev/null \
        --data-urlencode "chat_id=${CHAT_ID}" \
        --data-urlencode "text=${text}" \
        "https://api.telegram.org/bot${BOT_TOKEN}/sendMessage" \
        || log "Telegram-Senden fehlgeschlagen"
}

fail() {
    log "FEHLER: $1"
    notify "❌ USB-Backup auf ${HOST} fehlgeschlagen
$1

Details: journalctl -u solix-usb-backup"
    exit 1
}

mounted_parts() {
    # alle eingehaengten Partitionen des Ziel-Sticks (leer = nichts eingehaengt)
    lsblk -nro NAME,MOUNTPOINT "/dev/$DEST" 2>/dev/null | awk 'NF==2 {print $1" -> "$2}'
}

[[ $EUID -eq 0 ]] || fail "Skript muss als root laufen (sudo)."
[[ "$DEST" =~ ^sd[a-z]$ ]] || fail "Ungueltiges Ziel '$DEST' (erwartet z.B. sda)."
[[ -b "/dev/$DEST" ]] || fail "USB-Stick /dev/$DEST nicht gefunden – eingesteckt?"
command -v rpi-clone >/dev/null || fail "rpi-clone ist nicht installiert."

ROOT_SRC="$(findmnt -no SOURCE /)"
ROOT_DISK="$(lsblk -no PKNAME "$ROOT_SRC" 2>/dev/null | head -n1)"
[[ "$DEST" != "$ROOT_DISK" ]] || fail "/dev/$DEST ist die laufende System-Karte – Abbruch."

TRAN="$(lsblk -dno TRAN "/dev/$DEST" | tr -d ' ')"
[[ "$TRAN" == "usb" ]] || fail "/dev/$DEST ist kein USB-Geraet (Typ: ${TRAN:-unbekannt}) – Abbruch."

STICK="$(lsblk -dno VENDOR,MODEL,SIZE "/dev/$DEST" | xargs)"
log "Start: /dev/$DEST ($STICK), System auf $ROOT_DISK"

if [[ -f "$DB" ]]; then
    python3 - "$DB" "$SNAP" <<'PY' || fail "DB-Snapshot fehlgeschlagen."
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
    chown --reference="$DB" "$SNAP" 2>/dev/null || true
    log "DB-Snapshot ok: $(du -h "$SNAP" | cut -f1)"
else
    log "Hinweis: $DB nicht gefunden – kein DB-Snapshot."
fi

START=$(date +%s)
OUT="$(mktemp)"
rpi-clone -u "$DEST" 2>&1 | tee "$OUT" | tee -a "$LOG"
RC=${PIPESTATUS[0]}
if [[ $RC -ne 0 ]] || grep -qi 'abort' "$OUT"; then
    LAST="$(tail -n 3 "$OUT")"
    HINT=""
    if grep -qi 'initializ' "$OUT"; then
        HINT="
Der Stick muss neu eingerichtet werden – dafuer einmal manuell ausfuehren: sudo rpi-clone $DEST"
    fi
    WHY="Exit-Code $RC"; [[ $RC -eq 0 ]] && WHY="Abbruch"
    rm -f "$OUT"
    fail "rpi-clone: ${WHY}
${LAST}${HINT}"
fi
rm -f "$OUT"
sync

MP="$(mounted_parts)"
if [[ -n "$MP" ]]; then
    log "Noch eingehaengt, haenge aus: $MP"
    lsblk -nro MOUNTPOINT "/dev/$DEST" | grep -v '^$' | sort -r | while read -r m; do umount "$m" || true; done
    sleep 2
    MP="$(mounted_parts)"
    [[ -z "$MP" ]] || fail "Backup ok, aber Stick noch eingehaengt – NICHT abziehen:
$MP"
fi
log "lsblk nach dem Backup:"
lsblk -o NAME,SIZE,MOUNTPOINT "/dev/$DEST" | tee -a "$LOG"

DUR=$(( $(date +%s) - START ))
DUR_TXT="$(( DUR / 60 )) min $(( DUR % 60 )) s"
log "Fertig in $DUR_TXT"
notify "✅ USB-Backup auf ${HOST} erfolgreich
Stick: ${STICK}
Dauer: ${DUR_TXT}
Keine Partition mehr eingehaengt – du kannst den Stick abziehen."
exit 0
