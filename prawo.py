"""Baza prawa nowych technologii: pobieranie, parsowanie, wyszukiwanie.

Uruchom `uv run prawo.py`, żeby zaktualizować bazę, albo `uv run prawo.py Sejm EROD` dla wybranych źródeł.
"""
import csv
import html
import http.client
import io
import json
import logging
import os
import re
import sqlite3
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import certifi
import numpy as np

DB = Path(__file__).with_name("prawo.db")
FILES = Path(__file__).with_name("wytyczne")

# --- Zakres: tu dopisuje się kolejne akty i źródła -------------------------

EU_ACTS = {"32024R1689": "AI Act", "32023R2854": "Data Act"}
PL_ACTS = {"DU/2026/1003": "ustawa o AI"}
FEEDS = {
    "Komisja Europejska": "https://digital-strategy.ec.europa.eu/en/rss.xml",
    "EROD": "https://www.edpb.europa.eu/feed/news_en",
    "EIOD": "https://www.edps.europa.eu/feed/news_en",
    "CNIL": "https://www.cnil.fr/en/rss.xml",
}
# Strony tematyczne Komisji: z nich trafiają do bazy wytyczne w PDF (po polsku, jeśli są)
GUIDELINE_HUBS = ["regulatory-framework-ai", "data-act"]
GUIDELINE_PAGES = re.compile(r"/en/(?:library|faqs|consultations)/[\w-]*(?:guid|frequently|navigating|template|code-practice)[\w-]*")
COURT_PHRASES = ['"sztucznej inteligencji"', '"2024/1689"', '"2023/2854"']
EU_TITLES = ["artificial intelligence", "AI Act", "Data Act"]  # dokumenty UE szukane po tytule, także te bez cytowania aktu
ARCHIVE_FROM = "2024-01-01"  # jak daleko wstecz przeglądać komunikaty UODO i ministerstwa
SEJM_TERM = 10  # ponytail: zmień po wyborach, API nie wskazuje wprost bieżącej kadencji w tych adresach
PL_TITLES = ["sztucznej inteligencji", "zarządzaniu danymi", "dostępu do danych", "dostępie do danych"]

TOPIC = re.compile(
    r"\b(?:AI|IA|GPAI)\b|(?i:sztuczn\w+ inteligencj|artificial intelligence|intelligence artificielle"
    r"|machine learning|\bdata act\b|akt\w* w sprawie danych|zarządzani\w+ danymi"
    r"|sprawiedliw\w+ dostęp\w+ do danych|fair access to and use of data|règlement sur les données"
    r"|2024/1689|2023/2854|digital omnibus|cyfrow\w+ omnibus|akt zbiorczy prawa cyfrowego)"
)


def on_topic(title, body=""):
    """Temat w tytule albo wyraźnie obecny w treści; pojedyncza wzmianka to za mało."""
    # ponytail: reguła na słowach; ocena modelem językowym, jeśli szum zacznie przeszkadzać
    return bool(TOPIC.search(title)) or len(TOPIC.findall(body)) >= 3


# --- Pobieranie ------------------------------------------------------------

CELLAR = "https://publications.europa.eu/"
SEJM = "https://api.sejm.gov.pl/"
# systemowy magazyn Pythona na macOS nie zna certyfikatu Certum, którego używa Sejm
TLS = ssl.create_default_context(cafile=certifi.where())
TLS.load_verify_locations(Path(__file__).with_name("certum.pem"))  # brakujące ogniwo łańcucha uodo.gov.pl


def get(url, timeout=60, **headers):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*", **headers})
    for last in (False, True):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=TLS) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if last or e.code not in (429, 503):
                raise
            wait = e.headers.get("Retry-After") or ""
            time.sleep(min(int(wait) if wait.isdigit() else 10, 60))  # serwer prosi o przerwę
        except http.client.IncompleteRead:  # urwane pobieranie dużego pliku
            if last:
                raise


def get_json(url):
    return json.loads(get(url))


def fetch_all(fetch, items):
    """Pobiera po 4 naraz i oddaje pary (element, wynik). Pojedyncze błędy pomija, następna aktualizacja spróbuje znowu."""
    def attempt(item):
        try:
            return fetch(item)
        except Exception as e:
            return e

    items, failed = list(items), 0
    with ThreadPoolExecutor(4) as pool:
        for item, result in zip(items, pool.map(attempt, items)):
            if isinstance(result, Exception):
                failed += 1
                print(f"pominięto {item}: {type(result).__name__}: {result}", file=sys.stderr)
            else:
                yield item, result
    if failed > 5 and failed == len(items):
        raise ValueError(f"nie udało się pobrać żadnego z {failed} dokumentów")


def sparql(query):
    prefix = (
        "PREFIX cdm: <http://publications.europa.eu/ontology/cdm#> "
        "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
        "PREFIX lang: <http://publications.europa.eu/resource/authority/language/> "
    )
    url = CELLAR + "webapi/rdf/sparql?" + urllib.parse.urlencode(
        {"query": prefix + query, "format": "application/sparql-results+json"}
    )
    rows = json.loads(get(url, timeout=120))["results"]["bindings"]
    return [{k: v["value"] for k, v in row.items()} for row in rows]


def strip_tags(markup):
    markup = re.sub(r"(?s)<(script|style)\b.*?</\1>|</?em>", "", markup)
    markup = re.sub(r"</?(?:%s)\b[^>]*>" % "|".join(BLOCKS), "\n", markup)
    return clean(html.unescape(re.sub(r"<[^>]+>", " ", markup)))


def pl_date(text):
    """'30.12.2026' -> '2026-12-30'"""
    d, m, y = text.strip().split(".")
    return f"{y}-{m}-{d}"


def eu_text(celex, lang="pol"):
    return get(CELLAR + "resource/celex/" + celex, Accept="application/xhtml+xml", **{"Accept-Language": lang})


# --- Parsowanie ------------------------------------------------------------

BLOCKS = {"p", "div", "td", "tr", "table", "li", "br", "hr", "h1", "h2", "h3"}


def clean(text):
    text = re.sub(r"▼\w+|►\w+|◄", "", text.replace("\xa0", " "))
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    # numer punktu stoi w osobnej komórce tabeli: doklej go do treści
    return re.sub(r"(?m)^(\(?\w{1,5}[.)]|[—–-])\n", r"\1 ", text)


