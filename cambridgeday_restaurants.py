#!/usr/bin/env python3
"""
Identify every restaurant/cafe/bar named in Cambridge Day's Food + Drink articles,
use Claude to extract them, look up addresses via Google Places, and write
everything into a Google Sheet.

Articles can come from either of two sources:
  1. A local WordPress eXtended RSS (WXR) export -- pass --xml-file /path/to/export.xml
     (e.g. a file downloaded from the site's Tools > Export admin page). This reads
     each post's full content directly out of the export, so no network access is
     needed to gather article text, and it's robust to the live site's HTML changing.
  2. Live-crawling the category archive (the original/default behavior) at
     --category-url, fetching each article's HTML over HTTP.

Either way, the downstream pipeline is identical: Claude extraction, Places
address/coordinate lookup, and Google Sheets writing.

Setup:
    pip install -r requirements.txt
    export ANTHROPIC_API_KEY=...
    export GOOGLE_MAPS_API_KEY=...
    Download an OAuth "Desktop app" client secret from Google Cloud Console
    (API: Google Sheets API) and save it as client_secret.json next to this
    script (or pass --client-secrets /path/to/file.json).

Run:
    python3 cambridgeday_restaurants.py --xml-file /path/to/export.xml
    python3 cambridgeday_restaurants.py   # live-crawl mode (original behavior)

The first run opens a browser for a one-time Google sign-in/consent, then caches
a token.json next to this script. Re-running the script only processes articles
it hasn't seen before (tracked in cambridgeday_state.json) and appends new rows
to the same Google Sheet -- state is shared across both source modes, keyed by
article URL, so switching modes (or using both over time) won't re-process the
same article twice.

Use --dry-run to gather + extract + resolve addresses without touching Google
Sheets (writes the results to a local JSON file instead) -- handy for checking
quality before spending a real Sheets write.
"""

from __future__ import annotations

import argparse
import html as html_module
import json
import logging
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

LOG = logging.getLogger("cambridgeday_restaurants")

DEFAULT_CATEGORY_URL = "https://www.cambridgeday.com/category/arts-and-culture/food/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "CambridgeDayRestaurantRoundup/1.0 (personal research script)"
)
# Boilerplate that Cambridge Day appends to every article (donation pitch, etc.)
# -- cut the article text off at the first of these markers.
TRAILING_BOILERPLATE_MARKERS = (
    "Support our work",
    "A stronger Cambridge Day",
    "Please consider making a financial contribution",
)
# Cambridge, MA city center -- used to bias Places API results toward the area
# Cambridge Day actually covers (Cambridge/Somerville/Boston metro).
CAMBRIDGE_MA_LATLNG = (42.3736, -71.1097)

# WordPress eXtended RSS (WXR) export namespaces, per the wxr_version="1.2" schema.
WXR_NAMESPACES = {
    "wp": "http://wordpress.org/export/1.2/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "excerpt": "http://wordpress.org/export/1.2/excerpt/",
    "dc": "http://purl.org/dc/elements/1.1/",
}
# The <category domain="category" nicename="..."> value for Food + Drink posts.
DEFAULT_CATEGORY_NICENAME = "food"

DEFAULT_STATE_FILE = "cambridgeday_state.json"
DEFAULT_CLIENT_SECRETS = "client_secret.json"
DEFAULT_TOKEN_FILE = "token.json"
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class Article:
    url: str
    title: str
    date: Optional[datetime]
    author: Optional[str]
    text: str = ""
    image_url: str = ""


@dataclass
class RestaurantMention:
    name: str
    excerpt: str
    address: Optional[str]
    article_title: str
    article_url: str
    article_date: Optional[str]


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #


def build_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    adapter = requests.adapters.HTTPAdapter(max_retries=3)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# --------------------------------------------------------------------------- #
# Crawling the category listing
# --------------------------------------------------------------------------- #


