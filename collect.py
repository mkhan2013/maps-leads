"""Collect business leads from Google Maps and public business websites.

Reads a places CSV (area + state) and a services list. For each area, searches
every service, opens each Maps profile, then visits that business website and
saves all profiles to leads.csv and website-qualified entries to finallead.csv.

  python collect.py
  python collect.py --places places.csv --services services.txt --out finallead.csv
  python collect.py --status

Replace places.csv with your area,state list before a full run. The script
stops at the daily cap and continues the next time you start it. If Google
shows a human check, complete it in the browser window; the script waits.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent

LEAD_COLUMNS = [
    "Company name",
    "Phone",
    "Industry",
    "Area",
    "State",
    "Website",
    "Email",
    "Maps URL",
    "Collected at",
]
FINAL_COLUMNS = ["Company name", "Email", "Industry"]

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
MAILTO_RE = re.compile(r"mailto:([^?'>\s]+)", re.I)
CF_RE = re.compile(r'data-cfemail="([0-9a-fA-F]+)"')
HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.I)
PLACE_ID_RE = re.compile(r"(0x[0-9a-f]+:0x[0-9a-f]+)", re.I)

BAD_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "sentry.io",
    "wixpress.com",
    "domain.com",
    "email.com",
    "yoursite.com",
    "godaddy.com",
    "wordpress.com",
    "schema.org",
    "w3.org",
    "squarespace.com",
    "google.com",
    "gstatic.com",
    "googleapis.com",
}
BAD_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "json"}
BAD_LOCAL_PARTS = {
    "email",
    "name",
    "user",
    "username",
    "your",
    "youremail",
    "test",
    "someone",
    "abc",
}
SKIP_WEBSITE_HOSTS = {
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "youtube.com",
    "tiktok.com",
    "yelp.com",
    "google.com",
    "goo.gl",
    "maps.app.goo.gl",
}
WEBSITE_SELECTORS = (
    'a[data-item-id="authority"]',
    'a[aria-label^="Website"]',
    'a[data-tooltip="Open website"]',
)
PHONE_SELECTOR = 'a[href^="tel:"], [data-item-id^="phone:"], button[aria-label^="Phone"]'
CONTACT_HINTS = ("contact", "about", "impressum", "reach")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


def load_places(path: Path) -> list[tuple[str, str]]:
    if not path.exists():
        raise SystemExit(f"Places file not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        sample = handle.read(4096)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(handle, dialect=dialect)
        if not reader.fieldnames:
            raise SystemExit(f"{path} needs a header row such as area,state")
        fields = {(name or "").strip().lower(): name for name in reader.fieldnames}
        area_key = (
            fields.get("area")
            or fields.get("area name")
            or fields.get("city")
            or fields.get("place")
        )
        state_key = fields.get("state") or fields.get("state name")
        places: list[tuple[str, str]] = []
        seen_places: set[tuple[str, str]] = set()
        for row in reader:
            if area_key and state_key:
                area = " ".join((row.get(area_key) or "").split())
                state = " ".join((row.get(state_key) or "").split())
            elif area_key:
                raw = (row.get(area_key) or "").strip()
                if "," not in raw:
                    continue
                area, state = [
                    " ".join(part.split()) for part in raw.rsplit(",", 1)
                ]
            else:
                raise SystemExit(
                    f"{path} needs columns named area and state "
                    "(area name / state name / city are also accepted)."
                )
            if area and state:
                key = (area.casefold(), state.casefold())
                if key not in seen_places:
                    places.append((area, state))
                    seen_places.add(key)
    return places


def load_services(path: Path) -> list[str]:
    if not path.exists():
        raise SystemExit(f"Services file not found: {path}")
    services = []
    seen_services: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        service = " ".join(line.split())
        key = service.casefold()
        if service and not service.startswith("#") and key not in seen_services:
            services.append(service)
            seen_services.add(key)
    if not services:
        raise SystemExit(f"Add at least one service to {path}")
    return services


def build_queries(places: list[tuple[str, str]], services: list[str]) -> list[dict]:
    queries = []
    seen_queries: set[str] = set()
    for area, state in places:
        for service in services:
            key = json.dumps(
                [
                    " ".join(service.split()).casefold(),
                    " ".join(area.split()).casefold(),
                    " ".join(state.split()).casefold(),
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if key in seen_queries:
                continue
            seen_queries.add(key)
            queries.append(
                {
                    "service": service,
                    "area": area,
                    "state": state,
                    "text": f"{service} in {area}, {state}",
                    "key": key,
                }
            )
    return queries


def decode_cfemail(encoded: str) -> str:
    try:
        data = bytes.fromhex(encoded)
    except ValueError:
        return ""
    if len(data) < 2:
        return ""
    key = data[0]
    return "".join(chr(byte ^ key) for byte in data[1:])


def clean_email(value: str) -> str:
    value = urllib.parse.unquote(value or "")
    value = value.strip().strip(".,;:<>()[]{}'\"")
    value = value.replace("mailto:", "").lower()
    if value.startswith("mailto:"):
        value = value[7:]
    return value.split("?")[0].strip()


def valid_email(email: str) -> bool:
    if not email or len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.split("@")
    if not local or not domain or "." not in domain:
        return False
    if local in BAD_LOCAL_PARTS or "noreply" in local or "no-reply" in local:
        return False
    tld = domain.rsplit(".", 1)[-1]
    if tld in BAD_TLDS or not tld.isalpha():
        return False
    for bad in BAD_DOMAINS:
        if domain == bad or domain.endswith("." + bad):
            return False
    return True


def extract_emails(html: str) -> set[str]:
    found: set[str] = set()
    for match in EMAIL_RE.findall(html):
        found.add(clean_email(match))
    for match in MAILTO_RE.findall(html):
        found.add(clean_email(match))
    for encoded in CF_RE.findall(html):
        found.add(clean_email(decode_cfemail(encoded)))
    return {email for email in found if valid_email(email)}


def host_of(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def is_usable_website(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = host_of(url)
    if host in {"localhost", "127.0.0.1"} or host.endswith(".local"):
        return False
    for blocked in SKIP_WEBSITE_HOSTS:
        if host == blocked or host.endswith("." + blocked):
            return False
    return True


def unwrap_google_redirect(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if "google." in host and parsed.path == "/url":
        target = urllib.parse.parse_qs(parsed.query).get("q", [None])[0]
        return target or None
    return url


def place_key(url: str) -> str:
    match = PLACE_ID_RE.search(url or "")
    if match:
        return match.group(1).lower()
    return urllib.parse.urlparse(url).path


def fetch_html(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        final = response.geturl()
        if not is_usable_website(final):
            return ""
        content_type = (response.headers.get("Content-Type") or "").lower()
        if content_type and "html" not in content_type and "text/" not in content_type:
            return ""
        return response.read(1_000_000).decode("utf-8", "ignore")


def same_site(link: str, website: str) -> bool:
    return host_of(link) == host_of(website)


def contact_links(html: str, website: str) -> list[str]:
    links = []
    seen = set()
    for href in HREF_RE.findall(html):
        absolute = urllib.parse.urljoin(website, href)
        if not is_usable_website(absolute) or not same_site(absolute, website):
            continue
        lowered = absolute.lower()
        if not any(hint in lowered for hint in CONTACT_HINTS):
            continue
        key = absolute.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        links.append(key)
        if len(links) >= 3:
            break
    return links


def emails_from_website(website: str, pause: float) -> set[str]:
    try:
        html = fetch_html(website)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return set()
    found = extract_emails(html)
    if found:
        return found
    for link in contact_links(html, website):
        time.sleep(pause)
        try:
            found |= extract_emails(fetch_html(link))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            continue
        if len(found) >= 8:
            break
    return found


class LeadWriter:
    def __init__(self, path: Path, columns: list[str]):
        self.path = path
        self.columns = columns
        new_file = not path.exists() or path.stat().st_size == 0
        if not new_file:
            with path.open(newline="", encoding="utf-8-sig") as existing:
                header = next(csv.reader(existing), [])
            if header != columns:
                raise SystemExit(
                    f"{path} has an unexpected header. Expected: "
                    f"{','.join(columns)}"
                )
        self.handle = path.open(
            "a",
            newline="",
            encoding="utf-8-sig" if new_file else "utf-8",
        )
        self.writer = csv.DictWriter(self.handle, fieldnames=columns)
        if new_file:
            self.writer.writeheader()
            self.handle.flush()

    def write(self, row: dict) -> None:
        self.writer.writerow(row)
        self.handle.flush()

    def __enter__(self) -> LeadWriter:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        self.handle.close()


def split_emails(value: str) -> set[str]:
    return {
        email.strip().lower()
        for email in (value or "").split(";")
        if email.strip()
    }


def load_lead_state(path: Path) -> tuple[set[str], set[str], int]:
    seen_places: set[str] = set()
    emails: set[str] = set()
    emails_today: set[str] = set()
    today = date.today().isoformat()
    if not path.exists() or path.stat().st_size == 0:
        return seen_places, emails, 0
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            maps_url = (row.get("Maps URL") or row.get("maps_url") or "").strip()
            if maps_url:
                seen_places.add(place_key(maps_url))
            row_emails = split_emails(row.get("Email") or row.get("email") or "")
            emails.update(row_emails)
            collected_at = row.get("Collected at") or row.get("collected_at") or ""
            if collected_at.startswith(today):
                emails_today.update(row_emails)
    return seen_places, emails, len(emails_today)


def final_row_key(company: str, email: str, industry: str) -> tuple[str, str, str]:
    return (
        " ".join(company.split()).casefold(),
        email.strip().casefold(),
        " ".join(industry.split()).casefold(),
    )


def load_final_row_keys(path: Path) -> set[tuple[str, str, str]]:
    keys: set[tuple[str, str, str]] = set()
    if not path.exists() or path.stat().st_size == 0:
        return keys
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            keys.add(
                final_row_key(
                    row.get("Company name") or "",
                    row.get("Email") or "",
                    row.get("Industry") or "",
                )
            )
    return keys


def reconcile_final_leads(
    leads_path: Path,
    writer: LeadWriter,
    known_rows: set[tuple[str, str, str]],
) -> None:
    if not leads_path.exists() or leads_path.stat().st_size == 0:
        return
    with leads_path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if not (row.get("Website") or "").strip():
                continue
            company = row.get("Company name") or ""
            industry = row.get("Industry") or ""
            emails = sorted(split_emails(row.get("Email") or "")) or [""]
            for email in emails:
                key = final_row_key(company, email, industry)
                if key in known_rows:
                    continue
                writer.write(
                    {
                        "Company name": company,
                        "Email": email,
                        "Industry": industry,
                    }
                )
                known_rows.add(key)


def load_progress(path: Path) -> dict:
    default = {
        "completed_queries": [],
        "seen_places": [],
        "daily_counts": {},
        "current_query": None,
        "last_completed_query": None,
    }
    progress = json.loads(path.read_text(encoding="utf-8")) if path.exists() else default
    temporary = path.with_suffix(".json.tmp")
    if not temporary.exists():
        return progress

    try:
        temporary_progress = json.loads(temporary.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        print(
            f"Warning: ignoring invalid temporary progress file {temporary}: {error}",
            flush=True,
        )
        return progress

    current_completed = set(progress.get("completed_queries") or [])
    temporary_completed = set(temporary_progress.get("completed_queries") or [])
    current_places = set(progress.get("seen_places") or [])
    temporary_places = set(temporary_progress.get("seen_places") or [])
    current_counts = progress.get("daily_counts") or {}
    temporary_counts = temporary_progress.get("daily_counts") or {}
    does_not_lose_progress = (
        current_completed.issubset(temporary_completed)
        and current_places.issubset(temporary_places)
        and all(
            int(count) <= int(temporary_counts.get(day, 0))
            for day, count in current_counts.items()
        )
    )
    temporary_is_newer = not path.exists() or (
        temporary.stat().st_mtime >= path.stat().st_mtime
    )
    if does_not_lose_progress and temporary_is_newer:
        os.replace(temporary, path)
        print("Recovered the latest saved progress checkpoint.", flush=True)
        return temporary_progress
    print(
        f"Warning: ignoring an older temporary progress file: {temporary}",
        flush=True,
    )
    return progress


def save_progress(
    path: Path,
    completed: set[str],
    seen_places: set[str],
    daily_counts: dict[str, int],
    current_query: dict | None,
    last_completed_query: dict | None,
) -> None:
    payload = {
        "completed_queries": sorted(completed),
        "seen_places": sorted(seen_places),
        "daily_counts": daily_counts,
        "current_query": current_query,
        "last_completed_query": last_completed_query,
    }
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def order_pending_queries(
    queries: list[dict], completed: set[str], current_query: dict | None
) -> list[dict]:
    pending = [
        query
        for query in queries
        if query["key"] not in completed and query["text"] not in completed
    ]
    current_key = current_query.get("key") if current_query else None
    if current_key:
        for index, query in enumerate(pending):
            if query["key"] == current_key:
                pending.insert(0, pending.pop(index))
                break
    return pending


def next_uncompleted_query(
    queries: list[dict], completed: set[str], after_key: str
) -> dict | None:
    start = next(
        (index for index, query in enumerate(queries) if query["key"] == after_key),
        -1,
    )
    ordered = queries[start + 1 :] + queries[: start + 1]
    return next(
        (
            query
            for query in ordered
            if query["key"] not in completed and query["text"] not in completed
        ),
        None,
    )


def dismiss_consent(page) -> None:
    labels = ("Accept all", "Reject all", "I agree")
    for frame in page.frames:
        for label in labels:
            try:
                button = frame.get_by_role("button", name=label)
                if button.count():
                    button.first.click(timeout=1500)
                    return
            except Exception:
                continue


def wait_for_results(page, timeout_s: int = 180) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if page.locator('div[role="feed"]').count():
            return True
        body = ""
        try:
            body = page.locator("body").inner_text(timeout=1000)
        except Exception:
            body = ""
        if "can't find" in body.lower() or "no results for" in body.lower():
            return False
        time.sleep(1)
    raise SystemExit(
        "Google Maps did not show results. If a human check is on screen, "
        "solve it and run the script again."
    )


def collect_place_links(page, per_query: int, seen_places: set[str]) -> tuple[list[dict], bool]:
    fresh: list[dict] = []
    looked: set[str] = set()
    stagnant = 0
    while len(fresh) < per_query and stagnant < 5:
        anchors = page.locator('div[role="feed"] a[href*="/maps/place/"]')
        added = 0
        count = anchors.count()
        for index in range(count):
            href = anchors.nth(index).get_attribute("href") or ""
            key = place_key(href)
            if not href or key in looked:
                continue
            looked.add(key)
            added += 1
            if key in seen_places:
                continue
            name = anchors.nth(index).get_attribute("aria-label") or ""
            fresh.append({"name": name.strip(), "maps_url": urllib.parse.urljoin("https://www.google.com", href), "key": key})
            if len(fresh) >= per_query:
                break
        end = page.get_by_text("reached the end of the list")
        if end.count():
            return fresh, True
        page.locator('div[role="feed"]').evaluate(
            "el => { el.scrollBy(0, Math.max(el.clientHeight, 800)); }"
        )
        page.wait_for_timeout(2500)
        if added == 0:
            stagnant += 1
        else:
            stagnant = 0
    reached_end = stagnant >= 5 and len(looked) > 0
    return fresh, reached_end


def normalize_phone(value: str) -> str | None:
    value = urllib.parse.unquote(value or "").strip()
    value = re.sub(r"^(?:phone:)?tel:", "", value, flags=re.I)
    value = re.sub(r"^phone\s*:?\s*", "", value, flags=re.I)
    digits = re.sub(r"\D", "", value)
    if 7 <= len(digits) <= 15:
        return value
    return None


def extract_phone(page) -> str | None:
    locator = page.locator(PHONE_SELECTOR)
    for index in range(locator.count()):
        item = locator.nth(index)
        candidates = (
            item.get_attribute("href") or "",
            item.get_attribute("data-item-id") or "",
            item.get_attribute("aria-label") or "",
            item.inner_text() or "",
        )
        for candidate in candidates:
            phone = normalize_phone(candidate)
            if phone:
                return phone
    return None


def extract_profile(
    page, maps_url: str, fallback_name: str
) -> tuple[str, str, str | None, str | None]:
    page.goto(maps_url, wait_until="domcontentloaded", timeout=60000)
    dismiss_consent(page)
    try:
        page.wait_for_selector("h1", timeout=20000)
    except Exception:
        pass
    name = fallback_name
    try:
        text = page.locator("h1").first.inner_text(timeout=5000).strip()
        if text:
            name = text
    except Exception:
        pass
    website = None
    for selector in WEBSITE_SELECTORS:
        locator = page.locator(selector)
        if locator.count():
            website = unwrap_google_redirect(locator.first.get_attribute("href"))
            if website:
                break
    phone = extract_phone(page)
    return name, page.url, website, phone


def launch_browser(playwright, headless: bool):
    profile = str(ROOT / "browser-profile")
    options = {
        "user_data_dir": profile,
        "headless": headless,
        "viewport": {"width": 1400, "height": 900},
        "locale": "en-US",
    }
    try:
        return playwright.chromium.launch_persistent_context(channel="chrome", **options)
    except Exception:
        return playwright.chromium.launch_persistent_context(**options)


def run_query(
    page,
    query: dict,
    args,
    leads_writer: LeadWriter,
    final_writer: LeadWriter,
    seen_final_rows: set[tuple[str, str, str]],
    seen_emails: set[str],
    seen_places: set[str],
    emails_today: list[int],
    progress_path: Path,
    completed: set[str],
    daily_counts: dict[str, int],
    last_completed_query: dict | None,
) -> bool:
    search_url = "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(query["text"])
    print(f"Searching: {query['text']}", flush=True)
    page.goto(search_url, wait_until="domcontentloaded", timeout=60000)
    dismiss_consent(page)
    if not wait_for_results(page):
        print(f"No results for {query['text']}", flush=True)
        return True
    listings, reached_end = collect_place_links(page, args.per_query, seen_places)
    print(f"  {len(listings)} new profiles", flush=True)
    for listing in listings:
        if emails_today[0] >= args.daily_cap:
            return False
        try:
            name, maps_url, website, phone = extract_profile(
                page, listing["maps_url"], listing["name"]
            )
        except Exception as error:
            print(f"  profile details unavailable ({error}); saving Maps listing", flush=True)
            name, maps_url, website, phone = (
                listing["name"],
                listing["maps_url"],
                None,
                None,
            )
        time.sleep(args.delay)
        found: set[str] = set()
        usable_website = bool(website and is_usable_website(website))
        if usable_website:
            found = emails_from_website(website, args.delay)

        for email in sorted(found - seen_emails):
            if emails_today[0] >= args.daily_cap:
                break
            seen_emails.add(email)
            emails_today[0] += 1
            daily_counts[date.today().isoformat()] = emails_today[0]
            print(
                f"  {emails_today[0]}/{args.daily_cap} "
                f"{name or listing['name']}: {email}",
                flush=True,
            )

        collected_at = datetime.now().isoformat(timespec="seconds")
        saved_emails = sorted(found.intersection(seen_emails))
        leads_writer.write(
            {
                "Company name": name or listing["name"],
                "Phone": phone or "",
                "Industry": query["service"],
                "Area": query["area"],
                "State": query["state"],
                "Website": website or "",
                "Email": "; ".join(saved_emails),
                "Maps URL": maps_url,
                "Collected at": collected_at,
            }
        )
        if usable_website:
            for email in saved_emails or [""]:
                key = final_row_key(name or listing["name"], email, query["service"])
                if key in seen_final_rows:
                    continue
                final_writer.write(
                    {
                        "Company name": name or listing["name"],
                        "Email": email,
                        "Industry": query["service"],
                    }
                )
                seen_final_rows.add(key)

        seen_places.add(listing["key"])
        save_progress(
            progress_path,
            completed,
            seen_places,
            daily_counts,
            query,
            last_completed_query,
        )
        if not website or not is_usable_website(website):
            print(f"  {name or listing['name']}: no website", flush=True)
        elif not found:
            print(f"  {name or listing['name']}: {website} (no email)", flush=True)
    return reached_end


def load_collection_state(args):
    places = load_places(Path(args.places))
    services = load_services(Path(args.services))
    if not places:
        raise SystemExit(
            f"{args.places} has no places yet. Add rows with area,state "
            f"(see {ROOT / 'places.example.csv'})."
        )
    queries = build_queries(places, services)
    progress_path = ROOT / "progress.json"
    progress = load_progress(progress_path)
    completed = set(progress.get("completed_queries") or [])
    seen_places = set(progress.get("seen_places") or [])
    daily_counts = progress.get("daily_counts") or {}
    leads_path = ROOT / "leads.csv"
    out_path = Path(args.out)
    lead_places, seen_emails, lead_emails_today = load_lead_state(leads_path)
    seen_places.update(lead_places)
    seen_final_rows = load_final_row_keys(out_path)
    emails_today_count = max(
        int(daily_counts.get(date.today().isoformat(), 0)),
        lead_emails_today,
    )
    return (
        places,
        services,
        queries,
        progress,
        completed,
        seen_places,
        daily_counts,
        leads_path,
        out_path,
        seen_emails,
        seen_final_rows,
        emails_today_count,
    )


def show_status(args) -> int:
    (
        places,
        services,
        queries,
        progress,
        completed,
        seen_places,
        daily_counts,
        leads_path,
        out_path,
        seen_emails,
        seen_final_rows,
        emails_today,
    ) = load_collection_state(args)
    pending = order_pending_queries(
        queries, completed, progress.get("current_query")
    )
    completed_count = sum(
        1
        for query in queries
        if query["key"] in completed or query["text"] in completed
    )
    print(
        f"Unique areas/services: {len(places)}/{len(services)}. "
        f"Searches complete: {completed_count}/{len(queries)}. "
        f"Businesses already seen: {len(seen_places)}. "
        f"Unique emails in leads: {len(seen_emails)}. "
        f"Website rows: {len(seen_final_rows)}. "
        f"Collected today: {emails_today}/{args.daily_cap}. "
        f"Outputs: {leads_path}, {out_path}."
    )
    last_completed = progress.get("last_completed_query")
    if not last_completed:
        last_completed = next(
            (
                query
                for query in reversed(queries)
                if query["key"] in completed or query["text"] in completed
            ),
            None,
        )
    if last_completed:
        print(f"Last completed search: {last_completed['text']}")
    if pending:
        query = pending[0]
        position = next(
            index + 1
            for index, item in enumerate(queries)
            if item["key"] == query["key"]
        )
        if progress.get("current_query"):
            print(f"Saved resume point ({position}/{len(queries)}): {query['text']}")
        elif (
            (seen_places or completed)
            and not progress.get("last_completed_query")
        ):
            print(
                "The old progress file has no exact active-search checkpoint. "
                f"Safe resume point ({position}/{len(queries)}): {query['text']}"
            )
            print("Previously seen businesses and emails will be skipped.")
        else:
            print(f"Next search ({position}/{len(queries)}): {query['text']}")
    else:
        print("All configured searches are complete.")
    return 0


def collect(args) -> int:
    (
        places,
        services,
        queries,
        progress,
        completed,
        seen_places,
        daily_counts,
        leads_path,
        out_path,
        seen_emails,
        seen_final_rows,
        emails_today_count,
    ) = load_collection_state(args)
    progress_path = ROOT / "progress.json"
    current_query = progress.get("current_query")
    last_completed_query = progress.get("last_completed_query")
    if not last_completed_query:
        last_completed_query = next(
            (
                query
                for query in reversed(queries)
                if query["key"] in completed or query["text"] in completed
            ),
            None,
        )
    pending = order_pending_queries(queries, completed, current_query)
    emails_today = [emails_today_count]
    if args.max_queries:
        pending = pending[: args.max_queries]
    legacy_progress = (
        not current_query
        and not progress.get("last_completed_query")
        and bool(seen_places or completed)
    )
    print(
        f"{len(places)} areas, {len(services)} services, "
        f"{len(pending)} searches queued. "
        f"Collected today: {emails_today[0]}/{args.daily_cap}. "
        f"Writing {leads_path} and {out_path}",
        flush=True,
    )
    if pending:
        if current_query:
            print(f"Resuming search: {pending[0]['text']}", flush=True)
        elif legacy_progress:
            print(
                "Previous progress has no exact active-search checkpoint. "
                f"Safely continuing at: {pending[0]['text']}. "
                "Previously seen businesses and emails will be skipped.",
                flush=True,
            )
        else:
            print(f"Next search: {pending[0]['text']}", flush=True)
    if emails_today[0] >= args.daily_cap:
        print("Daily cap already reached.", flush=True)
        return 0
    if not pending:
        print("Every area and service in the current files is already done.", flush=True)
        return 0

    from playwright.sync_api import sync_playwright

    with LeadWriter(leads_path, LEAD_COLUMNS) as leads_writer, LeadWriter(
        out_path, FINAL_COLUMNS
    ) as final_writer:
        reconcile_final_leads(leads_path, final_writer, seen_final_rows)
        with sync_playwright() as playwright:
            context = launch_browser(playwright, args.headless)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                for index, query in enumerate(pending):
                    if emails_today[0] >= args.daily_cap:
                        current_query = query
                        save_progress(
                            progress_path,
                            completed,
                            seen_places,
                            daily_counts,
                            current_query,
                            last_completed_query,
                        )
                        print("Daily cap reached.", flush=True)
                        break
                    current_query = query
                    save_progress(
                        progress_path,
                        completed,
                        seen_places,
                        daily_counts,
                        current_query,
                        last_completed_query,
                    )
                    finished = run_query(
                        page,
                        query,
                        args,
                        leads_writer,
                        final_writer,
                        seen_final_rows,
                        seen_emails,
                        seen_places,
                        emails_today,
                        progress_path,
                        completed,
                        daily_counts,
                        last_completed_query,
                    )
                    if finished:
                        completed.add(query["key"])
                        last_completed_query = query
                        current_query = next_uncompleted_query(
                            queries, completed, query["key"]
                        )
                        save_progress(
                            progress_path,
                            completed,
                            seen_places,
                            daily_counts,
                            current_query,
                            last_completed_query,
                        )
                    elif emails_today[0] >= args.daily_cap:
                        print(
                            f"Daily cap reached. Resume point: {query['text']}",
                            flush=True,
                        )
                        break
            finally:
                context.close()
    print(
        f"Saved {leads_path} and {out_path}. "
        f"Emails collected today: {emails_today[0]}.",
        flush=True,
    )
    return 0


def self_test() -> int:
    places = [("Austin", "Texas"), ("Miami", "Florida")]
    services = ["Salon", "Web agency"]
    queries = [item["text"] for item in build_queries(places, services)]
    assert queries == [
        "Salon in Austin, Texas",
        "Web agency in Austin, Texas",
        "Salon in Miami, Florida",
        "Web agency in Miami, Florida",
    ]
    sample = """
        <a href="mailto:hello@brightstudio.com">Email</a>
        <p>info@brightstudio.com</p>
        <span data-cfemail="2a584b4e4b6a48584f4b4e595e5f4e434504494547"></span>
        <img src="sprite@2x.png">
        <p>test@example.com</p>
        noreply@brightstudio.com
    """
    found = extract_emails(sample)
    assert "hello@brightstudio.com" in found
    assert "info@brightstudio.com" in found
    assert "rada@breadstudio.com" in found
    assert "test@example.com" not in found
    assert "noreply@brightstudio.com" not in found
    assert all(not email.endswith(".png") for email in found)
    assert decode_cfemail("2a584b4e4b6a48584f4b4e595e5f4e434504494547") == "rada@breadstudio.com"
    parsed = load_places(ROOT / "places.example.csv")
    assert parsed
    loaded_services = load_services(ROOT / "services.txt")
    assert loaded_services
    assert not valid_email("sprite@2x.png")
    assert is_usable_website("https://brightstudio.com/contact")
    assert not is_usable_website("https://facebook.com/brightstudio")
    assert len(
        build_queries(
            [("Austin", "Texas"), (" austin ", " TEXAS ")],
            ["Salon", " salon "],
        )
    ) == 1
    test_queries = build_queries(
        [("Austin", "Texas"), ("Miami", "Florida")],
        ["Salon", "Web agency"],
    )
    assert order_pending_queries(
        test_queries, set(), test_queries[2]
    )[0]["key"] == test_queries[2]["key"]
    assert next_uncompleted_query(
        test_queries, {test_queries[0]["key"]}, test_queries[0]["key"]
    )["key"] == test_queries[1]["key"]
    assert parse_args([]).daily_cap == 500

    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        places_path = Path(directory) / "places.csv"
        places_path.write_text(
            "area,state\nAustin,Texas\n austin , TEXAS \n",
            encoding="utf-8",
        )
        services_path = Path(directory) / "services.txt"
        services_path.write_text("Salon\n salon \n", encoding="utf-8")
        assert load_places(places_path) == [("Austin", "Texas")]
        assert load_services(services_path) == ["Salon"]

        lead_path = Path(directory) / "leads.csv"
        with LeadWriter(lead_path, LEAD_COLUMNS) as writer:
            writer.write(
                {
                    "Company name": "Bright Studio",
                    "Phone": "+1 555-123-4567",
                    "Industry": "Marketing agency",
                    "Area": "Austin",
                    "State": "Texas",
                    "Website": "https://brightstudio.com",
                    "Email": "hello@brightstudio.com",
                    "Maps URL": "https://www.google.com/maps/place/Bright+Studio/data=0x1234:0x5678",
                    "Collected at": datetime.now().isoformat(timespec="seconds"),
                }
            )

        assert normalize_phone("phone:tel:+1 555-123-4567") == "+1 555-123-4567"
        lead_places, lead_emails, emails_today = load_lead_state(lead_path)
        assert "0x1234:0x5678" in lead_places
        assert lead_emails == {"hello@brightstudio.com"}
        assert emails_today == 1

        output_path = Path(directory) / "finallead.csv"
        with LeadWriter(output_path, FINAL_COLUMNS) as writer:
            reconcile_final_leads(lead_path, writer, set())
        with LeadWriter(output_path, FINAL_COLUMNS) as writer:
            keys = load_final_row_keys(output_path)
            reconcile_final_leads(lead_path, writer, keys)
        with output_path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            assert reader.fieldnames == FINAL_COLUMNS
            rows = list(reader)
            assert rows == [{
                "Company name": "Bright Studio",
                "Email": "hello@brightstudio.com",
                "Industry": "Marketing agency",
            }]
        assert load_final_row_keys(output_path) == {
            ("bright studio", "hello@brightstudio.com", "marketing agency")
        }
        progress_path = Path(directory) / "progress.json"
        save_progress(
            progress_path,
            set(),
            set(),
            {},
            test_queries[2],
            test_queries[1],
        )
        saved = load_progress(progress_path)
        assert saved["current_query"]["key"] == test_queries[2]["key"]
        assert saved["last_completed_query"]["key"] == test_queries[1]["key"]
        recovery_path = Path(directory) / "recovery.json"
        today = date.today().isoformat()
        save_progress(
            recovery_path,
            set(),
            set(),
            {today: 1},
            test_queries[0],
            None,
        )
        recovery_temp = recovery_path.with_suffix(".json.tmp")
        recovery_temp.write_text(
            json.dumps(
                {
                    "completed_queries": [],
                    "seen_places": [],
                    "daily_counts": {today: 2},
                    "current_query": test_queries[1],
                    "last_completed_query": None,
                }
            ),
            encoding="utf-8",
        )
        recovered = load_progress(recovery_path)
        assert recovered["daily_counts"][today] == 2
        assert recovered["current_query"]["key"] == test_queries[1]["key"]

    print("self-test ok", flush=True)
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect public business emails into a CSV.")
    parser.add_argument("--places", default=str(ROOT / "places.csv"))
    parser.add_argument("--services", default=str(ROOT / "services.txt"))
    parser.add_argument("--out", default=str(ROOT / "finallead.csv"))
    parser.add_argument("--daily-cap", type=int, default=500)
    parser.add_argument("--per-query", type=int, default=100)
    parser.add_argument("--max-queries", type=int, default=0)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show saved progress and the next search without starting the browser",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.self_test:
        return self_test()
    if args.status:
        return show_status(args)
    return collect(args)


if __name__ == "__main__":
    raise SystemExit(main())
