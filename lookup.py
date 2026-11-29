"""
lookup.py - Official / free data sources + ISBN/text helpers
============================================================
Sources (all free, zero Tavily/Gemini credits):
  1. French Wikipedia (MediaWiki Action API — official API, no scraping)
  2. BnF Catalogue Général (SRU API in unimarcXchange format)
  3. Google Books API

Pure Python (no Streamlit dependency).
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from collections import Counter
from html.parser import HTMLParser
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

import websearch as ws

WIKI_API_URL = "https://fr.wikipedia.org/w/api.php"
WIKI_HEADERS = {"User-Agent": "MangaTracker/2.0 (personal French manga bookshelf)"}
GOOGLE_URL = "https://www.googleapis.com/books/v1/volumes"
BNF_URL = "https://catalogue.bnf.fr/api/SRU"

MXC_NS = {
    "srw": "http://www.loc.gov/zing/srw/",
    "mxc": "info:lc/xmlns/marcxchange-v2",
}

EXCLUDE_WORDS = [
    "coffret", "box", "artbook", "art book", "databook", "data book",
    "guide", "magazine", "fanbook", "fan book", "anime comics", "roman",
    "light novel", "integrale", "intégrale", "pack", "poster",
    "volumes derives", "volumes dérivés", "color walk", "edition collector",
]

VOLUME_PATTERNS = [
    re.compile(r"(?<!\w)(?:tome|vol(?:ume)?|t|n°|no|#)\.?\s*0*(\d{1,4})(?!\d)", re.I),
    re.compile(r"(?<!\d)0*(\d{1,4})\s*$"),
]
ONESHOT_REMAINDERS = {"", "one shot", "oneshot", "tome unique", "volume unique", "one shot edition"}


# ============================================================ text helpers
def normalize(text: str) -> str:
    return ws.normalize(text)


def clean_isbn(raw: str) -> str:
    return ws.clean_isbn(raw)


def valid_isbn13(code: str) -> bool:
    return ws.valid_isbn13(code)


def isbn10_to_13(code10: str) -> Optional[str]:
    return ws.isbn10_to_13(code10)


def to_isbn13(text: str) -> Optional[str]:
    return ws.to_isbn13(text)


def extract_volume(title: str, series: str) -> Optional[int]:
    rest = title or ""
    for v in ws.series_variants(series):
        rest = re.sub(re.escape(v), " ", rest, flags=re.I)
    rest = re.sub(re.escape(series), " ", rest, flags=re.I)
    for pattern in VOLUME_PATTERNS:
        m = pattern.search(rest)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 999:
                return val
    return None


def excluded_word(title: str) -> str:
    t = normalize(title)
    return next((w for w in EXCLUDE_WORDS if normalize(w) in t), "")


def is_excluded(title: str) -> bool:
    return bool(excluded_word(title))


def cover_fallback(isbn: str) -> str:
    """Open Library cover URL rendered directly by the visitor's browser."""
    code = clean_isbn(isbn)
    if len(code) in (10, 13):
        return f"https://covers.openlibrary.org/b/isbn/{code}-M.jpg?default=false"
    return ""


def detect_series(book_title: str, series_titles: List[str]) -> Optional[str]:
    t = normalize(book_title)
    best = None
    for s in series_titles:
        for v in ws.series_variants(s):
            if v in t and (best is None or len(v) > len(normalize(best))):
                best = s
                break
    return best


def most_common_author(records: List[dict]) -> str:
    google = [r["authors"] for r in records if r.get("source") == "Google Books" and r.get("authors")]
    pool = google or [r["authors"] for r in records if r.get("authors")]
    return Counter(pool).most_common(1)[0][0] if pool else ""


