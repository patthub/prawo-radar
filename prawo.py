"""Baza prawa nowych technologii: pobieranie, parsowanie, wyszukiwanie.

Uruchom `uv run prawo.py`, żeby zaktualizować bazę, albo `uv run prawo.py Sejm EROD` dla wybranych źródeł.
"""
import csv
import html
import io
import json
import os
import re
import sqlite3
import ssl
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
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
    with urllib.request.urlopen(req, timeout=timeout, context=TLS) as r:
        return r.read()


def get_json(url):
    return json.loads(get(url))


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
            return [(f"{name} {m[1]}{m[2]}", "", text[m.end():e].strip()) for m, e in zip(found, ends)]
    return chunks(text)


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

    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)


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
        # przy pierwszym pobraniu źródła "nowość" ma datę dokumentu, nie dzisiejszą
        db.execute("INSERT INTO events VALUES(?,?,?)", (day if baseline else today(), id, "nowy dokument"))
    elif old["state"] != state:
        db.execute("INSERT INTO events VALUES(?,?,?)", (today(), id, f"zmiana: {old['state'] or '—'} → {state or '—'}"))


def save_units(db, doc, version, units):
    """Zapisuje treść; poprzednia wersja zostaje w bazie jako archiwalna."""
    old = {r["ref"]: r["text"] for r in db.execute("SELECT ref, text FROM units WHERE doc=? AND current=1", (doc,))}
    new = {ref: text for ref, _, text in units}
    if old == new:
        return
    if list(old) == ["opis"]:
        old = {}  # opis zastępujemy pełnym tekstem, to nie jest zmiana treści
    if len(new) < 0.8 * len(old) or not new:
        raise ValueError(f"{doc}: sparsowano {len(new)} jednostek zamiast {len(old)}, zostawiam starą wersję")
    stale = "SELECT c.id FROM chunks c JOIN units u ON u.id=c.unit WHERE u.doc=?"
    db.execute(f"DELETE FROM fts WHERE rowid IN ({stale})", (doc,))
    db.execute(f"DELETE FROM chunks WHERE id IN ({stale})", (doc,))
    db.execute("UPDATE units SET current=0 WHERE doc=?", (doc,))
    d = db.execute("SELECT name, title FROM docs WHERE id=?", (doc,)).fetchone()
    name = d["name"] or d["title"][:200]
    for ref, title, text in units:
        rowid = db.execute(
            "INSERT INTO units(doc, version, current, ref, title, text) VALUES(?,?,1,?,?,?)",
            (doc, version, ref, title, text),
        ).lastrowid
        # indeksujemy fragmenty, bo ranking bm25 zaniża długie artykuły (np. definicje)
        for _, _, part in chunks(text, 900):
            head = f"{name}, {ref} {title}".strip()
            chunk = db.execute("INSERT INTO chunks(unit, head, text) VALUES(?,?,?)", (rowid, head, part)).lastrowid
            db.execute("INSERT INTO fts(rowid, head, body) VALUES(?,?,?)", (chunk, fold(f"{name} {title}"), fold(part)))
    if old:
        changed = [r for r in new if old.get(r) != new[r]] + [r + " (usunięty)" for r in old if r not in new]
        db.execute("INSERT INTO events VALUES(?,?,?)", (today(), doc, "zmiana treści: " + ", ".join(changed)))


