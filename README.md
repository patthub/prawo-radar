# prawo-radar

Darmowa, otwarta baza prawa nowych technologii dla modeli AI: **AI Act, Data Act, polska ustawa o systemach sztucznej
inteligencji** oraz projekty, wytyczne, orzeczenia i komunikaty na ich temat. Codziennie sprawdza oficjalne źródła
i zapamiętuje, co się zmieniło.

Działa na Twoim komputerze jako serwer [MCP](https://modelcontextprotocol.io). Nie wymaga kluczy API, a model
odpowiada na podstawie tekstu przepisu i podaje link do źródła.

Przykładowe pytania:

- Co nowego w AI Act w ostatnim miesiącu?
- Od kiedy stosuje się przepisy o systemach wysokiego ryzyka?
- Czy program do rekrutacji jest systemem wysokiego ryzyka?
- Na jakim etapie jest polska ustawa wdrażająca Data Act?

## Instalacja przez asystenta AI

Jeśli używasz Claude Code, Codexa, Gemini CLI lub innego agenta z dostępem do terminala, wklej mu:

> Zainstaluj i podłącz prawo-radar według instrukcji: https://raw.githubusercontent.com/patthub/prawo-radar/main/AGENTS.md

Zwykły czat bez dostępu do terminala nie zrobi tego sam, ale poprowadzi Cię krok po kroku.

## Instalacja ręczna

Potrzebujesz [uv](https://docs.astral.sh/uv/getting-started/installation/) (sam pobierze Pythona) i ok. 1,5 GB miejsca.

```bash
git clone https://github.com/patthub/prawo-radar.git
cd prawo-radar
uv run prawo.py
```

Ostatnie polecenie buduje bazę i pobiera model językowy (ok. 0,5 GB). Za pierwszym razem trwa to ok. 40 minut, głównie
przez indeksowanie ok. 50 tys. fragmentów. Możesz je przerwać i wznowić tym samym poleceniem. Najważniejsze akty są
indeksowane najpierw, więc pytać można wcześniej. Kolejne aktualizacje trwają ok. 2 minut.

## Podłączenie do modeli

W przykładach zamień:

- `/ścieżka/do/prawo-radar` na pełną ścieżkę folderu (wypisze ją `pwd`),
- `/ścieżka/do/uv` na wynik `which uv` (Windows: `where uv`). Aplikacje okienkowe często nie widzą samego `uv`.

### Claude Code

W folderze projektu:

```bash
claude mcp add --scope user prawo-radar -- uv run --directory "$PWD" server.py
```

### Claude Desktop

Zamknij aplikację i uruchom w folderze projektu `uv run podlacz.py claude-desktop`. Skrypt zachowa inne ustawienia
i zrobi kopię pliku. Możesz też zrobić to ręcznie: Settings → Developer → Edit Config otwiera plik `claude_desktop_config.json`. Dodaj:

```json
{
  "mcpServers": {
    "prawo-radar": {
      "command": "/ścieżka/do/uv",
      "args": ["run", "--directory", "/ścieżka/do/prawo-radar", "server.py"]
    }
  }
}
```

Zamknij aplikację całkowicie i uruchom ją ponownie. Na Windows w ścieżkach używaj `\\` zamiast `\`.

### OpenAI Codex

```bash
codex mcp add prawo-radar -- uv run --directory "$PWD" server.py
```

Z tej samej konfiguracji (`~/.codex/config.toml`) korzysta też aplikacja ChatGPT na komputer.

### ChatGPT w przeglądarce

Nie łączy się z serwerami lokalnymi bezpośrednio. Potrzebny jest
[Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) od OpenAI, konto na ich platformie
i uprawnienia administratora przestrzeni roboczej. Prościej użyć aplikacji na komputer.

### Gemini CLI

```bash
gemini mcp add -s user prawo-radar uv run --directory "$PWD" server.py
```

Jeśli polecenie źle odczyta argumenty, dodaj blok `mcpServers` z sekcji Claude Desktop do `~/.gemini/settings.json`.

### VS Code i GitHub Copilot

Paleta poleceń → **MCP: Add Server** → **Command (stdio)** i wklej:

```
/ścieżka/do/uv run --directory /ścieżka/do/prawo-radar server.py
```

### Modele lokalne (LM Studio)

Zakładka **Program** → **Install** → **Edit mcp.json**. Dodaj sam wpis `"prawo-radar": {…}` z sekcji Claude Desktop,
bez zewnętrznego `mcpServers`. Wybierz model, który obsługuje narzędzia.

### Inne programy

Każdy klient MCP obsługujący serwery lokalne (stdio), np. Cursor, potrzebuje tych samych danych: polecenia `uv`
i argumentów `run --directory /ścieżka/do/prawo-radar server.py`.

### Sprawdzenie

Zapytaj: „Użyj prawo-radar i pokaż art. 4 AI Act”. Odpowiedź powinna zawierać tekst przepisu i link do EUR-Lex.

## Narzędzia

| Narzędzie | Co robi |
|---|---|
| `szukaj` | Szuka po słowach i po znaczeniu, najpierw przepisy, potem inne źródła |
| `pobierz_artykul` | Zwraca pełny tekst artykułu, motywu lub załącznika |
| `co_nowego` | Pokazuje nowe dokumenty i zmiany z wybranej liczby dni |

## Aktualizacja

`./codziennie.sh` włącza na macOS codzienną aktualizację o 7:00, a `./codziennie.sh stop` ją wyłącza.
Na Linuksie dodaj `uv run --directory /ścieżka/do/prawo-radar prawo.py` do crona.
Serwer dodatkowo odświeża bazę w tle przy starcie, jeśli minęło 20 godzin. O awarii źródła ostrzega każda odpowiedź
narzędzi. Wybrane źródła odświeżysz przez np. `uv run prawo.py Sejm UODO`.

## Źródła

- **Cellar (Urząd Publikacji UE):** teksty skonsolidowane oraz pełne teksty dokumentów, które cytują AI Act lub Data Act albo mają w tytule sztuczną inteligencję lub Data Act
- **API Sejmu:** ustawy, akty wykonawcze, uchwały, procesy legislacyjne, druki z uzasadnieniami
- **Wykaz prac legislacyjnych rządu (CSV z gov.pl):** projekty przed skierowaniem do Sejmu
- **Komisja Europejska:** strony z wytycznymi, FAQ i RSS; **CNIL:** RSS
- **EROD i EIOD:** wytyczne, opinie i raporty z działu o sztucznej inteligencji, RSS
- **UODO:** aktualności i decyzje Prezesa; **Ministerstwo Cyfryzacji:** aktualności (oba od 2024 r.)
- **SAOS:** orzeczenia sądów powszechnych i KIO

Kolejne akty i kanały dopisuje się na początku `prawo.py`.

## Wytyczne w PDF

`robots.txt` Komisji zabrania automatom pobierania plików PDF, więc baza ma tylko treść tych stron. Pełny tekst dodasz sam:
pobierz polską wersję ze strony, zapisz w folderze `wytyczne` pod czytelną nazwą i uruchom `uv run prawo.py Pliki`.
Najważniejsze:

- [zakazane praktyki](https://digital-strategy.ec.europa.eu/en/library/commission-publishes-guidelines-prohibited-artificial-intelligence-ai-practices-defined-ai-act)
- [definicja systemu AI](https://digital-strategy.ec.europa.eu/en/library/commission-publishes-guidelines-ai-system-definition-facilitate-first-ai-acts-rules-application)
- [modele ogólnego przeznaczenia](https://digital-strategy.ec.europa.eu/en/library/guidelines-scope-obligations-providers-general-purpose-ai-models-under-ai-act)

Wytyczne do art. 50 AI Act i o danych z pojazdów pobierają się same z Cellar.

## Ograniczenia

- Brakuje orzeczeń NSA i WSA: ich serwis zabrania automatom wyszukiwania. SAOS ma orzeczenia SN tylko do 2016 r.
- RCL blokuje automaty. Zastępuje go wykaz prac rządu, ale bez tekstów projektów i uwag z konsultacji.
- Dokumenty UE, które tylko cytują AI Act lub Data Act (np. oceny skutków innych ustaw), mają w bazie pełny tekst, ale
  `szukaj` przegląda wyłącznie ich fragmenty na temat. Całość czyta `pobierz_artykul`.
- Opinie do druków sejmowych to zwykle skany bez warstwy tekstowej, więc ich nie ma. Druki i uzasadnienia są.
- Temat rozpoznają słowa kluczowe, więc wśród nowości trafiają się wpisy poboczne.
- Polskie ustawy pochodzą z PDF, więc przypisy z dołu strony mogą wpaść w treść artykułu.
- To narzędzie do wyszukiwania źródeł, nie porada prawna.

## Rozwój

`uv run test_prawo.py` sprawdza parsery, wykrywanie zmian i trafność na 27 pytaniach kontrolnych.

Kod: licencja [MIT](LICENSE). Teksty prawne i dokumenty pochodzą z serwisów wymienionych wyżej. Repozytorium ich nie
zawiera, każdy pobiera je bezpośrednio ze źródeł.