def parse_listing_page(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main", id="main") or soup.select_one("main.site-main")
    if main is None:
        return []

    entries = []
    for art in main.find_all("article"):
        h2 = art.find("h2", class_="entry-title")
        if h2 is None:
            # Not a main post-loop article (defensive; shouldn't happen inside <main>).
            continue
        link = h2.find("a")
        if link is None or not link.get("href"):
            continue
        time_tag = art.find("time", class_="entry-date")
        date_dt = None
        if time_tag and time_tag.get("datetime"):
            try:
                date_dt = datetime.fromisoformat(time_tag["datetime"])
            except ValueError:
                date_dt = None
        author_tag = art.select_one(".author.vcard a")
        entries.append(
            {
                "url": link["href"],
                "title": link.get_text(strip=True),
                "date": date_dt,
                "author": author_tag.get_text(strip=True) if author_tag else None,
            }
        )
    return entries


def crawl_article_list(
    session: requests.Session,
    category_url: str,
    cutoff_dt: datetime,
    max_pages: int,
    sleep_s: float,
) -> list[Article]:
    articles: list[Article] = []
    page = 1
    while page <= max_pages:
        page_url = category_url if page == 1 else urljoin(category_url, f"page/{page}/")
        LOG.info("Fetching listing page %d: %s", page, page_url)
        resp = session.get(page_url, timeout=20)
        if resp.status_code == 404:
            LOG.info("Page %d returned 404 -- end of archive.", page)
            break
        resp.raise_for_status()

        entries = parse_listing_page(resp.text)
        if not entries:
            LOG.info("Page %d had no articles -- stopping.", page)
            break

        hit_cutoff = False
        for e in entries:
            if e["date"] is not None and e["date"] < cutoff_dt:
                hit_cutoff = True
                continue
            articles.append(Article(url=e["url"], title=e["title"], date=e["date"], author=e["author"]))

        if hit_cutoff:
            LOG.info("Reached articles older than the cutoff date on page %d -- stopping.", page)
            break

        page += 1
        time.sleep(sleep_s)

    return articles


def fetch_article_text(session: requests.Session, url: str) -> str:
    resp = session.get(url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    content = soup.select_one("div.entry-content")
    if content is None:
        return ""

    for tag in content.select("script, style, .sharedaddy, .jp-relatedposts"):
        tag.decompose()

    text = content.get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()

    for marker in TRAILING_BOILERPLATE_MARKERS:
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx].strip()
            break

    return text


TITLE_SUFFIX_RE = re.compile(r"\s*-\s*Cambridge Day\s*$")


def fetch_article_title(session: requests.Session, url: str) -> str:
    """Live-fetch fallback for an article's headline, for URLs not covered by a
    WXR export. Reads the page's <title> tag and strips the site's own suffix."""
    resp = session.get(url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    title_tag = soup.find("title")
    if title_tag is None:
        return ""
    return TITLE_SUFFIX_RE.sub("", title_tag.get_text(strip=True)).strip()


def fetch_article_image(session: requests.Session, url: str) -> str:
    """Live-fetch fallback for an article's lead image, for URLs not covered by
    a WXR export. Reads the page's og:image meta tag (set by the site's SEO
    plugin to the post's featured image)."""
    resp = session.get(url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    meta_tag = soup.find("meta", property="og:image")
    if meta_tag is None or not meta_tag.get("content"):
        return ""
    return meta_tag["content"].strip()


# --------------------------------------------------------------------------- #
# Parsing a local WordPress eXtended RSS (WXR) export
# --------------------------------------------------------------------------- #


def html_to_text(raw_html: str) -> str:
    """Converts a WXR <content:encoded> blob -- which may mix Gutenberg block
    comments, classic-editor shortcodes (e.g. [caption]...[/caption]) and raw
    HTML, depending on how old the post is -- into plain text."""
    text = raw_html
    # Strip Gutenberg block editor comments, e.g. <!-- wp:paragraph --> / <!-- /wp:paragraph -->
    text = re.sub(r"<!--\s*/?wp:.*?-->", " ", text, flags=re.DOTALL)
    # Strip classic-editor [caption ...] / [/caption] shortcode markers, keeping the
    # caption text itself (often has useful info, e.g. a restaurant name/address).
    text = re.sub(r"\[caption[^\]]*\]", " ", text)
    text = re.sub(r"\[/caption\]", " ", text)
    # Defensively strip any other bracket shortcodes, e.g. [gallery], [embed].
    text = re.sub(r"\[/?[a-zA-Z][a-zA-Z0-9_-]*(?:\s[^\]]*)?\]", " ", text)
    # Drop script/style blocks entirely.
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.DOTALL | re.IGNORECASE)
    # Strip remaining HTML tags.
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_module.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()

    for marker in TRAILING_BOILERPLATE_MARKERS:
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx].strip()
            break

    return text


# Control characters that are illegal in XML 1.0 (expat will refuse to parse a file
# containing one) but occasionally slip into a WordPress export via a bad copy/paste.
_XML_ILLEGAL_CHARS_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def parse_wxr_file(
    xml_path: Path,
    category_nicename: str,
    cutoff_dt: Optional[datetime],
) -> list[Article]:
    """Parses a local WordPress eXtended RSS (WXR) export and returns every
    published post tagged with the given category (matched against a
    <category domain="category" nicename="..."> element), newest first.

    Unlike the live-crawl path, article text comes straight from the export's
    <content:encoded> field -- no HTTP requests needed."""
    raw = xml_path.read_text(encoding="utf-8")
    cleaned, n_stripped = _XML_ILLEGAL_CHARS_RE.subn(" ", raw)
    if n_stripped:
        LOG.warning("Stripped %d XML-illegal control character(s) from %s.", n_stripped, xml_path)
    root = ET.fromstring(cleaned)
    channel = root.find("channel")
    if channel is None:
        return []

    # Build a map of attachment post ID -> file URL, so each post's featured
    # image (referenced by ID via its "_thumbnail_id" postmeta) can be resolved.
    attachment_urls: dict[str, str] = {}
    for item in channel.findall("item"):
        if item.findtext("wp:post_type", default="", namespaces=WXR_NAMESPACES) != "attachment":
            continue
        post_id = (item.findtext("wp:post_id", default="", namespaces=WXR_NAMESPACES) or "").strip()
        url = (item.findtext("wp:attachment_url", default="", namespaces=WXR_NAMESPACES) or "").strip()
        if post_id and url:
            attachment_urls[post_id] = url

    articles: list[Article] = []
    for item in channel.findall("item"):
        post_type = item.findtext("wp:post_type", default="", namespaces=WXR_NAMESPACES)
        if post_type != "post":
            continue
        status = item.findtext("wp:status", default="", namespaces=WXR_NAMESPACES)
        if status != "publish":
            continue

        in_category = any(
            cat.get("domain") == "category" and cat.get("nicename") == category_nicename
            for cat in item.findall("category")
        )
        if not in_category:
            continue

        pub_date_text = (item.findtext("pubDate", default="") or "").strip()
        date_dt = None
        if pub_date_text:
            try:
                date_dt = parsedate_to_datetime(pub_date_text)
            except (TypeError, ValueError):
                date_dt = None
        if date_dt is not None and date_dt.tzinfo is None:
            date_dt = date_dt.replace(tzinfo=timezone.utc)

        if cutoff_dt is not None and date_dt is not None and date_dt < cutoff_dt:
            continue

        # Titles are stored with literal HTML entities inside the CDATA (e.g. "&amp;"
        # that should render as "&") -- unescape them, unlike content (already handled
        # by html_to_text) which also needs full tag/shortcode stripping.
        title = html_module.unescape((item.findtext("title", default="") or "").strip())
        link = (item.findtext("link", default="") or "").strip()
        author = item.findtext("dc:creator", default=None, namespaces=WXR_NAMESPACES)
        content = item.findtext("content:encoded", default="", namespaces=WXR_NAMESPACES) or ""

        thumbnail_id = ""
        for meta in item.findall("wp:postmeta", namespaces=WXR_NAMESPACES):
            key = meta.findtext("wp:meta_key", default="", namespaces=WXR_NAMESPACES)
            if key == "_thumbnail_id":
                thumbnail_id = (meta.findtext("wp:meta_value", default="", namespaces=WXR_NAMESPACES) or "").strip()
                break
        image_url = attachment_urls.get(thumbnail_id, "")

        articles.append(
            Article(
                url=link,
                title=title,
                date=date_dt,
                author=author.strip() if author else None,
                text=html_to_text(content),
                image_url=image_url,
            )
        )

    articles.sort(key=lambda a: a.date or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return articles


# --------------------------------------------------------------------------- #
# Restaurant extraction via the Anthropic API
# --------------------------------------------------------------------------- #

EXTRACTION_SYSTEM_PROMPT = """\
You read local food-news articles from Cambridge Day (covering Cambridge/Somerville/\
Boston, Massachusetts) and extract every restaurant, cafe, bar, bakery or other food \
or drink business that is named in the article. You respond with strict JSON only.\
"""

EXTRACTION_USER_TEMPLATE = """\
Article title: {title}
Published: {date}
URL: {url}

Article text:
\"\"\"
{text}
\"\"\"

Return ONLY a JSON array (no prose, no markdown code fences) listing every distinct \
restaurant, cafe, bar, bakery or other food/drink business named in the article text \
above. For each one, include these fields:
- "name": the business's name exactly as it appears in the article
- "excerpt": a short verbatim quote (under 40 words) copied from the article text \
that mentions this business
- "address": a street address ONLY if one is explicitly stated in the article text \
for this business, otherwise null
- "is_main_subject": true if this business is what the article is centrally about \
-- what it reviews, profiles or is primarily reporting on -- or false if it's a \
passing/incidental mention (a comparison, a former tenant of the same space, a \
different location of the same chain mentioned briefly, an aside). An article can \
legitimately have more than one main subject (e.g. a roundup covering several \
places on purpose) -- don't force a single winner.

Rules:
- Include a business only if it is actually named (skip vague references like "the \
restaurant" or "a nearby cafe").
- Include every distinct business mentioned, even incidental ones -- just mark \
is_main_subject accordingly. Don't omit a business because it's incidental.
- Do not include non-food businesses, publications, neighborhoods, or people.
- Do not invent or guess an address; leave it null unless it's actually in the text.
- Do not list the same business twice.
- If no restaurants/food businesses are named, return [].
"""


def extract_restaurants_with_claude(client, model: str, article: Article) -> list[dict]:
    if not article.text:
        return []

    prompt = EXTRACTION_USER_TEMPLATE.format(
        title=article.title,
        date=article.date.isoformat() if article.date else "unknown",
        url=article.url,
        text=article.text,
    )
    response = client.messages.create(
        model=model,
        max_tokens=2000,
        system=EXTRACTION_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = "".join(block.text for block in response.content if getattr(block, "type", None) == "text").strip()
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw).strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        LOG.warning("Could not parse Claude's response for %s; skipping. Raw: %.200s", article.url, raw)
        return []

    if not isinstance(data, list):
        LOG.warning("Claude's response for %s was not a JSON array; skipping.", article.url)
        return []

    cleaned = []
    seen_names = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        name = (item.get("name") or "").strip()
        if not name or name.lower() in seen_names:
            continue
        seen_names.add(name.lower())
        cleaned.append(
            {
                "name": name,
                "excerpt": (item.get("excerpt") or "").strip(),
                "address": (item.get("address") or None),
                "is_main_subject": bool(item.get("is_main_subject", True)),
            }
        )
    return cleaned


# --------------------------------------------------------------------------- #
# Address lookup via Google Places
# --------------------------------------------------------------------------- #


PLACES_SEARCH_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"


def lookup_address(session: requests.Session, api_key: str, name: str) -> Optional[str]:
    lat, lng = CAMBRIDGE_MA_LATLNG
    body = {
        "textQuery": f"{name} restaurant Cambridge Massachusetts",
        "locationBias": {
            "circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 20000.0}
        },
    }
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.formattedAddress",
    }
    try:
        resp = session.post(PLACES_SEARCH_TEXT_URL, json=body, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        LOG.warning("Places lookup failed for %r: %s", name, exc)
        return None

    places = data.get("places") or []
    if places:
        return places[0].get("formattedAddress")
    return None


class AddressResolver:
    """Resolves (and caches) restaurant addresses via Google Places."""

    def __init__(self, session: requests.Session, api_key: Optional[str], sleep_s: float):
        self.session = session
        self.api_key = api_key
        self.sleep_s = sleep_s
        self._cache: dict[str, Optional[str]] = {}

    def resolve(self, name: str, address_from_text: Optional[str]) -> Optional[str]:
        if address_from_text:
            return address_from_text
        if not self.api_key:
            return None
        key = name.strip().lower()
        if key in self._cache:
            return self._cache[key]
        address = lookup_address(self.session, self.api_key, name)
        self._cache[key] = address
        time.sleep(self.sleep_s)
        return address


def geocode_address(session: requests.Session, api_key: str, address: str) -> Optional[tuple[float, float]]:
    lat, lng = CAMBRIDGE_MA_LATLNG
    body = {
        "textQuery": address,
        "locationBias": {
            "circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 20000.0}
        },
    }
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.location",
    }
    try:
        resp = session.post(PLACES_SEARCH_TEXT_URL, json=body, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        LOG.warning("Geocoding failed for %r: %s", address, exc)
        return None

    places = data.get("places") or []
    if places:
        location = places[0].get("location")
        if location and "latitude" in location and "longitude" in location:
            return (location["latitude"], location["longitude"])
    return None


class CoordinateResolver:
    """Resolves (and caches) lat/lng for a street address via Google Places."""

    def __init__(self, session: requests.Session, api_key: Optional[str], sleep_s: float):
        self.session = session
        self.api_key = api_key
        self.sleep_s = sleep_s
        self._cache: dict[str, Optional[tuple[float, float]]] = {}

    def resolve(self, address: str) -> Optional[tuple[float, float]]:
        if not self.api_key or not address:
            return None
        key = address.strip().lower()
        if key in self._cache:
            return self._cache[key]
        coords = geocode_address(self.session, self.api_key, address)
        self._cache[key] = coords
        time.sleep(self.sleep_s)
        return coords


# --------------------------------------------------------------------------- #
# State (so re-runs don't redo work)
# --------------------------------------------------------------------------- #


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"processed_urls": [], "spreadsheet_id": None, "pending_rows": []}


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=2, default=str))


