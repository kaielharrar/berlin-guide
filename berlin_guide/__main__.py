"""Aufruf: python -m berlin_guide [--days 30] [--out out]

Erzeugt out/berlin.ics (Abo-Feed) und out/index.html (Seite mit Abo-Link).
"""
# ÜBERBLICK: Diese Datei ist der Dirigent. Sie holt Events aus allen Quellen (sources/),
# räumt auf (curate), lässt Claude bewerten (score), schreibt Kalenderdateien (ics) und
# passt aufs Claude-Budget auf (usage). Wie SQL: FROM -> WHERE/DISTINCT -> Ranking -> Export.
#
# Oben drüber: der Docstring (Doku), sagt wie man's startet und was rauskommt.

# Kompatibilitäts-Schalter für Type Hints (-> None, : Path). Kannst du ignorieren.
from __future__ import annotations

# Standardbibliothek: argparse = Kommandozeilen-Optionen, logging = Statusmeldungen,
# os = Umgebungsvariablen/Secrets lesen, datetime/Path/ZoneInfo = Datum, Pfade, Berliner Zeit.
import argparse
import logging
import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# Externe Library für HTTP-Requests (Webseiten abrufen). Separat, weil nicht Standardbibliothek.
import requests

# Eigene Module aus diesem Paket (der Punkt = "aus diesem Ordner").
# Jedes Modul in sources/ hat eine fetch()-Funktion, die eine Liste von Events zurückgibt.
from . import curate, ics, score, usage
from .sources import berlinde, luma, mitvergnuegen, private, web

# Globale Konstanten: ROOT = Repo-Ordner (zwei Ebenen über dieser Datei),
# USER_AGENT sagt Webseiten höflich, wer anfragt, log = Logger für Meldungen.
ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "berlin-guide/0.1 (private event calendar; +https://github.com/kaielharrar/berlin-guide)"
log = logging.getLogger("berlin_guide")

# Dict Name -> Funktion. Funktionen sind in Python normale Werte, man kann sie
# in ein Dict packen und später aufrufen. Kostenlose Quellen, ohne Claude.
# Danach dasselbe für Quellen, bei denen Claude Webseiten ausliest (kostet Geld, Tagesbudget).
FREE_SOURCES = {  # ohne Claude
    "luma": luma.fetch,
    "berlin.de": berlinde.fetch,
    # "Eventbrite": eventbrite.fetch,  # aus GitHub Actions blockiert (HTTP 405), lokal funktioniert es
}
CLAUDE_SOURCES = {  # lesen Seiten mit Claude aus – teilen sich das Tagesbudget
    "Mit Vergnügen": mitvergnuegen.fetch,
    "Magazine": web.fetch_public,  # web_sources in config/profile.yaml
    "privat": private.fetch,  # Quellenliste im Secret PRIVATE_SOURCES, nur persönlicher Feed
}


# Baut die Reihenfolge aller Quellen: erst die kostenlosen, dann die Claude-Quellen,
# rotiert nach Tag (Tagesnummer modulo 3), damit nicht immer dieselbe leer ausgeht.
# Unterstrich am Namen = "nur intern benutzen". {**a, **b} = zwei Dicts zusammenführen.
def _sources() -> dict:
    """Reihenfolge der Claude-Quellen rotiert täglich, damit bei knappem Budget jede mal zuerst dran ist."""
    names = list(CLAUDE_SOURCES)
    k = date.today().toordinal() % len(names)
    return {**FREE_SOURCES, **{n: CLAUDE_SOURCES[n] for n in names[k:] + names[:k]}}


