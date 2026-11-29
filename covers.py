"""
covers.py - find missing covers on the web, by ISBN, for review
===============================================================
Order of preference:
  1. Google Books by ISBN (lookup.lookup_isbn, free)
  2. Open Library by ISBN (browser-side fallback)
  3. This module: Tavily image search (1-2 credits per ISBN, user review required)
"""
from __future__ import annotations

import re
from typing import Callable, Dict, List, Optional

import websearch as ws
from websearch import SearchError, normalize

BAD_HINTS = (
    "logo", "icon", "sprite", "banner", "avatar", "pixel", "favicon", "placeholder",
    "spinner", "badge", "payment", "flag", "button", "header", "footer", "social", "newsletter",
)
GOOD_HINTS = ("cover", "couverture", "jaquette", "visuel", "produit", "product", "packshot")
LIKELY_SCORE = 3


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def score_image(url: str, description: str, isbn: str, series: str = "", volume: Optional[int] = None) -> Optional[int]:
    low = url.lower()
    if not low.startswith("https://") or re.search(r"\.(svg|gif|ico)(\?|$)", low):
        return None
    blob = f"{low} {(description or '').lower()}"
    if any(h in blob for h in BAD_HINTS):
        return None
    score = 0
    if isbn in _digits(url):
        score += 3
    if isbn in _digits(description or ""):
        score += 2
    if any(h in blob for h in GOOD_HINTS):
        score += 2
    if series and ws.contains_series(blob, series):
        score += 2
    if volume and re.search(rf"(?:tome|vol(?:ume)?|t)[ \-_.]?0*{volume}(?!\d)", blob):
        score += 1
    return score


def _page_matches_title(page: dict, series: str, volume: Optional[int]) -> bool:
    if not series or not volume:
        return False
    text = f"{page.get('title', '')} {page.get('text', '')}"
    return ws.contains_series(text, series) and ws.volumes_mentioned(text, series) == {volume}


def candidates_from(data: dict, isbn: str, series: str = "", volume: Optional[int] = None) -> List[dict]:
    found: Dict[str, dict] = {}

    def add(url, description, page, tied, match):
        score = score_image(url, description, isbn, series, volume)
        if score is None:
            return
        score += (1 if tied else 0) + (2 if match == "isbn" else 0)
        if url not in found or score > found[url]["score"]:
            found[url] = {"url": url, "page": page, "description": description, "score": score, "match": match}

    for page in data.get("pages", []):
        page_text = f"{page.get('title', '')} {page.get('text', '')}"
        names_isbn = isbn in _digits(page_text)
        multi_vol_page = bool(series and len(ws.volumes_mentioned(page_text, series)) > 1)
        if names_isbn or _page_matches_title(page, series, volume):
            for img in page.get("images", []):
                img_blob = f"{img['url']} {img.get('description', '')}".lower()
                img_has_isbn = isbn in _digits(img_blob)
                img_has_vol = bool(volume and re.search(rf"(?:tome|vol(?:ume)?|t)[ \-_.]?0*{volume}(?!\d)", img_blob))
                # On multi-volume listing pages, only prove ISBN match if the image itself carries ISBN or volume
                if names_isbn and (not multi_vol_page or img_has_isbn or img_has_vol):
                    match = "isbn"
                else:
                    match = "title"
                add(img["url"], img.get("description", ""), page.get("url", ""), True, match)

    for img in data.get("images", []):
        if isbn in _digits(img["url"]) or isbn in _digits(img.get("description", "")):
            add(img["url"], img.get("description", ""), "", False, "isbn")

    return sorted(found.values(), key=lambda c: (-(c["match"] == "isbn"), -c["score"]))


def is_proven(candidates: List[dict]) -> bool:
    """Only auto-select in the review UI when the edition is proven by the ISBN."""
    return bool(candidates) and candidates[0]["match"] == "isbn" and candidates[0]["score"] >= LIKELY_SCORE


def find_cover(isbn: str, series: str, volume: Optional[int], search_images: Callable[[str], dict]) -> List[dict]:
    first = " ".join(p for p in (isbn, series, f"tome {volume}" if volume else "", "manga couverture") if p)
    candidates = candidates_from(search_images(first), isbn, series, volume)
    if series and volume and not any(c["match"] == "isbn" for c in candidates):
        second = f"{series} tome {volume} manga couverture édition française"
        merged = {c["url"]: c for c in candidates}
        for c in candidates_from(search_images(second), isbn, series, volume):
            if c["url"] not in merged or c["score"] > merged[c["url"]]["score"]:
                merged[c["url"]] = c
        candidates = sorted(merged.values(), key=lambda c: (-(c["match"] == "isbn"), -c["score"]))
    return candidates[:3]


def find_covers(
    rows: List[dict],
    search_images: Callable[[str], dict],
    max_lookups: int = 10,
    progress: Optional[Callable[[str], None]] = None,
) -> Dict[str, object]:
    say = progress or (lambda msg: None)
    items, error, searched = [], "", 0
    for row in rows[:max_lookups]:
        say(f"{row['series']} {row['volume']}: ISBN {row['isbn']}")
        try:
            candidates = find_cover(row["isbn"], row["series"], row["volume"], search_images)
        except SearchError as exc:
            error = str(exc)
            say(f"Search stopped: {exc}")
            break
        searched += 1
        items.append({"row": row, "candidates": candidates})
    return {"items": items, "error": error, "searched": searched}