# --------------------------------------------------------------------------- #
# Google Sheets writing
# --------------------------------------------------------------------------- #


def get_sheets_service(client_secrets_path: Path, token_path: Path):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), GOOGLE_SCOPES)
    needs_new_consent = not creds or not creds.valid
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            needs_new_consent = False
        except Exception:
            LOG.warning("Refresh token appears expired/revoked -- falling back to a fresh consent flow.")
            needs_new_consent = True
    if needs_new_consent:
        if not client_secrets_path.exists():
            raise FileNotFoundError(
                f"Google OAuth client secret not found at {client_secrets_path}. "
                "Download one from Google Cloud Console (OAuth client type: Desktop app)."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets_path), GOOGLE_SCOPES)
        creds = flow.run_local_server(port=0)
    token_path.write_text(creds.to_json())

    return build("sheets", "v4", credentials=creds)


SHEET_TAB_NAME = "Restaurants"
SHEET_HEADERS = ["Restaurant", "Address", "Excerpt", "Article", "Date"]


def _row_values(m: RestaurantMention) -> list[str]:
    return [m.name, m.address or "", m.excerpt, m.article_url, m.article_date or ""]


def create_spreadsheet_with_rows(sheets_service, title: str, rows: list[RestaurantMention]) -> str:
    spreadsheet = (
        sheets_service.spreadsheets()
        .create(
            body={
                "properties": {"title": title},
                "sheets": [{"properties": {"sheetId": 0, "title": SHEET_TAB_NAME}}],
            },
            fields="spreadsheetId",
        )
        .execute(num_retries=5)
    )
    spreadsheet_id = spreadsheet["spreadsheetId"]

    values = [SHEET_HEADERS] + [_row_values(m) for m in rows]
    sheets_service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"{SHEET_TAB_NAME}!A1",
        valueInputOption="USER_ENTERED",
        body={"values": values},
    ).execute(num_retries=5)

    sheets_service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={
            "requests": [
                {
                    "repeatCell": {
                        "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                        "fields": "userEnteredFormat.textFormat.bold",
                    }
                },
                {
                    "updateSheetProperties": {
                        "properties": {"sheetId": 0, "gridProperties": {"frozenRowCount": 1}},
                        "fields": "gridProperties.frozenRowCount",
                    }
                },
            ]
        },
    ).execute(num_retries=5)

    return spreadsheet_id


def append_rows_to_spreadsheet(sheets_service, spreadsheet_id: str, rows: list[RestaurantMention]) -> None:
    values = [_row_values(m) for m in rows]
    sheets_service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=f"{SHEET_TAB_NAME}!A1",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": values},
    ).execute(num_retries=5)


def backfill_missing_addresses(sheets_service, spreadsheet_id: str, resolver: "AddressResolver") -> int:
    """Looks up (via Places) and fills in the Address column for existing rows that
    don't have one yet -- e.g. after an earlier run with --skip-places. Doesn't touch
    rows that already have an address, and doesn't re-crawl or call Claude at all."""
    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:B")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    updates = []
    for i, row in enumerate(rows, start=2):  # sheet rows are 1-indexed; row 1 is the header
        name = row[0] if len(row) > 0 else ""
        address = row[1] if len(row) > 1 else ""
        if not name or address:
            continue
        resolved = resolver.resolve(name, None)
        if resolved:
            updates.append({"range": f"{SHEET_TAB_NAME}!B{i}", "values": [[resolved]]})

    if updates:
        sheets_service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "USER_ENTERED", "data": updates},
        ).execute(num_retries=5)

    return len(updates)


def _col_letter(n: int) -> str:
    """1 -> A, 2 -> B, ..., 26 -> Z, 27 -> AA, etc."""
    letters = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


LAT_HEADER = "Latitude"
LON_HEADER = "Longitude"
CUISINE_HEADER = "Cuisine"
PRIMARY_SUBJECT_HEADER = "Primary Subject"
STATUS_HEADER = "Status"
HEADLINE_HEADER = "Headline"
IMAGE_HEADER = "Image"


def _ensure_columns(sheets_service, spreadsheet_id: str, headers: list[str]) -> list[int]:
    """Makes sure the sheet has all of `headers` as columns, appending any that are
    missing at the end of the header row. Returns their 1-based column numbers, in
    the same order as `headers`."""
    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!1:1")
        .execute(num_retries=5)
    )
    header_row = (result.get("values") or [[]])[0]

    missing = [h for h in headers if h not in header_row]
    if missing:
        start_col = len(header_row) + 1
        end_col = start_col + len(missing) - 1
        sheets_service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=f"{SHEET_TAB_NAME}!{_col_letter(start_col)}1:{_col_letter(end_col)}1",
            valueInputOption="USER_ENTERED",
            body={"values": [missing]},
        ).execute(num_retries=5)
        header_row = header_row + missing

    return [header_row.index(h) + 1 for h in headers]


