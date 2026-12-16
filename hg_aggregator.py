import os
import csv
import requests
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
from typing import List, Optional
from pydantic import BaseModel, Field
from playwright.sync_api import sync_playwright, Page
from google import genai
from google.genai import types

# --- SINGLE VENUE CONFIGURATION ---
VENUE_NAME = "Bar L'Hémisphère Gauche"
VENUE_ADDRESS = "221 Rue Beaubien E"
VENUE_CITY = "Montréal"
VENUE_PROVINCE = "QC"
VENUE_POSTAL = "H2S 1R5"
VENUE_COUNTRY = "Canada"

SOURCE_URLS = [
    "https://lepointdevente.com",
    "https://lepointdevente.com",
    "https://songkick.com",
    "https://ra.co",
    "https://eventbrite.ca",
    "https://cultmtl.com",
]

APIFY_TOKEN = os.environ.get("APIFY_TOKEN")
INSTAGRAM_HANDLE = "barhemispheregauche"

# WordPress REST API Configuration (pulled from GitHub Secrets)
WP_SITE_URL = os.environ.get("WP_SITE_URL", "https://mediaproject.club").rstrip("/")
WP_USERNAME = os.environ.get("WP_USERNAME")
WP_APP_PASSWORD = os.environ.get("WP_APP_PASSWORD")
WP_VENUE_ID = os.environ.get("WP_VENUE_ID")


class Artist(BaseModel):
    name: str
    role: str = Field(description="Headliner, Support, Open Mic Host, or DJ")
    genres: List[str]
    origin_city: Optional[str] = Field(description="e.g., Montreal, QC")
    is_cover_band: bool = False


class Show(BaseModel):
    event_title: str = Field(description="Clean event title, e.g., 'Band A + Band B'")
    date: str = Field(description="YYYY-MM-DD")
    doors_time: Optional[str] = Field(description="HH:MM 24h format, e.g., 19:00")
    music_time: Optional[str] = Field(description="HH:MM 24h format, e.g., 20:00")
    ticket_cost_numeric: Optional[str] = Field(
        description="Numeric price only, e.g., '15' or '0' for Free. Leave blank if unknown."
    )
    ticket_url: Optional[str]
    all_ages: bool = False
    sources_found: List[str]
    artists: List[Artist]


class VenueSchedule(BaseModel):
    shows: List[Show]


def dismiss_popups(page: Page):
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
    except Exception:
        pass

    close_selectors = [
        "button[aria-label*='close' i]",
        "button[aria-label*='dismiss' i]",
        "[class*='modal'] button",
        "[class*='popup'] button",
        "button:has-text('Close')",
        "button:has-text('Got it')",
        "button:has-text('Continue')",
        "button:has-text('Accept')",
        "button:has-text('Fermer')",
    ]
    for selector in close_selectors:
        try:
            btn = page.locator(selector).first
            if btn.is_visible(timeout=300):
                btn.click(timeout=500)
                page.wait_for_timeout(300)
        except Exception:
            pass

    page.evaluate("""
        () => {
            document.querySelectorAll('[role="dialog"], [aria-modal="true"], .modal, .popup, [class*="overlay"]').forEach(el => {
                el.remove();
            });
            document.body.style.overflow = 'auto';
        }
    """)


def scrape_web_sources(urls: List[str]) -> str:
    collected = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        page = context.new_page()
        for url in urls:
            try:
                page.goto(url, wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(1500)
                dismiss_popups(page)
                soup = BeautifulSoup(page.content(), "html.parser")

                ld_data = [
                    s.string for s in soup.find_all("script", type="application/ld+json") if s.string
                ]

                for tag in soup(["script", "style", "nav", "footer", "svg", "dialog"]):
                    tag.decompose()
                text = soup.get_text(separator="\n", strip=True)[:12000]

                collected.append(f"=== URL: {url} ===\nJSON-LD:\n{''.join(ld_data)[:8000]}\nTEXT:\n{text}")
            except Exception as e:
                print(f"Skipping {url}: {e}")
        browser.close()
    return "\n\n".join(collected)


def scrape_instagram(handle: str) -> tuple[str, list]:
    if not APIFY_TOKEN:
        return "", []
    api_url = f"https://apify.com{APIFY_TOKEN}"
    try:
        res = requests.post(api_url, json={"usernames": [handle], "resultsLimit": 12}, timeout=60)
        posts = res.json()
        captions = []
        flyer_parts = []

        for post in posts:
            captions.append(f"[{post.get('timestamp')}] {post.get('caption')} (Link: {post.get('url')})")
            img_url = post.get("displayUrl")
            if img_url:
                img_bytes = requests.get(img_url, timeout=10).content
                flyer_parts.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))

        return "=== INSTAGRAM (@barhemispheregauche) ===\n" + "\n---\n".join(captions), flyer_parts
    except Exception as e:
        print(f"Instagram error: {e}")
        return "", []


