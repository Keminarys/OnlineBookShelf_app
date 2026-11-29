"""
websearch.py - Tavily web search client + French date/ISBN/volume helpers
========================================================================
Pure Python (no Streamlit dependency).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, Iterable, List, Optional

import requests

TAVILY_URL = "https://api.tavily.com/search"
# Sites whose terms forbid scraping or that block automated access.
BLOCKED_DOMAINS = ("nautiljon.com", "manga-news.com", "bdfugue.com")
FRENCH_PREFIXES = ("9782", "97910")

_FRENCH_MONTHS: Dict[str, int] = {
    "janvier": 1, "janv": 1, "jan": 1,
    "fevrier": 2, "fevr": 2, "fev": 2,
    "mars": 3, "mar": 3,
    "avril": 4, "avr": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7, "juil": 7,
    "aout": 8,
    "septembre": 9, "sept": 9, "sep": 9,
    "octobre": 10, "oct": 10,
    "novembre": 11, "nov": 11,
    "decembre": 12, "dec": 12,
}


class SearchError(Exception):
    """The search service refused or failed (bad key, quota, network)."""


class TavilySearch:
    """Tavily Search API (basic search = 1 credit)."""

    name = "Tavily"

    def __init__(
        self,
        api_key: str,
        session: Optional[requests.Session] = None,
        max_results: int = 6,
        timeout: tuple = (5, 30),
        country: str = "france",
        include_raw: bool = False,
        exclude_domains: Iterable[str] = BLOCKED_DOMAINS,
        raw_chars: int = 25000,
        include_domains: Iterable[str] = (),
    ):
        self.api_key = api_key
        self.session = session or requests.Session()
        self.max_results = max_results
        self.timeout = timeout
        self.country = country
        self.include_raw = include_raw
        self.exclude_domains = list(exclude_domains)
        self.raw_chars = raw_chars
        self.include_domains = list(include_domains)

    def _post(self, payload: dict):
        return self.session.post(
            TAVILY_URL,
            json=payload,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=self.timeout,
        )

    def _call(self, payload: dict) -> dict:
        if not self.api_key:
            raise SearchError("no search API key configured")
        try:
            resp = self._post(payload)
            if resp.status_code == 400 and "country" in payload:
                payload = {k: v for k, v in payload.items() if k != "country"}
                resp = self._post(payload)
        except requests.RequestException as exc:
            raise SearchError(f"search service unreachable: {exc}") from exc

        if resp.status_code in (401, 403):
            raise SearchError("the search service refused the API key")
        if resp.status_code == 429:
            raise SearchError("search rate limit or monthly credits reached")
        if resp.status_code >= 400:
            raise SearchError(f"search service error (HTTP {resp.status_code})")
        try:
            return resp.json()
        except ValueError as exc:
            raise SearchError("search service returned something that is not JSON") from exc

    def _base_payload(self, query: str) -> dict:
        payload: dict = {
            "query": query,
            "search_depth": "basic",
            "max_results": self.max_results,
            "include_answer": False,
        }
        if self.country:
            payload["country"] = self.country
        if self.include_domains:
            # Restrict the search to these sites only (e.g. one publisher's website)
            payload["include_domains"] = self.include_domains
        elif self.exclude_domains:
            payload["exclude_domains"] = self.exclude_domains
        return payload

    def search(self, query: str) -> List[dict]:
        payload = self._base_payload(query)
        if self.include_raw:
            payload["include_raw_content"] = "markdown"
        data = self._call(payload)
        return [
            {
                "title": r.get("title", "") or "",
                "url": r.get("url", "") or "",
                "snippet": r.get("content", "") or "",
                "raw": (r.get("raw_content") or "")[: self.raw_chars],
            }
            for r in data.get("results", [])
        ]

    def search_images(self, query: str) -> dict:
        """Same credit as a normal search. Returns query-related images and page-tied images."""
        payload = self._base_payload(query)
        payload.update(
            {
                "include_images": True,
                "include_image_descriptions": True,
                "include_raw_content": "markdown",
            }
        )
        data = self._call(payload)

        def images(items):
            out = []
            for item in items or []:
                if isinstance(item, str):
                    out.append({"url": item, "description": ""})
                elif isinstance(item, dict) and item.get("url"):
                    out.append({"url": item["url"], "description": item.get("description", "") or ""})
            return out

        return {
            "images": images(data.get("images")),
            "pages": [
                {
                    "url": r.get("url", "") or "",
                    "title": r.get("title", "") or "",
                    "text": ((r.get("raw_content") or "") or (r.get("content") or ""))[: self.raw_chars],
                    "images": images(r.get("images")),
                }
                for r in data.get("results", [])
            ],
        }


# ==================================================================== text
def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def series_variants(series: str) -> List[str]:
    """Normalized series variants to tolerate N° / No / leading French articles."""
    base = normalize(series)
    if not base:
        return []
    variants = {base}
    variants.add(re.sub(r"\bn\s*(\d+)\b", r"no \1", base))
    variants.add(re.sub(r"\bno\s*(\d+)\b", r"n \1", base))
    for art in ("l ", "le ", "la ", "les "):
        if base.startswith(art) and len(base) > len(art) + 2:
            variants.add(base[len(art):])
    return sorted((v for v in variants if v), key=len, reverse=True)


def contains_series(text: str, series: str) -> bool:
    norm_text = normalize(text)
    return any(v in norm_text for v in series_variants(series))


# ==================================================================== ISBN
def clean_isbn(raw: str) -> str:
    return re.sub(r"[^0-9Xx]", "", raw or "").upper()


def valid_isbn10(code: str) -> bool:
    if not re.fullmatch(r"\d{9}[\dX]", code or ""):
        return False
    total = sum(int(d) * (10 - i) for i, d in enumerate(code[:9]))
    check = 10 if code[9] == "X" else int(code[9])
    return (total + check) % 11 == 0


def valid_isbn13(code: str) -> bool:
    if not re.fullmatch(r"97[89]\d{10}", code or ""):
        return False
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(code[:12]))
    return (10 - total % 10) % 10 == int(code[12])


def isbn10_to_13(code10: str) -> Optional[str]:
    code10 = clean_isbn(code10)
    if not valid_isbn10(code10):
        return None
    core = "978" + code10[:9]
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    return core + str((10 - total % 10) % 10)


def to_isbn13(text: str) -> Optional[str]:
    """Return a valid ISBN-13 from user input or text (ISBN-10 converted), else None."""
    code = clean_isbn(text)
    if len(code) == 13 and valid_isbn13(code):
        return code
    if len(code) == 10:
        return isbn10_to_13(code)
    return None


def find_isbns(text: str, allow_isbn10: bool = True, french_only: bool = False) -> List[str]:
    """Valid ISBN-13s found in text (converting valid French-group ISBN-10s like 2-7234-...)."""
    found: List[str] = []
    for m in re.finditer(r"(?<![\d-])(97[89](?:[- ]?\d){10})(?!\d)", text or ""):
        code = re.sub(r"\D", "", m.group(1))
        if valid_isbn13(code) and (not french_only or code.startswith(FRENCH_PREFIXES)) and code not in found:
            found.append(code)
    if allow_isbn10:
        # Match ISBN-10 starting with '2' (French-language publishing group) to avoid random 10-digit IDs
        for m in re.finditer(r"(?<![\d-])(2(?:[- ]?\d){8}[- ]?[\dXx])(?!\w)", text or ""):
            code13 = isbn10_to_13(m.group(1))
            if code13 and (not french_only or code13.startswith(FRENCH_PREFIXES)) and code13 not in found:
                found.append(code13)
    return found


# =================================================================== dates
def parse_french_date(text: str) -> str:
    """Parse ISO, DD/MM/YYYY, or French textual dates into YYYY-MM-DD / YYYY-MM / YYYY."""
    raw = (text or "").strip()
    if not raw:
        return ""
    m = re.fullmatch(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", raw)
    if m:
        year, month, day = int(m.group(1)), m.group(2), m.group(3)
        if month and not 1 <= int(month) <= 12:
            return ""
        if day:
            try:
                date(year, int(month), int(day))
            except ValueError:
                return ""
        return "-".join(p for p in m.groups() if p)

    # DD/MM/YYYY or DD-MM-YYYY
    m = re.search(r"\b(\d{1,2})[/.-](\d{1,2})[/.-]((?:19|20)\d{2})\b", raw)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return ""

    norm_raw = unicodedata.normalize("NFKD", raw)
    norm_raw = "".join(c for c in norm_raw if not unicodedata.combining(c)).lower()
    norm_raw = re.sub(r"\b1\s*er\b", "1", norm_raw)

    # "4 mai 2022" / "1 septembre 2000"
    m = re.search(r"\b(\d{1,2})\s+([a-z]+)\.?\s+((?:19|20)\d{2})\b", norm_raw)
    if m and m.group(2) in _FRENCH_MONTHS:
        try:
            return date(int(m.group(3)), _FRENCH_MONTHS[m.group(2)], int(m.group(1))).isoformat()
        except ValueError:
            pass

    # "juin 2005"
    m = re.search(r"\b([a-z]+)\.?\s+((?:19|20)\d{2})\b", norm_raw)
    if m and m.group(1) in _FRENCH_MONTHS:
        return f"{m.group(2)}-{_FRENCH_MONTHS[m.group(1)]:02d}"

    # "2026"
    m = re.search(r"\b((?:19|20)\d{2})\b", norm_raw)
    if m:
        return m.group(1)
    return ""


def is_upcoming(date_text: str, today: Optional[date] = None) -> bool:
    """True for a date strictly in the future."""
    today = today or date.today()
    m = re.fullmatch(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", (date_text or "").strip())
    if not m:
        return False
    year, month, day = int(m.group(1)), m.group(2), m.group(3)
    try:
        if day:
            return date(year, int(month), int(day)) > today
    except ValueError:
        return False
    if month:
        return (year, int(month)) > (today.year, today.month)
    return year > today.year


# ================================================================= volumes
_VOLUME_WORDS = r"(?:tome|volume|vol|t)"


def volumes_mentioned(text: str, series: str) -> set:
    """Volume numbers a text talks about ('tome 12', 'vol. 12', 'T12'), ignoring series-title digits."""
    tn = normalize(text)
    for v in series_variants(series):
        tn = tn.replace(v, " ")
    numbers = {int(m.group(1)) for m in re.finditer(rf"(?<![a-z0-9]){_VOLUME_WORDS} ?0*(\d{{1,4}})(?!\d)", tn)}
    if not numbers and re.search(r"tome unique|volume unique|one shot|oneshot", tn):
        numbers.add(1)
    return numbers