CELL_WRITE_CHUNK_SIZE = 100  # rows' worth of cell updates per batchUpdate call


def _flush_cell_updates(sheets_service, spreadsheet_id: str, updates: list[dict]) -> None:
    if not updates:
        return
    sheets_service.spreadsheets().values().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"valueInputOption": "USER_ENTERED", "data": updates},
    ).execute(num_retries=5)


def backfill_missing_coordinates(sheets_service, spreadsheet_id: str, resolver: "CoordinateResolver") -> int:
    """Geocodes the Address column into Latitude/Longitude columns (added if missing),
    for rows that have an address but no coordinates yet. Doesn't touch rows that
    already have coordinates, or rows with no address to geocode.

    Writes back in small chunks (rather than one giant batchUpdate at the end) so a
    network hiccup partway through a long run doesn't lose all the geocoding work
    that's already been done -- rows already written stay written even if a later
    chunk fails.
    """
    lat_col, lon_col = _ensure_columns(sheets_service, spreadsheet_id, [LAT_HEADER, LON_HEADER])
    last_col = _col_letter(max(lat_col, lon_col))

    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:{last_col}")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    to_geocode = []
    for i, row in enumerate(rows, start=2):  # sheet rows are 1-indexed; row 1 is the header
        address = row[1] if len(row) > 1 else ""
        existing_lat = row[lat_col - 1] if len(row) >= lat_col else ""
        existing_lon = row[lon_col - 1] if len(row) >= lon_col else ""
        if address and not existing_lat and not existing_lon:
            to_geocode.append((i, address))

    LOG.info("%d rows need geocoding.", len(to_geocode))

    filled = 0
    pending_updates: list[dict] = []
    for n, (i, address) in enumerate(to_geocode, 1):
        coords = resolver.resolve(address)
        if coords:
            lat, lon = coords
            pending_updates.append({"range": f"{SHEET_TAB_NAME}!{_col_letter(lat_col)}{i}", "values": [[lat]]})
            pending_updates.append({"range": f"{SHEET_TAB_NAME}!{_col_letter(lon_col)}{i}", "values": [[lon]]})
            filled += 1

        if len(pending_updates) >= CELL_WRITE_CHUNK_SIZE * 2:
            _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
            pending_updates = []
            LOG.info("Geocoded %d/%d, %d filled so far.", n, len(to_geocode), filled)

    _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
    return filled


# A generous box around Cambridge's actual coverage area (Cambridge, Somerville,
# inner Arlington, Allston/Boston border). A result outside this is implausible
# for a Cambridge Day restaurant mention and should not be trusted, even if it's
# technically still in Massachusetts (e.g. Lexington or Dover matching a
# same-named street/business elsewhere).
PLAUSIBLE_AREA_BBOX = (42.30, 42.43, -71.20, -71.00)  # (min_lat, max_lat, min_lng, max_lng)


def _in_plausible_area(lat: float, lon: float) -> bool:
    min_lat, max_lat, min_lng, max_lng = PLAUSIBLE_AREA_BBOX
    return min_lat <= lat <= max_lat and min_lng <= lon <= max_lng


def _looks_unverified(address: str, lat: Optional[float], lon: Optional[float]) -> bool:
    """True if an address/coordinate pair looks like it could be a bad geocode.

    An address with no comma is raw article text that never went through Places
    (so it has no city/state to disambiguate a common street name from a
    same-named one elsewhere) -- that's exactly the shape that has previously
    produced wildly wrong matches, even when the resulting coordinate happens
    to fall inside Massachusetts.
    """
    if "," not in address:
        return True
    if lat is None or lon is None:
        return False
    return not _in_plausible_area(lat, lon)


