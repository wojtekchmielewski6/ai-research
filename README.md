# ai-research

## `sec_financials.py` — dane finansowe z SEC EDGAR

Skrypt pobiera z oficjalnego API SEC (XBRL *company facts*,
`https://data.sec.gov/api/xbrl/companyfacts/`) dane o przepływach operacyjnych,
nakładach inwestycyjnych, aktywach i zadłużeniu wskazanych spółek.
Wymaga tylko biblioteki standardowej Pythona (>= 3.9).

### Uruchomienie

SEC wymaga nagłówka `User-Agent` z nazwą i adresem kontaktowym
([zasady dostępu](https://www.sec.gov/os/accessing-edgar-data)); zapytania bez
niego są odrzucane (HTTP 403).

```bash
export SEC_USER_AGENT="Nazwa instytucji imie.nazwisko@example.edu"
python3 sec_financials.py MSFT NVDA 0001652044 --out data/sec_facts.csv
python3 sec_financials.py --companies-file companies.example.txt --raw-dir data/raw
```

Spółki podaje się jako tickery lub numery CIK. Przydatne opcje:

| Opcja | Działanie |
|---|---|
| `--forms 10-K,10-Q,20-F` | tylko wskazane formularze (domyślnie wszystkie) |
| `--dedupe all\|first\|latest` | `all`: każde wystąpienie faktu w każdym zgłoszeniu (domyślnie); `first`: pierwsza publikacja (dane *point-in-time*); `latest`: ostatnia publikacja |
| `--variables ...` | podzbiór zmiennych |
| `--raw-dir DIR` | zapis surowych odpowiedzi JSON z SEC wraz z sumą SHA-256 |

### Wynik

`data/sec_facts.csv` — format długi, jeden wiersz = jedna wartość zaraportowana
w jednym zgłoszeniu:

| Kolumna | Znaczenie |
|---|---|
| `cik`, `ticker`, `entity_name` | identyfikacja spółki |
| `variable` | zmienna badawcza (`operating_cash_flow`, `capital_expenditures`, `total_assets`, `debt`, `total_liabilities`) |
| `taxonomy`, `concept`, `concept_label` | znacznik XBRL (`us-gaap` lub `ifrs-full`) |
| `value`, `unit` | wartość bez przekształceń i jej jednostka (np. `USD`, `TWD`) |
| `period_type`, `period_start`, `period_end`, `duration_days` | okres sprawozdawczy (`instant` dla pozycji bilansowych, `duration` dla przepływów) |
| `filed` | data publikacji zgłoszenia w EDGAR |
| `form`, `accession`, `source_filing_url`, `source_api_url` | źródło: formularz, numer accession, adres zgłoszenia i adres API |
| `filing_fy`, `filing_fp` | rok i okres obrotowy **zgłoszenia** (nie faktu — dane porównawcze dziedziczą je po zgłoszeniu, w którym się pojawiły) |
| `frame` | identyfikator okresu kalendarzowego nadany przez SEC (jeśli jest) |
| `retrieved_at_utc` | moment pobrania |

`data/sec_facts_missing.csv` — raport braków: nierozpoznane tickery, spółki bez
danych XBRL w SEC, nieudane pobrania oraz każdy znacznik, którego spółka nie
raportuje. **Braki nie są uzupełniane**: skrypt nie imputuje, nie interpoluje,
nie sumuje znaczników i nie wylicza wartości pochodnych.

### Uwagi metodologiczne

- Lista znaczników przypisanych do zmiennych znajduje się w słowniku `CONCEPTS`.
  Znaczniki nie są zamiennikami: np. `debt` obejmuje kilkanaście pozycji
  (dług długo- i krótkoterminowy, papiery komercyjne, z leasingiem i bez),
  które się częściowo pokrywają. Wybór i ewentualne sumowanie należy do badacza.
- Spółki zmieniają znaczniki w czasie (np. NVIDIA: nakłady inwestycyjne jako
  `PaymentsToAcquirePropertyPlantAndEquipment`, później `PaymentsToAcquireProductiveAssets`).
- Przepływy pieniężne w raportach kwartalnych są zwykle narastające od początku
  roku obrotowego — o długości okresu informuje `duration_days`.
- API obejmuje tylko fakty ze standardowych taksonomii bez wymiarów (segmentów);
  pozycje oznaczone znacznikami własnymi spółki nie są w nim dostępne.
  Dane XBRL istnieją w zasadzie od 2009 r.
- Emitenci zagraniczni (20-F) często podają wartości w dwóch walutach —
  obie są zachowane jako osobne wiersze z własną jednostką.

## `build_ai_universe.py` — lista spółek „związanych z AI”

Nie istnieje oficjalny rejestr spółek AI. Próba jest tu zdefiniowana kryterium
zewnętrznym: **spółki obecne w portfelach tematycznych funduszy ETF poświęconych
AI**, odczytanych z ich najnowszych publicznych raportów N-PORT w SEC EDGAR.

```bash
export SEC_USER_AGENT="Nazwa instytucji imie.nazwisko@example.edu"
python3 build_ai_universe.py --funds-file ai_etfs.txt --out-dir data --raw-dir data/raw_nport
python3 sec_financials.py --companies-file data/ai_universe_ciks.txt --out data/sec_facts.csv
```

| Plik | Zawartość |
|---|---|
| `data/ai_etf_funds.csv` | każdy fundusz z listy: status, nazwa serii z N-PORT, data portfela, data publikacji, numer accession, adres źródłowy |
| `data/ai_etf_holdings.csv` | każda bezpośrednia pozycja w akcjach zwykłych (nazwa, LEI, CUSIP, ISIN, kraj, wartość, udział w aktywach netto) |
| `data/ai_universe.csv` | spółki z przypisanym CIK: liczba funduszy, w których występują, udziały, metoda dopasowania |
| `data/ai_universe_unmatched.csv` | pozycje bez CIK (głównie emitenci zagraniczni nieraportujący w SEC, nazwy niejednoznaczne) |
| `data/ai_universe_ciks.txt` | lista CIK dla `sec_financials.py` (próg: `--min-funds N`) |

Ograniczenia, o których warto napisać w opisie próby:

- `ai_etfs.txt` to lista kandydatów sporządzona ręcznie, **nie** wyczerpujący
  rejestr. Skrypt sprawdza każdy ticker w SEC i odrzuca fundusz, którego nazwa
  serii w raporcie N-PORT nie zawiera „AI” / „Artificial Intelligence”.
- Przypisanie emitenta do CIK opiera się na dokładnej, znormalizowanej nazwie
  (ewentualnie potwierdzonej tickerem). Niczego nie zgaduje — przed analizą
  należy przejrzeć `ai_universe_unmatched.csv` i kolumnę `match_methods`.
- Skład pochodzi z jednego, najnowszego raportu każdego funduszu: próba jest
  dobrana ex post (możliwe obciążenie przeżywalnością i *look-ahead*).
- Raporty N-PORT są upubliczniane kwartalnie, z opóźnieniem ok. 60 dni.
