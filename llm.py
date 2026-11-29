"""
llm.py - Gemini as a grounded reader of search pages
====================================================
Pure Python (no Streamlit dependency).

Every extracted ISBN, date, and subtitle is verified against the exact source text:
  - ISBN-13 (or ISBN-10 converted to ISBN-13) with French prefix (978-2 / 979-10) whose digits
    literally appear in the source text;
  - date kept only when the quote is in the text and the year sits in the quote or its nearby
    section header;
  - subtitle cleaned so it never repeats "<Series> - Tome N".
"""
from __future__ import annotations

import json
import re
from typing import Dict, Iterable, List, Optional, Tuple

import requests

import websearch as ws

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-2.5-flash-lite"


class LLMError(Exception):
    """Gemini refused, ran out of quota, or answered something unusable."""


class GeminiClient:
    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        session: Optional[requests.Session] = None,
        timeout: tuple = (5, 60),
    ):
        self.api_key = api_key
        self.model = model or DEFAULT_MODEL
        self.session = session or requests.Session()
        self.timeout = timeout

    def generate(self, prompt: str, grounded: bool = False) -> Tuple[str, List[dict]]:
        if not self.api_key:
            raise LLMError("no Gemini API key configured")
        body: Dict[str, object] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0},
        }
        if grounded:
            body["tools"] = [{"google_search": {}}]
        else:
            body["generationConfig"]["responseMimeType"] = "application/json"
        try:
            resp = self.session.post(
                GEMINI_URL.format(model=self.model),
                json=body,
                headers={"x-goog-api-key": self.api_key},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise LLMError(f"Gemini unreachable: {exc}") from exc

        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400:
            raise LLMError(self._explain(resp.status_code, data))
        if (data.get("promptFeedback") or {}).get("blockReason"):
            raise LLMError(f"Gemini blocked the request ({data['promptFeedback']['blockReason']})")
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMError("Gemini returned no answer")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts)
        chunks = (candidates[0].get("groundingMetadata") or {}).get("groundingChunks") or []
        sources = [{"url": c["web"].get("uri", ""), "title": c["web"].get("title", "")} for c in chunks if "web" in c]
        return text, sources

    def _explain(self, status: int, data: dict) -> str:
        message = str((data.get("error") or {}).get("message", ""))[:160]
        if status == 429:
            return "Gemini quota reached (free tier limits): try again later"
        if status == 404:
            return f"Gemini model '{self.model}' not found: set GEMINI_MODEL in your secrets"
        if status in (401, 403) or (status == 400 and "api key" in message.lower()):
            return f"Gemini refused the API key or the feature for this key ({message or status})"
        if status >= 500:
            return "Gemini is temporarily unavailable"
        return f"Gemini rejected the request ({message or status})"


def parse_json_loose(text: str):
    t = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    starts = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    ends = [i for i in (t.rfind("}"), t.rfind("]")) if i >= 0]
    if starts and ends and min(starts) < max(ends):
        try:
            return json.loads(t[min(starts): max(ends) + 1])
        except ValueError:
            pass
    raise LLMError("Gemini did not answer in JSON")


