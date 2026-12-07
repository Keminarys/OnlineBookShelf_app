"""
Manga tracker - v2

Two pages:
  1. Bookshelf   : your series (owned / released / coming, covers), find new series,
                   update one or batch-update series using Wikipedia FR + BnF + Google Books
                   first, then Tavily + Gemini for gaps/upcoming releases.
  2. Add by ISBN : in a shop, scan or type an ISBN to check ownership and add it.

Run: streamlit run app.py
"""
import hmac
import html
import re
from collections import Counter
from datetime import date

import streamlit as st
import zxingcpp
from PIL import Image, ImageOps

import covers
import llm
import lookup as lk
import publishers as pubs
import researcher as rs
import sheets as sh
import ui
import websearch as ws

st.set_page_config(page_title="Manga tracker", page_icon="📚", layout="centered", initial_sidebar_state="collapsed")

PAGES = ["📚 Bookshelf", "➕ Add by ISBN"]
MAX_SERIES_PER_RUN = 4
MAX_COVER_LOOKUPS = 15
MAX_WEB_COVERS = 10
SAFE = rs.SAFE_LEVELS

SHELF_CSS = """
<style>
.shelf{display:flex;flex-wrap:wrap;gap:10px;margin-top:.5rem}
.vol{width:88px;text-align:center;font-size:.75rem;line-height:1.3}
.frame{position:relative;width:88px;height:132px}
.frame.big{width:110px;height:165px}
.frame .nocover{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
  border:1px dashed rgba(128,128,128,.6);border-radius:4px;opacity:.6;font-size:1.2rem}
.frame img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;border-radius:4px}
.vol.owned .frame img{outline:3px solid #2e7d32;outline-offset:-1px}
.vol.missing .frame{filter:grayscale(1);opacity:.35}
.vol.soon .frame{opacity:.65;outline:2px dashed #b58900;outline-offset:-2px}
</style>
"""


# ----------------------------------------------------------------- generic
def get_secret(name: str, default: str = "") -> str:
    try:
        return str(st.secrets.get(name, default) or default)
    except Exception:
        return default


def check_password():
    expected = get_secret("APP_PASSWORD")
    if not expected or st.session_state.get("auth_ok"):
        return
    pwd = st.text_input("Password", type="password")
    if pwd:
        if hmac.compare_digest(pwd, expected):
            st.session_state["auth_ok"] = True
            st.rerun()
        else:
            st.error("Wrong password.")
    st.stop()


def flash(kind: str, message: str):
    st.session_state["flash"] = (kind, message)


def compress(numbers):
    nums = sorted(numbers)
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ", ".join(out)


