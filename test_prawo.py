"""Testy: `uv run test_prawo.py`. Część offline działa zawsze, test trafności wymaga pobranej bazy."""
import json
import tempfile
from pathlib import Path

import podlacz
import prawo
import server

EU = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
<div id="rct_1"><p>(1)</p><p>Motyw.</p></div>
<div id="art_6"><p>Artykuł 6</p><div id="art_6.tit_1"><p>Tytuł</p></div>
<table><tr><td><p>a)</p></td><td><p>▼M1 pierwszy <span>punkt</span>;</p></td></tr></table></div>
</body></html>"""

PL = """Art. 1. Ustawa określa kary pienięż-
ne.
Dziennik Ustaw – 2 – Poz. 1003
Art. 2. W ustawie zmienianej:
Art. 77. Cytowany przepis innej ustawy.
Art. 2a. Dodany.
Art. 3. Koniec."""


def test_parsers():
    assert prawo.parse_eu(EU) == [("motyw 1", "", "(1) Motyw."), ("art. 6", "Tytuł", "a) pierwszy punkt;")]
    units = prawo.parse_pl(PL)
    assert [u[0] for u in units] == ["art. 1", "art. 2", "art. 2a", "art. 3"]
    assert units[0][2] == "Ustawa określa kary pieniężne."
    assert "Cytowany" in units[1][2]
    assert prawo.celex_status("32024R1689") == "prawo UE"
    assert prawo.celex_status("52026PC0502") == "projekt UE"
    assert prawo.celex_status("32026Y03795") == "dokument UE"


def test_full_texts():
    """Treść spoza artykułów nie ginie, a dokument tylko cytujący akt jest przeszukiwany we fragmentach na temat."""
    table = "<p>" + "Tabela poza artykułami. " * 80 + "</p>"
    doc = EU.replace("pierwszy", "pierwszy " + "treść " * 600).replace("</body>", table + "</body>").encode()
    units = prawo.eu_units([doc])
    assert [u[0] for u in units] == ["motyw 1", "art. 6", "część 1"] and "Tabela" in units[2][2]
    assert "Tabela" in prawo.eu_units([EU.encode(), doc])[-1][2]  # kilka plików: całość w częściach
    resolution = "§ 1. Ustanawia się politykę.\n§ 2. Wchodzi w życie.\nZałącznik\n" + "Treść polityki.\n" * 500
    assert [u[0] for u in prawo.parse_pl(resolution)][:3] == ["§ 1", "§ 2", "część 1"]
    assert list(prawo.fetch_all(lambda x: 1 / x, [0, 1])) == [(1, 1.0)]
    with tempfile.TemporaryDirectory() as tmp, prawo.closing(prawo.connect(Path(tmp) / "t.db")) as db:
        parts = [("część 1", "", "Wstęp."), ("część 2", "", "Rybołówstwo."), ("część 3", "", "Wpływ AI na połowy.")]
        for id, title, found in (("A", "Ocena skutków: rybołówstwo", ["część 1", "część 3"]),
                                 ("B", "Sztuczna inteligencja", ["część 1", "część 2", "część 3"])):
            prawo.save_doc(db, False, id, "EUR-Lex", "dokument UE", title, "u", "2020-01-01")
            prawo.save_units(db, id, "v", parts)
            assert db.execute("SELECT count(*) FROM units WHERE doc=?", (id,)).fetchone()[0] == 3
            refs = db.execute("SELECT u.ref FROM chunks c JOIN units u ON u.id=c.unit WHERE u.doc=? ORDER BY c.id", (id,))
            assert [r[0] for r in refs] == found
        # stary dokument znaleziony dzisiaj nie jest nowością z dzisiaj
        assert {r[0] for r in db.execute("SELECT day FROM events")} == {"2020-01-01"}
    assert server.collapse([("art. 1", "T"), ("część 1", ""), ("część 2", "")]) == ["art. 1 T", "część 1–2"]


def test_topic():
    for t in ("Guidelines on AI systems", "Rozporządzenie o sztucznej inteligencji", "L’IA et le RGPD"):
        assert prawo.TOPIC.search(t), t
    for t in ("Commission said it will maintain", "Kontrola dostępu do danych rejestru", "via ferrata"):
        assert not prawo.TOPIC.search(t), t


def test_refs():
    for given, expected in {"6": "art. 6", "Artykuł 4A": "art. 4a", "zał. iii": "załącznik III",
                            "III": "załącznik III", "motyw 12": "motyw 12", "art. 113": "art. 113"}.items():
        assert server.normalize_ref(given) == expected, given


def test_changes():
    """Zmiana przepisu daje zdarzenie i zostawia archiwum; ucięty tekst nie nadpisuje bazy."""
    with tempfile.TemporaryDirectory() as tmp, prawo.closing(prawo.connect(Path(tmp) / "t.db")) as db:
        doc = lambda baseline, state: prawo.save_doc(db, baseline, "X", "s", "prawo UE", "T", "u", "2020-01-01", state)
        doc(True, "v1")
        v1 = [(f"art. {i}", "", f"treść {i}") for i in range(1, 11)]
        prawo.save_units(db, "X", "v1", v1)
        prawo.save_units(db, "X", "v1b", v1)  # bez zmian: nowa wersja, ale bez zdarzenia
        assert {r[0] for r in db.execute("SELECT version FROM units")} == {"v1b"}
        doc(False, "v2")
        prawo.save_units(db, "X", "v2", v1[:9] + [("art. 10", "", "nowelizacja")])
        events = [tuple(r) for r in db.execute("SELECT day, what FROM events")]
        assert events == [("2020-01-01", "nowy dokument"), (prawo.today(), "zmiana: v1 → v2"),
                          (prawo.today(), "zmiana treści: art. 10")]
        assert db.execute("SELECT count(*) FROM units WHERE current=0").fetchone()[0] == 10
        assert [r["ref"] for r in prawo.search(db, "nowelizacja")] == ["art. 10"]
        try:
            prawo.save_units(db, "X", "v3", v1[:3])
            raise SystemExit("ucięty tekst nadpisał bazę")
        except ValueError:
            pass


def test_connect():
    """Dopisanie serwera zachowuje resztę konfiguracji i nie rusza błędnego pliku."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "nowy" / "c.json"
        assert podlacz.add_server(path, {"command": "uv"}) is None  # nowy plik: nie ma czego kopiować
        old = {"mcpServers": {"inny": {"command": "x"}}, "motyw": "ciemny"}
        path.write_text(json.dumps(old), encoding="utf-8")
        backup = podlacz.add_server(path, {"command": "uv"})
        assert json.loads(backup.read_text(encoding="utf-8")) == old
        new = json.loads(path.read_text(encoding="utf-8"))
        assert new["mcpServers"].pop("prawo-radar") == {"command": "uv"} and new == old
        path.write_text("{błąd", encoding="utf-8")
        try:
            podlacz.add_server(path, {"command": "uv"})
            raise SystemExit("nadpisano błędny plik")
        except json.JSONDecodeError:
            assert path.read_text(encoding="utf-8") == "{błąd"


