"""
sheets.py - Google Sheet persistence (gspread + service account)
=================================================================
Compatible with the 4-tab layout: series | catalog | collection | checks.
All multi-row updates use batch_update / append_rows to stay within API limits.
"""
import re
import unicodedata

import gspread
import streamlit as st

from websearch import is_upcoming

SERIES_TAB = "series"
CATALOG_TAB = "catalog"
COLLECTION_TAB = "collection"
CHECKS_TAB = "checks"

SERIES_HEADERS = ["title", "author", "nb_volumes"]
VOLUME_HEADERS = [
    "series", "volume", "title", "author", "publisher", "date", "isbn", "cover",
]
CHECKS_HEADERS = ["series", "checked_at"]
TAB_HEADERS = {
    CHECKS_TAB: CHECKS_HEADERS,
    SERIES_TAB: SERIES_HEADERS,
    CATALOG_TAB: VOLUME_HEADERS,
    COLLECTION_TAB: VOLUME_HEADERS,
}
ISBN_COLUMN = "G"


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def to_int(value, default=0):
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return default


def is_configured() -> bool:
    try:
        return "SHEET_ID" in st.secrets and "gcp_service_account" in st.secrets
    except Exception:
        return False


@st.cache_resource
def _client():
    creds = dict(st.secrets["gcp_service_account"])
    return gspread.service_account_from_dict(creds)


def _worksheet(name: str):
    headers = TAB_HEADERS[name]
    book = _client().open_by_key(st.secrets["SHEET_ID"])
    try:
        return book.worksheet(name)
    except gspread.WorksheetNotFound:
        ws = book.add_worksheet(title=name, rows=1000, cols=len(headers))
        ws.update(values=[headers], range_name="A1")
        if name in (CATALOG_TAB, COLLECTION_TAB):
            ws.format(f"{ISBN_COLUMN}:{ISBN_COLUMN}", {"numberFormat": {"type": "TEXT"}})
        return ws


@st.cache_data(ttl=30, show_spinner=False)
def load_series():
    return _worksheet(SERIES_TAB).get_all_records(numericise_ignore=["all"])


@st.cache_data(ttl=30, show_spinner=False)
def load_catalog():
    return _worksheet(CATALOG_TAB).get_all_records(numericise_ignore=["all"])


@st.cache_data(ttl=30, show_spinner=False)
def load_collection():
    return _worksheet(COLLECTION_TAB).get_all_records(numericise_ignore=["all"])


@st.cache_data(ttl=30, show_spinner=False)
def load_checks() -> dict:
    return {
        norm(r.get("series", "")): r.get("checked_at", "")
        for r in _worksheet(CHECKS_TAB).get_all_records(numericise_ignore=["all"])
    }


def _clear_caches():
    load_series.clear()
    load_catalog.clear()
    load_collection.clear()
    load_checks.clear()


def _rows_by_series(rows):
    out = {}
    for row in rows:
        vol = to_int(row.get("volume"), default=None)
        if vol is None or not row.get("series"):
            continue
        out.setdefault(norm(row["series"]), {}).setdefault(vol, row)
    return out


def build_bookshelf():
    owned = _rows_by_series(load_collection())
    catalog = _rows_by_series(load_catalog())
    shelf = []
    for s_row in load_series():
        title = (s_row.get("title") or "").strip()
        if not title:
            continue
        key = norm(title)
        o = owned.get(key, {})
        all_catalog = catalog.get(key, {})
        coming = {v: r for v, r in all_catalog.items() if is_upcoming(r.get("date", ""))}
        released = {v: r for v, r in all_catalog.items() if v not in coming}
        nb = to_int(s_row.get("nb_volumes"))
        total = max(nb, max(o, default=0), max(released, default=0))
        shelf.append(
            {
                "title": title,
                "author": s_row.get("author", ""),
                "nb": nb,
                "total": total,
                "owned": o,
                "catalog": released,
                "upcoming": {v: r for v, r in coming.items() if v not in o},
            }
        )
    shelf.sort(key=lambda x: x["title"].lower())
    return shelf


def add_series(title: str, author: str, nb_volumes: int) -> bool:
    ws = _worksheet(SERIES_TAB)
    existing = {norm(r[0]) for r in ws.get_all_values()[1:] if r}
    if norm(title) in existing:
        return False
    ws.append_row([title.strip(), author.strip(), int(nb_volumes)], value_input_option="RAW")
    _clear_caches()
    return True


def update_nb_volumes(title: str, nb_volumes: int) -> bool:
    ws = _worksheet(SERIES_TAB)
    for i, row in enumerate(ws.get_all_values()[1:], start=2):
        if row and norm(row[0]) == norm(title):
            ws.update_cell(i, 3, int(nb_volumes))
            _clear_caches()
            return True
    return False


