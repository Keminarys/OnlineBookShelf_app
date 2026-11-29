"""
publishers.py - registry of French manga publishers and their official websites
================================================================================
Used to restrict the Tavily web search to the right publisher's site(s).

To add a publisher later, add ONE line to the list at the bottom of this file:

    register("Delcourt", domains=["delcourt.fr"], aliases=["Delcourt Tonkam", "Tonkam"])

`aliases` are the spellings that can appear in the "publisher" column of your sheet
(matching ignores case, accents, punctuation, and works on whole words:
"Éditions Glénat Manga" matches the alias "glenat").
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

from websearch import normalize


@dataclass(frozen=True)
class Publisher:
    name: str
    domains: Tuple[str, ...]
    aliases: Tuple[str, ...] = ()


PUBLISHERS: Dict[str, Publisher] = {}


def register(name: str, domains: Iterable[str], aliases: Iterable[str] = ()) -> Publisher:
    pub = Publisher(name=name, domains=tuple(domains), aliases=tuple(aliases))
    PUBLISHERS[normalize(name)] = pub
    return pub


def names() -> List[str]:
    return sorted(p.name for p in PUBLISHERS.values())


def resolve(raw: str) -> Optional[Publisher]:
    """Map a free-text publisher ('Glénat Manga', 'Ki-oon') to a registered publisher, else None."""
    padded = f" {normalize(raw)} "
    if not padded.strip():
        return None
    best, best_len = None, 0
    for pub in PUBLISHERS.values():
        for alias in (pub.name, *pub.aliases):
            a = normalize(alias)
            if a and f" {a} " in padded and len(a) > best_len:
                best, best_len = pub, len(a)
    return best


# ------------------------------------------------------------------ registry
# Domains: check each one once in your browser (sites sometimes move).
register("Glénat", ["glenat.com"], aliases=["Glénat Manga", "Éditions Glénat"])
register("Kaze", ["kaze-manga.fr"], aliases=["Kazé", "Kazé Manga"])
register("Kana", ["kana.fr"], aliases=["Éditions Kana", "Dargaud Kana"])
register("Kurokawa", ["kurokawa.fr"])
register("Ki-oon", ["ki-oon.com"], aliases=["Kioon"])
# Kazé's manga label became Crunchyroll in France, so both sites are searched
register("Crunchyroll", ["crunchyroll.com", "kaze-manga.fr"], aliases=["Crunchyroll Manga"])
register("Pika", ["pika.fr"], aliases=["Pika Édition", "Pika Edition"])
register("Panini", ["panini.fr"], aliases=["Panini Manga", "Panini Comics"])