def aggregate_shows() -> VenueSchedule:
    web_text = scrape_web_sources(SOURCE_URLS)
    ig_text, ig_flyers = scrape_instagram(INSTAGRAM_HANDLE)

    client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
    prompt = f"""
    Extract all upcoming events taking place ONLY at '{VENUE_NAME}' ({VENUE_ADDRESS}, {VENUE_CITY}, {VENUE_POSTAL}).
    Strictly ignore events at any other Montreal venue (especially from Cult MTL or Eventbrite).

    Rules:
    1. Parse bilingual French/English details (e.g., 'Portes 19h / Show 20h' -> doors_time='19:00', music_time='20:00').
    2. Read any attached Instagram flyer images to capture lineup, cover charge, and times not written in captions.
    3. For 'ticket_cost_numeric', extract ONLY the number (e.g., '15$' -> '15', 'Gratuit/Free' -> '0'). Do not include '$' signs.
    4. Deduplicate: If the same show appears across multiple sources, merge them into ONE entry combining the ticket URL, full lineup, and genres.
    5. Infer artist genres (punk, metal, indie, comedy, open mic, etc.) and origin city where possible.

    Aggregated Text & JSON-LD:
    {web_text[:55000]}

    {ig_text[:15000]}
    """

    contents = [prompt] + ig_flyers[:8]

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=contents,
        config={
            "response_mime_type": "application/json",
            "response_schema": VenueSchedule,
        },
    )
    return VenueSchedule.model_validate_json(response.text)


def calculate_end_time(start_time_str: str, duration_hours: int = 3) -> str:
    try:
        t = datetime.strptime(start_time_str, "%H:%M")
        return (t + timedelta(hours=duration_hours)).strftime("%H:%M")
    except ValueError:
        return "23:00"


def build_description_html(show: Show) -> str:
    lineup_html = "".join(
        f"<li><strong>{a.name}</strong>"
        f"{f' ({a.origin_city})' if a.origin_city else ''} — "
        f"<em>{a.role}</em> [{', '.join(a.genres) if a.genres else 'Live'}]</li>"
        for a in show.artists
    )
    return (
        f"<p><strong>Portes / Doors:</strong> {show.doors_time or 'TBA'} | "
        f"<strong>Show:</strong> {show.music_time or 'TBA'} | "
        f"<strong>Admission:</strong> {'All Ages' if show.all_ages else '18+'}</p>"
        f"<ul>{lineup_html}</ul>"
        f"<p><small>Sources: {', '.join(show.sources_found)}</small></p>"
    )


def event_exists_in_wp(title: str, start_date: str, auth: tuple) -> bool:
    search_url = f"{WP_SITE_URL}/wp-json/tribe/events/v1/events"
    try:
        res = requests.get(
            search_url,
            params={"search": title, "start_date": f"{start_date} 00:00:00", "status": "any"},
            auth=auth,
            timeout=15,
        )
        if res.status_code == 200:
            events = res.json().get("events", [])
            for ev in events:
                if ev.get("title", "").strip().lower() == title.strip().lower():
                    return True
    except Exception as e:
        print(f"Deduplication lookup warning: {e}")
    return False


def push_to_the_events_calendar(schedule: VenueSchedule):
    if not (WP_USERNAME and WP_APP_PASSWORD):
        print("WP_USERNAME or WP_APP_PASSWORD not set — skipping direct WordPress REST API push.")
        return

    endpoint = f"{WP_SITE_URL}/wp-json/tribe/events/v1/events"
    auth = (WP_USERNAME, WP_APP_PASSWORD)

    for show in schedule.shows:
        if event_exists_in_wp(show.event_title, show.date, auth):
            print(f"Skipping duplicate already in WordPress: {show.event_title} ({show.date})")
            continue

        start_time = show.music_time or show.doors_time or "20:00"
        end_time = calculate_end_time(start_time, duration_hours=3)
        genres = sorted({g for a in show.artists for g in a.genres})

        payload = {
            "title": show.event_title,
            "description": build_description_html(show),
            "status": "draft",
            "start_date": f"{show.date} {start_time}:00",
            "end_date": f"{show.date} {end_time}:00",
            "timezone": "America/Toronto",
            "cost": show.ticket_cost_numeric or "",
            "currency_symbol": "$",
            "currency_position": "suffix",
            "website": show.ticket_url or "https://hemispheregauche.com",
            "show_map": True,
            "show_map_link": True,
            "categories": [{"name": g} for g in genres] if genres else [{"name": "Live Music"}],
            "tags": [{"name": a.name} for a in show.artists],
        }

