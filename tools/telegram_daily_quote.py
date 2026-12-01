#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""telegram_daily_quote.py

Kompaktes Daily-Quote-Skript (Deutsch), robust gegen Wiederholungen.

Fixes/Erweiterungen gegenüber deiner Version:
- Vollständige Implementierung der Filter-/Score-Funktionen (die in der Datei abgeschnitten waren). 
- Persistenz gegen Wiederholungen (Hash-Liste in ~/.cache/pi-daily-quote/used_quotes.json)
- Größere Autorenliste + optionale Themenliste (Wikiquote-Seiten), beides ohne großen Umbau.
- Auswahl bevorzugt "gute" Kandidaten, aber mit Varianz (Top-N Zufall), damit es nicht langweilig wird.

Benötigte Umgebungsvariablen:
  BOT_TOKEN   Telegram Bot Token
  CHAT_ID     Ziel-Chat-ID

Optional:
  GERMAN_SCORE_THRESHOLD (float, default 0.62)
  MAX_TRIES (int, default 10)
  MAX_QUOTES_FETCH (int, default 80)
  TOP_N (int, default 12)               # Zufall aus den besten TOP_N Kandidaten
  RESET_USED (1)                        # setzt die used-Liste vor der Auswahl zurück
"""

import os
import re
import json
import time
import asyncio
import random
import hashlib
from pathlib import Path
from typing import List, Optional, Tuple

import wikiquote
from telegram import Bot

# ---------------------------
# Quellen: Autoren + (optional) Themen/Seiten
# ---------------------------
# Hinweis: Wikiquote (lang="de") liefert oft gute deutsche Übersetzungen auch für internationale Autoren.

AUTHORS = [
    # deutschsprachig
    "Johann Wolfgang von Goethe",
    "Friedrich Schiller",
    "Heinrich Heine",
    "Erich Kästner",
    "Kurt Tucholsky",
    "Hermann Hesse",
    "Franz Kafka",
    "Theodor Fontane",
    "Bertolt Brecht",
    "Friedrich Nietzsche",
    "Albert Einstein",
    "Karl Valentin",
    "Marie von Ebner-Eschenbach",
    "Rainer Maria Rilke",

    # international (deutsche Wikiquote-Seiten haben häufig Übersetzungen)
    "Oscar Wilde",
    "Mark Twain",
    "George Bernard Shaw",
    "Winston Churchill",
    "Charlie Chaplin",
    "Mahatma Gandhi",
    "Antoine de Saint-Exupéry",
    "Søren Kierkegaard",
]

# Themen/Seiten (optional): nicht jede Seite funktioniert mit dem verwendeten wikiquote-Modul.
# Wenn eine Seite keine Zitate liefert, wird sie einfach ignoriert.
TOPICS = [
    "Sprichwort",
    "Leben",
    "Zeit",
    "Glück",
    "Freundschaft",
    "Mut",
]

# ---------------------------
# Konfiguration
# ---------------------------
TELEGRAM_TEXT_LIMIT = 3500
DEFAULT_THRESHOLD = 0.62
DEFAULT_MAX_TRIES = 10
DEFAULT_MAX_FETCH = 80
DEFAULT_TOP_N = 12

GERMAN_SCORE_THRESHOLD = float(os.getenv("GERMAN_SCORE_THRESHOLD", str(DEFAULT_THRESHOLD)))
MAX_TRIES = int(os.getenv("MAX_TRIES", str(DEFAULT_MAX_TRIES)))
MAX_QUOTES_FETCH = int(os.getenv("MAX_QUOTES_FETCH", str(DEFAULT_MAX_FETCH)))
TOP_N = int(os.getenv("TOP_N", str(DEFAULT_TOP_N)))

# Wiederholungs-Schutz
CACHE_DIR = Path.home() / ".cache" / "pi-daily-quote"
USED_FILE = CACHE_DIR / "used_quotes.json"
USED_MAX = 2500

# ---------------------------
# Sprach-/Qualitäts-Heuristiken
# ---------------------------
DE_STOPWORDS = {
    "der","die","das","und","oder","aber","nicht","kein","eine","einer","eines",
    "ich","du","er","sie","es","wir","ihr","mir","mich","dir","dich","uns","euch",
    "ist","sind","war","waren","sein","hat","haben","wird","werden",
    "zu","zum","zur","mit","von","für","auf","im","in","am","an","als","auch","noch","nur",
    "dass","weil","man","wenn","wie","so","da","doch","schon","denn","über","unter",
    "nach","vor","bei","aus","einen","einem","einer","den","dem","des","diese","dieser","dieses",
    "nicht","mehr","weniger","sehr","immer","nie","oft","selbst","schon","nur",
}

EN_STOPWORDS = {
    "the","and","or","but","not","no","a","an","of","to","in","on","for","with","as",
    "is","are","was","were","be","been","i","you","he","she","we","they","them","his","her","their",
}

META_BAD_SUBSTRINGS = (
    "quelle", "weblinks", "web links", "einzelnachweise", "literatur",
    "isbn", "siehe auch", "kategorie", "portal", "artikel", "wiki", "http://", "https://"
)

BAD_PATTERNS = [
    r"\s*[*\-•]\s+",            # Listenpunkte
    r"\s*\d+[.)]\s+",           # nummerierte Listen
    r"\[[^\]]*\]",              # [1], [Quelle] etc.
]

WORD_RE = re.compile(r"[a-zA-ZÄÖÜäöüß]+")


def _env(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        raise RuntimeError(f"Umgebungsvariable fehlt: {name}")
    return v


def _shorten(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + " …"


def _normalize(text: str) -> str:
    t = " ".join(text.replace("\u00A0", " ").split())
    return t.strip()


def _strip_bad_markup(text: str) -> str:
    t = text
    for pat in BAD_PATTERNS:
        t = re.sub(pat, "", t, flags=re.IGNORECASE)
    return _normalize(t)


def _is_obviously_bad(text: str) -> bool:
    t = text.strip().lower()
    if not t:
        return True
    if any(bad in t for bad in META_BAD_SUBSTRINGS):
        return True
    # sehr kurze "Zitate" sind häufig Müll
    if len(t) < 25:
        return True
    # Viele Klammern/Strukturhinweise -> oft Listen-/Quellenreste
    if t.count("(") + t.count(")") >= 4:
        return True
    # sehr viel "-" oder "•" deutet auf Listen hin
    if t.count("•") >= 1:
        return True
    return False


def _german_score(text: str) -> float:
    """Score 0..1: wie "deutsch & sinnvoll" der Text wirkt."""
    t = text.lower()
    words = [w.lower() for w in WORD_RE.findall(text)]
    n = len(words)
    if n == 0:
        return 0.0

    de_hits = sum(1 for w in words if w in DE_STOPWORDS)
    en_hits = sum(1 for w in words if w in EN_STOPWORDS)

    de_ratio = de_hits / n
    en_ratio = en_hits / n

    umlaut_bonus = 0.08 if any(ch in t for ch in "äöüß") else 0.0

    length_penalty = 0.0
    if len(text) < 40:
        length_penalty += 0.18
    if len(text) > 450:
        length_penalty += 0.10

    # Zahlen/URLs/Meta-Müll
    meta_penalty = 0.0
    if any(bad in t for bad in META_BAD_SUBSTRINGS):
        meta_penalty += 0.40
    if "http" in t:
        meta_penalty += 0.40

    score = (de_ratio * 1.35) - (en_ratio * 1.05) + umlaut_bonus
    score -= length_penalty + meta_penalty

    # clamp
    if score < 0:
        score = 0.0
    if score > 1:
        score = 1.0
    return score


def _hash_quote(source: str, quote: str) -> str:
    s = f"{source}||{quote}".encode("utf-8")
    return hashlib.sha256(s).hexdigest()


def _load_used() -> List[str]:
    try:
        with USED_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [x for x in data if isinstance(x, str)]
    except FileNotFoundError:
        return []
    except Exception:
        return []
    return []


def _save_used(hashes: List[str]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if len(hashes) > USED_MAX:
        hashes = hashes[-USED_MAX:]
    with USED_FILE.open("w", encoding="utf-8") as f:
        json.dump(hashes, f, ensure_ascii=False, indent=2)


def _filter_quotes(raw_quotes: List[str], used_set: set, source: str) -> List[Tuple[str, float]]:
    out: List[Tuple[str, float]] = []
    for q in raw_quotes or []:
        q = _strip_bad_markup(q)
        if not q or _is_obviously_bad(q):
            continue
        h = _hash_quote(source, q)
        if h in used_set:
            continue
        sc = _german_score(q)
        if sc >= GERMAN_SCORE_THRESHOLD:
            out.append((q, sc))
    out.sort(key=lambda x: x[1], reverse=True)
    return out


async def _wikiquote_quotes(page: str, max_quotes: int = MAX_QUOTES_FETCH, lang: str = "de") -> List[str]:
    # wikiquote ist blocking → in Thread auslagern
    return await asyncio.to_thread(wikiquote.quotes, page, max_quotes=max_quotes, lang=lang)


async def pick_quote() -> Optional[Tuple[str, str, float]]:
    """Versucht MAX_TRIES mal, ein gutes Zitat zu finden.

    Rückgabe: (Quelle/Autor, Zitat, Score) oder None
    """
    if os.getenv("RESET_USED", "").strip() == "1":
        _save_used([])

    used = _load_used()
    used_set = set(used)

    # Mehr Varianz: Themen mit kleiner Wahrscheinlichkeit beimischen
    # (wenn die Themen-Seite keine Zitate liefert, wird sie beim Versuch verworfen)
    for _ in range(MAX_TRIES):
        use_topic = (random.random() < 0.25) and bool(TOPICS)
        page = random.choice(TOPICS if use_topic else AUTHORS)

        try:
            raw = await _wikiquote_quotes(page, max_quotes=MAX_QUOTES_FETCH, lang="de")
        except Exception:
            continue

        candidates = _filter_quotes(raw, used_set, source=page)
        if not candidates:
            continue

        # aus den besten TOP_N Kandidaten zufällig wählen
        top = candidates[: max(1, min(TOP_N, len(candidates)))]
        quote, score = random.choice(top)

        # Persistieren
        used.append(_hash_quote(page, quote))
        _save_used(used)

        return page, quote, score

    return None


async def sende_zitat() -> None:
    token = _env("BOT_TOKEN")
    chat_id = _env("CHAT_ID")

    bot = Bot(token=token)

    picked = await pick_quote()
    if not picked:
        await bot.send_message(chat_id=chat_id, text="Kein passendes deutsches Zitat gefunden. (Filter zu streng?)")
        return

    source, quote, score = picked
    text = f"\"{quote}\"\n— {source}"
    await bot.send_message(chat_id=chat_id, text=_shorten(text))


if __name__ == "__main__":
    # Optional: Tages-Seed, damit es pro Tag stabil ist (nützlich bei Retries)
    # Falls du absolute Zufälligkeit willst, kommentiere die nächste Zeile aus.
    random.seed(int(time.strftime("%Y%m%d")))

    asyncio.run(sende_zitat())