def test_refresh():
    """Serwer odświeża bazę pustą lub starą, a świeżej nie rusza."""
    db_path, sync, calls = prawo.DB, prawo.sync, []
    with tempfile.TemporaryDirectory() as tmp:
        prawo.DB, prawo.sync = Path(tmp) / "t.db", lambda: calls.append(1)
        try:
            for last_ok, expected in ((None, 1), ("2020-01-01T00:00:00+00:00", 2), ("2999-01-01T00:00:00+00:00", 2)):
                with prawo.closing(prawo.connect()) as db, db:
                    if last_ok:
                        db.execute("INSERT OR REPLACE INTO runs VALUES('x', ?, NULL)", (last_ok,))
                server.refresh_if_stale()
                assert len(calls) == expected, last_ok
        finally:
            prawo.DB, prawo.sync = db_path, sync


AI, DATA, PL_AI = "32024R1689", "32023R2854", "DU/2026/1003"
QUESTIONS = [
    (AI, "jakie systemy AI są systemami wysokiego ryzyka", "art. 6|załącznik III"),
    (AI, "zakazane praktyki w zakresie AI", "art. 5"),
    (AI, "definicja systemu AI", "art. 3|motyw 12"),
    (AI, "kompetencje w zakresie AI personelu", "art. 4"),
    (AI, "obowiązki podmiotów stosujących systemy AI wysokiego ryzyka", "art. 26"),
    (AI, "ocena skutków dla praw podstawowych", "art. 27"),
    (AI, "oznaczanie deepfake treści wygenerowanych przez AI", "art. 50"),
    (AI, "obowiązki dostawców modeli AI ogólnego przeznaczenia", "art. 53"),
    (AI, "kary pieniężne za naruszenie zakazanych praktyk", "art. 99"),
    (AI, "piaskownice regulacyjne", "art. 57|art. 58|art. 59"),
    (AI, "nadzór ze strony człowieka", "art. 14"),
    (AI, "system zarządzania ryzykiem", "art. 9"),
    (AI, "od kiedy stosuje się przepisy o systemach wysokiego ryzyka", "art. 113"),
    (AI, "zgłaszanie poważnych incydentów", "art. 73"),
    (AI, "rejestracja w bazie danych UE systemów wysokiego ryzyka", "art. 49|art. 71"),
    (AI, "czy pracodawca musi informować pracowników o użyciu AI", "art. 26"),
    (AI, "scoring społeczny", "art. 5|motyw 31"),
    (DATA, "dostęp użytkownika do danych z produktu skomunikowanego", "art. 4|art. 3"),
    (DATA, "zmiana dostawcy usług przetwarzania danych opłaty", "art. 29|art. 25"),
    (DATA, "udostępnianie danych organom sektora publicznego wyjątkowa potrzeba", "art. 14|art. 15"),
    (DATA, "nieuczciwe postanowienia umowne dotyczące dostępu do danych", "art. 13"),
    (DATA, "tajemnica przedsiębiorstwa udostępnianie danych osobie trzeciej", "art. 5|art. 4"),
    (DATA, "inteligentne umowy wymogi", "art. 36"),
    (DATA, "rekompensata za udostępnienie danych", "art. 9"),
    (PL_AI, "zadania Komisji Rozwoju i Bezpieczeństwa Sztucznej Inteligencji", "art. 6"),
    (PL_AI, "układ w sprawie złagodzenia sankcji", "art. 70"),
    (PL_AI, "Komisja współpracuje z Komisją Nadzoru Finansowego", "art. 20"),
]


def test_search_quality():
    if not prawo.DB.exists():
        print("pominięto test trafności: najpierw `uv run prawo.py`")
        return
    top3 = missed = 0
    with prawo.closing(prawo.connect()) as db:
        for doc, question, refs in QUESTIONS:
            found = [(r["doc"], r["ref"]) for r in prawo.search(db, question)]
            rank = next((i for i, (d, ref) in enumerate(found, 1) if d == doc and ref in refs.split("|")), None)
            top3 += bool(rank and rank <= 3)
            missed += rank is None
            if not rank or rank > 3:
                print(f"  miejsce {rank or '>8'}: {question} (oczekiwane {refs}, jest {[r for _, r in found[:3]]})")
    n = len(QUESTIONS)
    print(f"trafność: {top3}/{n} w pierwszej trójce, {n - missed}/{n} w pierwszej ósemce")
    assert n - missed >= 0.8 * n


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print("ok", name)
