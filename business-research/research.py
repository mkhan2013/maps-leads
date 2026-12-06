"""Collect public business profile details from Google Maps into MySQL SQL."""

from __future__ import annotations

import argparse
import csv
import hashlib
from html.parser import HTMLParser
import json
import re
import time
import urllib.parse
import urllib.request
from ssl import create_default_context
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
IMAGES = OUTPUT / "images"
EXCLUDE_KEYWORDS_PATH = ROOT / "exclude-keywords.txt"
RECORDS_PATH = OUTPUT / "businesses.json"
SQL_PATH = OUTPUT / "businesses.sql"
PROGRESS_PATH = OUTPUT / "progress.json"
COLLECT_IMAGES = True
TABLE_NAME = "businesses"
PLACE_ID_RE = re.compile(r"(0x[0-9a-f]+:0x[0-9a-f]+)", re.I)
EMAIL_RE = re.compile(
    r"(?<![A-Z0-9._%+-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
    r"(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+",
    re.I,
)
ALLOWED_PUBLIC_DOMAINS = {
    "gmail.com",
    "outlook.com",
    "hotmail.com",
    "live.com",
    "msn.com",
    "yahoo.com",
    "ymail.com",
    "icloud.com",
}
FILE_LIKE_TLD = {
    "png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "ico",
    "css", "js", "xml", "json", "woff", "woff2", "ttf",
}
CONTACT_HINTS = ("contact", "about", "impressum")
CARE_SERVICE_PATTERNS = {
    "Assisted Living": re.compile(r"\bassisted living\b", re.I),
    "Memory Care": re.compile(
        r"\bmemory care\b|\bdementia care\b|\bAlzheimer['’]?s care\b", re.I
    ),
    "Independent Living": re.compile(r"\bindependent living\b", re.I),
}
PLACEHOLDER_MARKERS = (
    "demo data only",
    "demo listing",
    "placeholder profile",
    "placeholder details",
    "verified facility information will be added later",
    "replace with verified data",
)
WEBSITE_TEXT_LIMIT = 300_000
WEBSITE_PAGE_LIMIT = 6
WEBSITE_LINK_HINTS = (
    "assisted",
    "memory",
    "dementia",
    "independent",
    "care",
    "living",
    "service",
)
FIELDS = [
    "unique_code",
    "search_keyword",
    "business_name",
    "service",
    "phone",
    "email",
    "website_url",
    "address",
    "city",
    "state",
    "country",
    "found_in_searches",
    "rating",
    "review_count",
    "maps_url",
    "image_url",
    "image_path",
    "image_urls",
    "image_paths",
    "care_services",
    "care_service_evidence",
    "website_check_status",
    "website_check_error",
    "website_checked_at",
    "collected_at",
]


class WebsiteContentParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text_parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._skip_depth = 0
        self._skip_text_depth = 0
        self._active_anchor: tuple[str, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in {"script", "style", "noscript", "svg"}:
            self._skip_depth += 1
        if tag in {"header", "nav", "footer"}:
            self._skip_text_depth += 1
        if tag == "a" and self._skip_depth == 0:
            self._active_anchor = (attributes.get("href") or "", [])

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg"} and self._skip_depth:
            self._skip_depth -= 1
        if tag in {"header", "nav", "footer"} and self._skip_text_depth:
            self._skip_text_depth -= 1
        if tag == "a" and self._active_anchor is not None:
            href, text_parts = self._active_anchor
            self.links.append((href, " ".join(text_parts)))
            self._active_anchor = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if not self._skip_text_depth:
            self.text_parts.append(data)
        if self._active_anchor is not None:
            self._active_anchor[1].append(data)


def normalize(value: str) -> str:
    return " ".join((value or "").split()).casefold()


def load_exclude_keywords(path: Path = EXCLUDE_KEYWORDS_PATH) -> list[str]:
    if not path.exists():
        raise SystemExit(f"Exclusion keyword file not found: {path}")
    return [
        normalize(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def matching_exclusion_keyword(name: str, keywords: list[str]) -> str | None:
    normalized_name = normalize(name)
    return next((keyword for keyword in keywords if keyword in normalized_name), None)


def remove_record_images(
    record: dict, images_directory: Path | None = None
) -> None:
    image_paths = set()
    for field in ("image_path", "image_paths"):
        value = record.get(field)
        if isinstance(value, str):
            image_paths.update(path.strip() for path in value.split(";") if path.strip())
        elif isinstance(value, list):
            image_paths.update(str(path).strip() for path in value if str(path).strip())

    image_directory = (images_directory or IMAGES).resolve()
    for path in image_paths:
        image_path = (ROOT / path).resolve()
        if image_path.parent == image_directory and image_path.is_file():
            image_path.unlink()

    code = str(record.get("unique_code") or "")
    if re.fullmatch(r"[a-f0-9]{64}", code):
        for image_path in image_directory.glob(f"{code}_*"):
            if image_path.is_file():
                image_path.unlink()


def filter_excluded_records(
    records: dict[str, dict], keywords: list[str]
) -> tuple[dict[str, dict], int]:
    filtered = {}
    removed_count = 0
    for code, record in records.items():
        if matching_exclusion_keyword(record.get("business_name", ""), keywords):
            remove_record_images(record)
            removed_count += 1
        else:
            filtered[code] = record
    return filtered, removed_count


def is_facility_search(keyword: str) -> bool:
    return any(
        re.search(pattern, keyword, re.I)
        for pattern in (
            r"\bassisted\s+living\b",
            r"\bmemory\s+care\b|\bdementia\s+care\b",
            r"\bindependent\s+living\b",
        )
    )


def load_searches(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise SystemExit(f"Input CSV not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise SystemExit("Input CSV needs keyword, city, state, country columns.")
        headers = {name.strip().casefold(): name for name in reader.fieldnames if name}
        required = ("keyword", "city", "state", "country")
        missing = [field for field in required if field not in headers]
        if missing:
            raise SystemExit(f"Input CSV is missing columns: {', '.join(missing)}")
        searches = []
        seen = set()
        for row in reader:
            entry = {
                field: " ".join((row.get(headers[field]) or "").split())
                for field in required
            }
            if not all(entry.values()):
                continue
            key = tuple(normalize(entry[field]) for field in required)
            if key not in seen:
                searches.append(entry)
                seen.add(key)
    if not searches:
        raise SystemExit("Input CSV has no complete search rows.")
    return searches


def search_key(search: dict[str, str]) -> str:
    value = "|".join(normalize(search[field]) for field in ("keyword", "city", "state", "country"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def business_code(
    maps_url: str,
    name: str,
    address: str,
    search: dict[str, str],
) -> str:
    place_id = PLACE_ID_RE.search(maps_url or "")
    if place_id:
        identity = "maps:" + place_id.group(1).casefold()
    else:
        identity = "|".join(
            normalize(value)
            for value in (
                name,
                address,
                search["city"],
                search["state"],
                search["country"],
            )
        )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def sql_text(value: str | None) -> str:
    if value is None or value == "":
        return "NULL"
    encoded = value.encode("utf-8").hex()
    return f"CONVERT(X'{encoded}' USING utf8mb4)"


def render_sql(records: dict[str, dict]) -> str:
    columns = ", ".join(f"`{field}`" for field in FIELDS)
    statements = [
        "CREATE TABLE IF NOT EXISTS `businesses` (\n"
        "  `unique_code` CHAR(64) NOT NULL,\n"
        "  `search_keyword` TEXT NOT NULL,\n"
        "  `business_name` TEXT NOT NULL,\n"
        "  `service` TEXT NULL,\n"
        "  `phone` VARCHAR(100) NULL,\n"
        "  `email` TEXT NULL,\n"
        "  `website_url` TEXT NULL,\n"
        "  `address` TEXT NULL,\n"
        "  `city` VARCHAR(200) NOT NULL,\n"
        "  `state` VARCHAR(200) NOT NULL,\n"
        "  `country` VARCHAR(200) NOT NULL,\n"
        "  `found_in_searches` TEXT NULL,\n"
        "  `rating` DECIMAL(3,2) NULL,\n"
        "  `review_count` INT UNSIGNED NULL,\n"
        "  `maps_url` TEXT NULL,\n"
        "  `image_url` TEXT NULL,\n"
        "  `image_path` TEXT NULL,\n"
        "  `image_urls` TEXT NULL,\n"
        "  `image_paths` TEXT NULL,\n"
        "  `care_services` TEXT NULL,\n"
        "  `care_service_evidence` TEXT NULL,\n"
        "  `website_check_status` VARCHAR(40) NULL,\n"
        "  `website_check_error` TEXT NULL,\n"
        "  `website_checked_at` DATETIME NULL,\n"
        "  `collected_at` DATETIME NOT NULL,\n"
        "  PRIMARY KEY (`unique_code`)\n"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;"
    ]
    migrations = (
        ("care_services", "TEXT NULL"),
        ("care_service_evidence", "TEXT NULL"),
        ("found_in_searches", "TEXT NULL"),
        ("website_check_status", "VARCHAR(40) NULL"),
        ("website_check_error", "TEXT NULL"),
        ("website_checked_at", "DATETIME NULL"),
    )
    for field, definition in migrations:
        statements.append(
            "SET @column_exists = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'businesses' "
            f"AND COLUMN_NAME = '{field}');\n"
            "SET @migration = IF(@column_exists = 0, "
            f"'ALTER TABLE `businesses` ADD COLUMN `{field}` {definition}', "
            "'SELECT 1');\n"
            "PREPARE add_business_column FROM @migration;\n"
            "EXECUTE add_business_column;\n"
            "DEALLOCATE PREPARE add_business_column;"
        )
    for record in records.values():
        values = []
        for field in FIELDS:
            value = record.get(field)
            if field == "review_count":
                values.append(str(value) if value is not None else "NULL")
            elif field == "rating":
                values.append(f"{float(value):.2f}" if value is not None else "NULL")
            elif field in {
                "care_services",
                "care_service_evidence",
                "found_in_searches",
            }:
                encoded = json.dumps(value, ensure_ascii=False) if value else None
                values.append(sql_text(encoded) if encoded is not None else "NULL")
            else:
                values.append(sql_text(str(value)) if value is not None else "NULL")
        updates = ", ".join(
            f"`{field}`=VALUES(`{field}`)" for field in FIELDS if field != "unique_code"
        )
        statements.append(
            f"INSERT INTO `{TABLE_NAME}` ({columns}) VALUES "
            f"({', '.join(values)}) ON DUPLICATE KEY UPDATE {updates};"
        )
    return "\n\n".join(statements) + "\n"


def atomic_replace(source: Path, destination: Path) -> None:
    for attempt in range(5):
        try:
            source.replace(destination)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def persist(records: dict[str, dict]) -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if COLLECT_IMAGES:
        IMAGES.mkdir(parents=True, exist_ok=True)
    temporary_records = RECORDS_PATH.with_suffix(".json.tmp")
    temporary_records.write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary_sql = SQL_PATH.with_suffix(".sql.tmp")
    temporary_sql.write_text(render_sql(records), encoding="utf-8")
    atomic_replace(temporary_records, RECORDS_PATH)
    atomic_replace(temporary_sql, SQL_PATH)


def load_records() -> dict[str, dict]:
    if not RECORDS_PATH.exists():
        return {}
    data = json.loads(RECORDS_PATH.read_text(encoding="utf-8"))
    records = {}
    for key, value in data.items():
        value = dict(value)
        if not value.get("image_urls"):
            value["image_urls"] = value.get("image_url")
        if not value.get("image_paths"):
            value["image_paths"] = value.get("image_path")
        records[str(key)] = value
    return records


def load_progress(path: Path | None = None) -> dict:
    path = path or PROGRESS_PATH
    default = {"completed_searches": [], "current_search": None}
    progress = (
        json.loads(path.read_text(encoding="utf-8"))
        if path.exists()
        else default
    )
    temporary = path.with_suffix(".json.tmp")
    if not temporary.exists():
        return progress
    try:
        candidate = json.loads(temporary.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print(f"Warning: ignoring invalid checkpoint {temporary}.", flush=True)
        return progress
    if set(progress.get("completed_searches", [])).issubset(
        set(candidate.get("completed_searches", []))
    ):
        atomic_replace(temporary, path)
        print("Recovered the latest search checkpoint.", flush=True)
        return candidate
    print(f"Warning: ignoring stale checkpoint {temporary}.", flush=True)
    return progress


def save_progress(
    completed: set[str],
    current: dict | None,
    searches_by_key: dict[str, dict[str, str]],
    last_completed: dict | None = None,
    path: Path | None = None,
) -> None:
    path = path or PROGRESS_PATH
    OUTPUT.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(
            {
                "completed_searches": sorted(completed),
                "completed_queries": [
                    {"key": key, **searches_by_key[key]}
                    for key in searches_by_key
                    if key in completed
                ],
                "current_search": current,
                "last_completed_search": last_completed,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    atomic_replace(temporary, path)


def ordered_pending_searches(
    searches: list[dict[str, str]], completed: set[str], current: dict | None
) -> list[dict[str, str]]:
    pending = [
        item for item in searches if search_key(item) not in completed
    ]
    current_key = current.get("key") if isinstance(current, dict) else current
    if current_key:
        for index, item in enumerate(pending):
            if search_key(item) == current_key:
                pending.insert(0, pending.pop(index))
                break
    return pending


def show_status(input_path: str) -> int:
    searches = load_searches(Path(input_path))
    progress = load_progress()
    completed = set(progress.get("completed_searches") or [])
    records = load_records()
    pending = ordered_pending_searches(
        searches, completed, progress.get("current_search")
    )
    print(
        f"Searches complete: {len(completed & {search_key(item) for item in searches})}"
        f"/{len(searches)}. Businesses saved: {len(records)}."
    )
    completed_queries = progress.get("completed_queries") or []
    last = progress.get("last_completed_search")
    if not last and completed_queries:
        last = completed_queries[-1]
    if not last:
        last = next(
            (item for item in reversed(searches) if search_key(item) in completed),
            None,
        )
    if last:
        print(
            "Last completed: "
            f"{last['keyword']} in {last['city']}, {last['state']}, {last['country']}"
        )
    if pending:
        next_search = pending[0]
        print(
            "Resume/next search: "
            f"{next_search['keyword']} in {next_search['city']}, "
            f"{next_search['state']}, {next_search['country']}"
        )
    else:
        print("All searches in this CSV are complete.")
    return 0


def dismiss_consent(page) -> None:
    for label in ("Accept all", "Reject all", "I agree"):
        try:
            button = page.get_by_role("button", name=label)
            if button.count():
                button.first.click(timeout=1500)
                return
        except Exception:
            continue


def get_text(page, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count():
                value = (locator.inner_text(timeout=1500) or "").strip()
                if value:
                    return value
        except Exception:
            continue
    return ""


def clean_profile_text(value: str) -> str:
    if not value:
        return ""
    value = "".join(
        character
        for character in value
        if not ("\ue000" <= character <= "\uf8ff")
    )
    lines = [" ".join(line.split()) for line in value.replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line).strip(" ,")


def get_attribute(page, selectors: tuple[str, ...], attribute: str) -> str:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count():
                value = locator.get_attribute(attribute, timeout=1500) or ""
                if value:
                    return value.strip()
        except Exception:
            continue
    return ""


def normalize_website_url(value: str) -> str:
    if not value:
        return ""
    value = urllib.parse.urljoin("https://www.google.com", value)
    parsed = urllib.parse.urlparse(value)
    if parsed.hostname and parsed.hostname.endswith("google.com") and parsed.path == "/url":
        target = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
        return target
    return value


def clean_email_address(email: str, website: str) -> str | None:
    email = email.strip().rstrip(".,;:)]").lower()
    if email.count("@") != 1:
        return None
    local, domain = email.rsplit("@", 1)
    domain = domain.rstrip(".")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", domain):
        return None
    if len(local) < 1 or len(email) > 254:
        return None
    tld = domain.rsplit(".", 1)[-1]
    if tld in FILE_LIKE_TLD:
        return None
    if local in {"noreply", "no-reply", "donotreply", "do-not-reply", "admin"}:
        return None
    if domain in ALLOWED_PUBLIC_DOMAINS:
        return email
    website_host = urllib.parse.urlparse(website).hostname or ""
    website_host = website_host[4:] if website_host.startswith("www.") else website_host
    if website_host and (
        domain == website_host
        or domain.endswith("." + website_host)
        or website_host.endswith("." + domain)
    ):
        return email
    return None


def select_one_email(emails: set[str], website: str) -> str | None:
    if not emails:
        return None
    website_host = urllib.parse.urlparse(website).hostname or ""
    website_host = website_host[4:] if website_host.startswith("www.") else website_host
    same_domain = sorted(
        email
        for email in emails
        if (domain := email.rsplit("@", 1)[-1])
        and (
            domain == website_host
            or domain.endswith("." + website_host)
            or website_host.endswith("." + domain)
        )
    )
    if same_domain:
        return same_domain[0]
    public = sorted(email for email in emails if email.rsplit("@", 1)[-1] in ALLOWED_PUBLIC_DOMAINS)
    if public:
        return public[0]
    return sorted(emails)[0]


def parse_website_html(html: str) -> WebsiteContentParser:
    parser = WebsiteContentParser()
    parser.feed(html)
    return parser


def care_service_evidence(pages: list[tuple[str, str]]) -> tuple[list[str], dict]:
    services = []
    evidence = {}
    for service, pattern in CARE_SERVICE_PATTERNS.items():
        for url, text in pages:
            match = pattern.search(text)
            if not match:
                continue
            start = max(0, match.start() - 100)
            end = min(len(text), match.end() + 100)
            snippet = " ".join(text[start:end].split())
            services.append(service)
            evidence[service] = [{"url": url, "snippet": snippet}]
            break
    return services, evidence


def classify_facility_pages(pages: list[tuple[str, str]]) -> tuple[list[str], dict, str]:
    all_text = "\n".join(text for _, text in pages)
    if any(marker in all_text.casefold() for marker in PLACEHOLDER_MARKERS):
        return [], {}, "demo_or_placeholder"
    services, evidence = care_service_evidence(pages)
    status = "website_evidence_found" if services else "no_care_services_found"
    return services, evidence, status


def analyze_facility_website(website: str) -> dict:
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    parsed_website = urllib.parse.urlparse(website)
    if parsed_website.scheme not in ("http", "https") or not parsed_website.hostname:
        return {
            "care_services": [],
            "care_service_evidence": {},
            "website_check_status": "website_missing",
            "website_check_error": None,
            "website_checked_at": None,
        }

    def canonical_host(host: str) -> str:
        return host[4:] if host.startswith("www.") else host

    def fetch_page(url: str) -> tuple[str | None, str, str | None]:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; BusinessResearch/1.0)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                final_url = response.geturl()
                final_host = urllib.parse.urlparse(final_url).hostname or ""
                if canonical_host(final_host) != canonical_host(site_host):
                    return None, final_url, "Website redirected to a different host."
                html = response.read(WEBSITE_TEXT_LIMIT).decode("utf-8", "ignore")
                return html, final_url, None
        except (OSError, ValueError) as error:
            return None, url, str(error)

    site_host = parsed_website.hostname
    html, final_url, error = fetch_page(website)
    if html is None:
        return {
            "care_services": [],
            "care_service_evidence": {},
            "website_check_status": "website_unavailable",
            "website_check_error": error,
            "website_checked_at": checked_at,
        }

    pages = []
    parser = parse_website_html(html)
    pages.append((final_url, " ".join(" ".join(parser.text_parts).split())))
    actual_host = urllib.parse.urlparse(final_url).hostname
    site_host = actual_host or site_host
    candidate_urls = []
    for href, link_text in parser.links:
        hint_text = f"{href} {link_text}".casefold()
        if not any(hint in hint_text for hint in WEBSITE_LINK_HINTS):
            continue
        target = urllib.parse.urljoin(final_url, href)
        target_parts = urllib.parse.urlparse(target)
        if (
            target_parts.scheme not in ("http", "https")
            or target_parts.hostname != site_host
        ):
            continue
        target = urllib.parse.urlunparse(target_parts._replace(fragment=""))
        if target != final_url and target not in candidate_urls:
            candidate_urls.append(target)
        if len(candidate_urls) >= WEBSITE_PAGE_LIMIT - 1:
            break

    for target in candidate_urls:
        page_html, page_url, _page_error = fetch_page(target)
        if page_html is None:
            continue
        page_parser = parse_website_html(page_html)
        pages.append(
            (page_url, " ".join(" ".join(page_parser.text_parts).split()))
        )

    services, evidence, status = classify_facility_pages(pages)
    return {
        "care_services": services,
        "care_service_evidence": evidence,
        "website_check_status": status,
        "website_check_error": None,
        "website_checked_at": checked_at,
    }


def fetch_public_emails(website: str) -> set[str]:
    if not website:
        return set()
    parsed = urllib.parse.urlparse(website)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return set()
    request = urllib.request.Request(
        website, headers={"User-Agent": "Mozilla/5.0 (compatible; BusinessResearch/1.0)"}
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            html = response.read(500_000).decode("utf-8", "ignore")
            base = response.geturl()
    except (OSError, ValueError):
        return set()
    emails = {
        cleaned
        for email in EMAIL_RE.findall(html)
        if (cleaned := clean_email_address(email, website)) is not None
    }
    if emails:
        return emails
    links = re.findall(r"""href=["']([^"']+)["']""", html, re.I)
    for link in links:
        if not any(hint in link.casefold() for hint in CONTACT_HINTS):
            continue
        target = urllib.parse.urljoin(base, link)
        target_parsed = urllib.parse.urlparse(target)
        if target_parsed.hostname != urllib.parse.urlparse(base).hostname:
            continue
        try:
            contact_request = urllib.request.Request(
                target,
                headers={"User-Agent": "Mozilla/5.0 (compatible; BusinessResearch/1.0)"},
            )
            with urllib.request.urlopen(contact_request, timeout=12) as response:
                page_html = response.read(500_000).decode("utf-8", "ignore")
            emails.update(
                cleaned
                for email in EMAIL_RE.findall(page_html)
                if (cleaned := clean_email_address(email, website)) is not None
            )
        except (OSError, ValueError):
            continue
        if emails:
            break
    return emails


def parse_reviews(page) -> tuple[float | None, int | None]:
    candidates: list[str] = []
    selectors = (
        '[aria-label*="stars"]',
        '[aria-label*="reviews"]',
        '[aria-label*="review"]',
        '[role="button"][aria-label]',
        'span[aria-label]',
    )
    for selector in selectors:
        try:
            locator = page.locator(selector)
            for index in range(min(locator.count(), 100)):
                aria = locator.nth(index).get_attribute("aria-label") or ""
                if aria:
                    candidates.append(aria)
        except Exception:
            continue
    try:
        body = page.locator("body").inner_text(timeout=3000)
        candidates.append(body)
    except Exception:
        pass

    patterns = (
        re.compile(
            r"(?<!\d)([1-5]\.\d)\s+(?:stars?|out of 5).{0,20}"
            r"([\d,]+)\s+(?:reviews?|ratings?)",
            re.I,
        ),
        re.compile(
            r"([\d,]+)\s+(?:reviews?|ratings?).{0,20}"
            r"(?<!\d)([1-5]\.\d)\s+(?:stars?|out of 5)",
            re.I,
        ),
        re.compile(
            r"(?<!\d)([1-5]\.\d)\s*\(\s*([\d,]+)\s+(?:reviews?|ratings?)\s*\)",
            re.I,
        ),
        re.compile(
            r"(?<!\d)([1-5]\.\d)\s*\(\s*([\d,]+)\s*\)",
            re.I,
        ),
    )
    for candidate in candidates:
        for pattern in patterns:
            match = pattern.search(candidate.replace("\n", " "))
            if not match:
                continue
            groups = match.groups()
            if pattern is patterns[1]:
                try:
                    review_count = int(groups[0].replace(",", ""))
                    rating = float(groups[1])
                except ValueError:
                    continue
            else:
                try:
                    rating = float(groups[0])
                    review_count = int(groups[1].replace(",", ""))
                except ValueError:
                    continue
            if 1.0 <= rating <= 5.0 and 0 <= review_count <= 10_000_000:
                return round(rating, 1), review_count
    return None, None


def download_profile_images(
    page,
    code: str,
) -> tuple[list[str], list[str]]:
    candidate_urls: list[str] = []
    def add_candidate(candidate: str) -> None:
        candidate = candidate.strip()
        if not candidate.startswith("http"):
            candidate = urllib.parse.urljoin("https://www.google.com", candidate)
        if not candidate.startswith("http"):
            return
        parsed = urllib.parse.urlparse(candidate)
        if not parsed.hostname or not parsed.hostname.endswith(".googleusercontent.com"):
            return
        if re.search(r"(?:=w(?:32|36|48|64)-h(?:32|36|48|64)|=w(?:32|36|48|64)-h)", candidate):
            return
        if candidate not in candidate_urls:
            candidate_urls.append(candidate)

    strict_selectors = (
        'button[aria-label*="Photo"] img',
        'button[aria-label*="photo"] img',
        'button[data-photo-index] img',
        'img[alt*="Photos"]',
        'img[alt*="Photo"]',
        "img[src*='googleusercontent.com']",
    )
    for selector in strict_selectors:
        try:
            locator = page.locator(selector)
            for index in range(min(locator.count(), 20)):
                candidate = locator.nth(index).get_attribute("src") or ""
                add_candidate(candidate)
        except Exception:
            continue

    try:
        page.wait_for_timeout(3000)
        controls = [
            page.locator("div.fontBodyMedium.nWfed").filter(
                has_text="See photos"
            ),
            page.locator("button, div[role='button'], a").filter(
                has_text=re.compile(r"(?i)\b\d*\s*photos?\b")
            ),
            page.get_by_text("Photos", exact=False),
            page.locator(
                'button[aria-label*="Photo"], '
                'button[aria-label*="photo"], '
                'div[role="button"][aria-label*="photo"], '
                'div[role="button"][aria-label*="Photo"]'
            ),
        ]
        for control in controls:
            if control.count():
                control.first.click(timeout=4000)
                page.wait_for_timeout(5000)
                break
    except Exception:
        pass

    try:
        for index in range(5):
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(700)
        for index in range(12):
            gallery_images = page.locator("img[src*='googleusercontent.com']")
            for image_index in range(min(gallery_images.count(), 150)):
                candidate = gallery_images.nth(image_index).get_attribute("src") or ""
                add_candidate(candidate)
            if len(candidate_urls) >= 7:
                break
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(1100)
        gallery_images = page.locator("img[src*='googleusercontent.com']")
        for index in range(min(gallery_images.count(), 150)):
            candidate = gallery_images.nth(index).get_attribute("src") or ""
            add_candidate(candidate)
    except Exception:
        pass

    try:
        html = page.content()
        for match in re.findall(
            r"https://(?:lh[1-6]|[a-z]+)\\.googleusercontent\\.com/"
            r"[^\"\\\s<>]+",
            html,
        ):
            candidate = html.unescape(match) if hasattr(html, "unescape") else match
            candidate = candidate.rstrip("\\,")
            add_candidate(candidate)
    except Exception:
        pass

    downloaded_urls: list[str] = []
    downloaded_paths: list[str] = []
    for candidate in candidate_urls:
        parsed = urllib.parse.urlparse(candidate)
        if parsed.hostname not in {
            "lh3.googleusercontent.com",
            "lh4.googleusercontent.com",
            "lh5.googleusercontent.com",
            "lh6.googleusercontent.com",
        } and not parsed.hostname.endswith(".googleusercontent.com"):
            continue
        request = urllib.request.Request(
            candidate,
            headers={"User-Agent": "Mozilla/5.0 (compatible; BusinessResearch/1.0)"},
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=20,
                context=create_default_context(),
            ) as response:
                content_type = (response.headers.get("Content-Type") or "").casefold()
                if not content_type.startswith(("image/jpeg", "image/png", "image/webp")):
                    continue
                data = response.read(8_000_000)
        except (OSError, ValueError):
            continue
        if len(data) < 10_000:
            continue
        if data.startswith(b"\xff\xd8\xff"):
            extension = ".jpg"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = ".png"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            extension = ".webp"
        else:
            continue

        IMAGES.mkdir(parents=True, exist_ok=True)
        index = len(downloaded_paths) + 1
        absolute = IMAGES / f"{code}_{index}{extension}"
        try:
            relative = absolute.relative_to(ROOT)
        except ValueError:
            relative = absolute
        temporary = absolute.with_suffix(extension + ".tmp")
        temporary.write_bytes(data)
        atomic_replace(temporary, absolute)
        downloaded_urls.append(candidate)
        downloaded_paths.append(str(relative).replace("\\", "/"))
        if len(downloaded_paths) >= 7:
            break
    if len(downloaded_paths) == 0:
        return downloaded_urls, downloaded_paths
    if len(downloaded_paths) < 5:
        for path_text in downloaded_paths:
            absolute = ROOT / path_text
            if absolute.exists():
                absolute.unlink()
        return [], []
    return downloaded_urls[:7], downloaded_paths[:7]


def profile_record(
    page,
    search: dict[str, str],
    listing: dict,
    collect_images: bool = True,
) -> dict:
    maps_url = listing["maps_url"]
    if "&hl=en" not in maps_url:
        separator = "&" if "?" in maps_url else "?"
        maps_url = maps_url + separator + "hl=en&authuser=0"
    elif "&authuser=0" not in maps_url:
        maps_url = maps_url.replace("&hl=en", "&hl=en&authuser=0")
    page.goto(
        maps_url,
        wait_until="domcontentloaded",
        timeout=60000,
    )
    dismiss_consent(page)
    try:
        page.wait_for_selector("h1", timeout=10000)
    except Exception:
        pass
    name = get_text(page, ("h1",)) or listing["name"]
    address = clean_profile_text(
        get_text(
            page,
            ('button[data-item-id="address"]', '[data-item-id="address"]'),
        )
    )
    phone_href = get_attribute(
        page,
        ('a[href^="tel:"]', '[data-item-id^="phone:"]'),
        "href",
    )
    phone = re.sub(r"^tel:", "", phone_href, flags=re.I)
    if not phone:
        phone = clean_profile_text(
            get_text(
                page,
                ('button[data-item-id^="phone:"]', '[data-item-id^="phone:"]'),
            )
        )
    website_url = normalize_website_url(get_attribute(
        page,
        (
            'a[data-item-id="authority"]',
            'a[aria-label^="Website"]',
            'a[data-tooltip="Open website"]',
        ),
        "href",
    ))
    facility_search = is_facility_search(search["keyword"])
    if facility_search:
        website_data = analyze_facility_website(website_url)
    else:
        website_data = {
            "care_services": [],
            "care_service_evidence": {},
            "website_check_status": "not_applicable",
            "website_check_error": None,
            "website_checked_at": None,
        }
    emails = fetch_public_emails(website_url)
    selected_email = select_one_email(emails, website_url)
    rating, review_count = parse_reviews(page)
    collected = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    code = business_code(listing["maps_url"], name, address, search)
    image_urls, image_paths = (
        download_profile_images(page, code) if collect_images else ([], [])
    )
    primary_image_url = image_urls[0] if image_urls else None
    primary_image_path = image_paths[0] if image_paths else None
    services = website_data["care_services"]
    return {
        "unique_code": code,
        "search_keyword": search["keyword"],
        "business_name": name,
        "service": (
            "; ".join(services) if services else None
        ) if facility_search else search["keyword"],
        "phone": phone or None,
        "email": selected_email,
        "website_url": website_url or None,
        "address": address or None,
        "city": search["city"],
        "state": search["state"],
        "country": search["country"],
        "found_in_searches": [
            {
                "keyword": search["keyword"],
                "city": search["city"],
                "state": search["state"],
                "country": search["country"],
            }
        ],
        "rating": rating,
        "review_count": review_count,
        "maps_url": listing["maps_url"],
        "image_url": primary_image_url,
        "image_path": primary_image_path,
        "image_urls": "; ".join(image_urls) or None,
        "image_paths": "; ".join(image_paths) or None,
        **website_data,
        "collected_at": collected,
    }


def merge_business_records(existing: dict, incoming: dict) -> dict:
    merged = {**existing, **incoming}
    found_in_searches = []
    seen_searches = set()
    for record in (existing, incoming):
        searches = record.get("found_in_searches")
        if not searches:
            if all(record.get(field) for field in ("search_keyword", "city", "state", "country")):
                searches = [
                    {
                        "keyword": record["search_keyword"],
                        "city": record["city"],
                        "state": record["state"],
                        "country": record["country"],
                    }
                ]
        if not isinstance(searches, list):
            continue
        for search in searches:
            if not isinstance(search, dict) or not all(
                isinstance(search.get(field), str) and search[field].strip()
                for field in ("keyword", "city", "state", "country")
            ):
                continue
            search = {
                field: search[field]
                for field in ("keyword", "city", "state", "country")
            }
            key = search_key(search)
            if key not in seen_searches:
                seen_searches.add(key)
                found_in_searches.append(search)
    merged["found_in_searches"] = found_in_searches
    services = list(
        dict.fromkeys(
            (existing.get("care_services") or [])
            + (incoming.get("care_services") or [])
        )
    )
    evidence = dict(existing.get("care_service_evidence") or {})
    evidence.update(incoming.get("care_service_evidence") or {})
    merged["care_services"] = services
    merged["care_service_evidence"] = evidence
    if incoming.get("website_check_status") == "demo_or_placeholder":
        merged["care_services"] = []
        merged["care_service_evidence"] = {}
        merged["service"] = None
    elif services:
        merged["service"] = "; ".join(services)
        if incoming.get("website_check_status") == "no_care_services_found":
            merged["website_check_status"] = "website_evidence_found"
    return merged


def collect_map_listings(page, max_results: int) -> list[dict[str, str]]:
    feed = page.locator('div[role="feed"]').first
    listings = []
    seen_urls = set()
    stagnant_scrolls = 0
    scroll_attempts = 0

    def collect_visible() -> None:
        links = feed.locator('a[href*="/maps/place/"]')
        for index in range(links.count()):
            anchor = links.nth(index)
            href = anchor.get_attribute("href") or ""
            if not href or href in seen_urls:
                continue
            seen_urls.add(href)
            listings.append(
                {
                    "maps_url": urllib.parse.urljoin(
                        "https://www.google.com", href
                    ),
                    "name": anchor.get_attribute("aria-label") or "",
                }
            )
            if len(listings) >= max_results:
                break

    while len(listings) < max_results and scroll_attempts < 40:
        collect_visible()
        if len(listings) >= max_results:
            break
        previous_count = len(listings)
        try:
            scroll_attempts += 1
            previous_height = feed.evaluate("(element) => element.scrollHeight")
            feed.evaluate("(element) => { element.scrollTop = element.scrollHeight; }")
            page.wait_for_timeout(1200)
            collect_visible()
            current_height = feed.evaluate("(element) => element.scrollHeight")
        except Exception as error:
            print(f"  Could not load more Maps listings: {error}", flush=True)
            break

        if len(listings) == previous_count and current_height <= previous_height:
            stagnant_scrolls += 1
            if stagnant_scrolls >= 3:
                break
        else:
            stagnant_scrolls = 0

    return listings


def collect(args) -> int:
    searches = load_searches(Path(args.input))
    progress = load_progress()
    completed = set(progress.get("completed_searches") or [])
    exclude_keywords = load_exclude_keywords()
    records, removed_count = filter_excluded_records(
        load_records(), exclude_keywords
    )
    persist(records)
    if removed_count:
        print(
            f"Removed {removed_count} saved businesses matching "
            f"{EXCLUDE_KEYWORDS_PATH.name}.",
            flush=True,
        )
    searches_by_key = {
        search_key(search): search for search in searches
    }
    last_completed = progress.get("last_completed_search")
    if not last_completed:
        last_completed = next(
            (
                {"key": search_key(item), **item}
                for item in reversed(searches)
                if search_key(item) in completed
            ),
            None,
        )
    pending = ordered_pending_searches(
        searches, completed, progress.get("current_search")
    )
    if args.max_searches:
        pending = pending[: args.max_searches]
    print(
        f"{len(searches)} unique searches; {len(records)} businesses already saved. "
        f"{len(pending)} searches queued. Output: {SQL_PATH}",
        flush=True,
    )
    if not pending:
        print("All searches in this CSV are complete.", flush=True)
        return 0

    from playwright.sync_api import sync_playwright

    profile_dir = OUTPUT / "browser-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        try:
            context = playwright.chromium.launch_persistent_context(
                str(profile_dir),
                channel="chrome",
                headless=args.headless,
                locale="en-US",
                viewport={"width": 1400, "height": 900},
            )
        except Exception:
            context = playwright.chromium.launch_persistent_context(
                str(profile_dir),
                headless=args.headless,
                locale="en-US",
                viewport={"width": 1400, "height": 900},
            )
        page = context.pages[0] if context.pages else context.new_page()
        try:
            for search in pending:
                key = search_key(search)
                current = {"key": key, **search}
                save_progress(completed, current, searches_by_key, last_completed)
                text = f"{search['keyword']} in {search['city']}, {search['state']}, {search['country']}"
                query = " ".join(
                    search[field] for field in ("keyword", "city", "state", "country")
                )
                url = (
                    "https://www.google.com/maps/search/?api=1&query="
                    + urllib.parse.quote(query)
                )
                print(f"Searching: {text}", flush=True)
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                dismiss_consent(page)
                try:
                    page.wait_for_selector('div[role="feed"]', timeout=30000)
                except Exception as error:
                    raise SystemExit(
                        "Google Maps results did not load. Complete any browser "
                        f"verification and retry. Details: {error}"
                    )

                listings = collect_map_listings(page, args.max_results)
                print(f"  Found {len(listings)} listings.", flush=True)

                for listing in listings:
                    matched_keyword = matching_exclusion_keyword(
                        listing.get("name", ""), exclude_keywords
                    )
                    if matched_keyword:
                        print(
                            f"  Excluded listing name matching "
                            f"'{matched_keyword}': {listing['name']}",
                            flush=True,
                        )
                        continue
                    try:
                        record = profile_record(
                            page,
                            search,
                            listing,
                            collect_images=not args.no_images,
                        )
                    except Exception as error:
                        print(
                            f"  Skipped a profile because it could not be read: {error}",
                            flush=True,
                        )
                        continue
                    matched_keyword = matching_exclusion_keyword(
                        record["business_name"], exclude_keywords
                    )
                    if matched_keyword:
                        remove_record_images(record)
                        print(
                            f"  Excluded profile name matching "
                            f"'{matched_keyword}': {record['business_name']}",
                            flush=True,
                        )
                        continue
                    records[record["unique_code"]] = merge_business_records(
                        records.get(record["unique_code"], {}),
                        record,
                    )
                    persist(records)
                    print(
                        f"  Saved: {record['business_name']} "
                        f"(website: {record['website_check_status']})",
                        flush=True,
                    )
                    time.sleep(args.delay)

                completed.add(key)
                last_completed = {"key": key, **search}
                current = None
                save_progress(completed, current, searches_by_key, last_completed)
        finally:
            context.close()
    print(f"Saved {len(records)} unique businesses to {SQL_PATH}.", flush=True)
    return 0


def sample_records() -> dict[str, dict]:
    samples = [
        ("Coffee shop", "Austin", "Texas", "United States", "Sample Coffee One"),
        ("Bookstore", "Seattle", "Washington", "United States", "Sample Books Two"),
        ("Bakery", "Toronto", "Ontario", "Canada", "Sample Bakery Three"),
    ]
    records = {}
    for keyword, city, state, country, name in samples:
        search = {
            "keyword": keyword,
            "city": city,
            "state": state,
            "country": country,
        }
        code = business_code("", name, f"{city}, {state}", search)
        records[code] = {
            "unique_code": code,
            "search_keyword": keyword,
            "business_name": name,
            "service": keyword,
            "phone": None,
            "email": None,
            "website_url": None,
            "address": f"{city}, {state}",
            "city": city,
            "state": state,
            "country": country,
            "found_in_searches": [
                {
                    "keyword": keyword,
                    "city": city,
                    "state": state,
                    "country": country,
                }
            ],
            "rating": None,
            "review_count": None,
            "maps_url": None,
            "image_url": None,
            "image_path": None,
            "image_urls": None,
            "image_paths": None,
            "care_services": [],
            "care_service_evidence": {},
            "website_check_status": "website_missing",
            "website_check_error": None,
            "website_checked_at": None,
            "collected_at": "2026-01-01 00:00:00",
        }
    return records


def self_test() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        input_path = Path(directory) / "searches.csv"
        input_path.write_text(
            "keyword,city,state,country\n"
            "Coffee shop,Austin,Texas,United States\n"
            " coffee shop , austin , TEXAS , united states \n"
            "Bakery,Toronto,Ontario,Canada\n",
            encoding="utf-8",
        )
        searches = load_searches(input_path)
        assert len(searches) == 2
        assert search_key(searches[0]) == search_key(
            {
                "keyword": " coffee shop ",
                "city": "austin",
                "state": "TEXAS",
                "country": "united states",
            }
        )
        assert search_key(searches[0]) != search_key(
            {
                **searches[0],
                "keyword": "Web development agency",
            }
        )
        assert search_key(searches[0]) != search_key(
            {
                **searches[0],
                "city": "Gaya",
            }
        )
        place_url = (
            "https://www.google.com/maps/place/Sample/data/"
            "0x888917b4b74bdd25:0x677440cda0e4d802"
        )
        other_keyword_search = {
            **searches[0],
            "keyword": "Website design agency",
        }
        assert business_code(
            place_url, "Sample Agency", "Patna", searches[0]
        ) == business_code(
            place_url, "Sample Agency", "Patna", other_keyword_search
        )
        test_current = {"key": search_key(searches[1]), **searches[1]}
        pending = ordered_pending_searches(searches, set(), test_current)
        assert pending[0] == searches[1]
        progress_path = Path(directory) / "progress.json"
        by_key = {search_key(item): item for item in searches}
        save_progress(set(), test_current, by_key, None, progress_path)
        saved = load_progress(progress_path)
        assert saved["current_search"]["city"] == "Toronto"
        save_progress(
            {search_key(searches[0])},
            None,
            by_key,
            {"key": search_key(searches[0]), **searches[0]},
            progress_path,
        )
        assert load_progress(progress_path)["completed_queries"][0]["keyword"] == "Coffee shop"
        completed_query = load_progress(progress_path)["completed_queries"][0]
        assert (
            completed_query["city"],
            completed_query["state"],
            completed_query["country"],
        ) == ("Austin", "Texas", "United States")
        exclusion_path = Path(directory) / "exclude-keywords.txt"
        exclusion_path.write_text(
            "# comments are ignored\nlocator\n Placement \n\n",
            encoding="utf-8",
        )
        exclusions = load_exclude_keywords(exclusion_path)
        assert exclusions == ["locator", "placement"]
        assert matching_exclusion_keyword("Assisted Living LOCATORS", exclusions) == (
            "locator"
        )
        assert matching_exclusion_keyword("Senior Placement Services", exclusions) == (
            "placement"
        )
        assert matching_exclusion_keyword("Galleria Woods", exclusions) is None
        filtered, removed_count = filter_excluded_records(
            {
                "locator": {"business_name": "Assisted Living Locators"},
                "facility": {"business_name": "Galleria Woods"},
            },
            exclusions,
        )
        assert removed_count == 1
        assert list(filtered) == ["facility"]
        images_directory = Path(directory) / "images"
        images_directory.mkdir()
        image_code = "a" * 64
        recorded_image = images_directory / f"{image_code}_1.jpg"
        orphaned_image = images_directory / f"{image_code}_7.jpg"
        unrelated_image = images_directory / f"{'b' * 64}_1.jpg"
        for image in (recorded_image, orphaned_image, unrelated_image):
            image.write_bytes(b"image")
        remove_record_images(
            {
                "unique_code": image_code,
                "image_paths": str(recorded_image),
            },
            images_directory,
        )
        assert not recorded_image.exists()
        assert not orphaned_image.exists()
        assert unrelated_image.exists()
    records = sample_records()
    records[next(iter(records))]["care_services"] = ["Assisted Living", "Memory Care"]
    records[next(iter(records))]["care_service_evidence"] = {
        "Assisted Living": [
            {"url": "https://example.org/care", "snippet": "Assisted living"}
        ]
    }
    sql = render_sql(records)
    assert len(records) == 3
    assert sql.count("INSERT INTO `businesses`") == 3
    assert sql.count("ON DUPLICATE KEY UPDATE") == 3
    assert "`care_services` TEXT NULL" in sql
    assert "ALTER TABLE `businesses` ADD COLUMN `care_services` TEXT NULL" in sql
    assert "`found_in_searches` TEXT NULL" in sql
    assert "ALTER TABLE `businesses` ADD COLUMN `found_in_searches` TEXT NULL" in sql
    assert sql_text('["Assisted Living", "Memory Care"]') in sql
    assert all(len(record["unique_code"]) == 64 for record in records.values())
    assert sql_text("O'Reilly") == "CONVERT(X'4f275265696c6c79' USING utf8mb4)"
    assert normalize_website_url("") == ""
    assert normalize_website_url(
        "https://www.google.com/url?q=https%3A%2F%2Fexample.org"
    ) == "https://example.org"
    assert clean_profile_text("\ue0c8\n221 W N Loop Blvd, Austin, TX") == (
        "221 W N Loop Blvd, Austin, TX"
    )
    assert clean_profile_text("\ue0c8\n221 W N Loop Blvd, Austin, TX") == (
        "221 W N Loop Blvd, Austin, TX"
    )
    assert clean_email_address("hello@epochcoffee.com", "https://epochcoffee.com") == (
        "hello@epochcoffee.com"
    )
    assert clean_email_address("owner@gmail.com", "https://epochcoffee.com") == (
        "owner@gmail.com"
    )
    assert clean_email_address("person@outlook.com", "https://epochcoffee.com") == (
        "person@outlook.com"
    )
    assert clean_email_address("sprite@2x.png", "https://epochcoffee.com") is None
    assert clean_email_address("photo@website.jpg", "https://epochcoffee.com") is None
    assert clean_email_address("random@unrelated.org", "https://epochcoffee.com") is None
    assert select_one_email(
        {"owner@gmail.com", "hello@epochcoffee.com"},
        "https://epochcoffee.com",
    ) == "hello@epochcoffee.com"
    assert select_one_email(
        {"person@outlook.com", "owner@gmail.com"},
        "https://epochcoffee.com",
    ) == "owner@gmail.com"
    website_page = parse_website_html(
        "<html><head><script>Memory Care</script></head><body>"
        "<nav><a href='/memory-care'>Memory Care</a></nav>"
        "<a href='/services'>Assisted Living</a>"
        "<p>Our community offers independent living.</p>"
        "</body></html>"
    )
    services, evidence, status = classify_facility_pages(
        [("https://example.org/", " ".join(website_page.text_parts))]
    )
    assert services == ["Assisted Living", "Independent Living"]
    assert set(evidence) == set(services)
    assert status == "website_evidence_found"
    assert ("/memory-care", "Memory Care") in website_page.links
    demo_services, demo_evidence, demo_status = classify_facility_pages(
        [
            (
                "https://thriveelder.com/facility/demo-facility-a",
                "Placeholder profile. Assisted Living Memory Care Independent Living. "
                "Verified facility information will be added later.",
            )
        ]
    )
    assert demo_services == []
    assert demo_evidence == {}
    assert demo_status == "demo_or_placeholder"
    assert is_facility_search("Assisted living facility")
    assert is_facility_search("Dementia care home")
    assert is_facility_search("Independent living facility")
    assert not is_facility_search("Coffee shop")
    old_record = {
        "care_services": ["Assisted Living"],
        "care_service_evidence": {"Assisted Living": [{"url": "https://example.org"}]},
    }
    new_record = {
        "service": "Memory Care",
        "care_services": ["Memory Care"],
        "care_service_evidence": {"Memory Care": [{"url": "https://example.org/care"}]},
    }
    merged = merge_business_records(old_record, new_record)
    assert merged["care_services"] == ["Assisted Living", "Memory Care"]
    assert set(merged["care_service_evidence"]) == {
        "Assisted Living",
        "Memory Care",
    }
    first_search = {
        "keyword": "web development agency",
        "city": "Patna",
        "state": "Bihar",
        "country": "India",
    }
    second_search = {
        "keyword": "website design agency",
        "city": "Patna",
        "state": "Bihar",
        "country": "India",
    }
    tracked = merge_business_records(
        {
            "search_keyword": first_search["keyword"],
            "city": first_search["city"],
            "state": first_search["state"],
            "country": first_search["country"],
            "found_in_searches": [first_search],
        },
        {
            "search_keyword": second_search["keyword"],
            "city": second_search["city"],
            "state": second_search["state"],
            "country": second_search["country"],
            "found_in_searches": [second_search],
        },
    )
    assert tracked["found_in_searches"] == [first_search, second_search]
    tracked_again = merge_business_records(
        tracked,
        {
            **tracked,
            "found_in_searches": [second_search],
        },
    )
    assert tracked_again["found_in_searches"] == [first_search, second_search]
    demo_merge = merge_business_records(
        merged,
        {
            "service": None,
            "care_services": [],
            "care_service_evidence": {},
            "website_check_status": "demo_or_placeholder",
        },
    )
    assert demo_merge["care_services"] == []
    assert demo_merge["service"] is None
    print("self-test ok (3 sample businesses; no live data collected)", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Search Google Maps for businesses and export deduplicated MySQL SQL."
    )
    parser.add_argument("--input", default=str(ROOT / "searches.csv"))
    parser.add_argument("--max-results", type=int, default=20)
    parser.add_argument("--max-searches", type=int, default=0)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--output-dir", default=str(OUTPUT))
    parser.add_argument(
        "--no-images",
        action="store_true",
        help="Skip profile photo collection and downloads.",
    )
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    configure_output(Path(args.output_dir), collect_images=not args.no_images)
    if args.max_results < 1:
        parser.error("--max-results must be at least 1")
    if args.self_test:
        return self_test()
    if args.status:
        return show_status(args.input)
    return collect(args)


def configure_output(output_directory: Path, collect_images: bool = True) -> None:
    global OUTPUT, IMAGES, RECORDS_PATH, SQL_PATH, PROGRESS_PATH, COLLECT_IMAGES
    OUTPUT = output_directory.resolve()
    IMAGES = OUTPUT / "images"
    RECORDS_PATH = OUTPUT / "businesses.json"
    SQL_PATH = OUTPUT / "businesses.sql"
    PROGRESS_PATH = OUTPUT / "progress.json"
    COLLECT_IMAGES = collect_images


if __name__ == "__main__":
    raise SystemExit(main())