# ===================================================== Wikipedia (MediaWiki)
class _WikiTableParser(HTMLParser):
    """Extract HTML tables as lists of rows of cells (is_header, text), stripping citations."""

    def __init__(self):
        super().__init__()
        self.tables: List[List[List[Tuple[bool, str]]]] = []
        self._table: Optional[List[List[Tuple[bool, str]]]] = None
        self._row: Optional[List[Tuple[bool, str]]] = None
        self._cell: Optional[List[str]] = None
        self._cell_is_header = False
        self._skip_depth = 0
        self._table_depth = 0

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        cls = attr_map.get("class", "")
        if tag == "sup" and "reference" in cls:
            self._skip_depth += 1
            return
        if tag == "style" or tag == "script":
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self._table = []
        elif self._table_depth == 1:
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th") and self._row is not None:
                self._cell = []
                self._cell_is_header = tag == "th"
            elif tag == "br" and self._cell is not None:
                self._cell.append("\n")

    def handle_endtag(self, tag):
        if tag in ("sup", "style", "script") and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "table":
            if self._table_depth == 1 and self._table is not None:
                self.tables.append(self._table)
                self._table = None
            self._table_depth = max(0, self._table_depth - 1)
        elif self._table_depth == 1:
            if tag in ("td", "th") and self._cell is not None and self._row is not None:
                raw = "".join(self._cell)
                raw = re.sub(r"\[(?:fr|ja|en|note)?\s*\d+\]", "", raw, flags=re.I)
                cleaned = re.sub(r"[ \t]+", " ", html.unescape(raw)).strip()
                self._row.append((self._cell_is_header, cleaned))
                self._cell = None
            elif tag == "tr" and self._row is not None and self._table is not None:
                if any(txt for _, txt in self._row):
                    self._table.append(self._row)
                self._row = None

    def handle_data(self, data):
        if not self._skip_depth and self._cell is not None:
            self._cell.append(data)


def _clean_wiki_subtitle(raw: str) -> str:
    text = re.sub(r"\s+", " ", (raw or "")).strip()
    # Drop trailing Japanese title + romaji in parentheses: "(花形登場, Hanagata Tōjō)"
    text = re.sub(r"\s*\([^)]*[\u3040-\u30ff\u4e00-\u9fff][^)]*\)\s*$", "", text).strip()
    return text.strip(" :-–—")


def _extract_wiki_subtitle_from_text(text: str) -> str:
    m = re.search(
        r"Titre\s+du\s+(?:volume|tome)\s*:\s*(.+?)(?=\s*(?:Personnages\s+en\s+couverture|Liste\s+des\s+chapitres|Notes\b|$|\n))",
        text,
        re.I | re.S,
    )
    return _clean_wiki_subtitle(m.group(1)) if m else ""


def _parse_wiki_tables(html_text: str, series: str, page_url: str) -> List[dict]:
    parser = _WikiTableParser()
    parser.feed(html_text or "")
    records: List[dict] = []

    for table in parser.tables:
        if len(table) < 2:
            continue
        header_blob = normalize(" ".join(txt for row in table[:2] for is_h, txt in row if is_h or len(row) <= 6))
        if "isbn" not in header_blob or not any(k in header_blob for k in ("date", "francais", "japonais", "tome", "no")):
            continue

        last_record: Optional[dict] = None
        for row in table:
            cells = [txt for _, txt in row]
            if not cells:
                continue

            first = re.sub(r"\[[^\]]*\]", "", cells[0]).strip()
            m_vol = re.fullmatch(r"0*(\d{1,3})", first)
            if not m_vol:
                # Could be the detail sub-row ("Titre du volume : ...") following a volume row
                if last_record is not None and not last_record.get("subtitle"):
                    joined = "\n".join(cells)
                    sub = _extract_wiki_subtitle_from_text(joined)
                    if sub:
                        last_record["subtitle"] = sub
                        last_record["title"] = f"{series} - Tome {last_record['volume']} : {sub}"
                continue

            volume = int(m_vol.group(1))
            if not 1 <= volume <= 999:
                continue

            # Identify French ISBN & date across the remaining cells.
            # Wikipedia tables order columns as: [no, (title?), JP date, JP ISBN, FR date, FR ISBN]
            fr_isbn = ""
            fr_isbn_idx = -1
            date_cells: List[Tuple[int, str]] = []
            for idx, cell in enumerate(cells[1:], start=1):
                fr_isbns = ws.find_isbns(cell, allow_isbn10=True, french_only=True)
                if fr_isbns:
                    fr_isbn = fr_isbns[0]
                    fr_isbn_idx = idx
                parsed_d = ws.parse_french_date(cell)
                if parsed_d:
                    date_cells.append((idx, parsed_d))

            fr_date = ""
            if fr_isbn_idx >= 0:
                # French date sits immediately before the French ISBN cell (or 1-2 cells before if title cell)
                prior_dates = [d for idx, d in date_cells if idx < fr_isbn_idx]
                if prior_dates:
                    fr_date = prior_dates[-1]
            elif len(date_cells) >= 2 and "francais" in header_blob:
                # Future French volume without ISBN yet, after JP date/ISBN
                fr_date = date_cells[-1][1]

            if not (fr_isbn or fr_date):
                last_record = None
                continue

            sub = _extract_wiki_subtitle_from_text(" ".join(cells[1:]))
            rec = {
                "source": "Wikipedia FR",
                "title": f"{series} - Tome {volume}" + (f" : {sub}" if sub else ""),
                "subtitle": sub,
                "authors": "",
                "publisher": "",
                "date": fr_date,
                "isbn": fr_isbn,
                "cover": "",
                "volume": volume,
                "ebook": False,
                "oneshot": False,
                "evidence": page_url,
                "confidence": "sourced" if fr_isbn else "announced",
            }
            records.append(rec)
            last_record = rec
    return records