# Hauptfunktion. Zuerst: Kommandozeilen-Optionen --days, --out, --profile mit Defaults
# definieren und einlesen, dann Logging-Format einschalten.
def main() -> None:
    ap = argparse.ArgumentParser(description="Berlin Guide – Abo-Kalender erzeugen")
    ap.add_argument("--days", type=int, default=None, help="Zeithorizont in Tagen")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--profile", type=Path, default=ROOT / "config" / "profile.yaml")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # Setup: config/profile.yaml als Dict laden, Claude-Tagesbudget setzen,
    # Zeithorizont bestimmen (Kommandozeile gewinnt, sonst Profil, sonst 30 Tage)
    # und eine HTTP-Session öffnen, die für alle Abrufe wiederverwendet wird.
    profile = curate.load_profile(args.profile)
    usage.set_daily_budget(profile.get("claude_budget_per_day_usd"))
    days = args.days or profile.get("horizon_days", 30)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    # Der Kern ("FROM"): Schleife über alle Quellen, fetch() aufrufen, Events einsammeln,
    # pro Quelle mitzählen. try/except: eine kaputte Quelle wird geloggt und liefert 0,
    # statt das ganze Programm abzubrechen.
    events, counts = [], {}
    # Jede Quelle einzeln absichern: fällt eine aus, laufen die anderen weiter.
    for name, fetch in _sources().items():
        try:
            got = fetch(days=days, session=session)
        except Exception as exc:  # noqa: BLE001
            log.error("Quelle %s fehlgeschlagen: %s", name, exc)
            got = []
        counts[name] = len(got)
        events += got

    # Aufräumen ("WHERE/DISTINCT"): mehrtägige Termine glätten, Ausschluss-Begriffe
    # aus dem Profil rausfiltern, Duplikate entfernen (auch quellenübergreifend), Kategorien taggen.
    curate.normalize_multiday(events)
    events = curate.dedupe(curate.exclude(events, profile))
    curate.tag(events, profile)

    # Öffentlicher Feed: alle Events außer privaten (List Comprehension = "WHERE NOT private").
    # Schreibt berlin.ics und index.html, dann eine Zusammenfassung ins Log.
    out: Path = args.out
    # Öffentlicher Feed ohne Events aus privaten Quellen
    public = [e for e in events if not e.private]
    public_counts = {k: v for k, v in counts.items() if k != "privat"}
    n = ics.write_feed(out / "berlin.ics", public, "Berlin Guide",
                       "Events in Berlin aus " + ", ".join(public_counts))
    (out / "index.html").write_text(_landing(n, public_counts), encoding="utf-8")
    log.info("Fertig: %d öffentliche Events %s, %d privat -> %s",
             n, public_counts, len(events) - n, out / "berlin.ics")

    # Persönlicher Feed: score.score() lässt Claude jedes Event 0–10 gegen dein
    # Interessenprofil bewerten. Gibt False zurück, wenn Profil oder API-Key fehlen,
    # dann wird der Block übersprungen. Sonst: curate.select nimmt Events ab min_score
    # (max. 3 pro Tag) -> fuer-dich.ics im geheimen Ordner FEED_TOKEN; der Rest -> weitere.ics.
    # Persönlicher Feed unter geheimem Pfad (FEED_TOKEN), nirgends verlinkt.
    if score.score(events):
        min_score = int(profile.get("min_score", 7))
        mine = curate.select(events, min_score, int(profile.get("max_per_day", 3)))
        token = os.environ.get("FEED_TOKEN") or "privat"
        ics.write_feed(out / token / "fuer-dich.ics", mine, "Berlin Guide – Für dich",
                       f"Persönlich ausgewählt (ab {min_score}/10)", personal=True)
        # „Weitere“: genau der Rest – zusammen mit „Für dich“ alle Events, ohne Überschneidung
        chosen = {e.uid for e in mine}
        rest = [e for e in events if e.uid not in chosen]
        ics.write_feed(out / token / "weitere.ics", rest, "Berlin Guide – Weitere",
                       "Alle übrigen Events", personal=True)
        log.info("Für dich: %d, Weitere: %d (ab %d/10)", len(mine), len(rest), min_score)
    # Abschluss: loggen, was Claude heute gekostet hat, Budgetstand speichern.
    # Bei 0 Events mit Fehler abbrechen, damit GitHub Actions keinen leeren Kalender veröffentlicht.
    log.info(usage.summary())
    log.info(usage.save_budget())
    if n == 0:
        raise SystemExit("Keine Events gefunden – Feed nicht aktualisieren.")


# Baut die Landingpage als f-String: Anzahl Events, Abo-Button, Anleitung für Google/Apple
# Kalender, Quellen und Zeitstempel. Doppelte {{ }} = echte geschweifte Klammern fürs CSS,
# einfache {n} werden eingesetzt. Das JavaScript unten macht aus dem Link einen
# webcal://-Link, damit Kalender-Apps direkt das Abo öffnen.
# (Keine Kommentare im HTML-String selbst, die würden sonst auf der Seite landen.)
def _landing(n: int, counts: dict) -> str:
    now = datetime.now(ZoneInfo("Europe/Berlin"))
    src = " · ".join(f"{k}: {v}" for k, v in counts.items())
    return f"""<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Berlin Guide</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:560px;margin:48px auto;padding:0 16px;background:#faf8f5;color:#1d1b19}}
@media(prefers-color-scheme:dark){{body{{background:#151412;color:#eeeae4}}code{{background:#2a2723!important}}}}
a.btn{{display:inline-block;background:#c2410c;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600}}
code{{background:#f1ece5;padding:2px 6px;border-radius:4px;word-break:break-all}}.m{{opacity:.7;font-size:14px}}</style></head>
<body><h1>Berlin Guide</h1>
<p>{n} Events · täglich aktualisiert</p>
<p><a class="btn" id="sub" href="berlin.ics">📅 Kalender abonnieren</a></p>
<p>Oder URL kopieren: <code id="url">berlin.ics</code></p>
<p class="m">Google Kalender: Weitere Kalender → „Per URL“ → URL einfügen.<br>
Apple Kalender: Ablage → Neues Kalenderabonnement.</p>
<p class="m">Quellen: {src} · Stand {now:%d.%m.%Y %H:%M}</p>
<script>const u=new URL('berlin.ics',location.href);
document.getElementById('url').textContent=u.href;
if(u.protocol==='https:')document.getElementById('sub').href='webcal://'+u.host+u.pathname;</script>
</body></html>"""


# Standard-Python-Trick: main() läuft nur, wenn die Datei direkt gestartet wird
# (python -m berlin_guide), nicht wenn jemand sie nur importiert.
if __name__ == "__main__":
    main()
