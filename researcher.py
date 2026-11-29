"""
researcher.py - 3-tier French series research
=============================================
  Tier 1 (free): French Wikipedia official MediaWiki API (volume tables)
  Tier 2 (free): BnF SRU (unimarcXchange) + Google Books (ISBNs, authors, publishers, covers)
  Tier 3 (paid): Tavily + Gemini ONLY for gaps, upcoming volumes, or series absent from Tier 1/2.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import lookup as lk
import publishers as pubs
import websearch as ws
from llm import LLMError

SAFE_LEVELS = ("cross-checked", "sourced", "announced")


@dataclass
class ResearchReport:
    queries: int = 0
    pages: int = 0
    llm_calls: int = 0
    wiki_volumes: int = 0
    catalog_volumes: int = 0
    search_error: str = ""
    llm_error: str = ""
    warnings: List[str] = field(default_factory=list)
    urls: List[str] = field(default_factory=list)
    publisher_scope: str = ""  # registered publisher whose site(s) were searched
    publisher_fallback: bool = False  # True when the publisher's site gave nothing and the open web was used


def queries_for(
    series: str,
    publisher: str = "",
    look_ahead: bool = True,
    known_total: int = 0,
    missing_volumes: Optional[List[int]] = None,
) -> List[str]:
    """Build targeted queries when most volumes are already known, or broad queries for unknown series."""
    p = f" {publisher}" if publisher else ""
    if known_total >= 4:
        out = [f'"{series}" "tome {known_total + 1}" OR "tome {known_total + 2}" manga sortie France{p}']
        if look_ahead:
            out.append(f'"{series}" prochain tome date de sortie France ISBN{p}')
        if missing_volumes:
            sample = " OR ".join(f'"tome {v}"' for v in missing_volumes[:4])
            out.append(f'"{series}" ({sample}) ISBN manga France{p}')
        return out

    out = [
        f'"{series}" liste des tomes édition française ISBN{p}',
        f'"{series}" manga tomes dates de sortie France{p}',
    ]
    if look_ahead:
        out.append(f'"{series}" prochain tome date de sortie France{p}')
    return out


def _digits(text: str) -> str:
    return re.sub(r"[^0-9Xx]", "", (text or "").upper())


def _contains_isbn(text: str, isbn13: str) -> bool:
    if not isbn13:
        return False
    if isbn13 in _digits(text):
        return True
    return isbn13 in ws.find_isbns(text, allow_isbn10=True, french_only=False)


def near_volume(text: str, isbn: str, volume: int, window: int = 160) -> bool:
    """Is `isbn` written next to `volume` in Markdown/text without crossing into another volume?"""
    if not text or not isbn:
        return False
    # Check line-by-line first (ideal for Markdown tables: "| 12 | ... | 978-2-... |")
    for line in text.splitlines():
        if _contains_isbn(line, isbn):
            if "|" in line:
                cells = [c.strip() for c in line.split("|")]
                if any(re.fullmatch(rf"(?:tome\s*)?0*{volume}", c, re.I) for c in cells):
                    return True
                if re.search(rf"(?:tome|vol(?:ume)?\.?|t|n°|#)\s*0*{volume}(?!\d)", line, re.I):
                    return True
                # Inside a table row that has another explicit volume cell -> do not bleed across rows
                if any(re.fullmatch(r"0*\d{1,3}", c) for c in cells):
                    return False

    pattern = r"[-\s]?".join(isbn)
    for m in re.finditer(pattern, text):
        before = text[max(0, m.start() - window): m.start()]
        after = text[m.end(): m.end() + 60]
        # Stop scanning before an earlier volume marker to prevent bleeding from Tome N-1
        markers = list(re.finditer(r"(?:tome|vol(?:ume)?\.?|t|n°|#)\s*0*(\d{1,4})(?!\d)", before, re.I))
        if markers:
            last_m = markers[-1]
            if int(last_m.group(1)) == volume:
                return True
            before = before[last_m.end():]
        if re.search(rf"(?:tome|vol(?:ume)?\.?|t|n°|#)\s*0*{volume}(?!\d)", before + " " + after, re.I):
            return True
        if re.search(rf"(?:^|\n|\|)\s*0*{volume}(?:\s*\||\s+|$)", before[-60:]):
            return True
    return False


def _interleave_by_query(batches: List[List[dict]]) -> List[dict]:
    """Round-robin merge across query result lists so Query 1 never starves Queries 2 & 3."""
    merged, seen = [], set()
    max_len = max((len(b) for b in batches), default=0)
    for idx in range(max_len):
        for batch in batches:
            if idx < len(batch):
                item = batch[idx]
                url = item.get("url", "")
                if url not in seen:
                    seen.add(url)
                    merged.append(item)
    return merged


def _make_record(
    series: str,
    volume: int,
    item: dict,
    publisher: str,
    author: str,
    supports: List[str],
    assoc: List[str],
    today: Optional[date],
    extra: Optional[dict] = None,
) -> dict:
    extra = extra or {}
    subtitle = item.get("subtitle", "") or extra.get("subtitle", "")
    date_text = item.get("date", "") or extra.get("date", "")
    isbn = item.get("isbn", "") or extra.get("isbn", "")
    if isbn:
        confidence = "cross-checked" if len(assoc) >= 2 else "sourced" if assoc else "unverified"
    elif date_text and ws.is_upcoming(date_text, today):
        confidence = "announced"
    else:
        confidence = "unverified"
    urls = list(dict.fromkeys(assoc or supports or ([extra["evidence"]] if extra.get("evidence") else [])))
    return {
        "source": extra.get("source") or "Tavily + Gemini",
        "title": f"{series} - Tome {volume}" + (f" : {subtitle}" if subtitle else ""),
        "subtitle": subtitle,
        "authors": author or extra.get("authors", ""),
        "publisher": publisher or extra.get("publisher", ""),
        "date": date_text,
        "isbn": isbn,
        "cover": extra.get("cover", ""),
        "volume": volume,
        "ebook": False,
        "oneshot": False,
        "confidence": confidence,
        "sources": ["web", "gemini"],
        "evidence": urls[0] if urls else "",
        "evidence_urls": urls,
        "quote": item.get("quote", ""),
        "supporting_results": len(assoc),
        "upcoming": ws.is_upcoming(date_text, today),
    }


def _search_pages(
    search: Callable[..., List[dict]],
    queries: List[str],
    series: str,
    report: ResearchReport,
    say: Callable[[str], None],
    domains: Tuple[str, ...] = (),
) -> List[List[dict]]:
    """Run queries (optionally restricted to some domains); keep only pages that mention the series."""
    batches: List[List[dict]] = []
    scope = f" [{', '.join(domains)}]" if domains else ""
    for query in queries:
        say(f"Tavily{scope}: {query}")
        try:
            results = search(query, list(domains)) if domains else search(query)
        except ws.SearchError as exc:
            report.search_error = str(exc)
            say(f"Search stopped: {exc}")
            break
        report.queries += 1
        kept = []
        for r in results:
            text = r.get("raw") or r.get("snippet") or ""
            if ws.contains_series(f"{r.get('title', '')} {text}", series):
                kept.append({"title": r.get("title", ""), "url": r.get("url", ""), "snippet": text})
        batches.append(kept)
    return batches


def _merge_free_sources(
    series: str,
    author: str,
    publisher: str,
    wiki_records: List[dict],
    catalog_records: List[dict],
    today: Optional[date],
) -> Dict[int, dict]:
    """Combine Wikipedia + BnF + Google Books per volume number."""
    by_vol: Dict[int, List[dict]] = defaultdict(list)
    for r in wiki_records + catalog_records:
        v = r.get("volume")
        if v and 1 <= int(v) <= 999:
            by_vol[int(v)].append(r)

    inferred_author = author or lk.most_common_author(catalog_records)
    inferred_pub = publisher or next((r["publisher"] for r in catalog_records if r.get("publisher")), "")

    merged: Dict[int, dict] = {}
    for vol, group in sorted(by_vol.items()):
        best = lk.pick_best_per_volume(group)[0]
        wiki_hit = any(r.get("source") == "Wikipedia FR" for r in group)
        bnf_hit = any(r.get("source") == "BnF" for r in group)
        gb_hit = any(r.get("source") == "Google Books" for r in group)
        sources_used = [s for s, flag in (("Wikipedia FR", wiki_hit), ("BnF", bnf_hit), ("Google Books", gb_hit)) if flag]

        isbn = best.get("isbn", "")
        date_text = best.get("date", "")
        # Cross-checked when 2 independent sources agree on the ISBN (or Wikipedia + BnF/GB)
        same_isbn_sources = {r.get("source") for r in group if r.get("isbn") and r.get("isbn") == isbn}
        if isbn:
            confidence = "cross-checked" if len(same_isbn_sources) >= 2 else "sourced"
        elif date_text and ws.is_upcoming(date_text, today):
            confidence = "announced"
        else:
            confidence = "unverified"

        sub = best.get("subtitle", "")
        title = best.get("title") or (f"{series} - Tome {vol}" + (f" : {sub}" if sub else ""))
        # Normalize generic Wikipedia/BnF titles cleanly
        if wiki_hit and sub:
            title = f"{series} - Tome {vol} : {sub}"
        elif not title or not ws.contains_series(title, series):
            title = f"{series} - Tome {vol}"

        merged[vol] = {
            "source": " + ".join(sources_used) or best.get("source", ""),
            "title": title,
            "subtitle": sub,
            "authors": best.get("authors") or inferred_author,
            "publisher": best.get("publisher") or inferred_pub,
            "date": date_text,
            "isbn": isbn,
            "cover": best.get("cover", ""),
            "volume": vol,
            "ebook": False,
            "oneshot": bool(best.get("oneshot")),
            "confidence": confidence,
            "sources": sources_used,
            "evidence": best.get("evidence", ""),
            "evidence_urls": [best["evidence"]] if best.get("evidence") else [],
            "quote": "",
            "supporting_results": len(same_isbn_sources),
            "upcoming": ws.is_upcoming(date_text, today),
        }
    return merged


def research_series(
    series: str,
    search: Optional[Callable[[str], List[dict]]],
    extractor: Optional[Callable[[str, List[dict], str, Optional[List[int]]], List[dict]]],
    publisher: str = "",
    author: str = "",
    look_ahead: bool = True,
    known_volumes: Optional[Iterable[int]] = None,
    known_total: int = 0,
    progress: Optional[Callable[[str], None]] = None,
    today: Optional[date] = None,
    use_free_sources: bool = True,
    wiki_fn: Optional[Callable[[str, List[str]], Tuple[List[dict], List[str]]]] = None,
    catalog_fn: Optional[Callable[[str, str, List[str]], List[dict]]] = None,
    restrict_to_publisher: bool = True,
) -> Tuple[List[dict], ResearchReport]:
    say = progress or (lambda msg: None)
    report = ResearchReport()

    wiki_records: List[dict] = []
    catalog_records: List[dict] = []
    wiki_urls: List[str] = []

    if use_free_sources:
        say("Wikipedia FR: checking volume tables...")
        if wiki_fn is not None:
            wiki_records, wiki_urls = wiki_fn(series, report.warnings)
        else:
            wiki_records, wiki_urls = lk.wiki_search_series(series, warnings=report.warnings)
        report.wiki_volumes = len({r["volume"] for r in wiki_records})

        say("BnF + Google Books: checking French catalog...")
        if catalog_fn is not None:
            catalog_records = catalog_fn(series, author, report.warnings)
        else:
            catalog_records, _ = lk.search_series(series, author, also_bnf=True, warnings=report.warnings)
        report.catalog_volumes = len({r["volume"] for r in catalog_records})

    merged = _merge_free_sources(series, author, publisher, wiki_records, catalog_records, today)
    report.urls.extend(wiki_urls)

    # Determine gaps and expected next volumes
    known_set = set(known_volumes or ()) | set(merged.keys())
    top_vol = max(known_total, max(known_set, default=0))
    missing_gaps = [v for v in range(1, top_vol + 1) if v not in merged or not merged[v].get("isbn")]
    target_vols = missing_gaps[:8] + ([top_vol + 1, top_vol + 2] if top_vol > 0 else [])

    # Tier 3: Tavily + Gemini (focused on gaps/upcoming if free sources already found the series)
    if search is not None and extractor is not None:
        inferred_pub = publisher or next((r["publisher"] for r in merged.values() if r.get("publisher")), "")
        query_args = dict(look_ahead=look_ahead, known_total=len(merged), missing_volumes=missing_gaps)
        known_pub = pubs.resolve(inferred_pub) if restrict_to_publisher else None
        if known_pub:
            # Search only the publisher's own site(s); the publisher name is no longer needed in the query
            report.publisher_scope = known_pub.name
            per_query_results = _search_pages(
                search, queries_for(series, "", **query_args), series, report, say, known_pub.domains
            )
            if not any(per_query_results) and not report.search_error:
                report.publisher_fallback = True
                say(f"Nothing on the {known_pub.name} site: falling back to the open web")
                per_query_results = _search_pages(
                    search, queries_for(series, inferred_pub, **query_args), series, report, say
                )
        else:
            per_query_results = _search_pages(
                search, queries_for(series, inferred_pub, **query_args), series, report, say
            )

        evidence = _interleave_by_query(per_query_results)
        report.pages = len(evidence)
        report.urls.extend(e["url"] for e in evidence if e.get("url") and e["url"] not in report.urls)

        if evidence:
            say(f"Gemini: reading {len(evidence)} page(s)")
            try:
                report.llm_calls += 1
                try:
                    items = extractor(series, evidence, inferred_pub, target_vols or None)
                except TypeError:
                    items = extractor(series, evidence, inferred_pub)
            except LLMError as exc:
                report.llm_error = str(exc)
                say(f"Gemini stopped: {exc}")
                items = []

            by_volume: Dict[int, List[dict]] = defaultdict(list)
            for item in items:
                by_volume[item["volume"]].append(item)

            for vol, candidates in sorted(by_volume.items()):
                best_rank, best_rec = None, None
                for item in candidates:
                    if item.get("isbn"):
                        supports = [e["url"] for e in evidence if _contains_isbn(e["snippet"], item["isbn"])]
                        assoc = [e["url"] for e in evidence if near_volume(e["snippet"], item["isbn"], vol)]
                    else:
                        supports, assoc = [], []
                    rec = _make_record(series, vol, item, inferred_pub, author, supports, assoc, today, merged.get(vol))
                    rank = (bool(rec["isbn"]), len(assoc), len(supports), bool(rec["date"]))
                    if best_rank is None or rank > best_rank:
                        best_rank, best_rec = rank, rec

                if best_rec:
                    if vol not in merged:
                        merged[vol] = best_rec
                    else:
                        cur = merged[vol]
                        # Only upgrade empty fields from Tavily/Gemini; keep free/authoritative data intact
                        if not cur.get("isbn") and best_rec.get("isbn"):
                            cur["isbn"] = best_rec["isbn"]
                            cur["confidence"] = best_rec["confidence"]
                            cur["evidence"] = best_rec["evidence"]
                        if not cur.get("date") and best_rec.get("date"):
                            cur["date"] = best_rec["date"]
                            cur["upcoming"] = best_rec["upcoming"]
                        if not cur.get("subtitle") and best_rec.get("subtitle"):
                            cur["subtitle"] = best_rec["subtitle"]
                            cur["title"] = f"{series} - Tome {vol} : {best_rec['subtitle']}"
                        if not cur.get("quote") and best_rec.get("quote"):
                            cur["quote"] = best_rec["quote"]

    return [merged[v] for v in sorted(merged)], report


# ============================================================ review proposals
def diff_against_shelf(s: dict, records: List[dict]) -> List[dict]:
    """Compare researched records against a shelf entry without ever overwriting existing fields."""
    proposals = []
    for rec in records:
        v = rec["volume"]
        row = s["catalog"].get(v) or s["owned"].get(v) or s["upcoming"].get(v)
        if row is None:
            proposals.append(dict(rec, action="add", fills=[]))
            continue
        generic = f"{s['title']} - Tome {v}"
        fills = []
        if rec.get("isbn") and not (row.get("isbn") or "").strip():
            fills.append("isbn")
        if rec.get("date") and not (row.get("date") or "").strip():
            fills.append("date")
        if rec.get("cover") and not (row.get("cover") or "").strip():
            fills.append("cover")
        if rec.get("subtitle") and (row.get("title") or "").strip() in ("", generic):
            fills.append("title")
        if fills:
            proposals.append(dict(rec, action="fill", fills=fills))
    return proposals


# ================================================================== ISBN page
def identify_isbn_web(
    isbn: str,
    search: Callable[[str], List[dict]],
    identifier: Callable[[str, List[dict]], Optional[dict]],
) -> Tuple[Optional[dict], List[str]]:
    results = search(f"ISBN {isbn} livre manga")
    evidence = [
        {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("raw") or r.get("snippet") or ""}
        for r in results
    ]
    evidence = [e for e in evidence if _contains_isbn(f"{e['title']} {e['snippet']}", isbn)]
    if not evidence:
        return None, []
    return identifier(isbn, evidence), [e["url"] for e in evidence]