def has_text(db, doc):
    return db.execute("SELECT 1 FROM units WHERE doc=? AND current=1 AND ref!='opis'", (doc,)).fetchone() is not None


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
    for celex, r in cited.items():
        if celex in EU_ACTS or celex.startswith("0"):  # 0… to konsolidacje innych aktów
            continue
        title = r.get("pl") or r.get("en") or f"(bez tytułu) {celex}"
        save_doc(db, baseline, celex, "EUR-Lex", celex_status(celex, title), title,
                 f"https://eur-lex.europa.eu/legal-content/PL/TXT/?uri=CELEX:{celex}", r["d"],
                 notes="Dotyczy lub cytuje: " + ", ".join(sorted(r["acts"])))
        if TOPIC.search(title) and not has_text(db, celex):
            for lang in ("pol", "eng"):
                try:
                    data = eu_text(celex, lang)
                    units = parse_eu(data) or chunks(el_text(ET.fromstring(data)))
                    save_units(db, celex, f"tekst pierwotny ({lang})", units)
                    break
                except (urllib.error.HTTPError, ET.ParseError, ValueError):
                    continue  # część dokumentów nie ma XHTML: zostaje tytuł i link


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
    if status == "prawo PL" and act.get("textPDF"):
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
        save_doc(db, baseline, f"druk {SEJM_TERM}/{p['number']}", "Sejm", "projekt PL", p["title"],
                 f"https://www.sejm.gov.pl/Sejm{SEJM_TERM}.nsf/PrzebiegProc.xsp?nr={p['number']}",
                 (full.get("processStartDate") or "")[:10], state, summary=p.get("description") or "")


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
        if db.execute("SELECT 1 FROM docs WHERE id=?", (url,)).fetchone():
            continue
        markup = get(url).decode()
        title = strip_tags(re.search(r"(?s)<h1[^>]*>(.*?)</h1>", markup)[1]).replace("\n", " ")
        day = re.search(r"meta-item\">\s*(?:Publication |Update )?(\d\d? [A-Z][a-z]+ \d{4})", markup)
        day = datetime.strptime(day[1], "%d %B %Y").date().isoformat() if day else today()
        body = re.search(r'(?s)<div class="ecl">(.*?)<h2>Downloads</h2>', markup) or re.search(r'(?s)<div class="ecl">(.*?)</main>', markup)
        save_doc(db, baseline, url, "Komisja Europejska", "wytyczne UE", title, url, day,
                 notes="Baza ma opis ze strony. Pełny tekst PDF pobierz ze strony i zapisz w folderze `wytyczne`.",
                 summary=re.sub(r"\s+", " ", strip_tags(body[1]))[:3000] if body else "")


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
    recent = (date.today() - timedelta(days=14)).isoformat()
    for url, title, day in items:
        title, day = strip_tags(title).replace("\n", " "), pl_date(day)
        if has_text(db, url) or not (TOPIC.search(title) or day >= recent):
            continue
        page = get(url).decode()
        body = strip_tags(page[page.index('class="article__text'):].split(">", 1)[1]).split("\nMetadane\n")[0]
        if on_topic(title, body):
            save_doc(db, baseline, url, "UODO", "komunikat", title, url, day)
            save_units(db, url, "komunikat", chunks(body))


def sync_ministry(db, baseline):
    root, found = "https://www.gov.pl", 0
    for n in range(1, 11 if baseline else 4):
        page = get(f"{root}/web/cyfryzacja/wiadomosci?page={n}&size=10").decode()
        for day, link, title, intro in re.findall(
                r'(?s)<span class="date">\s*([\d.]+)\s*</span>.*?<div class="title">\s*<a href="([^"]+)">(.*?)</a>'
                r'\s*</div>\s*<div class="intro">(.*?)</div>', page):
            found += 1
            title, url = strip_tags(title), root + link
            if has_text(db, url) or not on_topic(title, strip_tags(intro)) and not TOPIC.search(strip_tags(intro)):
                continue
            save_doc(db, baseline, url, "Ministerstwo Cyfryzacji", "komunikat", title, url, pl_date(day))
            article = re.search(r'(?s)<div class="editor-content">(.*?)</article>', get(url).decode())
            save_units(db, url, "komunikat", chunks(strip_tags(article[1] if article else intro)))
    if not found:
        raise ValueError("zmienił się układ listy wiadomości")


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
    rows = db.execute("SELECT id, head, text FROM chunks WHERE vec IS NULL ORDER BY length(text)").fetchall()
    for i in range(0, len(rows), 256):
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