def delete_series(title: str) -> None:
    """Remove a series and all its volume/check rows across all tabs."""
    target = norm(title)
    for tab in (SERIES_TAB, CATALOG_TAB, COLLECTION_TAB, CHECKS_TAB):
        ws = _worksheet(tab)
        rows = ws.get_all_values()
        to_delete = [i for i, r in enumerate(rows[1:], start=2) if r and norm(r[0]) == target]
        for row_idx in reversed(to_delete):
            ws.delete_rows(row_idx)
    _clear_caches()


def _merge_row(existing: list, new: list, generic_title: str) -> list:
    merged = list(existing)
    for i in range(2, len(VOLUME_HEADERS)):
        current = str(existing[i]).strip()
        if i == 2 and current == generic_title:
            current = ""
        if not current and str(new[i]).strip():
            merged[i] = new[i]
    return merged


def upsert_volumes(series: str, records, tab: str = COLLECTION_TAB, fill_only: bool = False) -> dict:
    """Write volumes in two batched operations (one batch_update + one append_rows)."""
    ws = _worksheet(tab)
    values = ws.get_all_values()
    index = {}
    isbns = set()
    for i, row in enumerate(values[1:], start=2):
        row = row + [""] * (len(VOLUME_HEADERS) - len(row))
        vol = to_int(row[1], default=None)
        if vol is not None:
            index[(norm(row[0]), vol)] = (i, row)
        if row[6].strip():
            isbns.add(row[6].strip())

    updates = []
    new_rows = []
    counts = {"added": 0, "updated": 0, "skipped": 0}
    for rec in records:
        vol = int(rec["volume"])
        key = (norm(series), vol)
        isbn = (rec.get("isbn") or "").strip()
        row = [
            series, vol, rec.get("title", ""), rec.get("authors", ""), rec.get("publisher", ""),
            rec.get("date", ""), isbn, rec.get("cover", ""),
        ]
        if key in index:
            row_number, existing = index[key]
            merged = _merge_row(existing, row, f"{series} - Tome {vol}")
            if row_number and [str(c) for c in merged] != [str(c) for c in existing]:
                updates.append({"range": f"A{row_number}:H{row_number}", "values": [merged]})
                index[key] = (row_number, merged)
                if merged[6].strip():
                    isbns.add(merged[6].strip())
                counts["updated"] += 1
            else:
                counts["skipped"] += 1
        elif fill_only or (isbn and isbn in isbns):
            counts["skipped"] += 1
        else:
            new_rows.append(row)
            index[key] = (None, row)
            if isbn:
                isbns.add(isbn)
            counts["added"] += 1

    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    if new_rows:
        ws.append_rows(new_rows, value_input_option="RAW")
    if updates or new_rows:
        _clear_caches()
    return counts


def unmark_volumes(series: str, volumes) -> int:
    """Remove volumes from the user's owned collection tab."""
    target_series = norm(series)
    target_vols = {int(v) for v in volumes}
    if not target_vols:
        return 0
    ws = _worksheet(COLLECTION_TAB)
    rows = ws.get_all_values()
    to_delete = [
        i for i, r in enumerate(rows[1:], start=2)
        if r and norm(r[0]) == target_series and to_int(r[1], default=None) in target_vols
    ]
    for row_idx in reversed(to_delete):
        ws.delete_rows(row_idx)
    if to_delete:
        _clear_caches()
    return len(to_delete)


def set_checked(titles, when: str) -> None:
    ws = _worksheet(CHECKS_TAB)
    rows = {norm(r[0]): i for i, r in enumerate(ws.get_all_values()[1:], start=2) if r}
    updates, new_rows = [], []
    for title in titles:
        key = norm(title)
        if key in rows:
            updates.append({"range": f"B{rows[key]}", "values": [[when]]})
        else:
            new_rows.append([title, when])
    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    if new_rows:
        ws.append_rows(new_rows, value_input_option="RAW")
    if updates or new_rows:
        _clear_caches()


def rows_missing_cover(series_title: str = ""):
    key = norm(series_title)
    seen, out = set(), []
    for loader in (load_collection, load_catalog):
        for row in loader():
            isbn = (row.get("isbn") or "").strip()
            if (not key or norm(row.get("series", "")) == key) and isbn and not (row.get("cover") or "").strip() and isbn not in seen:
                seen.add(isbn)
                out.append({"series": row.get("series", ""), "volume": to_int(row.get("volume")), "isbn": isbn})
    return out


def fill_covers(covers: dict) -> int:
    written = 0
    for tab in (COLLECTION_TAB, CATALOG_TAB):
        ws = _worksheet(tab)
        updates = []
        for i, row in enumerate(ws.get_all_values()[1:], start=2):
            row = row + [""] * (len(VOLUME_HEADERS) - len(row))
            url = covers.get(row[6].strip())
            if url and not row[7].strip():
                updates.append({"range": f"H{i}", "values": [[url]]})
        if updates:
            ws.batch_update(updates, value_input_option="RAW")
            written += len(updates)
    if written:
        _clear_caches()
    return written