def parse_ranges(text: str, limit: int = 500):
    nums = set()
    for part in re.split(r"[,\s;]+", (text or "").strip()):
        m = re.fullmatch(r"(\d{1,4})-(\d{1,4})", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            nums.update(range(min(a, b), max(a, b) + 1))
        elif part.isdigit():
            nums.add(int(part))
    return sorted(nums)[:limit]


def decode_barcode(image_file):
    """Return a valid ISBN-13 from a photo (handles phone EXIF rotation & large images)."""
    img = ImageOps.exif_transpose(Image.open(image_file)).convert("RGB")
    if max(img.size) > 1800:
        img.thumbnail((1800, 1800))
    for result in zxingcpp.read_barcodes(img):
        digits = re.sub(r"\D", "", result.text or "")
        m = re.search(r"97[89]\d{10}", digits)
        if m and lk.valid_isbn13(m.group(0)):
            return m.group(0)
    return None


def run_page(render):
    if not sh.is_configured():
        st.warning(
            "Google Sheet not configured: add SHEET_ID and [gcp_service_account] to your secrets "
            "(see secrets.toml.example)."
        )
        return
    try:
        render()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Error: {exc}")


def row_to_record(title: str, volume: int, row: dict) -> dict:
    return {
        "volume": volume,
        "title": row.get("title") or f"{title} - Tome {volume}",
        "authors": row.get("author", ""),
        "publisher": row.get("publisher", ""),
        "date": row.get("date", ""),
        "isbn": row.get("isbn", ""),
        "cover": row.get("cover", ""),
    }


# -------------------------------------------------------- cached API tools
@st.cache_data(ttl=24 * 3600, show_spinner=False)
def wiki_cached(series: str):
    warnings = []
    recs, urls = lk.wiki_search_series(series, warnings=warnings)
    return recs, urls, warnings


@st.cache_data(ttl=24 * 3600, show_spinner=False)
def catalog_cached(series: str, author: str, google_key: str):
    warnings = []
    recs, _ = lk.search_series(series, author, also_bnf=True, api_key=google_key or None, warnings=warnings)
    return recs, warnings


@st.cache_data(ttl=3600, show_spinner=False)
def lookup_isbn_cached(isbn: str, google_key: str):
    warnings = []
    rec = lk.lookup_isbn(isbn, use_bnf=True, api_key=google_key or None, warnings=warnings)
    return rec, warnings


@st.cache_data(ttl=7 * 24 * 3600, show_spinner=False)
def tavily_cached(query: str, api_key: str, raw: bool, domains: tuple = ()):
    return ws.TavilySearch(api_key, include_raw=raw, include_domains=domains).search(query)


@st.cache_data(ttl=7 * 24 * 3600, show_spinner=False)
def gemini_cached(prompt: str, grounded: bool, api_key: str, model: str):
    return llm.GeminiClient(api_key, model).generate(prompt, grounded)


@st.cache_data(ttl=30 * 24 * 3600, show_spinner=False)
def tavily_images_cached(query: str, api_key: str):
    return ws.TavilySearch(api_key).search_images(query)


class CachedGemini:
    def __init__(self, api_key: str, model: str):
        self.api_key, self.model = api_key, model

    def generate(self, prompt: str, grounded: bool = False):
        return gemini_cached(prompt, grounded, self.api_key, self.model)


def free_source_callbacks():
    gkey = get_secret("GOOGLE_BOOKS_API_KEY")

    def wiki_fn(series: str, warnings_out: list):
        recs, urls, w = wiki_cached(series)
        warnings_out.extend(w)
        return [dict(r) for r in recs], list(urls)

    def catalog_fn(series: str, author: str, warnings_out: list):
        recs, w = catalog_cached(series, author, gkey)
        warnings_out.extend(w)
        return [dict(r) for r in recs]

    return wiki_fn, catalog_fn


def research_tools():
    tavily, gemini = get_secret("TAVILY_API_KEY"), get_secret("GEMINI_API_KEY")
    if not (tavily and gemini):
        return None
    client = CachedGemini(gemini, get_secret("GEMINI_MODEL", llm.DEFAULT_MODEL))
    return (
        lambda q, domains=None: tavily_cached(q, tavily, True, tuple(domains or ())),
        lambda q, domains=None: tavily_cached(q, tavily, False, tuple(domains or ())),
        lambda series, snippets, publisher, target_vols=None: llm.extract_series(
            client, series, snippets, publisher, target_volumes=target_vols
        ),
        lambda isbn, evidence: llm.identify_isbn(client, isbn, evidence),
    )


def image_search_tool():
    key = get_secret("TAVILY_API_KEY")
    return (lambda q: tavily_images_cached(q, key)) if key else None


def main_publisher(s) -> str:
    rows = list(s["owned"].values()) + list(s["catalog"].values())
    counts = Counter(r.get("publisher", "") for r in rows if r.get("publisher"))
    return counts.most_common(1)[0][0] if counts else ""


# ----------------------------------------------------------- covers / tiles
def cover_html(cover: str, isbn: str = "", big: bool = False) -> str:
    url = cover or lk.cover_fallback(isbn)
    img = (
        f'<img src="{html.escape(url, quote=True)}" alt="" loading="lazy" referrerpolicy="no-referrer">'
        if url
        else ""
    )
    return f'<div class="frame{" big" if big else ""}"><div class="nocover">?</div>{img}</div>'


def shelf_html(total, owned_rows, catalog_rows, upcoming_rows=None, state="missing"):
    items = []
    upcoming_rows = upcoming_rows or {}
    for v in range(1, total + 1):
        if v in upcoming_rows and v not in owned_rows:
            continue  # rendered below as .soon so delayed volumes never appear twice
        o, c = owned_rows.get(v), catalog_rows.get(v)
        cover = (o or {}).get("cover") or (c or {}).get("cover") or ""
        isbn = (o or {}).get("isbn") or (c or {}).get("isbn") or ""
        title = (o or c or {}).get("title") or f"Volume {v}"
        label = f"✓ {v}" if o else f"{v}"
        items.append(
            f'<div class="vol {"owned" if o else state}" title="{html.escape(title, quote=True)}">'
            f"{cover_html(cover, isbn)}<span>{label}</span></div>"
        )
    for v, row in sorted(upcoming_rows.items()):
        when = row.get("date", "")
        name = row.get("title") or f"Volume {v}"
        items.append(
            f'<div class="vol soon" title="{html.escape(name, quote=True)}">'
            f'{cover_html(row.get("cover", ""), row.get("isbn", ""))}<span>{v} · {html.escape(when) or "soon"}</span></div>'
        )
    return '<div class="shelf">' + "".join(items) + "</div>"


# ============================================================ PAGE 1: shelf
def render_shelf_page():
    shelf = sh.build_bookshelf()
    tools = research_tools()
    if shelf:
        render_to_buy(shelf, tools)
        render_summary(shelf)
    render_find_new(shelf, tools)
    if shelf:
        render_update_section(shelf, tools)
        render_series_list(shelf, tools)


def render_to_buy(shelf, tools):
    """Wrapper at the top of the page: every released volume not owned yet, all series together."""
    groups = []
    for s in shelf:
        missing = [v for v in range(1, s["total"] + 1) if v not in s["owned"] and v not in s["upcoming"]]
        if missing or s["upcoming"]:
            groups.append((s, missing))
    n_missing = sum(len(m) for _, m in groups)
    n_soon = sum(len(s["upcoming"]) for s, _ in groups)
    label = f"🛒 To buy: {n_missing} volume{'s' if n_missing != 1 else ''} in {len([g for g in groups if g[1]])} series"
    if n_soon:
        label += f" · {n_soon} upcoming"
    checks = sh.load_checks()
    with st.expander(label, expanded=False):
        stalest_first = sorted(shelf, key=lambda s: checks.get(sh.norm(s["title"]), ""))
        if st.button(f"🔎 Check all {len(shelf)} series for new volumes", type="primary", key="check_all"):
            run_update(stalest_first, tools)
        oldest = min((checks.get(sh.norm(s["title"])) or "never" for s in shelf), default="never")
        st.caption(f"Oldest check: {oldest} · about 3 web searches per series.")
        render_pending()
        if not groups:
            st.success("Nothing left to buy: you own every released volume. 🎉")
            return
        st.markdown(SHELF_CSS, unsafe_allow_html=True)
        for s, missing in groups:
            parts = []
            if missing:
                parts.append(f"missing {compress(missing)}")
            if s["upcoming"]:
                parts.append(f"upcoming {compress(s['upcoming'])}")
            st.markdown(f"**{html.escape(s['title'])}** · {' · '.join(parts)}")
            tiles = []
            for v in missing:
                row = s["catalog"].get(v) or {}
                name = row.get("title") or f"Volume {v}"
                tiles.append(
                    f'<div class="vol tobuy" title="{html.escape(name, quote=True)}">'
                    f'{cover_html(row.get("cover", ""), row.get("isbn", ""))}<span>{v}</span></div>'
                )
            for v, row in sorted(s["upcoming"].items()):
                name = row.get("title") or f"Volume {v}"
                when = html.escape(row.get("date", "")) or "soon"
                tiles.append(
                    f'<div class="vol soon" title="{html.escape(name, quote=True)}">'
                    f'{cover_html(row.get("cover", ""), row.get("isbn", ""))}<span>{v} · {when}</span></div>'
                )
            st.markdown('<div class="shelf">' + "".join(tiles) + "</div>", unsafe_allow_html=True)


def render_summary(shelf):
    owned_total = sum(len(s["owned"]) for s in shelf)
    released_total = sum(s["total"] for s in shelf)
    ratio = owned_total / released_total if released_total else 0.0
    c1, c2, c3 = st.columns(3)
    c1.metric("Series followed", len(shelf))
    c2.metric("Volumes owned / released", f"{owned_total} / {released_total}")
    c3.metric("Completion", f"{round(100 * ratio)}%")
    st.progress(ratio)


# ------------------------------------------------------------- find a series
def _follow(name: str, author: str, key: str):
    state = st.session_state.get(key) or {}
    records = state.get("records", [])
    if not records:
        return
    released = [r for r in records if not r["upcoming"]]
    upcoming_vols = {r["volume"] for r in records if r["upcoming"]}
    owned = [n for n in parse_ranges(st.session_state.get(f"{key}_owned", "")) if n not in upcoming_vols]
    inferred_author = author or next((r.get("authors") for r in records if r.get("authors")), "")
    try:
        sh.add_series(name, inferred_author, max((r["volume"] for r in released), default=0))
        sh.upsert_volumes(name, records, tab=sh.CATALOG_TAB)
        have = {r["volume"]: r for r in records}
        owned_records = [have[n] if n in have else {"volume": n, "title": f"{name} - Tome {n}"} for n in owned]
        if owned_records:
            sh.upsert_volumes(name, owned_records, tab=sh.COLLECTION_TAB)
        sh.set_checked([name], date.today().isoformat())
        flash("success", f"✅ {name} is on your bookshelf: {len(released)} released volume(s), {len(owned)} owned.")
    except Exception as exc:  # noqa: BLE001
        flash("error", f"Could not save: {exc}")
    st.session_state.pop(key, None)


def render_find_new(shelf, tools):
    with st.expander("🔎 Find a new series", expanded=not shelf):
        c1, c2, c3 = st.columns([3, 2, 2])
        name = c1.text_input("Series name (French title)", placeholder="One Piece", key="fn_name").strip()
        author = c2.text_input("Author (optional)", placeholder="Eiichiro Oda", key="fn_author").strip()
        chosen = c3.selectbox("Publisher (optional)", ["(any)"] + pubs.names(), key="fn_publisher")
        publisher = "" if chosen == "(any)" else chosen
        if not name:
            st.caption("Checks French Wikipedia + BnF + Google Books first (free), then Tavily + Gemini if configured.")
            return
        search, _, extractor, _ = tools if tools else (None, None, None, None)
        wiki_fn, catalog_fn = free_source_callbacks()
        key = f"fn_{sh.norm(name)}"
        if st.button(f"Search “{name}”", key="fn_btn"):
            with st.status("Researching...", expanded=True) as status:
                records, report = rs.research_series(
                    name,
                    search,
                    extractor,
                    author=author,
                    publisher=publisher,
                    progress=status.write,
                    wiki_fn=wiki_fn,
                    catalog_fn=catalog_fn,
                )
                status.update(label=f"{len(records)} volume(s) found", state="complete")
            st.session_state[key] = {"records": records, "report": report}
            st.rerun()

        state = st.session_state.get(key)
        if state is None:
            return
        records, report = state["records"], state["report"]
        for w in report.warnings:
            st.caption(f"⚠️ {w}")
        if report.publisher_scope:
            st.caption(
                f"🏢 Web search limited to the {report.publisher_scope} website"
                + (" (nothing found there, open web used instead)" if report.publisher_fallback else "")
            )
        if report.search_error:
            st.warning(f"Web search stopped: {report.search_error}")
        if report.llm_error:
            st.warning(f"Gemini stopped: {report.llm_error}")
        if not tools:
            st.info("TAVILY_API_KEY / GEMINI_API_KEY not set: searched free sources only (Wikipedia FR, BnF, Google Books).")
        if not records:
            st.error("Nothing usable found. Try the exact French title, or add the author.")
            return

        released = [r for r in records if not r["upcoming"]]
        coming = [r for r in records if r["upcoming"]]
        st.markdown(SHELF_CSS, unsafe_allow_html=True)
        m1, m2, m3 = st.columns(3)
        m1.metric("Highest released volume", max((r["volume"] for r in released), default=0))
        m2.metric("Volumes found", len(records))
        m3.metric("Coming", len(coming))
        st.markdown(
            shelf_html(
                max((r["volume"] for r in released), default=0),
                {},
                {r["volume"]: r for r in released},
                {r["volume"]: r for r in coming},
                state="known",
            ),
            unsafe_allow_html=True,
        )
        levels = Counter(r["confidence"] for r in records)
        st.caption(
            f"Sources: {report.wiki_volumes} Wikipedia, {report.catalog_volumes} BnF/GB, {report.pages} web page(s) · "
            "Confidence: " + ", ".join(f"{n} {lvl}" for lvl, n in levels.items())
        )
        with st.expander("Sources of each volume"):
            for r in records:
                link = f"[source]({r['evidence']})" if r.get("evidence") else "no link"
                quote = f" · « {r['quote']} »" if r.get("quote") else ""
                st.markdown(
                    f"- **{r['volume']}** · ISBN {r['isbn'] or '—'} · {r.get('date') or 'no date'} · "
                    f"{r['source']} · {r['confidence']} · {link}{quote}"
                )
        if sh.norm(name) in {sh.norm(s["title"]) for s in shelf}:
            st.info("This series is already on your bookshelf: use Update below.")
            return
        st.text_input("Volumes you own (ex: 1-10, 12), empty if none yet", key=f"{key}_owned")
        st.button("📚 Add to my bookshelf", type="primary", key=f"{key}_add", on_click=_follow, args=(name, author, key))


# ------------------------------------------------------------- update series
def render_update_section(shelf, tools):
    c1, c2 = st.columns(2)
    if c1.button("🖼️ Covers by ISBN", key="cov_all"):
        run_cover_completion()
    if c2.button("🌐 Covers on the web", key="cov_web", disabled=image_search_tool() is None):
        run_web_covers()
    render_cover_review()


def render_pending():
    """New volumes found by the last check, with the button that saves them."""
    pending = st.session_state.get("upd") or {}
    count = sum(len(v["proposals"]) for v in pending.values())
    if not pending:
        return
    if count == 0:
        st.success("Check finished: no new volume found.")
        return
    st.markdown("**🔔 Found by the last check**")
    for title, state in pending.items():
        adds = [p for p in state["proposals"] if p["action"] == "add"]
        fills = [p for p in state["proposals"] if p["action"] == "fill"]
        if not adds and not fills:
            continue
        bits = []
        out = [p["volume"] for p in adds if not p["upcoming"]]
        soon = [p["volume"] for p in adds if p["upcoming"]]
        if out:
            bits.append(f"new volume(s) {compress(out)}")
        if soon:
            bits.append(f"upcoming {compress(soon)}")
        if fills:
            bits.append(f"{len(fills)} detail(s) to fill in")
        st.markdown(f"- **{html.escape(title)}**: " + ", ".join(bits))
    st.caption("Review the details in each series below if you like (safe changes are pre-ticked).")
    st.button("✅ Save the ticked changes", type="primary", key="apply_all", on_click=_apply_updates)


def run_update(batch, tools, merge_pending: bool = False):
    search, _, extractor, _ = tools if tools else (None, None, None, None)
    wiki_fn, catalog_fn = free_source_callbacks()
    results = dict(st.session_state.get("upd") or {}) if merge_pending else {}
    checked = []
    with st.status("Updating series...", expanded=True) as status:
        bar = st.progress(0.0)
        for n, s in enumerate(batch, 1):
            bar.progress((n - 1) / len(batch), text=f"{n}/{len(batch)} · {s['title']}")
            status.write(f"**{s['title']}**")
            known_vols = set(s["catalog"]) | set(s["owned"]) | set(s["upcoming"])
            records, report = rs.research_series(
                s["title"],
                search,
                extractor,
                publisher=main_publisher(s),
                author=s["author"],
                known_volumes=known_vols,
                known_total=s["total"],
                progress=status.write,
                wiki_fn=wiki_fn,
                catalog_fn=catalog_fn,
            )
            results[s["title"]] = {"proposals": rs.diff_against_shelf(s, records), "report": report, "nb": s["nb"]}
            if report.search_error or report.llm_error:
                status.write("Web search stopped: " + (report.search_error or report.llm_error))
                break
            checked.append(s["title"])
        status.update(label=f"{len(checked)} series researched", state="complete")
    if checked:
        sh.set_checked(checked, date.today().isoformat())
    st.session_state["upd"] = results
    st.rerun()


def _apply_updates():
    results = st.session_state.get("upd") or {}
    added = filled = 0
    try:
        for title, state in results.items():
            chosen = [
                p for p in state["proposals"]
                if st.session_state.get(f"ua_{sh.norm(title)}_{p['volume']}", p["confidence"] in SAFE)
            ]
            if not chosen:
                continue
            res = sh.upsert_volumes(title, chosen, tab=sh.CATALOG_TAB)
            fill_rows = [p for p in chosen if p["action"] == "fill"]
            if fill_rows:
                sh.upsert_volumes(title, fill_rows, tab=sh.COLLECTION_TAB, fill_only=True)
            released_max = max((p["volume"] for p in chosen if not p["upcoming"]), default=0)
            if released_max > state["nb"]:
                sh.update_nb_volumes(title, released_max)
            added += res["added"]
            filled += res["updated"]
        flash("success", f"✅ {added} volume(s) added, {filled} filled in.")
    except Exception as exc:  # noqa: BLE001
        flash("error", f"Could not save: {exc}")
    st.session_state.pop("upd", None)


def run_cover_completion():
    todo = sh.rows_missing_cover()
    batch = todo[:MAX_COVER_LOOKUPS]
    if not batch:
        flash("success", "No volume with an ISBN is missing a cover.")
        st.rerun()
    gkey = get_secret("GOOGLE_BOOKS_API_KEY")
    found = {}
    with st.status("Looking for covers...", expanded=True) as status:
        for row in batch:
            status.write(f"{row['series']} {row['volume']}: ISBN {row['isbn']}")
            rec, _ = lookup_isbn_cached(row["isbn"], gkey)
            if rec and rec.get("cover"):
                found[row["isbn"]] = rec["cover"]
        status.update(label=f"{len(found)} cover(s) found", state="complete")
    written = sh.fill_covers(found) if found else 0
    left = len(todo) - len(batch)
    flash(
        "success",
        f"🖼️ {len(found)}/{len(batch)} cover(s) found ({written} saved)"
        + (f", {left} more to try next time" if left else ""),
    )
    st.rerun()


def run_web_covers():
    tried = st.session_state.setdefault("cover_tried", set())
    rows = [r for r in sh.rows_missing_cover() if r["isbn"] not in tried]
    if not rows:
        flash("success", "No more volume to try (all ISBNs missing a cover were already tried in this session).")
        st.rerun()
    with st.status("Looking for covers on the web...", expanded=True) as status:
        out = covers.find_covers(rows, image_search_tool(), max_lookups=MAX_WEB_COVERS, progress=status.write)
        status.update(label=f"{out['searched']} search(es) done", state="complete")
    tried.update(item["row"]["isbn"] for item in out["items"])
    st.session_state["covers_review"] = out
    st.rerun()


def _apply_covers():
    review = st.session_state.get("covers_review") or {}
    chosen = {}
    for item in review.get("items", []):
        isbn, options = item["row"]["isbn"], item["candidates"]
        pasted = (st.session_state.get(f"crp_{isbn}") or "").strip()
        default_pick = "1" if covers.is_proven(options) else "none"
        pick = st.session_state.get(f"crr_{isbn}", default_pick)
        if pasted.startswith("https://"):
            chosen[isbn] = pasted
        elif pick != "none" and options:
            chosen[isbn] = options[int(pick) - 1]["url"]
    try:
        written = sh.fill_covers(chosen) if chosen else 0
        flash("success", f"🖼️ {written} cover(s) saved.")
    except Exception as exc:  # noqa: BLE001
        flash("error", f"Could not save: {exc}")
    st.session_state.pop("covers_review", None)


def render_cover_review():
    review = st.session_state.get("covers_review")
    if not review:
        return
    if review["error"]:
        st.warning(f"Web search stopped: {review['error']}")
    items = review["items"]
    if not items:
        return
    st.markdown("**Covers found on the web** (check each picture, or paste your own https:// link):")
    st.markdown(SHELF_CSS, unsafe_allow_html=True)
    for item in items:
        row, options = item["row"], item["candidates"]
        with st.container(border=True):
            st.markdown(f"**{row['series']}**, volume {row['volume']} · ISBN {row['isbn']}")
            if options:
                cols = st.columns(len(options))
                for i, (col, cand) in enumerate(zip(cols, options), start=1):
                    col.markdown(cover_html(cand["url"], big=True), unsafe_allow_html=True)
                    domain = re.sub(r"^https?://(www\.)?", "", cand["page"] or cand["url"]).split("/")[0]
                    col.caption(f"{i} · {domain} · {cand['match']} · score {cand['score']}")
                labels = [str(i) for i in range(1, len(options) + 1)] + ["none"]
                default_idx = 0 if covers.is_proven(options) else len(labels) - 1
                st.radio("Which cover?", labels, index=default_idx, horizontal=True, key=f"crr_{row['isbn']}")
            else:
                st.caption("Nothing found for this ISBN.")
            st.text_input("Or paste a cover link (https://...)", key=f"crp_{row['isbn']}")
    st.button("💾 Save the chosen covers", type="primary", key="cov_save", on_click=_apply_covers)


# ----------------------------------------------------------------- series list
def _mark_owned(s, input_key: str):
    numbers = [n for n in parse_ranges(st.session_state.get(input_key, "")) if n not in s["upcoming"]]
    if not numbers:
        flash("error", "Nothing to mark (volumes that are not out yet cannot be owned).")
        return
    records = [row_to_record(s["title"], n, s["catalog"].get(n, {})) for n in numbers]
    try:
        res = sh.upsert_volumes(s["title"], records, tab=sh.COLLECTION_TAB)
        top = max(numbers)
        if top > s["nb"]:
            sh.update_nb_volumes(s["title"], top)
        flash("success", f"✅ {s['title']}: {res['added']} volume(s) marked as owned, {res['skipped']} already owned.")
    except Exception as exc:  # noqa: BLE001
        flash("error", f"Could not save: {exc}")
    st.session_state[input_key] = ""


def _unmark_owned(s, input_key: str):
    numbers = parse_ranges(st.session_state.get(input_key, ""))
    if not numbers:
        flash("error", "Enter volume numbers to unmark (ex: 4, 7-8).")
        return
    try:
        removed = sh.unmark_volumes(s["title"], numbers)
        flash("success", f"🗑️ {s['title']}: {removed} volume(s) removed from your collection.")
    except Exception as exc:  # noqa: BLE001
        flash("error", f"Could not update: {exc}")
    st.session_state[input_key] = ""


def _delete_series(title: str):
    try:
        sh.delete_series(title)
        flash("success", f"🗑️ {title} removed from your bookshelf.")
    except Exception as exc:  # noqa: BLE001
        flash("error", f"Could not delete: {exc}")


def render_proposals(s):
    state = (st.session_state.get("upd") or {}).get(s["title"])
    if not state:
        return
    report = state["report"]
    if report.search_error or report.llm_error:
        st.warning(report.search_error or report.llm_error)
    if not state["proposals"]:
        if not (report.search_error or report.llm_error):
            st.info("Nothing to add or fill: this series is up to date.")
        return
    st.markdown("**Proposed changes** (untick what you do not want):")
    for p in state["proposals"]:
        when = f"🗓 coming {p['date']}" if p["upcoming"] else (p["date"] or "no date")
        what = "new volume" if p["action"] == "add" else "fills " + ", ".join(p["fills"])
        link = f" · [source]({p['evidence']})" if p.get("evidence") else ""
        st.checkbox(
            f"Volume {p['volume']} · {what} · {when} · {p.get('source', '')} · {p['confidence']}{link}",
            value=p["confidence"] in SAFE,
            key=f"ua_{sh.norm(s['title'])}_{p['volume']}",
        )


def render_series_list(shelf, tools):
    st.markdown(SHELF_CSS, unsafe_allow_html=True)
    pending = st.session_state.get("upd") or {}
    for s in shelf:
        total, owned = s["total"], len(s["owned"])
        pct = round(100 * owned / total) if total else 0
        mark = "✅ " if total and owned >= total else ""
        coming = f" · 🗓 {len(s['upcoming'])} coming" if s["upcoming"] else ""
        todo = f" · 🔔 {len(pending[s['title']]['proposals'])} change(s)" if pending.get(s["title"], {}).get("proposals") else ""
        with st.expander(f"{mark}**{s['title']}** — {owned}/{total} ({pct}%){coming}{todo}"):
            h1, h2 = st.columns([4, 1])
            h1.caption(s["author"] or "Unknown author")
            if h2.button("🔄 Update", key=f"upd_one_{sh.norm(s['title'])}"):
                run_update([s], tools, merge_pending=True)
            if total:
                st.progress(owned / total)
                missing = [v for v in range(1, total + 1) if v not in s["owned"] and v not in s["upcoming"]]
                if missing:
                    st.markdown(f"**To buy:** {compress(missing)}")
                elif not s["upcoming"]:
                    st.success("Complete collection")
            else:
                st.info("No released volume known yet: update this series.")
            if s["upcoming"]:
                st.markdown(
                    "**Coming:** "
                    + ", ".join(f"{v} ({row.get('date') or 'date unknown'})" for v, row in sorted(s["upcoming"].items()))
                )
            st.markdown(shelf_html(total, s["owned"], s["catalog"], s["upcoming"]), unsafe_allow_html=True)
            render_proposals(s)

            key = f"own_{sh.norm(s['title'])}"
            c1, c2, c3 = st.columns([3, 1, 1])
            c1.text_input("Volumes (ex: 1-10, 12)", key=key)
            c2.button("✅ Mark owned", key=f"{key}_btn", on_click=_mark_owned, args=(s, key))
            c3.button("🗑️ Unmark", key=f"{key}_del_btn", on_click=_unmark_owned, args=(s, key))

            with st.popover("Remove series"):
                st.warning(f"Delete **{s['title']}** and all its entries from Google Sheets?")
                st.button(
                    "Confirm delete",
                    type="primary",
                    key=f"rm_{sh.norm(s['title'])}",
                    on_click=_delete_series,
                    args=(s["title"],),
                )


# ========================================================== PAGE 2: by ISBN
def isbn_index(shelf) -> dict:
    index = {}
    for s in shelf:
        for rows, is_owned in ((s["catalog"], False), (s["upcoming"], False), (s["owned"], True)):
            for v, row in rows.items():
                isbn = (row.get("isbn") or "").strip()
                if isbn:
                    index[isbn] = {
                        "series": s["title"],
                        "volume": v,
                        "owned": v in s["owned"] or is_owned,
                        "row": row,
                    }
    return index


def _add_scanned(series_key: str, volume_key: str, rec: dict):
    series, volume = st.session_state.get(series_key), int(st.session_state.get(volume_key, 1))
    record = dict(rec, volume=volume)
    if not record.get("title"):
        record["title"] = f"{series} - Tome {volume}"
    try:
        sh.upsert_volumes(series, [record], tab=sh.COLLECTION_TAB)
        sh.upsert_volumes(series, [record], tab=sh.CATALOG_TAB)
        msg = f"✅ Added {series} #{volume}"
        st.session_state.setdefault("log", []).insert(0, msg)
        flash("success", msg)
        st.session_state["cam_n"] = st.session_state.get("cam_n", 0) + 1
    except Exception as exc:  # noqa: BLE001
        flash("error", f"Could not save: {exc}")


def render_add_card(isbn, rec, titles, series, volume, tag):
    with st.container(border=True):
        c_img, c_txt = st.columns([1, 4])
        c_img.markdown(cover_html(rec.get("cover", ""), isbn), unsafe_allow_html=True)
        c_txt.markdown(f"**{rec.get('title') or 'Unknown title'}**")
        c_txt.caption(
            f"{rec.get('authors') or 'Unknown author'} · {rec.get('publisher') or 'Unknown publisher'} "
            f"· ISBN {isbn} · {rec.get('source', '')}"
        )
        series_key, volume_key = f"as_{tag}_{isbn}", f"av_{tag}_{isbn}"
        st.selectbox("Series", titles, index=titles.index(series) if series in titles else 0, key=series_key)
        st.number_input("Volume number", min_value=1, max_value=999, value=int(volume or 1), key=volume_key)
        st.button(
            "Add to my collection",
            type="primary",
            key=f"aa_{tag}_{isbn}",
            on_click=_add_scanned,
            args=(series_key, volume_key, rec),
        )


def handle_isbn(isbn, shelf, tools):
    titles = [s["title"] for s in shelf]
    hit = isbn_index(shelf).get(isbn)
    if hit:
        row = hit["row"]
        with st.container(border=True):
            c_img, c_txt = st.columns([1, 4])
            c_img.markdown(cover_html(row.get("cover", ""), isbn), unsafe_allow_html=True)
            label = f"**{hit['series']}**, volume {hit['volume']}"
            if hit["owned"]:
                c_txt.success(f"✅ You already own it: {label}")
            else:
                c_txt.warning(f"📕 You do not own it yet: {label}")
            c_txt.caption(row.get("title", ""))
        if not hit["owned"]:
            rec = row_to_record(hit["series"], hit["volume"], row)
            st.session_state[f"as_idx_{isbn}"], st.session_state[f"av_idx_{isbn}"] = hit["series"], hit["volume"]
            st.button(
                "Add to my collection",
                type="primary",
                key=f"aa_idx_{isbn}",
                on_click=_add_scanned,
                args=(f"as_idx_{isbn}", f"av_idx_{isbn}", rec),
            )
        return

    rec, warnings = lookup_isbn_cached(isbn, get_secret("GOOGLE_BOOKS_API_KEY"))
    for w in warnings:
        st.caption(f"⚠️ {w}")
    source_note = "Not in your bookshelf yet."
    if rec is None and tools:
        _, snippets, _, identifier = tools
        if st.button("🌐 Identify on the web (1 search + 1 Gemini call)", key=f"web_{isbn}"):
            with st.status("Identifying...", expanded=True) as status:
                try:
                    found, urls = rs.identify_isbn_web(isbn, snippets, identifier)
                except (ws.SearchError, llm.LLMError) as exc:
                    found, urls = None, []
                    status.write(f"Stopped: {exc}")
                status.update(label="Done", state="complete")
            st.session_state[f"id_{isbn}"] = {"found": found, "urls": urls}
            st.rerun()
        state = st.session_state.get(f"id_{isbn}")
        if state and state["found"]:
            f = state["found"]
            rec = {
                "title": f.get("title") or f.get("series", ""),
                "authors": "",
                "publisher": f.get("publisher", ""),
                "date": "",
                "isbn": isbn,
                "cover": "",
                "source": "web (unverified)",
            }
            source_note = "Identified on the web, check it: " + ", ".join(state["urls"][:2])
            st.session_state[f"idvol_{isbn}"] = f.get("volume") or 1
        elif state:
            st.error("The web does not tell who this ISBN is.")

    if rec is None:
        rec = {"title": "", "authors": "", "publisher": "", "date": "", "isbn": isbn, "cover": "", "source": "manual"}
        st.error(f"ISBN {isbn} is not in your bookshelf nor found online: you can still add it by hand.")
    else:
        st.info(source_note)

    series = lk.detect_series(rec["title"], titles) or (titles[0] if titles else "")
    volume = (
        (lk.extract_volume(rec["title"], series) if series and rec["title"] else None)
        or st.session_state.get(f"idvol_{isbn}")
    )
    render_add_card(isbn, rec, titles, series, volume, "new")


def render_isbn_page():
    shelf = sh.build_bookshelf()
    if not shelf:
        st.info("Add a series on the Bookshelf page first.")
        return
    tools = research_tools()
    n = st.session_state.setdefault("cam_n", 0)
    st.caption("In a shop: scan the barcode of a book to know if you already own it.")
    photo = st.camera_input("Barcode: fill the frame, keep it flat and well lit", key=f"cam_{n}")
    typed = st.text_input("...or type / scan an ISBN (USB and Bluetooth scanners type here)", key=f"typed_{n}")
    with st.expander("Photo not sharp enough? Upload one instead"):
        upload = st.file_uploader("Photo of the barcode", type=["jpg", "jpeg", "png"], key=f"up_{n}")

    isbn = None
    source = photo or upload
    if source is not None:
        isbn = decode_barcode(source)
        if not isbn:
            st.warning("No valid ISBN barcode detected. Get closer, avoid glare, or type the ISBN.")
    elif typed.strip():
        isbn = lk.to_isbn13(typed)
        if not isbn:
            st.warning("This is not a valid ISBN (checksum failed).")
    if isbn:
        handle_isbn(isbn, shelf, tools)

    log = st.session_state.get("log", [])
    if log:
        st.markdown("**Recent additions**")
        for line in log[:10]:
            st.write(line)


# --------------------------------------------------------------------- app
check_password()
ui.inject()
ui.header()

flash_message = st.session_state.pop("flash", None)
if flash_message:
    kind, text = flash_message
    (st.success if kind == "success" else st.error)(text)

page = st.radio("Page", PAGES, horizontal=True, label_visibility="collapsed", key="page")
run_page(render_shelf_page if page == PAGES[0] else render_isbn_page)