def wiki_search_pages(series: str, session: Optional[requests.Session] = None) -> List[str]:
    """Find French Wikipedia page titles likely containing the volume list of `series`."""
    sess = session or requests.Session()
    series_clean = series.strip()

    def search(q: str, limit: int = 15) -> List[str]:
        r = sess.get(
            WIKI_API_URL,
            params={"action": "query", "list": "search", "srsearch": q, "srlimit": limit, "format": "json"},
            headers=WIKI_HEADERS,
            timeout=15,
        )
        r.raise_for_status()
        return [item["title"] for item in (r.json().get("query") or {}).get("search", []) if item.get("title")]

    titles = search(f'intitle:"{series_clean}" ("Liste des chapitres" OR "Liste des volumes" OR "Liste des tomes")')
    filtered = [
        t for t in titles
        if ws.contains_series(t, series_clean)
        and any(k in normalize(t) for k in ("liste des chapitres", "liste des volumes", "liste des tomes"))
        and (not is_excluded(t) or is_excluded(series_clean))
    ]
    if not filtered:
        # Fallback: some shorter series list volumes directly on their main Wikipedia article
        candidates = search(f'intitle:"{series_clean}" "Date de sortie" "ISBN"', limit=5)
        filtered = [
            t for t in candidates
            if ws.contains_series(t, series_clean) and (not is_excluded(t) or is_excluded(series_clean))
        ][:2]

    # Sort multi-part lists naturally: (1re partie), (2e partie)...
    def part_key(t: str):
        m = re.search(r"\((\d+)", t)
        return (int(m.group(1)) if m else 0, t)

    return sorted(dict.fromkeys(filtered), key=part_key)


