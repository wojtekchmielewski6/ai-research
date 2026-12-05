#!/usr/bin/env python3
"""Buduje listę spółek "związanych z AI" na podstawie składów tematycznych
funduszy ETF, odczytanych z ich oficjalnych raportów N-PORT w SEC EDGAR.

Kroki (wszystko z www.sec.gov / data.sec.gov):
  1. ticker funduszu -> CIK i identyfikator serii  (company_tickers_mf.json)
  2. najnowszy publiczny raport NPORT-P danej serii (EDGAR)
  3. bezpośrednie pozycje w akcjach zwykłych (assetCat = EC, pozycja długa)
  4. przypisanie emitenta do CIK: po tickerze z N-PORT albo po dokładnej
     (znormalizowanej) nazwie z company_tickers.json; nazwy niejednoznaczne
     i nieznalezione NIE są zgadywane - trafiają do raportu niedopasowanych.

Fundusz jest uwzględniany tylko wtedy, gdy nazwa serii podana w samym raporcie
N-PORT zawiera "Artificial Intelligence" lub "AI" (kontrola listy wejściowej).

Przykład:
    export SEC_USER_AGENT="Nazwa instytucji imie.nazwisko@example.edu"
    python3 build_ai_universe.py --funds-file ai_etfs.txt --out-dir data
    python3 sec_financials.py --companies-file data/ai_universe_ciks.txt
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

from sec_financials import SecClient, write_csv

MF_TICKERS_URL = "https://www.sec.gov/files/company_tickers_mf.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SERIES_FILINGS_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                      "&CIK={series}&type=NPORT-P&dateb=&owner=include&count=40&output=atom")
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
NPORT_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accn_nodash}/primary_doc.xml"

AI_NAME_RE = re.compile(r"artificial intelligence|(?<![A-Za-z])A\.?I\.?(?![A-Za-z])", re.I)
NAME_SUFFIXES = {
    "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC",
    "NV", "SA", "AG", "SE", "AB", "ASA", "OYJ", "SPA", "KK", "LLC", "LP", "THE", "ADR", "ADS",
    "CLASS", "CL", "A", "B", "C", "DE", "NEW",
}

FUND_FIELDS = ["fund_ticker", "status", "detail", "registrant_cik", "registrant_name",
               "series_id", "series_name", "report_date", "filed", "accession",
               "n_equity_holdings", "net_assets_usd", "source_url"]
HOLDING_FIELDS = ["fund_ticker", "series_id", "series_name", "report_date", "filed", "accession",
                  "holding_name", "holding_title", "lei", "cusip", "isin", "nport_ticker",
                  "asset_cat", "issuer_cat", "country", "balance", "units", "currency",
                  "value_usd", "pct_of_net_assets", "matched_cik", "match_method", "source_url"]
UNIVERSE_FIELDS = ["cik", "ticker", "sec_name", "n_funds", "funds", "max_pct_of_net_assets",
                   "mean_pct_of_net_assets", "match_methods", "holding_names"]
UNMATCHED_FIELDS = ["holding_name", "lei", "cusip", "isin", "nport_ticker", "country",
                    "n_funds", "funds", "reason"]


def strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def text(el: ET.Element | None, path: str) -> str:
    if el is None:
        return ""
    found = el.find(path)
    return (found.text or "").strip() if found is not None else ""


def norm_name(name: str) -> str:
    tokens = re.sub(r"[^A-Z0-9 ]", "", name.upper().replace("&", " AND ").replace("-", " ")
                    .replace("/", " ")).split()
    while len(tokens) > 1 and tokens[-1] in NAME_SUFFIXES:
        tokens.pop()
    if len(tokens) > 1 and tokens[0] == "THE":
        tokens.pop(0)
    return "".join(tokens)


def parse_nport(xml_bytes: bytes) -> tuple[dict, list[dict]]:
    """Zwraca (metadane raportu, wszystkie pozycje portfela) z primary_doc.xml."""
    root = strip_ns(ET.fromstring(xml_bytes))
    gen = root.find(".//genInfo")
    meta = {
        "registrant_name": text(gen, "regName"),
        "registrant_cik": text(gen, "regCik").lstrip("0"),
        "series_name": text(gen, "seriesName"),
        "series_id": text(gen, "seriesId"),
        "report_date": text(gen, "repPdDate"),
        "net_assets_usd": text(root.find(".//fundInfo"), "netAssets"),
    }
    holdings = []
    for sec in root.iter("invstOrSec"):
        ids = sec.find("identifiers")
        get_id = lambda tag: (ids.find(tag).get("value", "") if ids is not None  # noqa: E731
                              and ids.find(tag) is not None else "")
        holdings.append({
            "holding_name": text(sec, "name"), "holding_title": text(sec, "title"),
            "lei": text(sec, "lei"), "cusip": text(sec, "cusip"),
            "isin": get_id("isin"), "nport_ticker": get_id("ticker"),
            "asset_cat": text(sec, "assetCat"), "issuer_cat": text(sec, "issuerCat"),
            "country": text(sec, "invCountry"), "balance": text(sec, "balance"),
            "units": text(sec, "units"), "currency": text(sec, "curCd"),
            "value_usd": text(sec, "valUSD"), "pct_of_net_assets": text(sec, "pctVal"),
            "payoff": text(sec, "payoffProfile"),
            "is_derivative": sec.find("derivativeInfo") is not None,
        })
    return meta, holdings


def series_filings_from_atom(client: SecClient, series_id: str) -> list[dict]:
    root = strip_ns(ET.fromstring(client.get(SERIES_FILINGS_URL.format(series=series_id))))
    out = []
    for entry in root.iter("entry"):
        accn = text(entry, ".//accession-number")
        if accn and text(entry, ".//filing-type") == "NPORT-P":
            out.append({"accession": accn, "filed": text(entry, ".//filing-date")})
    return sorted(out, key=lambda f: f["filed"], reverse=True)


def latest_nport(client: SecClient, cik: int, series_id: str, max_scan: int) -> tuple[dict, bytes, str]:
    """Najnowszy NPORT-P danej serii: (zgłoszenie, treść XML, adres źródłowy)."""
    try:
        candidates = series_filings_from_atom(client, series_id)
    except (urllib.error.URLError, ET.ParseError, TimeoutError):
        candidates = []
    if not candidates:
        # Droga zapasowa: przegląd zgłoszeń NPORT-P całego rejestrującego (trustu).
        recent = json.loads(client.get(SUBMISSIONS_URL.format(cik=cik)))["filings"]["recent"]
        candidates = [{"accession": a, "filed": d}
                      for a, d, f in zip(recent["accessionNumber"], recent["filingDate"], recent["form"])
                      if f == "NPORT-P"][:max_scan]
    for filing in candidates:
        url = NPORT_URL.format(cik=cik, accn_nodash=filing["accession"].replace("-", ""))
        try:
            xml_bytes = client.get(url)
        except urllib.error.HTTPError:
            continue
        if f">{series_id}<".encode() in xml_bytes:
            return filing, xml_bytes, url
    raise LookupError(f"nie znaleziono raportu NPORT-P serii {series_id} "
                      f"(sprawdzono {len(candidates)} zgłoszeń)")


def build_issuer_index(client: SecClient) -> tuple[dict, dict, dict]:
    data = json.loads(client.get(TICKERS_URL))
    by_ticker, by_name, info = {}, defaultdict(set), {}
    for row in data.values():  # kolejność pliku: pierwszy ticker danej spółki = główny
        cik = int(row["cik_str"])
        by_ticker[row["ticker"].upper()] = cik
        by_name[norm_name(row["title"])].add(cik)
        info.setdefault(cik, {"ticker": row["ticker"], "sec_name": row["title"]})
    return by_ticker, by_name, info


def match_issuer(h: dict, by_ticker: dict, by_name: dict) -> tuple[int | None, str]:
    ciks = by_name.get(norm_name(h["holding_name"]), set())
    t = h["nport_ticker"].upper().replace(".", "-")
    if t and t in by_ticker:
        cik = by_ticker[t]
        # Ticker z N-PORT może być lokalny (giełda zagraniczna) - wymagamy zgodności z nazwą.
        if cik in ciks:
            return cik, "ticker+name"
        if not ciks:
            return None, "ticker_found_but_name_differs"
    if len(ciks) == 1:
        return next(iter(ciks)), "exact_normalized_name"
    if len(ciks) > 1:
        return None, "ambiguous_name"
    return None, "not_in_sec_ticker_list"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("funds", nargs="*", help="tickery funduszy ETF")
    p.add_argument("--funds-file", type=Path, help="plik z tickerami funduszy (# = komentarz)")
    p.add_argument("--out-dir", type=Path, default=Path("data"))
    p.add_argument("--min-funds", type=int, default=1,
                   help="do listy CIK trafiają spółki obecne w co najmniej tylu funduszach")
    p.add_argument("--no-name-check", action="store_true",
                   help="nie wymagaj 'AI'/'Artificial Intelligence' w nazwie serii")
    p.add_argument("--max-scan", type=int, default=150,
                   help="limit zgłoszeń przeglądanych drogą zapasową")
    p.add_argument("--raw-dir", type=Path, help="katalog na surowe raporty N-PORT (XML)")
    p.add_argument("--user-agent", default=os.environ.get("SEC_USER_AGENT", ""))
    args = p.parse_args()
    if not args.user_agent.strip():
        sys.exit("Błąd: podaj --user-agent lub ustaw SEC_USER_AGENT (wymóg SEC).")

    tickers = [t.upper() for t in args.funds]
    if args.funds_file:
        for line in args.funds_file.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                tickers.append(line.upper())
    tickers = list(dict.fromkeys(tickers))
    if not tickers:
        sys.exit("Błąd: nie wskazano żadnego funduszu.")

    client = SecClient(args.user_agent)
    mf = json.loads(client.get(MF_TICKERS_URL))
    col = {name: i for i, name in enumerate(mf["fields"])}
    fund_index = {row[col["symbol"]].upper(): (int(row[col["cik"]]), row[col["seriesId"]])
                  for row in mf["data"] if row[col["symbol"]]}
    by_ticker, by_name, issuer_info = build_issuer_index(client)

    funds, holdings = [], []
    for ticker in tickers:
        rec = dict.fromkeys(FUND_FIELDS, "") | {"fund_ticker": ticker}
        funds.append(rec)
        if ticker not in fund_index:
            rec.update(status="fund_ticker_not_found", detail=f"brak w {MF_TICKERS_URL}")
            print(f"[{ticker}] brak tickera funduszu w SEC", file=sys.stderr)
            continue
        cik, series_id = fund_index[ticker]
        rec.update(registrant_cik=cik, series_id=series_id)
        try:
            filing, xml_bytes, url = latest_nport(client, cik, series_id, args.max_scan)
            meta, positions = parse_nport(xml_bytes)
        except (LookupError, urllib.error.URLError, ET.ParseError, KeyError, TimeoutError) as exc:
            rec.update(status="nport_not_retrieved", detail=str(exc))
            print(f"[{ticker}] nie pobrano N-PORT: {exc}", file=sys.stderr)
            continue
        if args.raw_dir:
            args.raw_dir.mkdir(parents=True, exist_ok=True)
            (args.raw_dir / f"{ticker}_{filing['accession']}.xml").write_bytes(xml_bytes)
        rec.update(meta, registrant_cik=cik, filed=filing["filed"],
                   accession=filing["accession"], source_url=url)
        if not args.no_name_check and not AI_NAME_RE.search(meta["series_name"]):
            rec.update(status="excluded_name_not_ai",
                       detail="nazwa serii nie zawiera 'AI' ani 'Artificial Intelligence'")
            print(f"[{ticker}] pominięty: {meta['series_name']!r}", file=sys.stderr)
            continue
        equity = [h for h in positions if h["asset_cat"] == "EC" and not h["is_derivative"]
                  and h["payoff"] in ("Long", "")]
        for h in equity:
            cik_match, method = match_issuer(h, by_ticker, by_name)
            holdings.append({**h, "fund_ticker": ticker, "series_id": meta["series_id"],
                             "series_name": meta["series_name"], "report_date": meta["report_date"],
                             "filed": filing["filed"], "accession": filing["accession"],
                             "matched_cik": f"{cik_match:010d}" if cik_match else "",
                             "match_method": method, "source_url": url})
        rec.update(status="ok", n_equity_holdings=len(equity))
        print(f"[{ticker}] {meta['series_name']} ({meta['report_date']}): "
              f"{len(equity)} pozycji w akcjach zwykłych", file=sys.stderr)

    matched, unmatched = defaultdict(list), defaultdict(list)
    for h in holdings:
        if h["matched_cik"]:
            matched[h["matched_cik"]].append(h)
        else:
            unmatched[(h["lei"] or h["isin"] or h["cusip"] or h["holding_name"])].append(h)

    universe = []
    for cik, hs in matched.items():
        by_fund = defaultdict(float)  # kilka klas akcji tej samej spółki w jednym funduszu
        for h in hs:
            by_fund[h["fund_ticker"]] += float(h["pct_of_net_assets"] or 0)
        universe.append({
            "cik": cik, **issuer_info[int(cik)], "n_funds": len(by_fund),
            "funds": ";".join(sorted(by_fund)),
            "max_pct_of_net_assets": round(max(by_fund.values()), 4),
            "mean_pct_of_net_assets": round(sum(by_fund.values()) / len(by_fund), 4),
            "match_methods": ";".join(sorted({h["match_method"] for h in hs})),
            "holding_names": ";".join(sorted({h["holding_name"] for h in hs})),
        })
    universe.sort(key=lambda r: (-r["n_funds"], -r["mean_pct_of_net_assets"]))
    unmatched_rows = []
    for hs in unmatched.values():
        fs = sorted({h["fund_ticker"] for h in hs})
        unmatched_rows.append({**{k: hs[0][k] for k in UNMATCHED_FIELDS if k in hs[0]},
                               "n_funds": len(fs), "funds": ";".join(fs),
                               "reason": ";".join(sorted({h["match_method"] for h in hs}))})
    unmatched_rows.sort(key=lambda r: -r["n_funds"])

    out = args.out_dir
    write_csv(out / "ai_etf_funds.csv", FUND_FIELDS, funds)
    write_csv(out / "ai_etf_holdings.csv", HOLDING_FIELDS, holdings)
    write_csv(out / "ai_universe.csv", UNIVERSE_FIELDS, universe)
    write_csv(out / "ai_universe_unmatched.csv", UNMATCHED_FIELDS, unmatched_rows)
    selected = [u for u in universe if u["n_funds"] >= args.min_funds]
    (out / "ai_universe_ciks.txt").write_text(
        "".join(f"{u['cik']}  # {u['sec_name']} ({u['n_funds']} funduszy)\n" for u in selected),
        encoding="utf-8")
    ok = sum(f["status"] == "ok" for f in funds)
    print(f"Fundusze: {ok}/{len(funds)} wczytane. Spółki z CIK: {len(universe)} "
          f"(na liście przy --min-funds={args.min_funds}: {len(selected)}). "
          f"Niedopasowane pozycje: {len(unmatched_rows)}. Wyniki w {out}/", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