def el_text(el):
    out = []

    def walk(e):
        tag = e.tag.rsplit("}", 1)[-1] if isinstance(e.tag, str) else ""
        if tag in ("script", "style"):
            return
        block = tag in BLOCKS
        out.append("\n" if block else "")
        out.append(re.sub(r"\s+", " ", e.text or ""))
        for child in e:
            walk(child)
            out.append(re.sub(r"\s+", " ", child.tail or ""))
        out.append("\n" if block else "")

    walk(el)
    return clean("".join(out))


def parse_eu(xhtml, kinds=("art", "anx", "rct")):
    """Zwraca [(oznaczenie, tytuł, tekst)] dla artykułów, załączników i motywów."""
    names = {"art": "art.", "anx": "załącznik", "rct": "motyw"}
    units = []
    for el in ET.fromstring(xhtml).iter():
        m = re.fullmatch(r"(art|anx|rct)_(\w+)", el.get("id") or "")
        if not m or m[1] not in kinds:
            continue
        lines = el_text(el).split("\n")
        title = ""
        if m[1] != "rct":
            lines = lines[1:]  # "Artykuł 6" / "ZAŁĄCZNIK III"
            title = lines.pop(0) if len(lines) > 1 else ""
        units.append((f"{names[m[1]]} {m[2]}", title, "\n".join(lines)))
    return units


def parse_pl(text):
    """Dzieli tekst z Dziennika Ustaw na artykuły (albo paragrafy rozporządzenia)."""
    text = re.sub(r"(?m)^\s*Dziennik Ustaw\s+–\s*\d+\s*–\s+Poz\. \d+\s*$", "", text)
    text = clean(re.sub(r"(\w)-[ \t]*\n[ \t]*(?=[a-ząćęłńóśźż])", r"\1", text))
    for pattern, name in ((r"(?m)^Art\. (\d+)([a-z]*)\. ?", "art."), (r"(?m)^§ (\d+)([a-z]*)\. ?", "§")):
        # Ustawy zmieniające cytują cudze artykuły, więc przyjmujemy tylko kolejne numery.
        found, last = [], 0
        for m in re.finditer(pattern, text):
            n = int(m[1])
            if n == last + 1 or (n == last and m[2]):
                found.append(m)
                last = n
        if found:
            ends = [m.start() for m in found[1:]] + [len(text)]
            units = [(f"{name} {m[1]}{m[2]}", "", text[m.end():e].strip()) for m, e in zip(found, ends)]
            ref, title, last = units[-1]
            body, sep, annex = last.partition("\nZałącznik")
            if len(annex) > 5000:  # np. Polityka AI jest załącznikiem do krótkiej uchwały
                units[-1] = (ref, title, body)
                units += [(r, "załącznik", t) for r, _, t in chunks(sep.strip() + annex)]
            return units
    return chunks(text)


def eu_units(parts):
    """Jednostki dokumentu UE z jednego lub kilku plików (akt i załączniki), bez gubienia treści spoza artykułów."""
    texts, units = [], []
    for data in parts:
        try:
            texts.append(el_text(ET.fromstring(data)))
        except ET.ParseError:  # starszy HTML
            texts.append(strip_tags(data.decode("utf-8", "replace")))
        else:
            units = parse_eu(data) if len(parts) == 1 else []
    text = re.sub(r"(?m)^\S+\.(?:docx|xml)\n", "", "\n".join(texts))  # nazwy plików źródłowych
    if sum(len(t) for _, _, t in units) < 0.6 * len(text):
        return chunks(text)
    seen = {line for _, title, t in units for line in (title, *t.split("\n"))}
    rest = "\n".join(l for l in text.split("\n") if l not in seen and not re.match(r"\(\s?\*?\d+\s?\) ", l))  # bez przypisów
    if len(rest) > 1500:
        units += [(ref, "pozostała treść, m.in. załączniki i tabele", t) for ref, _, t in chunks(rest)]
    return units


def chunks(text, size=2500):
    """Dokument bez artykułów (wytyczne, komunikaty): kawałki po całych akapitach."""
    parts, current = [], ""
    for line in text.split("\n"):
        if current and len(current) + len(line) > size:
            parts.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        parts.append(current)
    return [(f"część {i}", "", p.strip()) for i, p in enumerate(parts, 1)]


def pdf_text(data):
    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)  # ostrzega o każdym nietypowym foncie

    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)


def page_text(markup, end="</main>"):
    """Treść strony od nagłówka h1 do znacznika `end`."""
    return strip_tags(markup[markup.index("<h1"):].split(end, 1)[0])


def celex_status(celex, title=""):
    """prawo / projekt / wytyczne i komunikaty / orzecznictwo, na podstawie numeru CELEX."""
    if re.match(r"3\d{4}[RLD]", celex):  # rozporządzenia, dyrektywy, decyzje
        return "prawo UE"
    if celex[0] == "6":
        return "orzecznictwo UE"
    if re.match(r"5\d{4}(PC|AG|AP|XG)", celex):
        return "projekt UE"
    if "XC" in celex and re.search(r"(?i)wytyczn|guid", title):
        return "wytyczne UE"
    return "dokument UE"  # zalecenia, komunikaty, sprawozdania, opinie: nie są prawem