def _as_int(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _clean_subtitle(series: str, volume: int, raw: str) -> str:
    sub = (raw or "").strip()
    if not sub:
        return ""
    for v in ws.series_variants(series):
        sub = re.sub(rf"^\s*{re.escape(v)}\s*[-:,–—]?\s*", "", sub, flags=re.I)
    sub = re.sub(rf"^\s*{re.escape(series)}\s*[-:,–—]?\s*", "", sub, flags=re.I)
    sub = re.sub(rf"^\s*(?:tome|vol(?:ume)?|t|n°|#)\.?\s*0*{volume}\b\s*[-:,–—]?\s*", "", sub, flags=re.I)
    return sub.strip(" -:,–—")


def format_snippets(snippets: Iterable[dict], max_chars: int = 120000, per_page_chars: int = 25000) -> str:
    """Pack page texts within budget while preventing any single page from starving others."""
    blocks, size = [], 0
    for i, r in enumerate(snippets, 1):
        body = (r.get("snippet") or "")[:per_page_chars]
        block = f"[{i}] {r.get('title', '')} ({r.get('url', '')})\n{body}\n"
        if size + len(block) > max_chars:
            remaining = max_chars - size
            if remaining > 500:
                blocks.append(block[:remaining])
            break
        blocks.append(block)
        size += len(block)
    return "\n".join(blocks)


def _year_near_quote(norm_text: str, norm_quote: str, year: str) -> bool:
    if year in norm_quote:
        return True
    idx = norm_text.find(norm_quote)
    if idx < 0:
        return False
    # Handle tables grouped under a year header (e.g. "## 2025")
    context = norm_text[max(0, idx - 600): idx + len(norm_quote) + 120]
    return year in context


def verify_items(items, volumes: Optional[Iterable[int]], source_text: str, series: str = "") -> List[dict]:
    """Keep only what the given text proves (ISBN-10 converted to ISBN-13 when French-prefixed)."""
    allowed = set(volumes) if volumes is not None else None
    digits_text = re.sub(r"[^0-9Xx]", "", source_text.upper())
    norm_text = ws.normalize(source_text)
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        volume = _as_int(item.get("volume"))
        if volume is None or not 1 <= volume <= 999 or (allowed is not None and volume not in allowed):
            continue

        raw_isbn = ws.clean_isbn(str(item.get("isbn") or ""))
        isbn = ""
        if raw_isbn:
            cand13 = ws.to_isbn13(raw_isbn)
            if cand13 and cand13.startswith(ws.FRENCH_PREFIXES) and raw_isbn in digits_text:
                isbn = cand13

        quote = str(item.get("quote") or "").strip()
        norm_quote = ws.normalize(quote)
        quote_ok = bool(norm_quote) and norm_quote in norm_text

        date_text = ws.parse_french_date(str(item.get("date") or ""))
        if date_text and not (quote_ok and _year_near_quote(norm_text, norm_quote, date_text[:4])):
            date_text = ""

        raw_title = str(item.get("subtitle") or item.get("title") or "").strip()
        subtitle = ""
        if raw_title and len(raw_title) <= 100 and ws.normalize(raw_title) in norm_text:
            subtitle = _clean_subtitle(series, volume, raw_title) if series else raw_title

        if isbn or date_text or subtitle:
            out.append(
                {
                    "volume": volume,
                    "isbn": isbn,
                    "date": date_text,
                    "subtitle": subtitle,
                    "quote": quote if quote_ok else "",
                    "source": "Gemini (snippets)",
                }
            )
    return out


def _items_of(data) -> list:
    if isinstance(data, dict):
        return data.get("volumes") or []
    return data if isinstance(data, list) else []


def series_prompt(
    series: str,
    publisher: str,
    text: str,
    target_volumes: Optional[List[int]] = None,
) -> str:
    editor = f", éditeur {publisher}" if publisher else ""
    scope = (
        f"Concentre-toi sur les tomes manquants ou à venir (notamment : {', '.join(map(str, target_volumes))}) "
        "ainsi que tout nouveau tome annoncé."
        if target_volumes
        else "Relève TOUS les tomes de l'édition française principale (collection standard) qui apparaissent dans les extraits, y compris les tomes à paraître."
    )
    return (
        f"Tu lis des extraits de pages web sur la série de manga « {series} » (édition française{editor}).\n"
        f"{scope}\n"
        "Règles strictes :\n"
        "- Utilise UNIQUEMENT les extraits ci-dessous. N'invente rien : mets null si absent.\n"
        "- Ne retiens que l'édition française (ISBN commençant par 978-2, 979-10, ou ISBN-10 commençant par 2-). Ignore les éditions japonaises ou anglaises.\n"
        "- Ignore les coffrets, intégrales, éditions collector ou spéciales, romans, artbooks, fanbooks, guides.\n"
        '- "subtitle" est UNIQUEMENT le sous-titre propre du tome (null si le titre est juste "<Série> - Tome N").\n'
        '- "quote" est une ligne ou phrase copiée mot pour mot depuis un extrait, prouvant l\'ISBN ou la date.\n'
        "- Les dates françaises sont au format JJ/MM/AAAA (ex: 04/07/2024 = 2024-07-04). Donne AAAA-MM-JJ (ou AAAA-MM si seul le mois est connu).\n"
        'Réponds uniquement en JSON : {"volumes":[{"volume":1,"subtitle":null,"isbn":"978...","date":"2000-06-07","quote":"..."}]}\n\n'
        f"EXTRAITS :\n{text}"
    )


def extract_series(
    client,
    series: str,
    snippets: List[dict],
    publisher: str = "",
    target_volumes: Optional[List[int]] = None,
) -> List[dict]:
    text = format_snippets(snippets, max_chars=120000, per_page_chars=25000)
    if not text:
        return []
    raw, _ = client.generate(series_prompt(series, publisher, text, target_volumes), grounded=False)
    return verify_items(_items_of(parse_json_loose(raw)), None, text, series=series)


def identify_prompt(isbn: str, text: str) -> str:
    return (
        f"Voici des extraits de résultats de recherche web sur le livre dont l'ISBN est {isbn}.\n"
        "Identifie ce livre d'après ces extraits UNIQUEMENT : titre, série (si c'est un tome de manga ou de BD), "
        "numéro de tome, éditeur. N'invente rien : mets null quand l'information n'y est pas.\n"
        '"quote" est une phrase copiée mot pour mot depuis un extrait où figure cet ISBN.\n'
        'Réponds uniquement en JSON : {"title":"...","series":"...","volume":12,"publisher":"...","quote":"..."}\n\n'
        f"EXTRAITS :\n{text}"
    )


def identify_isbn(client, isbn: str, snippets: List[dict]) -> Optional[dict]:
    text = format_snippets(snippets, max_chars=20000, per_page_chars=10000)
    if not text or isbn not in re.sub(r"\D", "", text):
        return None
    raw, _ = client.generate(identify_prompt(isbn, text), grounded=False)
    data = parse_json_loose(raw)
    if not isinstance(data, dict):
        return None
    norm_text = ws.normalize(text)

    def grounded_field(name: str) -> str:
        value = str(data.get(name) or "").strip()
        return value if value and len(value) <= 120 and ws.normalize(value) in norm_text else ""

    out = {
        "title": grounded_field("title"),
        "series": grounded_field("series"),
        "publisher": grounded_field("publisher"),
        "volume": _as_int(data.get("volume")),
    }
    if not (out["title"] or out["series"]):
        return None
    return out
