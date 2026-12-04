"""Haiku-Test: vergleicht Haiku mit den schon gecachten Sonnet-Ergebnissen (nur Haiku wird aufgerufen).

Aufruf über den Workflow „Kosten messen“ (braucht cache/, ANTHROPIC_API_KEY, INTEREST_PROFILE).
Ausgabe nur als Zahlen – die Actions-Logs sind öffentlich.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from statistics import mean

import requests

from . import extract as ex
from . import score, usage
from .__main__ import USER_AGENT
from .sources import luma

MODEL = "claude-haiku-5-5"
EVENTS, PAGES = 60, 6
log = logging.getLogger("bench")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    client = ex.client_or_none()

    # Bewerten
    ref = json.loads(score.CACHE.read_text(encoding="utf-8"))["scores"]
    events = [e for e in luma.fetch(days=30, session=s) if e.uid in ref][:EVENTS]
    system = [{"type": "text", "text": score.INSTRUCTIONS.format(profile=score.load_profile()),
               "cache_control": {"type": "ephemeral"}}]
    got = {}
    for i in range(0, len(events), score.BATCH):
        got.update({r["uid"]: r["score"] for r in score._rate(client, system, events[i:i + score.BATCH], model=MODEL)})
    if got:
        a = [(ref[u]["score"], v) for u, v in got.items()]
        log.info("Bewerten: %d Events, mittlere Abweichung %.2f, gleiche Entscheidung (≥8) %d/%d, "
                 "Sonnet ≥8: %d, Haiku ≥8: %d, beide: %d", len(a), mean(abs(x - y) for x, y in a),
                 sum((x >= 8) == (y >= 8) for x, y in a), len(a), sum(x >= 8 for x, _ in a),
                 sum(y >= 8 for _, y in a), sum(x >= 8 and y >= 8 for x, y in a))

    # Auslesen (Mit Vergnügen)
    cache = ex.load_cache("mitvergnuegen.json")
    pages = sorted((u for u in cache if cache[u]["events"]), key=lambda u: cache[u]["published"], reverse=True)
    sonnet = haiku = both = n = 0
    for url in pages[:PAGES]:
        try:
            new = ex.extract(client, cache[url]["title"], datetime.fromisoformat(cache[url]["published"]),
                             ex.page_text(s, url, "article.single"), model=MODEL)
        except Exception as exc:  # noqa: BLE001
            log.info("Seite übersprungen (%s)", type(exc).__name__)
            continue
        old = [e["start_date"] for e in cache[url]["events"]]
        dates = [e.start_date for e in new]
        n += 1
        sonnet += len(old)
        haiku += len(dates)
        both += sum(min(old.count(d), dates.count(d)) for d in set(old))
    log.info("Auslesen: %d Seiten, Termine Sonnet %d, Haiku %d, mit gleichem Datum %d", n, sonnet, haiku, both)
    log.info(usage.summary())


if __name__ == "__main__":
    main()