# --- Baza ------------------------------------------------------------------

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS docs(
  id TEXT PRIMARY KEY, source TEXT, status TEXT, name TEXT, title TEXT, url TEXT,
  date TEXT, state TEXT, notes TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS units(
  id INTEGER PRIMARY KEY, doc TEXT, version TEXT, current INTEGER,
  ref TEXT, title TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS units_doc ON units(doc, current, ref);
CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, unit INTEGER, head TEXT, text TEXT, vec BLOB);
CREATE INDEX IF NOT EXISTS chunks_unit ON chunks(unit);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(head, body);
CREATE TABLE IF NOT EXISTS events(day TEXT, doc TEXT, what TEXT);
CREATE TABLE IF NOT EXISTS skipped(url TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS runs(source TEXT PRIMARY KEY, last_ok TEXT, error TEXT);
"""


def connect(path=None):
    db = sqlite3.connect(path or DB, timeout=120)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def today():
    return date.today().isoformat()


def save_doc(db, baseline, id, source, status, title, url, day, state="", name="", notes="", summary=""):
    """Zapisuje dokument. Nowy dokument i zmiana stanu trafiają do `events`."""
    old = db.execute("SELECT state FROM docs WHERE id=?", (id,)).fetchone()
    db.execute(
        "INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "status=excluded.status, title=excluded.title, url=excluded.url, date=excluded.date, "
        "state=excluded.state, notes=excluded.notes, summary=excluded.summary",
        (id, source, status, name, title, url, day, state, notes, summary),
    )
    if old is None:
        # przy pierwszym pobraniu źródła i przy starych dokumentach "nowość" ma datę dokumentu, nie dzisiejszą
        old_news = day and day < (date.today() - timedelta(days=60)).isoformat()
        db.execute("INSERT INTO events VALUES(?,?,?)", (day if baseline or old_news else today(), id, "nowy dokument"))
    elif old["state"] != state:
        db.execute("INSERT INTO events VALUES(?,?,?)", (today(), id, f"zmiana: {old['state'] or '—'} → {state or '—'}"))


def save_units(db, doc, version, units):
    """Zapisuje treść; poprzednia wersja zostaje w bazie jako archiwalna."""
    old = {r["ref"]: r["text"] for r in db.execute("SELECT ref, text FROM units WHERE doc=? AND current=1", (doc,))}
    new = {ref: text for ref, _, text in units}
    if old == new:
        db.execute("UPDATE units SET version=? WHERE doc=? AND current=1", (version, doc))
        return
    if list(old) == ["opis"]:
        old = {}  # opis zastępujemy pełnym tekstem, to nie jest zmiana treści
    if len(new) < 0.8 * len(old) or not new:
        raise ValueError(f"{doc}: sparsowano {len(new)} jednostek zamiast {len(old)}, zostawiam starą wersję")
    stale = "SELECT c.id FROM chunks c JOIN units u ON u.id=c.unit WHERE u.doc=?"
    db.execute(f"DELETE FROM fts WHERE rowid IN ({stale})", (doc,))
    db.execute(f"DELETE FROM chunks WHERE id IN ({stale})", (doc,))
    db.execute("UPDATE units SET current=0 WHERE doc=?", (doc,))
    d = db.execute("SELECT name, title, source, status FROM docs WHERE id=?", (doc,)).fetchone()
    # Dokument UE, który tylko cytuje któryś z aktów (np. ocena skutków na 900 tys. znaków), przeszukujemy
    # wyłącznie we fragmentach na temat. Całość jest w `units` i czyta ją `pobierz_artykul`.
    only_topic = d["source"] == "EUR-Lex" and d["status"] in ("dokument UE", "projekt UE") and not TOPIC.search(d["title"])
    name = d["name"] or d["title"][:200]
    for n, (ref, title, text) in enumerate(units):
        rowid = db.execute(
            "INSERT INTO units(doc, version, current, ref, title, text) VALUES(?,?,1,?,?,?)",
            (doc, version, ref, title, text),
        ).lastrowid
        # indeksujemy fragmenty, bo ranking bm25 zaniża długie artykuły (np. definicje)
        for i, (_, _, part) in enumerate(chunks(text, 900)):
            if only_topic and (n or i) and not TOPIC.search(part):
                continue
            head = f"{name}, {ref} {title}".strip()
            chunk = db.execute("INSERT INTO chunks(unit, head, text) VALUES(?,?,?)", (rowid, head, part)).lastrowid
            db.execute("INSERT INTO fts(rowid, head, body) VALUES(?,?,?)", (chunk, fold(f"{name} {title}"), fold(part)))
    if old:
        changed = [r for r in new if old.get(r) != new[r]] + [r + " (usunięty)" for r in old if r not in new]
        db.execute("INSERT INTO events VALUES(?,?,?)", (today(), doc, "zmiana treści: " + ", ".join(changed)))


def has_text(db, doc):
    return db.execute("SELECT 1 FROM units WHERE doc=? AND current=1 AND ref!='opis'", (doc,)).fetchone() is not None


def is_skipped(db, url):
    """Strona już sprawdzona i nie na temat."""
    return db.execute("SELECT 1 FROM skipped WHERE url=?", (url,)).fetchone() is not None


# --- Źródła ----------------------------------------------------------------


def sync_eu_act(db, celex, name, baseline):
    base = f'?a cdm:resource_legal_id_celex "{celex}"^^xsd:string . '
    versions = sparql(
        f"SELECT DISTINCT ?c WHERE {{ {base} ?w cdm:act_consolidated_consolidates_resource_legal ?a ; "
        "cdm:resource_legal_id_celex ?c }"
    )
    prefix = "0" + celex[1:] + "-"
    # wersja skonsolidowana może mieć datę przyszłą: bierzemy ostatnią już obowiązującą
    dates = sorted(v["c"][len(prefix):] for v in versions if v["c"].startswith(prefix))
    dates = [d for d in dates if d <= today().replace("-", "")]
    original = eu_text(celex)
    meta = sparql(
        f"SELECT ?t ?d WHERE {{ {base} ?a cdm:work_date_document ?d . ?e cdm:expression_belongs_to_work ?a ; "
        "cdm:expression_uses_language lang:POL ; cdm:expression_title ?t }"
    )[0]
    units, version, source_celex = None, "tekst pierwotny", celex
    for d in reversed(dates):
        try:
            units = parse_eu(eu_text(prefix + d), ("art", "anx"))
            version, source_celex = f"{d[:4]}-{d[4:6]}-{d[6:]}", prefix + d
            break
        except (urllib.error.HTTPError, ET.ParseError):
            continue  # starsze konsolidacje bywają bez XHTML
    if units:
        units += parse_eu(original, ("rct",))  # konsolidacje pomijają motywy
    else:
        units = parse_eu(original)
    amended = sparql(
        f"SELECT DISTINCT ?c ?d WHERE {{ {base} ?w cdm:resource_legal_amends_resource_legal ?a ; "
        "cdm:resource_legal_id_celex ?c ; cdm:work_date_document ?d }"
    )
    notes = "Motywy pochodzą z tekstu pierwotnego, więc nie uwzględniają nowelizacji. Daty stosowania poszczególnych przepisów określa ostatni artykuł aktu."
    if amended:
        notes += " Akty zmieniające: " + ", ".join(f"{r['c']} ({r['d']})" for r in amended) + "."
    if amended and version == "tekst pierwotny":
        notes += " UWAGA: tekst w bazie nie uwzględnia tych zmian."
    elif late := [r["c"] for r in amended if r["d"] > version]:
        notes += " UWAGA: tekst w bazie nie uwzględnia nowszych zmian: " + ", ".join(late) + "."
    save_doc(db, baseline, celex, "EUR-Lex", "prawo UE", meta["t"],
             f"https://eur-lex.europa.eu/legal-content/PL/TXT/?uri=CELEX:{source_celex}",
             meta["d"], version, name, notes)
    save_units(db, celex, version, units)


def sync_eur_lex(db, baseline):
    for celex, name in EU_ACTS.items():
        sync_eu_act(db, celex, name, baseline)
    cited = {}
    for celex, name in EU_ACTS.items():
        rows = sparql(
            f'SELECT DISTINCT ?c ?d ?pl ?en WHERE {{ ?a cdm:resource_legal_id_celex "{celex}"^^xsd:string . '
            "?w cdm:work_cites_work ?a ; cdm:resource_legal_id_celex ?c ; cdm:work_date_document ?d . "
            "OPTIONAL { ?e cdm:expression_belongs_to_work ?w ; cdm:expression_uses_language lang:POL ; cdm:expression_title ?pl } "
            "OPTIONAL { ?f cdm:expression_belongs_to_work ?w ; cdm:expression_uses_language lang:ENG ; cdm:expression_title ?en } }"
        )
        if not rows:
            raise ValueError(f"brak dokumentów cytujących {name}: zapytanie przestało działać")
        for r in rows:
            doc = cited.setdefault(r["c"], {**r, "acts": set()})
            doc["acts"].add(name)
        # graf cytowań ma luki (np. rozporządzenie wykonawcze 2026/2487), więc szukamy też numeru aktu w tytułach
        number = f"{celex[1:5]}/{int(celex[6:])}"
        for r in sparql(
            f"SELECT DISTINCT ?c ?d ?pl ?en WHERE {{ ?f cdm:expression_title ?en ; cdm:expression_belongs_to_work ?w ; "
            f"cdm:expression_uses_language lang:ENG . ?en bif:contains '\"{number}\"' . "
            "?w cdm:work_date_document ?d ; cdm:resource_legal_id_celex ?c . "
            "OPTIONAL { ?e cdm:expression_belongs_to_work ?w ; cdm:expression_uses_language lang:POL ; cdm:expression_title ?pl } }"
        ):
            cited.setdefault(r["c"], {**r, "acts": set()})["acts"].add(name)
    for phrase in EU_TITLES:
        for r in sparql(
            "SELECT DISTINCT ?c ?d ?pl ?en WHERE { ?f cdm:expression_title ?en ; cdm:expression_belongs_to_work ?w ; "
            f"cdm:expression_uses_language lang:ENG . ?en bif:contains '\"{phrase}\"' . "
            "?w cdm:work_date_document ?d ; cdm:resource_legal_id_celex ?c . "
            "OPTIONAL { ?e cdm:expression_belongs_to_work ?w ; cdm:expression_uses_language lang:POL ; cdm:expression_title ?pl } }"
        ):
            if not re.search("(?i)open competition", r["en"]):  # konkursy na urzędników
                cited.setdefault(r["c"], {**r, "acts": set()})
    todo = []
    for celex, r in cited.items():
        if celex in EU_ACTS or celex[0] in "07":  # 0… to konsolidacje innych aktów, 7… wdrożenia krajowe
            continue
        title = r.get("pl") or r.get("en") or f"(bez tytułu) {celex}"
        save_doc(db, baseline, celex, "EUR-Lex", celex_status(celex, title), title,
                 f"https://eur-lex.europa.eu/legal-content/PL/TXT/?uri=CELEX:{celex}", r["d"],
                 notes="Dotyczy lub cytuje: " + ", ".join(sorted(r["acts"])) if r["acts"] else "")
        if not has_text(db, celex):
            todo.append(celex)
    db.commit()
    files = eu_files(todo)  # dokumentów bez pliku tekstowego tu nie ma: zostaje tytuł i link
    for celex, parts in fetch_all(lambda c: [get(url, timeout=120) for url in files[c][1]], files):
        save_units(db, celex, f"tekst pierwotny ({files[celex][0]})", eu_units(parts))
        db.commit()


def eu_files(celexes):
    """{celex: (język, [adresy części])}, po polsku, a gdy nie ma, po angielsku."""
    found = {}
    for i in range(0, len(celexes), 30):
        values = " ".join(f'"{c}"^^xsd:string' for c in celexes[i:i + 30])
        for r in sparql(
            f"SELECT DISTINCT ?c ?l ?t ?i WHERE {{ VALUES ?c {{ {values} }} ?w cdm:resource_legal_id_celex ?c . "
            "?e cdm:expression_belongs_to_work ?w ; cdm:expression_uses_language ?l . "
            "?m cdm:manifestation_manifests_expression ?e ; cdm:manifestation_type ?t . ?i cdm:item_belongs_to_manifestation ?m . "
            "FILTER(?l IN (lang:POL, lang:ENG) && str(?t) IN ('xhtml', 'html')) }"
        ):
            rank = (r["l"][-3:] != "POL", r["t"] != "xhtml")
            found.setdefault(r["c"], {}).setdefault(rank, set()).add(r["i"])
    out = {}
    for celex, options in found.items():
        best = min(options)
        out[celex] = ("eng" if best[0] else "pol", sorted(options[best], key=lambda u: (len(u), u)))
    return out


def sync_pl_act(db, eli, baseline):
    act = get_json(SEJM + "eli/acts/" + eli)
    refs = act.get("references", {})
    notes = [act.get("comments") or ""]
    texts = act.get("texts") or []
    unified = next((t for t in texts if t["type"] == "U"), None)
    if refs.get("Akty zmieniające"):
        notes.append("Akty zmieniające: " + ", ".join(r["id"] for r in refs["Akty zmieniające"]) + "."
                     + ("" if unified else " UWAGA: tekst w bazie nie uwzględnia tych zmian."))
    if act.get("entryIntoForce"):
        notes.insert(0, f"Wejście w życie: {act['entryIntoForce']}.")
    status = "prawo PL" if act["type"] in ("Ustawa", "Rozporządzenie") else "dokument PL"
    save_doc(db, baseline, eli, "Sejm", status, act["title"],
             f"https://isap.sejm.gov.pl/isap.nsf/DocDetails.xsp?id={act['address']}",
             act.get("promulgation") or act.get("announcementDate") or "", act.get("status", ""),
             PL_ACTS.get(eli, ""), " ".join(n for n in notes if n))
    if act.get("textPDF"):
        path = f"/text/U/{unified['fileName']}" if unified else "/text.pdf"
        version = "tekst ujednolicony" if unified else "tekst ogłoszony"
        save_units(db, eli, version, parse_pl(pdf_text(get(SEJM + "eli/acts/" + eli + path))))
    return [r["id"] for r in refs.get("Akty wykonawcze", [])]


def sync_sejm(db, baseline):
    todo = list(PL_ACTS)
    for phrase in PL_TITLES:
        q = urllib.parse.urlencode({"title": phrase, "limit": 200})
        todo += [i["ELI"] for i in get_json(SEJM + "eli/acts/search?" + q)["items"] if TOPIC.search(i["title"])]
    done = set()
    while todo:
        eli = todo.pop()
        if eli not in done:
            done.add(eli)
            executive = sync_pl_act(db, eli, baseline)
            if eli in PL_ACTS:
                todo += executive
    processes, size = [], 5000  # 5000 to maksimum tego API
    while page := get_json(SEJM + f"sejm/term{SEJM_TERM}/processes?limit={size}&offset={len(processes)}"):
        processes += page
        if len(page) < size:
            break
    if not processes:
        raise ValueError("pusta lista procesów legislacyjnych")
    for p in processes:
        text = p.get("title", "") + " " + (p.get("description") or "")
        if not on_topic(p.get("title", ""), text) and not TOPIC.search(p.get("description") or ""):
            continue
        full = get_json(SEJM + f"sejm/term{SEJM_TERM}/processes/{p['number']}")
        stages = [s for s in full.get("stages", []) if s.get("stageName")]
        state = stages[-1]["stageName"] if stages else ""
        if full.get("ELI"):
            state += f" ({full['ELI']})"
        id = f"druk {SEJM_TERM}/{p['number']}"
        save_doc(db, baseline, id, "Sejm", "projekt PL", p["title"],
                 f"https://www.sejm.gov.pl/Sejm{SEJM_TERM}.nsf/PrzebiegProc.xsp?nr={p['number']}",
                 (full.get("processStartDate") or "")[:10], state, summary=p.get("description") or "")
        sync_print(db, id, p["number"])


def sync_print(db, id, number):
    """Druk sejmowy z uzasadnieniem oraz opinie do niego; pobiera ponownie, gdy przybędzie załączników."""
    base = SEJM + f"sejm/term{SEJM_TERM}/prints/"
    info = get_json(base + number)
    files = {f"{number}/{f}": "druk" for f in info.get("attachments", []) if f.endswith(".pdf")}
    for extra in info.get("additionalPrints", []):
        files.update({f"{extra['number']}/{f}": extra["title"] for f in extra.get("attachments", []) if f.endswith(".pdf")})
    version = lambda n: f"druk i załączniki ({n}/{len(files)})"  # niepełny zestaw pobierzemy znowu
    if db.execute("SELECT 1 FROM units WHERE doc=? AND current=1 AND version=?", (id, version(len(files)))).fetchone():
        return
    units, fetched = [], 0
    for path, data in fetch_all(lambda f: get(base + f, timeout=120), files):
        fetched += 1
        text = clean(pdf_text(data))
        if len(text) < 200:
            print(f"pominięto {path}: PDF nie ma warstwy tekstowej", file=sys.stderr)
            continue
        units += [(f"część {len(units) + i}", files[path], t) for i, (_, _, t) in enumerate(chunks(text), 1)]
    if units:
        save_units(db, id, version(fetched), units)


def sync_feed(db, source, url, baseline):
    items = list(ET.fromstring(get(url)).iter("item"))
    if not items:
        raise ValueError("kanał RSS jest pusty")
    for item in items:
        link = (item.findtext("link") or "").strip()
        title = html.unescape((item.findtext("title") or "").strip())
        summary = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", item.findtext("description") or ""))).strip()
        if not link or not on_topic(title, summary):
            continue
        try:
            day = parsedate_to_datetime(item.findtext("pubDate")).date().isoformat()
        except (TypeError, ValueError):
            day = today()
        save_doc(db, baseline, link, source, "komunikat", title, link, day, summary=summary[:3000])
        if not has_text(db, link):
            for _, markup in fetch_all(lambda u: get(u).decode(), [link]):
                save_units(db, link, "komunikat", chunks(page_text(markup, "</main>" if source == "Komisja Europejska" else "</article>")))


def sync_guidelines(db, baseline):
    """Strony Komisji z wytycznymi, FAQ i wzorami. Zapisuje opis ze strony i link.

    Plików PDF nie pobiera: robots.txt na ec.europa.eu zabrania tego automatom. Pobrane ręcznie czyta sync_files.
    """
    root = "https://digital-strategy.ec.europa.eu"
    pages = set()
    for hub in GUIDELINE_HUBS:
        pages |= set(GUIDELINE_PAGES.findall(get(f"{root}/en/policies/{hub}").decode()))
    if not pages:
        raise ValueError("na stronach Komisji nie ma odnośników do wytycznych")
    for page in sorted(pages):
        url = root + page
        if has_text(db, url):
            continue
        markup = get(url).decode()
        title = strip_tags(re.search(r"(?s)<h1[^>]*>(.*?)</h1>", markup)[1]).replace("\n", " ")
        day = re.search(r"meta-item\">\s*(?:Publication |Update )?(\d\d? [A-Z][a-z]+ \d{4})", markup)
        day = datetime.strptime(day[1], "%d %B %Y").date().isoformat() if day else today()
        body = re.search(r'(?s)<div class="ecl">(.*?)<h2>Downloads</h2>', markup) or re.search(r'(?s)<div class="ecl">(.*?)</main>', markup)
        save_doc(db, baseline, url, "Komisja Europejska", "wytyczne UE", title, url, day,
                 notes="Baza ma treść strony, bez załączników. Pełny tekst PDF pobierz ze strony i zapisz w folderze `wytyczne`.",
                 summary=re.sub(r"\s+", " ", strip_tags(body[1]))[:3000] if body else "")
        save_units(db, url, "treść strony", chunks(page_text(markup)))
        db.commit()  # limit zapytań w połowie listy nie cofnie zapisanych stron


def sync_dpa(db, baseline):
    """Wytyczne, opinie i raporty EROD oraz EIOD z działu o sztucznej inteligencji (pełne teksty PDF)."""
    edpb, edps = "https://www.edpb.europa.eu", "https://www.edps.europa.eu"
    lists = {
        "EROD": (edpb + "/documents_en?topic%5B552%7C12%5D=552%7C12&page=", r'href="(/documents/[^"?]+_en)"'),
        "EIOD": (edps + "/our-work/search-publications/subjects/artificial-intelligence_en?page=",
                 r'<h2>\s*<a href="(/(?!press-publications/publications/newsletters)[^"]+)" rel="bookmark"'),
    }
    for source, (listing, pattern) in lists.items():
        urls = []
        for n in range(20):
            page = get(listing + str(n)).decode()
            new = [u for u in re.findall(pattern, page[page.index("<main"):]) if u not in urls]
            if not new:
                break
            urls += new
        if not urls:
            raise ValueError(f"zmienił się układ listy dokumentów {source}")
        root = edpb if source == "EROD" else edps
        todo = [root + u for u in dict.fromkeys(urls) if not has_text(db, root + u) and not is_skipped(db, root + u)]
        for url, (title, day, text) in fetch_all(dpa_document, todo):
            if len(text) < 500 or not on_topic(title, text):  # krótkie to same odsyłacze
                db.execute("INSERT OR IGNORE INTO skipped VALUES(?)", (url,))
                continue
            guidance = re.search(r"guideline|guidance|recommendation|opinion|orientations", url)
            save_doc(db, baseline, url, source, "wytyczne UE" if guidance else "dokument UE", title, url, day)
            save_units(db, url, "pełny tekst", chunks(text))


def dpa_document(url):
    """(tytuł, data, tekst) publikacji EROD lub EIOD: z PDF, a gdy go nie ma, ze strony."""
    markup = get(url).decode()
    body = markup[markup.index("<h1"):markup.index("</main>")]
    title = strip_tags(body.split("</h1>")[0]).replace("\n", " ")
    day = re.search(r'<time datetime="(\d{4}-\d\d-\d\d)', body) or re.search(r"/(\d{4}-\d\d-\d\d)", url)
    if day:
        day = day[1]
    else:
        d = re.search(r'(?s)class="day">\s*(\d+)\s*<.*?class="month">\s*(\w{3})\w*\s*<.*?class="year">\s*(\d{4})', body)
        day = datetime.strptime(f"{d[1]} {d[2].title()} {d[3]}", "%d %b %Y").date().isoformat() if d else ""
    article = body.split("</article>")[0] if "edps." in url else body.split("Related documents")[0]
    files = list(dict.fromkeys(re.findall(r'href="([^"]*/system/files/[^"]+\.pdf)"', article)))
    files = [f for f in files if re.search(r"_en\W|_en_", f)] or files[:1]
    text = "\n".join(pdf_text(get(urllib.parse.urljoin(url, f), timeout=120)) for f in files)
    return title, day, clean(text) if len(text) > 500 else strip_tags(article)


def sync_files(db, baseline):
    """Pliki PDF dodane ręcznie do folderu `wytyczne`; nazwa pliku staje się tytułem."""
    for path in sorted(FILES.glob("*.pdf")):
        id = f"plik {path.name}"
        day = date.fromtimestamp(path.stat().st_mtime).isoformat()
        text = clean(re.sub(r"(\w)-[ \t]*\n[ \t]*(?=[a-ząćęłńóśźż])", r"\1", pdf_text(path.read_bytes())))
        if len(text) < 500:
            raise ValueError(f"{path.name}: PDF nie ma warstwy tekstowej")
        save_doc(db, baseline, id, "plik lokalny", "wytyczne UE", path.stem.replace("_", " "), path.as_uri(), day)
        save_units(db, id, "PDF", chunks(text))


def sync_government(db, baseline):
    """Wykaz prac legislacyjnych rządu: projekty na długo przed Sejmem."""
    page = get("https://www.gov.pl/web/premier/wplip-rm").decode()
    link = re.search(r'href="(/register-file/[^"]+\.csv)"', page)
    if not link:
        raise ValueError("na stronie wykazu nie ma pliku CSV")
    rows = list(csv.DictReader(io.StringIO(get("https://www.gov.pl" + link[1]).decode("utf-8-sig")), delimiter=";"))
    if not rows or "Numer projektu" not in rows[0]:
        raise ValueError("zmienił się format wykazu")
    for r in rows:
        r = {k: (v or "").strip() for k, v in r.items() if k}
        body = "\n".join(v for k, v in r.items() if k.startswith(("Cele projektu", "Istota rozwiązań")))
        if not on_topic(r["Tytuł"], body):
            continue
        state = "; ".join(x for x in (r["Status realizacji"], r["Planowane przyjęcie przez RM"],
                                      r["Informacja o rezygnacji z prac nad projektem"]) if x)
        id = f"wykaz {r['Numer projektu']}"
        save_doc(db, baseline, id, "Rząd", "projekt PL", r["Tytuł"], r["Podgląd"], r["Data publikacji"][:10],
                 state, notes=f"Odpowiada: {r['Organ odpowiedzialny za opracowanie projektu']}")
        if body:
            save_units(db, id, "opis z wykazu", chunks(clean(body)))


def sync_uodo(db, baseline):
    listing = get("https://uodo.gov.pl/pl/138").decode()
    items = re.findall(r'(?s)<a href="(https://uodo\.gov\.pl/pl/138/\d+)" class="ui-card">.*?ui-card__title">(.*?)</span>'
                       r'.*?<span>(\d\d\.\d\d\.\d{4})</span>', listing)
    if not items:
        raise ValueError("zmienił się układ listy aktualności")
    todo = {url: (strip_tags(title).replace("\n", " "), pl_date(day)) for url, title, day in items}
    todo = {u: v for u, v in todo.items() if v[1] >= ARCHIVE_FROM and not has_text(db, u) and not is_skipped(db, u)}
    for url, page in fetch_all(lambda u: get(u).decode(), todo):
        title, day = todo[url]
        body = strip_tags(page[page.index('class="article__text'):].split(">", 1)[1]).split("\nMetadane\n")[0]
        if on_topic(title, body):
            save_doc(db, baseline, url, "UODO", "komunikat", title, url, day)
            save_units(db, url, "komunikat", chunks(body))
        elif day < (date.today() - timedelta(days=14)).isoformat():  # świeże wpisy bywają uzupełniane
            db.execute("INSERT OR IGNORE INTO skipped VALUES(?)", (url,))


def sync_uodo_decisions(db, baseline):
    """Decyzje Prezesa UODO, w których treści jest mowa o sztucznej inteligencji."""
    root = "https://orzeczenia.uodo.gov.pl"
    page = get(root + "/search?" + urllib.parse.urlencode({"q": "sztucznej inteligencji"})).decode()
    ids = dict.fromkeys(re.findall(r'href="/document/([^"/]+)/content', page))
    if not ids and "itemsCount" not in page:
        raise ValueError("zmienił się układ wyszukiwarki orzeczeń UODO")
    todo = [u for u in (f"{root}/document/{id}/content" for id in ids) if not has_text(db, u) and not is_skipped(db, u)]
    for url, page in fetch_all(lambda u: get(u, timeout=120).decode(), todo):
        text = strip_tags(page[page.index('class="nlex-document'):].split(">", 1)[1].split('<div class="footer-content')[0])
        if not TOPIC.search(text):
            db.execute("INSERT OR IGNORE INTO skipped VALUES(?)", (url,))
            continue
        number = strip_tags(re.search(r"<title>(.*?) •", page)[1])
        day = re.search(r"Warszawa,\s+(?:dnia\s+)?(\d+)\s+(\w+)\s+(\d{4})", strip_tags(page))
        day = f"{day[3]}-{MONTHS.index(fold(day[2])[:3]) + 1:02}-{int(day[1]):02}" if day else url.split(":")[-2] + "-01-01"
        save_doc(db, baseline, url, "UODO", "orzecznictwo PL", f"Decyzja Prezesa UODO {number}", url, day)
        save_units(db, url, "decyzja", chunks(text))


MONTHS = "sty lut mar kwi maj cze lip sie wrz paz lis gru".split()


def sync_ministry(db, baseline):
    root, todo, found = "https://www.gov.pl", {}, 0
    # archiwum przeglądamy raz: potem w bazie są już wpisy z jego początku
    oldest = db.execute("SELECT min(date) FROM docs WHERE source='Ministerstwo Cyfryzacji'").fetchone()[0]
    deep = not oldest or oldest[:4] > ARCHIVE_FROM[:4]
    listing = lambda n: get(f"{root}/web/cyfryzacja/wiadomosci?page={n}&size=10").decode()
    for _, page in fetch_all(listing, range(1, 201 if deep else 4)):
        for day, link, title, intro in re.findall(
                r'(?s)<span class="date">\s*([\d.]+)\s*</span>.*?<div class="title">\s*<a href="([^"]+)">(.*?)</a>'
                r'\s*</div>\s*<div class="intro">(.*?)</div>', page):
            found += 1
            title, day, intro, url = strip_tags(title), pl_date(day), strip_tags(intro), root + link
            if day >= ARCHIVE_FROM and not has_text(db, url) and TOPIC.search(f"{title}\n{intro}"):
                todo[url] = title, day, intro
    if not found:
        raise ValueError("zmienił się układ listy wiadomości")
    for url, page in fetch_all(lambda u: get(u).decode(), todo):
        title, day, intro = todo[url]
        article = re.search(r'(?s)<div class="editor-content">(.*?)</article>', page)
        save_doc(db, baseline, url, "Ministerstwo Cyfryzacji", "komunikat", title, url, day)
        save_units(db, url, "komunikat", chunks(strip_tags(article[1]) if article else intro))


def sync_courts(db, baseline):
    """Orzeczenia sądów powszechnych z SAOS. Sądów administracyjnych SAOS nie ma, a NSA zabrania automatom szukania."""
    ids, api = {}, "https://www.saos.org.pl/api/"
    for phrase in COURT_PHRASES:
        q = urllib.parse.urlencode({"all": phrase, "pageSize": 100, "sortingField": "JUDGMENT_DATE",
                                    "sortingDirection": "DESC"})
        ids.update({i["id"]: i for i in get_json(api + "search/judgments?" + q)["items"]})
    if not ids:
        raise ValueError("SAOS nie zwrócił żadnych orzeczeń")
    for id in ids:
        url = f"https://www.saos.org.pl/judgments/{id}"
        if has_text(db, url):
            continue
        j = get_json(f"{api}judgments/{id}")["data"]
        text = strip_tags(j["textContent"])
        if not on_topic("", text) and not re.search(r"2024/1689|2023/2854", text):
            continue
        court = ((j.get("division") or {}).get("court") or {}).get("name", "")
        title = f"{j['courtCases'][0]['caseNumber']}, {court}".strip(", ")
        save_doc(db, baseline, url, "SAOS", "orzecznictwo PL", title, url, j["judgmentDate"],
                 notes="Słowa kluczowe: " + ", ".join(j.get("keywords") or []) if j.get("keywords") else "")
        save_units(db, url, "orzeczenie", chunks(text))


def index(db, baseline):
    """Opisy dokumentów bez pełnego tekstu i wektory znaczeniowe brakujących fragmentów."""
    for d in db.execute("SELECT * FROM docs WHERE id NOT IN (SELECT doc FROM units)").fetchall():
        save_units(db, d["id"], "tytuł i opis", [("opis", "", f"{d['title']}\n{d['summary']}".strip())])
    db.commit()  # liczenie wektorów trwa, nie trzymamy w tym czasie blokady zapisu
    # najpierw akty bazowe i dokumenty na temat, żeby przy pierwszym uruchomieniu szybko dało się szukać
    rows = db.execute("SELECT c.id, c.head, c.text FROM chunks c JOIN units u ON u.id=c.unit JOIN docs d ON d.id=u.doc "
                      "WHERE c.vec IS NULL ORDER BY d.name='', d.source='EUR-Lex', length(c.text)").fetchall()
    for i in range(0, len(rows), 256):
        if i % 5120 == 0 and len(rows) > 5120:
            print(f"       indeksowanie: {i}/{len(rows)}", file=sys.stderr)
        batch = rows[i:i + 256]
        vectors = embed([f"passage: {r['head']}\n{r['text']}" for r in batch])
        with db:
            db.executemany("UPDATE chunks SET vec=? WHERE id=?", [(v.tobytes(), r["id"]) for v, r in zip(vectors, batch)])


def sync(only=()):
    """Aktualizuje wszystkie źródła (albo tylko wymienione). Awaria jednego nie zatrzymuje reszty. Zwraca {źródło: błąd}."""
    jobs = {"EUR-Lex": sync_eur_lex, "Sejm": sync_sejm}
    for name, url in FEEDS.items():
        jobs[name] = lambda db, baseline, n=name, u=url: sync_feed(db, n, u, baseline)
    jobs |= {"Wytyczne KE": sync_guidelines, "Pliki": sync_files, "Rząd": sync_government, "UODO": sync_uodo,
             "Decyzje UODO": sync_uodo_decisions, "Dokumenty EROD i EIOD": sync_dpa,
             "Ministerstwo Cyfryzacji": sync_ministry, "Orzeczenia": sync_courts, "Indeks": index}
    errors = {}
    with closing(connect()) as db:
        for source, job in jobs.items():
            if only and source not in (*only, "Indeks"):
                continue
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            row = db.execute("SELECT last_ok FROM runs WHERE source=?", (source,)).fetchone()
            baseline = not (row and row["last_ok"])
            try:
                with db:
                    job(db, baseline)
                    db.execute("INSERT INTO runs VALUES(?,?,NULL) ON CONFLICT(source) DO UPDATE "
                               "SET last_ok=excluded.last_ok, error=NULL", (source, now))
                print(f"ok     {source}", file=sys.stderr)
            except Exception as e:  # granica źródła: błąd zapisujemy i pokazujemy użytkownikowi
                errors[source] = f"{type(e).__name__}: {e}"
                with db:
                    db.execute("INSERT INTO runs VALUES(?,NULL,?) ON CONFLICT(source) DO UPDATE "
                               "SET error=excluded.error", (source, errors[source]))
                print(f"BŁĄD   {source}: {errors[source]}", file=sys.stderr)
    return errors


# --- Wyszukiwanie ----------------------------------------------------------

STOP = set("a aby albo ale by byc co czy dla do gdy i ich ile jak jaka jaki jakie jest kiedy kto ktora ktore ktory "
           "ma moze musi na nie o od oraz po pod przez przy sa sie ta tak te tego to tym w we z za ze "
           "the of to and in for is are what which".split())


def fold(text):
    text = unicodedata.normalize("NFKD", text.casefold().replace("ł", "l"))
    return "".join(c for c in text if not unicodedata.combining(c))


def stems(query):
    # ponytail: obcięcie końcówki zamiast polskiego stemmera; Morfologik lub embeddingi, gdy testy pokażą braki
    words = [w for w in re.findall(r"\w+", fold(query)) if w not in STOP]
    return list(dict.fromkeys(w if len(w) < 5 else w[: max(4, len(w) - (3 if len(w) > 7 else 2))] for w in words))


_model = None


def embed(texts):
    """Lokalny model wielojęzyczny (MIT, ok. 0,5 GB pobierane raz): polskie pytanie znajdzie też angielski tekst."""
    global _model
    if _model is None:
        from fastembed import TextEmbedding
        from fastembed.common.model_description import ModelSource, PoolingType

        name = "intfloat/multilingual-e5-small"
        TextEmbedding.add_custom_model(model=name, pooling=PoolingType.MEAN, normalization=True, dim=384,
                                       sources=ModelSource(hf=name), model_file="onnx/model.onnx")
        cache = os.environ.get("FASTEMBED_CACHE_PATH") or str(Path.home() / ".cache" / "fastembed")
        _model = TextEmbedding(name, cache_dir=cache)
    return [np.asarray(v, dtype=np.float32) for v in _model.embed(texts, batch_size=32)]


def search(db, query, status=None, limit=8, others=4):
    """Łączy ranking po słowach i po znaczeniu (reciprocal rank fusion).

    Najpierw do `limit` przepisów, potem do `others` innych źródeł, żeby wytyczne i komunikaty nie wypchnęły prawa.
    """
    terms = stems(query)
    if not terms:
        return []
    # ponytail: wszystkie wektory w pamięci przy każdym pytaniu; sqlite-vec powyżej ok. 100 tys. fragmentów
    rows = {r["id"]: r for r in db.execute(
        "SELECT c.id, c.unit, c.vec, u.ref, u.doc, d.name, d.status FROM chunks c JOIN units u ON u.id=c.unit JOIN docs d ON d.id=u.doc "
        "WHERE ? IS NULL OR d.status LIKE ? || '%'", (status, status))}
    match = " OR ".join(f'"{t}"*' for t in terms)
    by_words = [r[0] for r in db.execute(
        "SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY bm25(fts, 2.0, 1.0)", (match,)) if r[0] in rows][:200]
    ids = [i for i, r in rows.items() if r["vec"]]
    by_meaning = []
    if ids:
        try:
            q = embed(["query: " + query])[0]
        except Exception as e:  # np. model niepobrany i brak sieci: zostaje wyszukiwanie po słowach
            print(f"Wyszukiwanie po znaczeniu niedostępne: {e}", file=sys.stderr)
        else:
            similarity = np.frombuffer(b"".join(rows[i]["vec"] for i in ids), dtype=np.float32).reshape(len(ids), -1) @ q
            by_meaning = [ids[i] for i in np.argsort(-similarity)[:200]]
    scores = {}
    for ranking in (by_words, by_meaning):
        for rank, id in enumerate(ranking):
            scores[id] = scores.get(id, 0) + 1 / (60 + rank)
    best = {}
    for id, score in scores.items():
        r = rows[id]
        # przepisy aktów bazowych przed motywami i dokumentami, które tylko o nich mówią
        score *= (0.75 if r["ref"].startswith("motyw") else 1) * (1 if r["name"] else 0.75)
        if score > best.get(r["unit"], (0, 0))[0]:
            best[r["unit"]] = (score, id)
    law, other, per_doc = [], [], {}
    for _, id in sorted(best.values(), reverse=True):
        r = rows[id]
        if r["status"].startswith("prawo"):
            law.append(id)
        elif per_doc.get(r["doc"], 0) < 2:  # najwyżej dwa fragmenty z jednego dokumentu
            per_doc[r["doc"]] = per_doc.get(r["doc"], 0) + 1
            other.append(id)
    # gdy filtr wyklucza prawo, inne źródła dostają cały limit
    top = law[:limit] + other[:others if law else limit]
    return [dict(db.execute(
        "SELECT u.*, c.text AS passage, d.name, d.title AS doc_title, d.status, d.url, d.date, d.state FROM chunks c "
        "JOIN units u ON u.id=c.unit JOIN docs d ON d.id=u.doc WHERE c.id=?", (id,)).fetchone()) for id in top]


def warnings(db, max_age_days=3):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    out = []
    for r in db.execute("SELECT * FROM runs"):
        if r["error"] or (r["last_ok"] or "") < cutoff:
            out.append(f"{r['source']}: ostatnia udana aktualizacja {r['last_ok'] or 'nigdy'}"
                       + (f", błąd: {r['error']}" if r["error"] else ""))
    return out


if __name__ == "__main__":
    sys.exit(1 if sync(sys.argv[1:]) else 0)