def lookup_place_with_location(
    session: requests.Session, api_key: str, name: str
) -> tuple[Optional[str], Optional[tuple[float, float]]]:
    """Like `lookup_address`, but also returns the place's location."""
    lat, lng = CAMBRIDGE_MA_LATLNG
    body = {
        "textQuery": f"{name} restaurant Cambridge Massachusetts",
        "locationBias": {
            "circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 20000.0}
        },
    }
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.formattedAddress,places.location",
    }
    try:
        resp = session.post(PLACES_SEARCH_TEXT_URL, json=body, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        LOG.warning("Name-based lookup failed for %r: %s", name, exc)
        return None, None

    places = data.get("places") or []
    if not places:
        return None, None
    place = places[0]
    location = place.get("location")
    coords = (location["latitude"], location["longitude"]) if location else None
    return place.get("formattedAddress"), coords


def recheck_coordinates(
    sheets_service, spreadsheet_id: str, session: requests.Session, api_key: str, sleep_s: float
) -> tuple[int, int]:
    """Re-geocodes rows whose existing Latitude/Longitude look untrustworthy
    (see `_looks_unverified`), overwriting them if a trustworthy re-geocode
    disagrees.

    Tries a name-based Places lookup first (more reliable -- it matches the
    actual business rather than hoping a bare street address disambiguates
    correctly) and falls back to geocoding the stored Address text. A result is
    only trusted if it falls within `PLAUSIBLE_AREA_BBOX`; if neither signal
    produces a trustworthy result, the row is left untouched and logged for
    manual review rather than overwritten with an equally unreliable guess.

    Unlike `backfill_missing_coordinates`, this can overwrite already-filled
    cells -- it's meant to be run after fixing a geocoding bug, to repair rows
    that were resolved incorrectly before the fix.
    """
    lat_col, lon_col = _ensure_columns(sheets_service, spreadsheet_id, [LAT_HEADER, LON_HEADER])
    last_col = _col_letter(max(2, lat_col, lon_col))

    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:{last_col}")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    # Rows that *don't* need rechecking are themselves evidence: if another row
    # for the exact same restaurant name already has a trustworthy address, reuse
    # it directly instead of risking an ambiguous fresh Places lookup landing on
    # a different (and wrong) same-area match -- a real failure mode seen in
    # practice (e.g. a generic name search returning an unrelated nearby business).
    known_good: dict[str, tuple[str, float, float]] = {}
    candidates = []
    for i, row in enumerate(rows, start=2):  # sheet rows are 1-indexed; row 1 is the header
        name = row[0] if len(row) > 0 else ""
        address = row[1] if len(row) > 1 else ""
        lat_raw = row[lat_col - 1] if len(row) >= lat_col else ""
        lon_raw = row[lon_col - 1] if len(row) >= lon_col else ""
        if not name or not address or not lat_raw or not lon_raw:
            continue
        try:
            lat, lon = float(lat_raw), float(lon_raw)
        except ValueError:
            continue
        if _looks_unverified(address, lat, lon):
            candidates.append((i, name, address, lat, lon))
        else:
            known_good.setdefault(name.strip().lower(), (address, lat, lon))

    LOG.info("%d rows look unverified and will be re-geocoded.", len(candidates))

    rechecked = 0
    changed = 0
    pending_updates: list[dict] = []
    for n, (i, name, old_address, old_lat, old_lon) in enumerate(candidates, 1):
        rechecked += 1
        reused = known_good.get(name.strip().lower())
        if reused:
            new_address, (new_lat, new_lon) = reused
            new_coords = (new_lat, new_lon)
        else:
            new_address, new_coords = lookup_place_with_location(session, api_key, name)
            time.sleep(sleep_s)
            if not new_coords or not _in_plausible_area(*new_coords):
                new_coords = geocode_address(session, api_key, old_address)
                new_address = None
                time.sleep(sleep_s)
            if not new_coords or not _in_plausible_area(*new_coords):
                LOG.warning(
                    "Row %d (%r, %r): could not verify a trustworthy location -- left unchanged.",
                    i, name, old_address,
                )
                continue

        new_lat, new_lon = new_coords
        if abs(new_lat - old_lat) > 0.002 or abs(new_lon - old_lon) > 0.002:
            LOG.info(
                "Row %d (%r): (%s, %s) -> (%s, %s)",
                i, name, old_lat, old_lon, new_lat, new_lon,
            )
            pending_updates.append(
                {"range": f"{SHEET_TAB_NAME}!{_col_letter(lat_col)}{i}", "values": [[new_lat]]}
            )
            pending_updates.append(
                {"range": f"{SHEET_TAB_NAME}!{_col_letter(lon_col)}{i}", "values": [[new_lon]]}
            )
            if new_address and new_address != old_address:
                pending_updates.append({"range": f"{SHEET_TAB_NAME}!B{i}", "values": [[new_address]]})
            changed += 1

        if len(pending_updates) >= CELL_WRITE_CHUNK_SIZE * 2:
            _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
            pending_updates = []
            LOG.info("Rechecked %d/%d, %d changed so far.", n, len(candidates), changed)

    _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
    return rechecked, changed


CUISINE_SYSTEM_PROMPT = """\
You read local food-news articles from Cambridge Day (covering Cambridge/Somerville/\
Boston, Massachusetts) and identify the cuisine of each named restaurant. You respond \
with strict JSON only.\
"""

CUISINE_USER_TEMPLATE = """\
Article text:
\"\"\"
{text}
\"\"\"

For each of these restaurant names (exactly as given), identify its cuisine based on \
what the article says or clearly implies -- be specific but concise (1-3 words, e.g. \
"Mexican", "Hunan Chinese", "Seafood", "Bakery/Cafe", "New American"). If the article \
genuinely gives no clue about a restaurant's cuisine, use null for it.

Restaurant names:
{names}

Return ONLY a JSON object (no prose, no markdown code fences) mapping each restaurant \
name exactly as given to its cuisine string or null, e.g.:
{{"Restaurant A": "Italian", "Restaurant B": null}}
"""


def identify_cuisines_with_claude(client, model: str, article_text: str, names: list[str]) -> dict[str, str]:
    if not article_text or not names:
        return {}

    prompt = CUISINE_USER_TEMPLATE.format(text=article_text, names="\n".join(f"- {n}" for n in names))
    response = client.messages.create(
        model=model,
        max_tokens=1000,
        system=CUISINE_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = "".join(block.text for block in response.content if getattr(block, "type", None) == "text").strip()
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw).strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        LOG.warning("Could not parse cuisine response; skipping. Raw: %.200s", raw)
        return {}
    if not isinstance(data, dict):
        return {}

    return {k: v for k, v in data.items() if isinstance(v, str) and v.strip()}


def backfill_cuisines(
    sheets_service, claude, model: str, session: requests.Session, spreadsheet_id: str, sleep_s: float
) -> int:
    """Identifies each row's cuisine (via Claude, reading the full source article --
    not just the stored excerpt, since an incidental mention may need the fuller
    context) and fills in a Cuisine column (added if missing). Rows from the same
    article are grouped into a single Claude call. Doesn't touch rows that already
    have a cuisine, or rows with no article link."""
    (cuisine_col,) = _ensure_columns(sheets_service, spreadsheet_id, [CUISINE_HEADER])
    last_col = _col_letter(max(cuisine_col, 4))  # need column D (Article) at least

    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:{last_col}")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    by_article: dict[str, list[tuple[int, str]]] = {}
    for i, row in enumerate(rows, start=2):  # sheet rows are 1-indexed; row 1 is the header
        name = row[0] if len(row) > 0 else ""
        article_url = row[3] if len(row) > 3 else ""
        existing_cuisine = row[cuisine_col - 1] if len(row) >= cuisine_col else ""
        if name and article_url and not existing_cuisine:
            by_article.setdefault(article_url, []).append((i, name))

    total_rows = sum(len(v) for v in by_article.values())
    LOG.info("%d articles need cuisine lookups, covering %d rows.", len(by_article), total_rows)

    filled = 0
    pending_updates: list[dict] = []
    for n, (article_url, items) in enumerate(by_article.items(), 1):
        try:
            text = fetch_article_text(session, article_url)
            cuisines = identify_cuisines_with_claude(claude, model, text, [name for _, name in items])
        except Exception:
            LOG.exception("Failed to get cuisines for %s -- skipping its rows.", article_url)
            continue

        for row_i, name in items:
            cuisine = cuisines.get(name)
            if cuisine:
                pending_updates.append(
                    {"range": f"{SHEET_TAB_NAME}!{_col_letter(cuisine_col)}{row_i}", "values": [[cuisine]]}
                )
                filled += 1

        if len(pending_updates) >= CELL_WRITE_CHUNK_SIZE:
            _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
            pending_updates = []
            LOG.info("Processed %d/%d articles, %d cuisines filled so far.", n, len(by_article), filled)

        time.sleep(sleep_s)

    _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
    return filled


PRIMARY_SUBJECT_SYSTEM_PROMPT = """\
You read local food-news articles from Cambridge Day (covering Cambridge/Somerville/\
Boston, Massachusetts) and determine, for each restaurant already identified in the \
article, whether it is the article's main subject. You respond with strict JSON only.\
"""

PRIMARY_SUBJECT_USER_TEMPLATE = """\
Article text:
\"\"\"
{text}
\"\"\"

For each of these restaurant/food business names already identified in the article \
above (exactly as given), determine whether it is a MAIN SUBJECT of the article -- \
what the article is centrally about, reviewing or profiling -- as opposed to a \
passing/incidental mention (a comparison, a former tenant of the same space, a \
different location of the same chain mentioned briefly, an aside). An article can \
legitimately have more than one main subject (e.g. a roundup covering several \
places on purpose) -- don't force a single winner.

Restaurant names:
{names}

Return ONLY a JSON object (no prose, no markdown code fences) mapping each name \
exactly as given to true or false, e.g.:
{{"Restaurant A": true, "Restaurant B": false}}
"""


def classify_primary_subject_with_claude(
    client, model: str, article_text: str, names: list[str]
) -> dict[str, bool]:
    if not article_text or not names:
        return {}

    prompt = PRIMARY_SUBJECT_USER_TEMPLATE.format(
        text=article_text, names="\n".join(f"- {n}" for n in names)
    )
    response = client.messages.create(
        model=model,
        max_tokens=1000,
        system=PRIMARY_SUBJECT_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = "".join(block.text for block in response.content if getattr(block, "type", None) == "text").strip()
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw).strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        LOG.warning("Could not parse primary-subject response; skipping. Raw: %.200s", raw)
        return {}
    if not isinstance(data, dict):
        return {}

    return {k: bool(v) for k, v in data.items() if isinstance(v, bool)}


def backfill_primary_subject(
    sheets_service,
    claude,
    model: str,
    session: requests.Session,
    spreadsheet_id: str,
    sleep_s: float,
    article_text_lookup: Optional[dict[str, str]] = None,
) -> int:
    """Classifies each row as a main subject of its article (Yes) or an incidental
    mention (No) and fills in a Primary Subject column (added if missing). Rows from
    the same article are grouped into a single Claude call. Doesn't touch rows that
    already have a value, or rows with no article link.

    `article_text_lookup` (url -> article text, e.g. built from a WXR export via
    parse_wxr_file) avoids a live HTTP fetch for any article it covers."""
    article_text_lookup = article_text_lookup or {}
    (subject_col,) = _ensure_columns(sheets_service, spreadsheet_id, [PRIMARY_SUBJECT_HEADER])
    last_col = _col_letter(max(subject_col, 4))  # need column D (Article) at least

    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:{last_col}")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    by_article: dict[str, list[tuple[int, str]]] = {}
    for i, row in enumerate(rows, start=2):  # sheet rows are 1-indexed; row 1 is the header
        name = row[0] if len(row) > 0 else ""
        article_url = row[3] if len(row) > 3 else ""
        existing = row[subject_col - 1] if len(row) >= subject_col else ""
        if name and article_url and not existing:
            by_article.setdefault(article_url, []).append((i, name))

    total_rows = sum(len(v) for v in by_article.values())
    LOG.info("%d articles need primary-subject classification, covering %d rows.", len(by_article), total_rows)

    filled = 0
    pending_updates: list[dict] = []
    for n, (article_url, items) in enumerate(by_article.items(), 1):
        try:
            text = article_text_lookup.get(article_url) or fetch_article_text(session, article_url)
            classification = classify_primary_subject_with_claude(
                claude, model, text, [name for _, name in items]
            )
        except Exception:
            LOG.exception("Failed to classify %s -- skipping its rows.", article_url)
            continue

        for row_i, name in items:
            is_main = classification.get(name)
            if is_main is not None:
                pending_updates.append(
                    {
                        "range": f"{SHEET_TAB_NAME}!{_col_letter(subject_col)}{row_i}",
                        "values": [["Yes" if is_main else "No"]],
                    }
                )
                filled += 1

        if len(pending_updates) >= CELL_WRITE_CHUNK_SIZE:
            _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
            pending_updates = []
            LOG.info("Processed %d/%d articles, %d rows classified so far.", n, len(by_article), filled)

        if article_url not in article_text_lookup:
            time.sleep(sleep_s)

    _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
    return filled


# --------------------------------------------------------------------------- #
# Business status (open/closed) via Google Places
# --------------------------------------------------------------------------- #


def lookup_business_status(
    session: requests.Session, api_key: str, name: str, address: Optional[str]
) -> Optional[str]:
    """Returns Google Places' businessStatus for a restaurant ("OPERATIONAL",
    "CLOSED_TEMPORARILY" or "CLOSED_PERMANENTLY"), or None if no match was found."""
    query = f"{name}, {address}" if address else name
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.businessStatus",
    }
    try:
        resp = session.post(PLACES_SEARCH_TEXT_URL, json={"textQuery": query}, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        LOG.warning("Status lookup failed for %r: %s", name, exc)
        return None

    places = data.get("places") or []
    if places:
        return places[0].get("businessStatus")
    return None


class StatusResolver:
    """Resolves (and caches, for this run only) a restaurant's business status via
    Google Places. Unlike AddressResolver/CoordinateResolver, callers are expected to
    re-check every row each run rather than skip ones that already have a value --
    status changes over time, which is the whole point."""

    def __init__(self, session: requests.Session, api_key: Optional[str], sleep_s: float):
        self.session = session
        self.api_key = api_key
        self.sleep_s = sleep_s
        self._cache: dict[tuple[str, str], Optional[str]] = {}

    def resolve(self, name: str, address: Optional[str]) -> Optional[str]:
        if not self.api_key:
            return None
        key = (name.strip().lower(), (address or "").strip().lower())
        if key in self._cache:
            return self._cache[key]
        status = lookup_business_status(self.session, self.api_key, name, address)
        self._cache[key] = status
        time.sleep(self.sleep_s)
        return status


def backfill_business_status(sheets_service, spreadsheet_id: str, resolver: "StatusResolver") -> int:
    """Looks up (via Places) and (re-)writes the Status column for every row that has
    a name -- overwriting any existing value, since the point is catching restaurants
    that have closed since the last run. Multiple rows for the same restaurant only
    trigger one Places lookup (cached by name+address for this run)."""
    (status_col,) = _ensure_columns(sheets_service, spreadsheet_id, [STATUS_HEADER])
    last_col = _col_letter(max(status_col, 2))  # need column B (Address) at least

    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:{last_col}")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    updated = 0
    pending_updates: list[dict] = []
    for n, (i, row) in enumerate(((i, row) for i, row in enumerate(rows, start=2)), 1):
        name = row[0] if len(row) > 0 else ""
        address = row[1] if len(row) > 1 else ""
        if not name:
            continue
        status = resolver.resolve(name, address or None)
        if status:
            pending_updates.append(
                {"range": f"{SHEET_TAB_NAME}!{_col_letter(status_col)}{i}", "values": [[status]]}
            )
            updated += 1

        if len(pending_updates) >= CELL_WRITE_CHUNK_SIZE:
            _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
            pending_updates = []
            LOG.info("Checked %d/%d rows, %d statuses updated so far.", n, len(rows), updated)

    _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
    return updated


# --------------------------------------------------------------------------- #
# Article headlines
# --------------------------------------------------------------------------- #


def backfill_headlines(
    sheets_service,
    session: requests.Session,
    spreadsheet_id: str,
    sleep_s: float,
    article_title_lookup: Optional[dict[str, str]] = None,
) -> int:
    """Fills in a Headline column (added if missing) for rows that don't have one
    yet, using the article's real title. `article_title_lookup` (url -> title, e.g.
    built from a WXR export) avoids a live HTTP fetch for any article it covers;
    rows for articles outside it fall back to fetching the page's <title> tag.
    Multiple rows for the same article only trigger one lookup."""
    article_title_lookup = article_title_lookup or {}
    (headline_col,) = _ensure_columns(sheets_service, spreadsheet_id, [HEADLINE_HEADER])
    last_col = _col_letter(max(headline_col, 4))  # need column D (Article) at least

    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:{last_col}")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    by_article: dict[str, list[int]] = {}
    for i, row in enumerate(rows, start=2):  # sheet rows are 1-indexed; row 1 is the header
        article_url = row[3] if len(row) > 3 else ""
        existing = row[headline_col - 1] if len(row) >= headline_col else ""
        if article_url and not existing:
            by_article.setdefault(article_url, []).append(i)

    LOG.info("%d articles need a headline, covering %d rows.", len(by_article), sum(len(v) for v in by_article.values()))

    filled = 0
    pending_updates: list[dict] = []
    for n, (article_url, row_indices) in enumerate(by_article.items(), 1):
        title = article_title_lookup.get(article_url)
        if not title:
            try:
                title = fetch_article_title(session, article_url)
            except Exception:
                LOG.exception("Failed to fetch title for %s -- skipping its rows.", article_url)
                continue
            time.sleep(sleep_s)
        if not title:
            continue

        for row_i in row_indices:
            pending_updates.append(
                {"range": f"{SHEET_TAB_NAME}!{_col_letter(headline_col)}{row_i}", "values": [[title]]}
            )
            filled += 1

        if len(pending_updates) >= CELL_WRITE_CHUNK_SIZE:
            _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
            pending_updates = []
            LOG.info("Processed %d/%d articles, %d headlines filled so far.", n, len(by_article), filled)

    _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
    return filled


# --------------------------------------------------------------------------- #
# Article lead images
# --------------------------------------------------------------------------- #


def backfill_images(
    sheets_service,
    session: requests.Session,
    spreadsheet_id: str,
    sleep_s: float,
    article_image_lookup: Optional[dict[str, str]] = None,
) -> int:
    """Fills in an Image column (added if missing) for rows that don't have one
    yet, using the article's lead/featured photo. `article_image_lookup` (url ->
    image URL, e.g. built from a WXR export) avoids a live HTTP fetch for any
    article it covers; rows for articles outside it fall back to fetching the
    page's og:image meta tag. Multiple rows for the same article only trigger
    one lookup."""
    article_image_lookup = article_image_lookup or {}
    (image_col,) = _ensure_columns(sheets_service, spreadsheet_id, [IMAGE_HEADER])
    last_col = _col_letter(max(image_col, 4))  # need column D (Article) at least

    result = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB_NAME}!A2:{last_col}")
        .execute(num_retries=5)
    )
    rows = result.get("values", [])

    by_article: dict[str, list[int]] = {}
    for i, row in enumerate(rows, start=2):  # sheet rows are 1-indexed; row 1 is the header
        article_url = row[3] if len(row) > 3 else ""
        existing = row[image_col - 1] if len(row) >= image_col else ""
        if article_url and not existing:
            by_article.setdefault(article_url, []).append(i)

    LOG.info("%d articles need an image, covering %d rows.", len(by_article), sum(len(v) for v in by_article.values()))

    filled = 0
    pending_updates: list[dict] = []
    for n, (article_url, row_indices) in enumerate(by_article.items(), 1):
        image_url = article_image_lookup.get(article_url)
        if not image_url:
            try:
                image_url = fetch_article_image(session, article_url)
            except Exception:
                LOG.exception("Failed to fetch image for %s -- skipping its rows.", article_url)
                continue
            time.sleep(sleep_s)
        if not image_url:
            continue

        for row_i in row_indices:
            pending_updates.append(
                {"range": f"{SHEET_TAB_NAME}!{_col_letter(image_col)}{row_i}", "values": [[image_url]]}
            )
            filled += 1

        if len(pending_updates) >= CELL_WRITE_CHUNK_SIZE:
            _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
            pending_updates = []
            LOG.info("Processed %d/%d articles, %d images filled so far.", n, len(by_article), filled)

    _flush_cell_updates(sheets_service, spreadsheet_id, pending_updates)
    return filled


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--category-url", default=DEFAULT_CATEGORY_URL)
    parser.add_argument(
        "--xml-file",
        default=None,
        help=(
            "Parse Food + Drink articles from a local WordPress eXtended RSS (WXR) "
            "export instead of live-crawling the site. Article text comes straight "
            "from the export (no HTTP requests needed to gather it)."
        ),
    )
    parser.add_argument(
        "--category-nicename",
        default=DEFAULT_CATEGORY_NICENAME,
        help="WXR <category domain=\"category\" nicename=\"...\"> slug to filter to when using --xml-file.",
    )
    parser.add_argument(
        "--years-back",
        type=float,
        default=None,
        help=(
            "Only process articles from the last N years. Defaults to 3.0 when "
            "live-crawling; with --xml-file, defaults to no cutoff (every matching "
            "post in the export is processed)."
        ),
    )
    parser.add_argument("--max-pages", type=int, default=300, help="Safety cap on listing pages to crawl.")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N new articles (testing).")
    parser.add_argument("--sleep", type=float, default=0.5, help="Seconds to sleep between HTTP requests.")
    parser.add_argument("--anthropic-model", default="claude-sonnet-5-5")
    parser.add_argument("--sheet-title", default="Cambridge Day Restaurant Roundup")
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--client-secrets", default=DEFAULT_CLIENT_SECRETS)
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip Google Sheets entirely; write results to <state-file>.dry-run.json instead.",
    )
    parser.add_argument("--skip-places", action="store_true", help="Never call the Google Places API.")
    parser.add_argument(
        "--fill-missing-addresses",
        action="store_true",
        help=(
            "Don't crawl or call Claude -- just look up (via Google Places) and fill in "
            "the Address column for rows already in the sheet that don't have one yet."
        ),
    )
    parser.add_argument(
        "--add-coordinates",
        action="store_true",
        help=(
            "Don't crawl or call Claude -- just geocode the Address column into "
            "Latitude/Longitude columns (added if missing) for rows that have an "
            "address but no coordinates yet."
        ),
    )
    parser.add_argument(
        "--recheck-coordinates",
        action="store_true",
        help=(
            "Don't crawl or call Claude -- re-geocode rows whose existing "
            "Latitude/Longitude look untrustworthy (address has no city/state, or "
            "the coordinate falls outside Massachusetts/nearby), overwriting them "
            "if the re-geocode disagrees. Fixes rows resolved before the Places "
            "location-bias fix to geocode_address()."
        ),
    )
    parser.add_argument(
        "--add-cuisine",
        action="store_true",
        help=(
            "Don't crawl again -- just identify each row's cuisine (via Claude, "
            "reading the full source article) and fill in a Cuisine column (added "
            "if missing) for rows that don't have one yet."
        ),
    )
    parser.add_argument(
        "--filter-primary-subject",
        action="store_true",
        help=(
            "Don't crawl again -- just classify each row as a main subject of its "
            "article (Yes) or an incidental mention (No), via Claude, and fill in a "
            "Primary Subject column (added if missing) for rows that don't have one "
            "yet. If --xml-file is also given, article text is read from the export "
            "instead of a live HTTP fetch wherever it covers that article."
        ),
    )
    parser.add_argument(
        "--check-status",
        action="store_true",
        help=(
            "Don't crawl again -- just (re-)check every row's business status via "
            "Google Places and write it to a Status column (added if missing), "
            "overwriting any existing value since the point is catching restaurants "
            "that have closed since the last run."
        ),
    )
    parser.add_argument(
        "--add-headline",
        action="store_true",
        help=(
            "Don't crawl again -- just fill in a Headline column (added if missing) "
            "for rows that don't have one yet, using the article's real title. If "
            "--xml-file is also given, titles are read from the export instead of a "
            "live HTTP fetch wherever it covers that article."
        ),
    )
    parser.add_argument(
        "--add-image",
        action="store_true",
        help=(
            "Don't crawl again -- just fill in an Image column (added if missing) "
            "for rows that don't have one yet, using the article's lead/featured "
            "photo. If --xml-file is also given, images are read from the export's "
            "featured-image reference instead of a live HTTP fetch wherever it "
            "covers that article."
        ),
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    import os

    state_path = Path(args.state_file)
    state = load_state(state_path)
    session = build_session()

    if (
        args.fill_missing_addresses
        or args.add_coordinates
        or args.recheck_coordinates
        or args.add_cuisine
        or args.filter_primary_subject
        or args.check_status
        or args.add_headline
        or args.add_image
    ):
        if not state.get("spreadsheet_id"):
            LOG.error("No spreadsheet_id in %s -- run the script normally first to create a sheet.", state_path)
            return 1
        sheets_service = get_sheets_service(Path(args.client_secrets), Path(args.token_file))

        if args.fill_missing_addresses or args.add_coordinates or args.recheck_coordinates:
            places_api_key = os.environ.get("GOOGLE_MAPS_API_KEY")
            if not places_api_key:
                LOG.error(
                    "GOOGLE_MAPS_API_KEY is required for --fill-missing-addresses/"
                    "--add-coordinates/--recheck-coordinates."
                )
                return 1

            if args.fill_missing_addresses:
                resolver = AddressResolver(session, places_api_key, args.sleep)
                filled = backfill_missing_addresses(sheets_service, state["spreadsheet_id"], resolver)
                LOG.info("Filled in %d missing addresses.", filled)

            if args.add_coordinates:
                coord_resolver = CoordinateResolver(session, places_api_key, args.sleep)
                geocoded = backfill_missing_coordinates(sheets_service, state["spreadsheet_id"], coord_resolver)
                LOG.info("Filled in %d sets of coordinates.", geocoded)

            if args.recheck_coordinates:
                rechecked, changed = recheck_coordinates(
                    sheets_service, state["spreadsheet_id"], session, places_api_key, args.sleep
                )
                LOG.info("Rechecked %d rows, changed %d.", rechecked, changed)

        if args.add_cuisine:
            anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY")
            if not anthropic_api_key:
                LOG.error("ANTHROPIC_API_KEY is required for --add-cuisine.")
                return 1
            try:
                from anthropic import Anthropic
            except ImportError:
                LOG.error("The 'anthropic' package is required: pip install anthropic")
                return 1
            claude = Anthropic(api_key=anthropic_api_key)
            cuisines_filled = backfill_cuisines(
                sheets_service, claude, args.anthropic_model, session, state["spreadsheet_id"], args.sleep
            )
            LOG.info("Filled in %d cuisines.", cuisines_filled)

        if args.filter_primary_subject:
            anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY")
            if not anthropic_api_key:
                LOG.error("ANTHROPIC_API_KEY is required for --filter-primary-subject.")
                return 1
            try:
                from anthropic import Anthropic
            except ImportError:
                LOG.error("The 'anthropic' package is required: pip install anthropic")
                return 1
            claude = Anthropic(api_key=anthropic_api_key)
            article_text_lookup: dict[str, str] = {}
            if args.xml_file:
                xml_articles = parse_wxr_file(Path(args.xml_file), args.category_nicename, None)
                article_text_lookup = {a.url: a.text for a in xml_articles}
                LOG.info("Loaded article text for %d articles from %s.", len(article_text_lookup), args.xml_file)
            classified = backfill_primary_subject(
                sheets_service,
                claude,
                args.anthropic_model,
                session,
                state["spreadsheet_id"],
                args.sleep,
                article_text_lookup,
            )
            LOG.info("Classified %d rows for primary subject.", classified)

        if args.check_status:
            places_api_key = os.environ.get("GOOGLE_MAPS_API_KEY")
            if not places_api_key:
                LOG.error("GOOGLE_MAPS_API_KEY is required for --check-status.")
                return 1
            status_resolver = StatusResolver(session, places_api_key, args.sleep)
            updated = backfill_business_status(sheets_service, state["spreadsheet_id"], status_resolver)
            LOG.info("Updated status for %d rows.", updated)

        if args.add_headline:
            article_title_lookup: dict[str, str] = {}
            if args.xml_file:
                xml_articles = parse_wxr_file(Path(args.xml_file), args.category_nicename, None)
                article_title_lookup = {a.url: a.title for a in xml_articles}
                LOG.info("Loaded titles for %d articles from %s.", len(article_title_lookup), args.xml_file)
            headlines_filled = backfill_headlines(
                sheets_service, session, state["spreadsheet_id"], args.sleep, article_title_lookup
            )
            LOG.info("Filled in %d headlines.", headlines_filled)

        if args.add_image:
            article_image_lookup: dict[str, str] = {}
            if args.xml_file:
                xml_articles = parse_wxr_file(Path(args.xml_file), args.category_nicename, None)
                article_image_lookup = {a.url: a.image_url for a in xml_articles if a.image_url}
                LOG.info("Loaded images for %d articles from %s.", len(article_image_lookup), args.xml_file)
            images_filled = backfill_images(
                sheets_service, session, state["spreadsheet_id"], args.sleep, article_image_lookup
            )
            LOG.info("Filled in %d images.", images_filled)

        return 0

    anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not anthropic_api_key:
        LOG.error("ANTHROPIC_API_KEY is not set.")
        return 1
    try:
        from anthropic import Anthropic
    except ImportError:
        LOG.error("The 'anthropic' package is required: pip install anthropic")
        return 1
    claude = Anthropic(api_key=anthropic_api_key)

    places_api_key = None if args.skip_places else os.environ.get("GOOGLE_MAPS_API_KEY")
    if not places_api_key and not args.skip_places:
        LOG.warning("GOOGLE_MAPS_API_KEY is not set -- addresses will only come from article text.")

    processed_urls = set(state["processed_urls"])

    if args.xml_file:
        cutoff_dt = None
        if args.years_back is not None:
            cutoff_dt = datetime.now(timezone.utc) - timedelta(days=int(args.years_back * 365.25))
            LOG.info(
                "Parsing %s (category=%r) back to %s ...",
                args.xml_file, args.category_nicename, cutoff_dt.date(),
            )
        else:
            LOG.info("Parsing %s (category=%r), no date cutoff ...", args.xml_file, args.category_nicename)
        all_articles = parse_wxr_file(Path(args.xml_file), args.category_nicename, cutoff_dt)
        LOG.info("Found %d articles in the export matching the category.", len(all_articles))
    else:
        years_back = args.years_back if args.years_back is not None else 3.0
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=int(years_back * 365.25))
        LOG.info("Crawling %s back to %s ...", args.category_url, cutoff_dt.date())
        all_articles = crawl_article_list(session, args.category_url, cutoff_dt, args.max_pages, args.sleep)
        LOG.info("Found %d articles within the window.", len(all_articles))

    new_articles = [a for a in all_articles if a.url not in processed_urls]
    if args.limit is not None:
        new_articles = new_articles[: args.limit]
    LOG.info("%d of those are new.", len(new_articles))

    resolver = AddressResolver(session, places_api_key, args.sleep)
    new_rows: list[RestaurantMention] = []

    for i, article in enumerate(new_articles, 1):
        LOG.info("[%d/%d] %s", i, len(new_articles), article.title)
        try:
            if not article.text:
                article.text = fetch_article_text(session, article.url)
            mentions = extract_restaurants_with_claude(claude, args.anthropic_model, article)
        except Exception:
            LOG.exception("Failed to process %s -- skipping.", article.url)
            continue

        for m in mentions:
            if not m.get("is_main_subject", True):
                continue
            address = resolver.resolve(m["name"], m["address"])
            new_rows.append(
                RestaurantMention(
                    name=m["name"],
                    excerpt=m["excerpt"],
                    address=address,
                    article_title=article.title,
                    article_url=article.url,
                    article_date=article.date.date().isoformat() if article.date else None,
                )
            )

        processed_urls.add(article.url)
        state["processed_urls"] = sorted(processed_urls)
        save_state(state_path, state)
        time.sleep(args.sleep)

    LOG.info("Extracted %d restaurant mentions from %d new articles.", len(new_rows), len(new_articles))

    if not new_rows:
        LOG.info("Nothing new to write.")
        return 0

    if args.dry_run:
        out_path = state_path.with_suffix(".dry-run.json")
        out_path.write_text(json.dumps([m.__dict__ for m in new_rows], indent=2, default=str))
        LOG.info("Dry run -- wrote %d rows to %s instead of Google Sheets.", len(new_rows), out_path)
        return 0

    sheets_service = get_sheets_service(Path(args.client_secrets), Path(args.token_file))

    if state.get("spreadsheet_id"):
        LOG.info("Appending %d rows to existing sheet %s", len(new_rows), state["spreadsheet_id"])
        append_rows_to_spreadsheet(sheets_service, state["spreadsheet_id"], new_rows)
    else:
        LOG.info("Creating new Google Sheet %r with %d rows", args.sheet_title, len(new_rows))
        spreadsheet_id = create_spreadsheet_with_rows(sheets_service, args.sheet_title, new_rows)
        state["spreadsheet_id"] = spreadsheet_id
        save_state(state_path, state)
        LOG.info("Created sheet: https://docs.google.com/spreadsheets/d/%s/edit", spreadsheet_id)

    save_state(state_path, state)
    LOG.info("Done. Sheet: https://docs.google.com/spreadsheets/d/%s/edit", state["spreadsheet_id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