def wiki_search_series(
    series: str,
    session: Optional[requests.Session] = None,
    warnings: Optional[List[str]] = None,
) -> Tuple[List[dict], List[str]]:
    """Query French Wikipedia API for all French volumes of `series`."""
    sess = session or requests.Session()
    try:
        titles = wiki_search_pages(series, sess)
    except Exception as exc:
        if warnings is not None:
            warnings.append(f"Wikipedia unavailable: {exc}")
        return [], []

    all_records: List[dict] = []
    urls: List[str] = []
    for title in titles[:12]:
        try:
            r = sess.get(
                WIKI_API_URL,
                params={"action": "parse", "page": title, "prop": "text", "format": "json", "redirects": 1},
                headers=WIKI_HEADERS,
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            html_text = ((data.get("parse") or {}).get("text") or {}).get("*", "")
            if not html_text:
                continue
            page_url = f"https://fr.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"
            recs = _parse_wiki_tables(html_text, series, page_url)
            if recs:
                urls.append(page_url)
                all_records.extend(recs)
        except Exception as exc:
            if warnings is not None:
                warnings.append(f"Wikipedia page '{title}' skipped: {exc}")
    return all_records, urls


# ============================================================ Google Books
def google_search(
    query: str,
    max_pages: int = 5,
    api_key: Optional[str] = None,
    fr_only: bool = True,
    session: Optional[requests.Session] = None,
) -> List[dict]:
    sess = session or requests.Session()
    records: List[dict] = []
    for page in range(max_pages):
        params: dict = {
            "q": query,
            "printType": "books",
            "maxResults": 40,
            "startIndex": page * 40,
        }
        if fr_only:
            params["langRestrict"] = "fr"
        if api_key:
            params["key"] = api_key
        r = sess.get(GOOGLE_URL, params=params, timeout=15)
        if r.status_code == 429:
            raise RuntimeError("Google Books quota exceeded. Add GOOGLE_BOOKS_API_KEY in secrets.")
        r.raise_for_status()
        items = r.json().get("items", [])
        for it in items:
            info = it.get("volumeInfo", {})
            if fr_only and info.get("language") and info.get("language") != "fr":
                continue
            isbn = ""
            for ident in info.get("industryIdentifiers", []):
                if ident.get("type") == "ISBN_13":
                    isbn = ident.get("identifier", "")
                    break
            if not isbn:
                for ident in info.get("industryIdentifiers", []):
                    if ident.get("type") == "ISBN_10":
                        isbn = to_isbn13(ident.get("identifier", "")) or ident.get("identifier", "")
                        break
            title = info.get("title", "")
            if info.get("subtitle"):
                title = f"{title} - {info['subtitle']}"
            records.append(
                {
                    "source": "Google Books",
                    "title": title,
                    "authors": ", ".join(info.get("authors", [])),
                    "publisher": info.get("publisher", ""),
                    "date": ws.parse_french_date(info.get("publishedDate", "")) or info.get("publishedDate", ""),
                    "isbn": clean_isbn(isbn),
                    "cover": (info.get("imageLinks", {}) or {}).get("thumbnail", "").replace("http://", "https://"),
                    "ebook": bool((it.get("saleInfo") or {}).get("isEbook")),
                }
            )
        if len(items) < 40:
            break
    return records


# ===================================================== BnF (unimarcXchange)
def _mxc_subfields(record_el: ET.Element, tag: str) -> List[Dict[str, str]]:
    out = []
    for df in record_el.findall(f"mxc:datafield[@tag='{tag}']", MXC_NS):
        subs: Dict[str, List[str]] = {}
        for sf in df.findall("mxc:subfield", MXC_NS):
            code = sf.attrib.get("code", "")
            if code and sf.text:
                subs.setdefault(code, []).append(sf.text.strip())
        if subs:
            out.append({k: " ".join(v) for k, v in subs.items()})
    return out


def bnf_search(cql_query: str, max_records: int = 200, session: Optional[requests.Session] = None) -> List[dict]:
    sess = session or requests.Session()
    records: List[dict] = []
    start = 1
    while start <= max_records:
        params = {
            "version": "1.2",
            "operation": "searchRetrieve",
            "query": cql_query,
            "recordSchema": "unimarcXchange",
            "maximumRecords": 50,
            "startRecord": start,
        }
        r = sess.get(BNF_URL, params=params, timeout=20)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        recs = root.findall(".//srw:recordData/mxc:record", MXC_NS)
        if not recs:
            break
        for mxc in recs:
            langs = [sf.get("a", "").lower() for sf in _mxc_subfields(mxc, "101")]
            if langs and not any("fre" in lang for lang in langs):
                continue

            isbn = ""
            for tag in ("010", "073"):
                for sf in _mxc_subfields(mxc, tag):
                    cand = to_isbn13(sf.get("a", ""))
                    if cand:
                        isbn = cand
                        break
                if isbn:
                    break

            f200 = (_mxc_subfields(mxc, "200") or [{}])[0]
            f461 = (_mxc_subfields(mxc, "461") or [{}])[0]
            f225 = (_mxc_subfields(mxc, "225") or [{}])[0]
            f214 = (_mxc_subfields(mxc, "214") or _mxc_subfields(mxc, "210") or [{}])[0]
            f211 = (_mxc_subfields(mxc, "211") or [{}])[0]

            series_part = f461.get("t", "") or f225.get("a", "")
            vol_hint = f461.get("v", "") or f200.get("h", "")
            title_parts = [p for p in (f200.get("a", ""), f200.get("h", ""), f200.get("i", ""), f200.get("e", "")) if p]
            title = " - ".join(title_parts) if title_parts else series_part
            if series_part and normalize(series_part) not in normalize(title):
                title = f"{series_part} - {title}" if title else series_part

            # Authors from 200$f or 700/701
            authors = f200.get("f", "")
            if not authors:
                names = []
                for tag in ("700", "701"):
                    for sf in _mxc_subfields(mxc, tag):
                        full = " ".join(p for p in (sf.get("b", ""), sf.get("a", "")) if p)
                        if full:
                            names.append(full)
                authors = ", ".join(dict.fromkeys(names))

            date_val = ws.parse_french_date(f211.get("a", "")) or ws.parse_french_date(f214.get("d", ""))
            records.append(
                {
                    "source": "BnF",
                    "title": title,
                    "series_hint": series_part,
                    "volume_hint": vol_hint,
                    "authors": authors,
                    "publisher": f214.get("c", ""),
                    "date": date_val,
                    "isbn": isbn,
                    "cover": "",
                    "ebook": False,
                }
            )
        if len(recs) < 50:
            break
        start += 50
    return records


def safe_call(label: str, warnings: Optional[List[str]], func: Callable, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        if warnings is not None:
            warnings.append(f"{label} unavailable: {exc}")
        return []


# ============================================================= ISBN lookup
def lookup_isbn(
    isbn: str,
    use_bnf: bool = False,
    api_key: Optional[str] = None,
    warnings: Optional[List[str]] = None,
) -> Optional[dict]:
    """Exact lookup of one ISBN-13 in Google Books (without strict language=fr filter)."""
    code = to_isbn13(isbn) or clean_isbn(isbn)
    records = safe_call("Google Books", warnings, google_search, f"isbn:{code}", 1, api_key, False)
    source = "Google Books"
    if not records and use_bnf:
        records = [
            r
            for r in safe_call("BnF", warnings, bnf_search, f'bib.isbn all "{code}"', 20)
            if clean_isbn(r["isbn"]) == code
        ]
        source = "BnF"
    if not records:
        return None
    rec = dict(records[0])
    rec["isbn"] = code
    rec["source"] = source
    return rec


# ================================================================== series
def _keep_series_records(records: List[dict], series: str, dropped: Optional[List[dict]] = None) -> List[dict]:
    kept = []

    def drop(rec, reason):
        if dropped is not None:
            dropped.append(
                {
                    "title": rec.get("title", ""),
                    "source": rec.get("source", ""),
                    "isbn": rec.get("isbn", ""),
                    "ebook": rec.get("ebook", False),
                    "reason": reason,
                }
            )

    for rec in records:
        title = rec.get("title", "")
        series_hint = rec.get("series_hint", "")
        if not (ws.contains_series(title, series) or (series_hint and ws.contains_series(series_hint, series))):
            drop(rec, "title does not contain the series name")
            continue
        word = excluded_word(title)
        if word and not excluded_word(series):
            drop(rec, f"excluded word '{word}'")
            continue

        volume = None
        if rec.get("volume_hint") and str(rec["volume_hint"]).strip().isdigit():
            v_int = int(str(rec["volume_hint"]).strip())
            if 1 <= v_int <= 999:
                volume = v_int
        if volume is None:
            volume = extract_volume(title, series)

        rec["oneshot"] = False
        if volume is None:
            title_norm = normalize(title)
            rem = title_norm
            for v in ws.series_variants(series):
                rem = rem.replace(v, "")
            if rem.strip() in ONESHOT_REMAINDERS:
                volume, rec["oneshot"] = 1, True
        if volume is None:
            drop(rec, "no volume number in the title")
            continue
        if not rec.get("isbn") and not rec.get("cover"):
            drop(rec, "no ISBN and no cover")
            continue
        rec["volume"] = volume
        kept.append(rec)
    return kept


def search_series(
    series: str,
    author: str = "",
    also_bnf: bool = True,
    api_key: Optional[str] = None,
    dropped: Optional[List[dict]] = None,
    warnings: Optional[List[str]] = None,
) -> Tuple[List[dict], str]:
    """Query Google Books + BnF SRU (unimarcXchange) for French print volumes."""
    g_query = f'intitle:"{series}"'
    if author:
        g_query += f' inauthor:"{author}"'
    gb_records = _keep_series_records(
        safe_call("Google Books", warnings, google_search, g_query, 5, api_key, True),
        series,
        dropped,
    )
    records = list(gb_records)
    source = "Google Books"

    if not gb_records or also_bnf:
        b_query = f'bib.title all "{series}" and bib.doctype all "a"'
        if author:
            b_query += f' and bib.author all "{author}"'
        bnf_records = _keep_series_records(
            safe_call("BnF", warnings, bnf_search, b_query, 250),
            series,
            dropped,
        )
        if gb_records and bnf_records:
            source = "Google Books + BnF"
        elif bnf_records:
            source = "BnF"
        records.extend(bnf_records)
    return records, source


def pick_best_per_volume(records: List[dict]) -> List[dict]:
    """Merge records per volume number: print beats e-book; fills missing cover/publisher/date/author."""
    groups: Dict[int, List[dict]] = {}
    for rec in records:
        groups.setdefault(int(rec["volume"]), []).append(rec)
    out = []
    for volume in sorted(groups):
        group = groups[volume]
        best = dict(
            max(
                group,
                key=lambda r: (
                    not r.get("ebook"),
                    bool(r.get("isbn")),
                    r.get("source") == "Wikipedia FR",
                    r.get("source") == "BnF",
                    r.get("source") == "Google Books",
                    bool(r.get("cover")),
                    len(r.get("date") or ""),
                ),
            )
        )
        for field in ("cover", "publisher", "authors", "date", "isbn", "evidence", "subtitle"):
            if not best.get(field):
                best[field] = next((r.get(field) for r in group if r.get(field)), "")
        out.append(best)
    return out
