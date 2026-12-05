#!/usr/bin/env python3
"""Pobiera z SEC EDGAR (XBRL "company facts") dane o przepływach operacyjnych,
nakładach inwestycyjnych, aktywach i zadłużeniu wskazanych spółek.

Źródło: oficjalne API SEC
    https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json
    https://www.sec.gov/files/company_tickers.json   (mapowanie ticker -> CIK)

Zasady:
  * Każdy wiersz wyniku to jedna wartość dokładnie tak, jak została zaraportowana
    w konkretnym zgłoszeniu (filing). Zachowywane są: źródło (numer accession,
    formularz, adres zgłoszenia, adres API), okres sprawozdawczy (początek/koniec),
    jednostka oraz data publikacji (pole `filed`).
  * Skrypt NIE imputuje, nie interpoluje, nie sumuje znaczników i nie wylicza
    wartości pochodnych. Brak danych jest odnotowywany w osobnym raporcie braków,
    a nie uzupełniany.

Przykład:
    export SEC_USER_AGENT="Nazwa instytucji imie.nazwisko@example.edu"
    python3 sec_financials.py MSFT NVDA 0001652044 --out data/sec_facts.csv

Wymaga wyłącznie biblioteki standardowej Pythona (>= 3.9).
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
FILING_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accn_nodash}/{accn}-index.htm"

# Zmienna badawcza -> lista znaczników XBRL (taksonomia, koncept).
# Znaczniki NIE są ze sobą łączone ani traktowane jako zamienniki: każdy trafia
# do wyniku pod własną nazwą, a wybór właściwego dla danej spółki należy do badacza.
CONCEPTS: dict[str, list[tuple[str, str]]] = {
    "operating_cash_flow": [
        ("us-gaap", "NetCashProvidedByUsedInOperatingActivities"),
        ("us-gaap", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
        ("ifrs-full", "CashFlowsFromUsedInOperatingActivities"),
    ],
    "capital_expenditures": [
        ("us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment"),
        ("us-gaap", "PaymentsToAcquireProductiveAssets"),
        ("us-gaap", "PaymentsToAcquireOtherPropertyPlantAndEquipment"),
        ("ifrs-full", "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"),
    ],
    "total_assets": [
        ("us-gaap", "Assets"),
        ("ifrs-full", "Assets"),
    ],
    "debt": [
        ("us-gaap", "DebtAndCapitalLeaseObligations"),
        ("us-gaap", "DebtLongtermAndShorttermCombinedAmount"),
        ("us-gaap", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
        ("us-gaap", "LongTermDebt"),
        ("us-gaap", "LongTermDebtNoncurrent"),
        ("us-gaap", "LongTermDebtCurrent"),
        ("us-gaap", "LongTermDebtAndCapitalLeaseObligations"),
        ("us-gaap", "LongTermDebtAndCapitalLeaseObligationsCurrent"),
        ("us-gaap", "DebtCurrent"),
        ("us-gaap", "ShortTermBorrowings"),
        ("us-gaap", "CommercialPaper"),
        ("us-gaap", "ConvertibleNotesPayable"),
        ("us-gaap", "ConvertibleNotesPayableCurrent"),
        ("us-gaap", "ConvertibleDebtNoncurrent"),
        ("us-gaap", "SeniorNotes"),
        ("us-gaap", "NotesPayable"),
        ("us-gaap", "LongTermNotesPayable"),
        ("ifrs-full", "Borrowings"),
        ("ifrs-full", "LongtermBorrowings"),
        ("ifrs-full", "ShorttermBorrowings"),
        ("ifrs-full", "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings"),
        ("ifrs-full", "NoncurrentPortionOfNoncurrentBorrowings"),
    ],
    # Zobowiązania ogółem to pojęcie szersze niż dług odsetkowy; osobna zmienna.
    "total_liabilities": [
        ("us-gaap", "Liabilities"),
        ("ifrs-full", "Liabilities"),
    ],
}

FIELDS = [
    "cik", "ticker", "entity_name", "variable", "taxonomy", "concept", "concept_label",
    "value", "unit", "period_type", "period_start", "period_end", "duration_days",
    "filed", "form", "accession", "filing_fy", "filing_fp", "frame",
    "source_filing_url", "source_api_url", "retrieved_at_utc",
]
MISSING_FIELDS = ["cik", "ticker", "entity_name", "variable", "taxonomy", "concept", "status", "detail"]


class SecClient:
    """Minimalny klient HTTP zgodny z zasadami SEC (User-Agent, <= 10 zapytań/s)."""

    def __init__(self, user_agent: str, min_interval: float = 0.15, retries: int = 4):
        self.user_agent = user_agent
        self.min_interval = min_interval
        self.retries = retries
        self._last = 0.0

    def get(self, url: str) -> bytes:
        for attempt in range(self.retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            req = urllib.request.Request(
                url, headers={"User-Agent": self.user_agent, "Accept-Encoding": "gzip"}
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        body = gzip.decompress(body)
                    return body
            except urllib.error.HTTPError as exc:
                # 404 = brak danych po stronie SEC; nie ponawiamy.
                if exc.code not in (429, 500, 502, 503, 504) or attempt == self.retries:
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == self.retries:
                    raise
            time.sleep(2 ** attempt)
        raise RuntimeError("unreachable")


def load_ticker_map(client: SecClient) -> dict[str, tuple[int, str]]:
    data = json.loads(client.get(TICKERS_URL))
    return {row["ticker"].upper(): (int(row["cik_str"]), row["title"]) for row in data.values()}


def resolve_companies(idents: list[str], client: SecClient) -> tuple[list[dict], list[dict]]:
    """Zwraca (spółki, nierozpoznane). Identyfikator czysto liczbowy = CIK, inaczej ticker."""
    ticker_map: dict[str, tuple[int, str]] | None = None
    companies, unresolved, seen = [], [], set()
    for ident in idents:
        if ident.isdigit():
            cik, ticker = int(ident), ""
        else:
            if ticker_map is None:
                ticker_map = load_ticker_map(client)
            hit = ticker_map.get(ident.upper())
            if hit is None:
                unresolved.append({"ticker": ident, "status": "ticker_not_found",
                                   "detail": f"brak tickera w {TICKERS_URL}"})
                continue
            cik, ticker = hit[0], ident.upper()
        if cik in seen:
            continue
        seen.add(cik)
        companies.append({"cik": cik, "ticker": ticker})
    return companies, unresolved


def days_between(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1


def extract_rows(facts: dict, company: dict, variables: list[str], forms: set[str] | None,
                 api_url: str, retrieved_at: str) -> tuple[list[dict], list[dict]]:
    """Przekształca odpowiedź companyfacts w wiersze obserwacji i wiersze braków."""
    cik = company["cik"]
    name = facts.get("entityName", "")
    base = {"cik": f"{cik:010d}", "ticker": company["ticker"], "entity_name": name}
    rows, missing = [], []
    for variable in variables:
        for taxonomy, concept in CONCEPTS[variable]:
            node = facts.get("facts", {}).get(taxonomy, {}).get(concept)
            key = {**base, "variable": variable, "taxonomy": taxonomy, "concept": concept}
            if node is None:
                missing.append({**key, "status": "concept_not_reported",
                                "detail": "spółka nie użyła tego znacznika w danych XBRL"})
                continue
            n_before = len(rows)
            for unit, observations in node.get("units", {}).items():
                for obs in observations:
                    if forms is not None and obs.get("form") not in forms:
                        continue
                    start, end, accn = obs.get("start"), obs["end"], obs["accn"]
                    rows.append({
                        **key,
                        "concept_label": node.get("label") or "",
                        # Wartość przepisana bez zmian; brak pola pozostaje pusty.
                        "value": obs.get("val", ""),
                        "unit": unit,
                        "period_type": "duration" if start else "instant",
                        "period_start": start or "",
                        "period_end": end,
                        "duration_days": days_between(start, end) if start else "",
                        "filed": obs.get("filed", ""),
                        "form": obs.get("form", ""),
                        "accession": accn,
                        "filing_fy": obs.get("fy") or "",
                        "filing_fp": obs.get("fp") or "",
                        "frame": obs.get("frame", ""),
                        "source_filing_url": FILING_URL.format(
                            cik=cik, accn_nodash=accn.replace("-", ""), accn=accn),
                        "source_api_url": api_url,
                        "retrieved_at_utc": retrieved_at,
                    })
            if len(rows) == n_before:
                missing.append({**key, "status": "no_observations_after_filters",
                                "detail": "znacznik istnieje, ale żadna obserwacja nie spełnia filtrów"})
    return rows, missing


def dedupe(rows: list[dict], mode: str) -> list[dict]:
    """Ten sam fakt bywa powtarzany w kolejnych zgłoszeniach (dane porównawcze, korekty).
    'first' zostawia pierwszą publikację (point-in-time), 'latest' ostatnią."""
    if mode == "all":
        return rows
    best: dict[tuple, dict] = {}
    for row in rows:
        k = (row["cik"], row["taxonomy"], row["concept"], row["unit"],
             row["period_start"], row["period_end"])
        cur = best.get(k)
        rank = (row["filed"], row["accession"])
        if cur is None:
            best[k] = row
        elif mode == "first" and rank < (cur["filed"], cur["accession"]):
            best[k] = row
        elif mode == "latest" and rank > (cur["filed"], cur["accession"]):
            best[k] = row
    return list(best.values())


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("companies", nargs="*", help="tickery lub numery CIK")
    p.add_argument("--companies-file", type=Path,
                   help="plik z tickerami/CIK, po jednym w wierszu (# = komentarz)")
    p.add_argument("--out", type=Path, default=Path("data/sec_facts.csv"),
                   help="plik wynikowy CSV (domyślnie: %(default)s)")
    p.add_argument("--missing-out", type=Path,
                   help="raport braków (domyślnie: <out>_missing.csv)")
    p.add_argument("--variables", default=",".join(CONCEPTS),
                   help="zmienne oddzielone przecinkami (domyślnie wszystkie: %(default)s)")
    p.add_argument("--forms", default="",
                   help="ogranicz do formularzy, np. '10-K,10-Q,20-F' (domyślnie: wszystkie)")
    p.add_argument("--dedupe", choices=["all", "first", "latest"], default="all",
                   help="all = każde wystąpienie faktu w każdym zgłoszeniu (domyślnie); "
                        "first = pierwsza publikacja; latest = ostatnia publikacja")
    p.add_argument("--raw-dir", type=Path,
                   help="katalog na surowe odpowiedzi JSON z SEC (replikowalność)")
    p.add_argument("--user-agent", default=os.environ.get("SEC_USER_AGENT", ""),
                   help="nagłówek User-Agent wymagany przez SEC, np. "
                        "'Instytucja kontakt@example.edu' (lub zmienna SEC_USER_AGENT)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.user_agent.strip():
        sys.exit("Błąd: SEC wymaga nagłówka User-Agent z nazwą i adresem kontaktowym. "
                 "Podaj --user-agent lub ustaw SEC_USER_AGENT.")

    idents = list(args.companies)
    if args.companies_file:
        for line in args.companies_file.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                idents.append(line)
    if not idents:
        sys.exit("Błąd: nie wskazano żadnej spółki.")

    variables = [v.strip() for v in args.variables.split(",") if v.strip()]
    unknown = [v for v in variables if v not in CONCEPTS]
    if unknown:
        sys.exit(f"Błąd: nieznane zmienne: {unknown}. Dostępne: {list(CONCEPTS)}")
    forms = {f.strip() for f in args.forms.split(",") if f.strip()} or None

    client = SecClient(args.user_agent)
    try:
        companies, unresolved = resolve_companies(idents, client)
    except (urllib.error.URLError, TimeoutError) as exc:
        sys.exit(f"Błąd: nie udało się pobrać mapowania ticker -> CIK ({TICKERS_URL}): {exc}")
    all_rows: list[dict] = []
    all_missing: list[dict] = [{**dict.fromkeys(MISSING_FIELDS, ""), **u} for u in unresolved]

    for company in companies:
        api_url = FACTS_URL.format(cik=company["cik"])
        label = company["ticker"] or f"CIK {company['cik']}"
        try:
            raw = client.get(api_url)
        except (urllib.error.URLError, TimeoutError) as exc:
            code = getattr(exc, "code", None)
            status = "no_xbrl_facts_at_sec" if code == 404 else "download_failed"
            all_missing.append({**dict.fromkeys(MISSING_FIELDS, ""),
                                "cik": f"{company['cik']:010d}", "ticker": company["ticker"],
                                "status": status, "detail": f"{api_url}: {exc}"})
            print(f"[{label}] BRAK DANYCH: {exc}", file=sys.stderr)
            continue
        retrieved_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if args.raw_dir:
            args.raw_dir.mkdir(parents=True, exist_ok=True)
            raw_path = args.raw_dir / f"CIK{company['cik']:010d}.json"
            raw_path.write_bytes(raw)
            (args.raw_dir / f"CIK{company['cik']:010d}.sha256").write_text(
                f"{hashlib.sha256(raw).hexdigest()}  {raw_path.name}  {retrieved_at}\n")
        rows, missing = extract_rows(json.loads(raw), company, variables, forms,
                                     api_url, retrieved_at)
        rows = dedupe(rows, args.dedupe)
        all_rows.extend(rows)
        all_missing.extend(missing)
        got = sorted({r["variable"] for r in rows})
        lacking = [v for v in variables if v not in got]
        print(f"[{label}] {len(rows)} obserwacji; zmienne bez żadnych danych: {lacking or 'brak'}",
              file=sys.stderr)

    all_rows.sort(key=lambda r: (r["cik"], r["variable"], r["concept"], r["unit"],
                                 r["period_end"], r["period_start"], r["filed"], r["accession"]))
    missing_out = args.missing_out or args.out.with_name(args.out.stem + "_missing.csv")
    write_csv(args.out, FIELDS, all_rows)
    write_csv(missing_out, MISSING_FIELDS, all_missing)
    print(f"Zapisano {len(all_rows)} obserwacji -> {args.out}\n"
          f"Zapisano {len(all_missing)} pozycji raportu braków -> {missing_out}", file=sys.stderr)
    # Kod 1, jeśli którejś spółki nie udało się w ogóle pobrać lub rozpoznać.
    hard = {"ticker_not_found", "download_failed", "no_xbrl_facts_at_sec"}
    return 1 if any(m["status"] in hard for m in all_missing) else 0


if __name__ == "__main__":
    sys.exit(main())
