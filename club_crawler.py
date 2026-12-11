#!/usr/bin/env python3
"""
Global Independent Club Crawler & AI Parser
Discovers career pages across 28,600+ club domains, uses Gemini 2.5 Flash to extract full HTML job
descriptions, city/region locations, and structured salaries, preserves unchanged active jobs in SQLite
with strict foreign-key deletions, rotates daily scans fairly, and enforces JBoard's exact taxonomy.
"""

import concurrent.futures
import csv
import hashlib
import html
import json
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape

# --- CONFIGURATION ---
CSV_FILE = "Data Golf Clubs September 2020.xlsx - Sheet1.csv"
DB_FILE = "clubs.db"
OUTPUT_XML = "public/independent_clubs.xml"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
# 8 workers for fast HTTP discovery & hash checks; Gemini calls are serialized via _GEMINI_LOCK below
MAX_WORKERS = 8
TIMEOUT = 10
MIN_DESC_CHARS = 80
MAX_RUNTIME_SECONDS = (5 * 3600) + (15 * 60)  # 5 hours and 15 minutes

# Strict global rate limiter so concurrent HTTP workers never exceed Gemini's 15 RPM free-tier limit
_GEMINI_LOCK = threading.Lock()
_LAST_GEMINI_CALL = 0.0
GEMINI_MIN_INTERVAL = 4.2

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

GLOBAL_TITLE_ANTI_KEYWORDS = [
    "tennis", "spa therapist", "spa attendant", "spa manager", "spa receptionist",
    "massage", "yoga", "ski ", "ski-", "snowboard", "esthetician", "hair stylist",
    "nail technician", "childcare", "nanny", "lifeguard", "pool attendant",
    "casual pool", "swim instructor", "equestrian"
]

PRIORITY_COUNTRIES = {
    "england", "scotland", "wales", "northern ireland", "uk", "united kingdom",
    "ireland", "usa", "united states", "canada", "australia", "spain", "portugal",
    "france", "germany", "uae", "united arab emirates", "global"
}

ALLOWED_JOB_TYPES = {"Full-time", "Part-time", "Contract", "Internship", "Temp"}


# --- XML & HTML SANITIZATION ---
def _xml_safe(value):
    if value is None:
        return ""
    return escape(_XML_ILLEGAL_RE.sub("", str(value)))


def _cdata_safe(value):
    if not value:
        return ""
    cleaned = _XML_ILLEGAL_RE.sub("", str(value))
    return cleaned.replace("]]>", "]]]]><![CDATA[>")


def _plain_text(raw_html):
    if not raw_html:
        return ""
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", str(raw_html), flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", html.unescape(txt)).strip()


# --- STRICT TAXONOMY MAPPERS ---
def map_category(raw_cat, title, desc):
    search_text = f"{str(raw_cat)} {str(title)}".lower()
    if any(k in search_text for k in ["agronomy", "turf", "greenkeep", "grounds", "landscap", "course maintenance", "mechanic", "superintendent", "irrigation"]):
        return "Greenkeeping"
    if any(k in search_text for k in ["food", "beverage", "f&b", "culinary", "chef", "cook", "bartender", "barista", "server", "restaurant", "hospitality", "kitchen", "waiter", "waitress", "banquet", "sommelier"]):
        return "Hospitality"
    if any(k in search_text for k in ["pga", "teaching", "instructor", "assistant pro", "head pro", "golf professional", "coach", "club fitter", "fitting specialist"]):
        return "PGA Professional"
    if any(k in search_text for k in ["general manager", "director of golf", "club manager", "operations manager", "club secretary", "managing secretary"]):
        return "Club Management"
    if any(k in search_text for k in ["retail", "merchandis", "buyer", "store manager", "shop assistant", "sales associate"]):
        return "Retail"
    if any(k in search_text for k in ["pro shop", "golf shop", "outside service", "bag drop", "cart attendant", "starter", "ranger", "marshal", "golf operations"]):
        return "Pro Shop"
    if any(k in search_text for k in ["sales", "account executive", "account manager", "business development", "membership advisor"]):
        return "Sales"
    if any(k in search_text for k in ["marketing", "social media", "content", "pr ", "communications", "brand"]):
        return "Marketing"
    if any(k in search_text for k in ["finance", "accountant", "accounting", "financial", "controller", "audit", "tax", "bookkeeper", "payroll"]):
        return "Finance"
    if any(k in search_text for k in ["hr ", "human resources", "talent", "recruit", "people "]):
        return "Human Resources"
    if any(k in search_text for k in ["tech", "software", "developer", "it ", "data", "product manager"]):
        return "Technology"
    if any(k in search_text for k in ["caddie", "caddy"]):
        return "Caddie"
    if any(k in search_text for k in ["event", "tournament", "wedding"]):
        return "Events"
    if any(k in search_text for k in ["customer service", "guest service", "member service", "reception", "front desk", "concierge"]):
        return "Customer Service"
    if any(k in search_text for k in ["manufactur", "production", "assembl", "factory"]):
        return "Manufacturing"
    if any(k in search_text for k in ["logistic", "warehouse", "supply chain", "shipping", "distribution"]):
        return "Logistics"
    if any(k in search_text for k in ["leisure", "fitness", "recreation"]):
        return "Leisure"
    if any(k in search_text for k in ["legal", "counsel", "compliance"]):
        return "Legal"
    if any(k in search_text for k in ["travel"]):
        return "Travel"
    if any(k in search_text for k in ["construction"]):
        return "Construction"
    if any(k in search_text for k in ["driving range", "topgolf", "bay host"]):
        return "Driving Range"
    if any(k in search_text for k in ["business", "strategy", "analyst", "admin", "administrator"]):
        return "Business"
    if any(k in search_text for k in ["engineer"]):
        return "Engineering"
    return ""


def map_job_type(raw_type, title):
    """Maps any raw AI or page job type strictly to the 5 Google-synced JBoard Job Types (or blank)."""
    norm = re.sub(r"[_\-/|]+", " ", f"{str(raw_type or '')} {str(title or '')}".lower())
    norm = re.sub(r"\s+", " ", norm).strip()

    result = ""
    if re.search(r"\b(intern|internship|internships|apprentice|apprenticeship|trainee|placement)\b", norm):
        result = "Internship"
    elif re.search(r"\b(temp|temporary|seasonal|summer|winter|casual|zero hour|zero hours|per diem|on call)\b", norm):
        result = "Temp"
    elif re.search(r"\b(contract|contractor|freelance|fixed term|ftc|maternity cover)\b", norm):
        result = "Contract"
    elif re.search(r"\b(part time|parttime|pt)\b", norm):
        result = "Part-time"
    elif re.search(r"\b(full time|fulltime|ft|permanent|regular)\b", norm):
        result = "Full-time"

    return result if result in ALLOWED_JOB_TYPES else ""


# --- DATABASE INITIALIZATION & IDEMPOTENT MIGRATIONS ---
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        """CREATE TABLE IF NOT EXISTS clubs
           (url TEXT PRIMARY KEY, name TEXT, country TEXT, career_url TEXT,
            last_hash TEXT, last_checked INTEGER DEFAULT 0)"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS jobs
           (job_reference TEXT PRIMARY KEY, title TEXT, company TEXT, apply_url TEXT,
            description TEXT, location TEXT, category TEXT, job_type TEXT, remote BOOLEAN,
            pubDate TEXT, salary_min TEXT, salary_max TEXT, currency TEXT, interval TEXT,
            club_url TEXT DEFAULT '')"""
    )

    club_cols = {row[1] for row in c.execute("PRAGMA table_info(clubs)").fetchall()}
    if "last_checked" not in club_cols:
        c.execute("ALTER TABLE clubs ADD COLUMN last_checked INTEGER DEFAULT 0")

    job_cols = {row[1] for row in c.execute("PRAGMA table_info(jobs)").fetchall()}
    if "club_url" not in job_cols:
        c.execute("ALTER TABLE jobs ADD COLUMN club_url TEXT DEFAULT ''")

    c.execute(
        """UPDATE jobs
           SET club_url = COALESCE(
               (SELECT c.url FROM clubs c WHERE c.career_url != '' AND c.career_url = jobs.apply_url LIMIT 1),
               (SELECT c.url FROM clubs c WHERE c.name = jobs.company LIMIT 1),
               ''
           )
           WHERE club_url IS NULL OR club_url = ''"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_club_url ON jobs(club_url)")
    conn.commit()
    return conn


def load_csv_to_db(conn):
    """Syncs all CSV rows via INSERT OR IGNORE and rescues any concatenated overflow row (e.g., line 28610)."""
    if not os.path.exists(CSV_FILE):
        print(f"Warning: {CSV_FILE} not found. Running against existing SQLite DB.")
        return

    c = conn.cursor()
    print("Syncing CSV clubs into local SQLite database...")
    to_insert = []
    with open(CSV_FILE, "r", encoding="utf-8", errors="ignore") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        header_len = len(header) if header else 124

        for row in reader:
            if len(row) > 6:
                url = (row[6] or "").strip()
                name = (row[1] or "Unknown Club").strip() or "Unknown Club"
                country = (row[3] or "").strip()
                if url.startswith("http"):
                    to_insert.append((url, name, country, "", "", 0))

            # Self-healing check for rows pasted without a newline at column 124+ (rescues The Belfry Hotel & Resort)
            if len(row) >= header_len + 6:
                extra = row[header_len:]
                e_name = (extra[0] or "").strip()
                e_country = (extra[2] or "").strip() if len(extra) > 2 else ""
                e_url = next((cell.strip() for cell in extra if cell.strip().startswith("http")), "")
                if e_url and e_name:
                    to_insert.append((e_url, e_name, e_country, "", "", 0))

    c.executemany(
        "INSERT OR IGNORE INTO clubs (url, name, country, career_url, last_hash, last_checked) VALUES (?, ?, ?, ?, ?, ?)",
        to_insert,
    )
    conn.commit()


# --- PHASE 1: DISCOVERY ---
def discover_career_page(club_url):
    try:
        req = urllib.request.Request(club_url, headers={"User-Agent": USER_AGENT})
        page_html = urllib.request.urlopen(req, timeout=TIMEOUT).read().decode("utf-8", errors="ignore")

        keywords = ("career", "job", "vacanc", "employment", "work-with", "work-for", "join-our-team", "join-the-team", "recruitment")
        anchor_keywords = ("career", "careers", "vacancies", "current vacancies", "jobs", "work with us", "work for us", "join our team", "employment")

        for m in re.finditer(r'<a[^>]+href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', page_html, re.IGNORECASE | re.DOTALL):
            href = html.unescape(m.group(1)).strip()
            if not href or href.lower().startswith(("mailto:", "tel:", "javascript:")):
                continue
            anchor_txt = _plain_text(m.group(2)).lower()
            if any(k in href.lower() for k in keywords) or any(ak in anchor_txt for ak in anchor_keywords):
                return urllib.parse.urljoin(club_url, href)

        for path in ("/vacancies", "/careers", "/jobs"):
            probe_url = urllib.parse.urljoin(club_url, path)
            try:
                probe_req = urllib.request.Request(probe_url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(probe_req, timeout=TIMEOUT) as resp:
                    if resp.getcode() == 200:
                        return probe_url
            except Exception:
                continue
    except Exception:
        pass
    return None


# --- PHASE 2: HASHING & EXTRACTION ---
def fetch_and_hash(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            page_html = resp.read().decode("utf-8", errors="ignore")

        cleaned = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", page_html, flags=re.IGNORECASE | re.DOTALL)
        raw_text = re.sub(r"<[^>]+>", " ", cleaned)
        raw_text = re.sub(r"\s+", " ", html.unescape(raw_text)).strip()

        content_hash = hashlib.sha256((raw_text + "v2").encode("utf-8")).hexdigest()
        return raw_text, content_hash
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return None, "DEAD_LINK"
        return None, None
    except (TimeoutError, socket.timeout):
        return None, None
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), (TimeoutError, socket.timeout)):
            return None, None
        reason_str = str(getattr(e, "reason", "")).lower()
        if any(dns_err in reason_str for dns_err in ("name or service not known", "nodename nor servname", "no address associated", "getaddrinfo failed")):
            return None, "DEAD_LINK"
        return None, None
    except Exception:
        return None, None


# --- PHASE 3: AI PARSING ---
def _format_club_location(extracted_loc, csv_country):
    loc = re.sub(r"\s+", " ", str(extracted_loc or "")).strip(" ,;-")
    country = re.sub(r"\s+", " ", str(csv_country or "")).strip(" ,;-")
    if not loc:
        return country
    if not country or country.lower() == "global" or country.lower() in loc.lower():
        return loc
    return f"{loc}, {country}"


def ai_extract_jobs(raw_text, company_name, country):
    global _LAST_GEMINI_CALL
    if not GEMINI_API_KEY:
        print("No Gemini API key found. Skipping AI extraction.")
        return []

    with _GEMINI_LOCK:
        elapsed = time.time() - _LAST_GEMINI_CALL
        if elapsed < GEMINI_MIN_INTERVAL:
            time.sleep(GEMINI_MIN_INTERVAL - elapsed)
        _LAST_GEMINI_CALL = time.time()

    api_url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"

    prompt = f"""
You are a strict golf industry job extraction bot. Read the following text from the career page of {company_name} ({country}).
If there are actual, currently open job vacancies listed on the page, extract them and return ONLY a valid JSON array of objects.
If there are NO specific open vacancies (for example, general 'check back soon' or speculative CV messages), return an empty JSON array [].

JSON Object schema:
{{
  "title": "Exact Job Title",
  "location": "City/Town and County/State if mentioned on the page (e.g., 'St Andrews, Fife' or 'Sutton Coldfield, West Midlands'), otherwise leave blank",
  "category": "Department (e.g., Greenkeeping, Hospitality, PGA Professional, Club Management, Pro Shop, Retail, Events, Sales, Marketing, Finance)",
  "job_type": "MUST be one of: Full-time, Part-time, Contract, Internship, Temp — or leave blank if not stated",
  "remote": false,
  "description": "A thorough, clean HTML job description (<p>, <ul>, <li>) covering the role overview, responsibilities, requirements, hours, and benefits listed on the page.",
  "salary_min": "Numeric value only, e.g., 30000 or 14.50 (if mentioned, otherwise leave blank)",
  "salary_max": "Numeric value only, e.g., 35000 or 16.00 (if mentioned, otherwise leave blank)",
  "currency": "GBP, USD, EUR, AUD, CAD (if mentioned, otherwise leave blank)",
  "interval": "YEARLY, HOURLY, MONTHLY (if mentioned, otherwise leave blank)"
}}

Text to analyze:
{raw_text[:10000]}
"""

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    req = urllib.request.Request(api_url, data=json.dumps(payload).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            data = json.loads(response.read().decode("utf-8"))
        text_resp = data["candidates"][0]["content"]["parts"][0]["text"]
        text_resp = text_resp.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(text_resp)
        return parsed if isinstance(parsed, list) else []
    except Exception as e:
        print(f"AI Parse Error for {company_name}: {e}")
        return None


# --- PHASE 4: THE PRODUCTION PIPELINE ---
def process_club(club_data):
    base_url, name, country, stored_career_url, last_hash = club_data
    checked_ts = int(time.time())

    if last_hash in ("DEAD_LINK", "NO_CAREERS_PAGE"):
        return None

    career_url = stored_career_url
    if not career_url:
        career_url = discover_career_page(base_url)
        if not career_url:
            return [], base_url, name, "", "NO_CAREERS_PAGE", checked_ts, True

    raw_text, current_hash = fetch_and_hash(career_url)

    if current_hash == "DEAD_LINK":
        return [], base_url, name, career_url, "DEAD_LINK", checked_ts, True

    if not raw_text or current_hash is None or current_hash == last_hash:
        return [], base_url, name, career_url, last_hash or "", checked_ts, False

    jobs = ai_extract_jobs(raw_text, name, country)
    if jobs is None:
        return [], base_url, name, career_url, last_hash or "", checked_ts, False

    extracted_jobs = []
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    for j in jobs:
        if not isinstance(j, dict):
            continue
        title = str(j.get("title") or "").strip()
        if not title:
            continue
        if any(anti in title.lower() for anti in GLOBAL_TITLE_ANTI_KEYWORDS):
            continue

        desc = str(j.get("description") or "").strip()
        if len(_plain_text(desc)) < MIN_DESC_CHARS:
            continue

        ref = hashlib.md5(f"{base_url}-{title.lower()}".encode("utf-8")).hexdigest()
        loc_formatted = _format_club_location(j.get("location", ""), country)

        sal_min = re.sub(r"[^\d\.]", "", str(j.get("salary_min") or ""))
        sal_max = re.sub(r"[^\d\.]", "", str(j.get("salary_max") or ""))
        cur = str(j.get("currency") or "").strip().upper()
        interval = str(j.get("interval") or "").strip().upper()
        if interval not in ("YEARLY", "HOURLY", "MONTHLY"):
            interval = ""

        extracted_jobs.append({
            "job_reference": ref,
            "title": title,
            "company": name,
            "apply_url": career_url,
            "description": desc,
            "location": loc_formatted,
            "category": str(j.get("category") or ""),
            "job_type": str(j.get("job_type") or ""),
            "remote": bool(j.get("remote", False)),
            "pubDate": now,
            "salary_min": sal_min,
            "salary_max": sal_max,
            "currency": cur,
            "interval": interval,
            "club_url": base_url,
        })

    return extracted_jobs, base_url, name, career_url, current_hash, checked_ts, True


def build_rss(conn):
    c = conn.cursor()
    c.execute(
        """SELECT title, company, location, category, job_type, remote, description,
                  apply_url, job_reference, pubDate, salary_min, salary_max, currency, interval
           FROM jobs"""
    )
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")

    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "  <channel>",
        "    <title>Global Independent Golf Clubs Feed</title>",
        "    <link>https://www.golf-jobs.com</link>",
        "    <description>Jobs extracted via AI from 28,600+ independent club websites</description>",
        f"    <lastBuildDate>{now}</lastBuildDate>",
    ]

    jobs = c.fetchall()

    if not jobs:
        out.extend([
            "    <item>",
            "      <title>System Mapping Placeholder</title>",
            "      <company>Golf Jobs Internal</company>",
            "      <location>Manchester, UK</location>",
            "      <category>Technology</category>",
            "      <job_type>Full-time</job_type>",
            "      <remote>true</remote>",
            "      <description><![CDATA[This is a hidden placeholder job used to map XML fields in JBoard. You can delete this in JBoard.]]></description>",
            "      <link>https://www.golf-jobs.com</link>",
            "      <apply_url>https://www.golf-jobs.com</apply_url>",
            "      <job_reference>MAPPING-001</job_reference>",
            "      <guid isPermaLink=\"false\">MAPPING-001</guid>",
            f"      <pubDate>{now}</pubDate>",
            "      <salary_min>30000</salary_min>",
            "      <salary_max>40000</salary_max>",
            "      <salary_currency>GBP</salary_currency>",
            "      <salary_interval>YEARLY</salary_interval>",
            "    </item>",
        ])
    else:
        for row in jobs:
            if any(anti in str(row[0] or "").lower() for anti in GLOBAL_TITLE_ANTI_KEYWORDS):
                continue
            mapped_category = map_category(row[3], row[0], row[6])
            mapped_job_type = map_job_type(row[4], row[0])

            out.extend([
                "    <item>",
                f"      <title>{_xml_safe(row[0])}</title>",
                f"      <company>{_xml_safe(row[1])}</company>",
                f"      <location>{_xml_safe(row[2])}</location>",
                f"      <category>{_xml_safe(mapped_category)}</category>",
                f"      <job_type>{_xml_safe(mapped_job_type)}</job_type>",
                f"      <remote>{'true' if row[5] else 'false'}</remote>",
                f"      <description><![CDATA[{_cdata_safe(row[6])}]]></description>",
                f"      <link>{_xml_safe(row[7])}</link>",
                f"      <apply_url>{_xml_safe(row[7])}</apply_url>",
                f"      <job_reference>{_xml_safe(row[8])}</job_reference>",
                f"      <guid isPermaLink=\"false\">{_xml_safe(row[8])}</guid>",
                f"      <pubDate>{_xml_safe(row[9])}</pubDate>",
                f"      <salary_min>{_xml_safe(row[10])}</salary_min>",
                f"      <salary_max>{_xml_safe(row[11])}</salary_max>",
                f"      <salary_currency>{_xml_safe(row[12])}</salary_currency>",
                f"      <salary_interval>{_xml_safe(row[13])}</salary_interval>",
                "    </item>",
            ])
    out.extend(["  </channel>", "</rss>"])

    xml_payload = "\n".join(out)
    ET.fromstring(xml_payload)

    os.makedirs(os.path.dirname(OUTPUT_XML), exist_ok=True)
    with open(OUTPUT_XML, "w", encoding="utf-8") as f:
        f.write(xml_payload)


def _club_sort_key(row):
    """
    Fair rotation order:
    1. Unscanned rows (last_hash == '') always run first (priority markets first).
    2. Previously scanned live clubs rotate by oldest last_checked timestamp so high-SHA256
       domains are never starved across daily 5h15m windows.
    """
    _url, _name, country, _career_url, last_hash, last_checked = row
    is_unscanned = 0 if not last_hash else 1
    is_priority = 0 if (country or "").strip().lower() in PRIORITY_COUNTRIES else 1
    return (is_unscanned, last_checked or 0, is_priority)


def main():
    conn = init_db()
    load_csv_to_db(conn)
    c = conn.cursor()

    c.execute(
        """SELECT url, name, country, career_url, last_hash, COALESCE(last_checked, 0)
           FROM clubs
           WHERE last_hash NOT IN ('DEAD_LINK', 'NO_CAREERS_PAGE')"""
    )
    clubs = sorted(c.fetchall(), key=_club_sort_key)

    print(f"Beginning scan of {len(clubs)} active/unscanned clubs (graceful cap: {MAX_RUNTIME_SECONDS}s)...")

    updates_to_make = []
    clubs_to_clear = []
    jobs_to_insert = []
    scanned_count = 0
    start_time = time.time()

    def _flush_batch():
        if not updates_to_make and not clubs_to_clear and not jobs_to_insert:
            return
        if updates_to_make:
            c.executemany(
                "UPDATE clubs SET career_url = ?, last_hash = ?, last_checked = ? WHERE url = ?",
                updates_to_make,
            )
            updates_to_make.clear()
        if clubs_to_clear:
            c.executemany(
                "DELETE FROM jobs WHERE club_url = ? OR (club_url = '' AND apply_url != '' AND apply_url = ?)",
                clubs_to_clear,
            )
            clubs_to_clear.clear()
        if jobs_to_insert:
            c.executemany(
                """INSERT OR REPLACE INTO jobs
                   (job_reference, title, company, apply_url, description, location, category,
                    job_type, remote, pubDate, salary_min, salary_max, currency, interval, club_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                jobs_to_insert,
            )
            jobs_to_insert.clear()
        conn.commit()

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(process_club, (row[0], row[1], row[2], row[3], row[4]))
            for row in clubs
        ]

        for future in concurrent.futures.as_completed(futures):
            if time.time() - start_time > MAX_RUNTIME_SECONDS:
                print("Approaching GitHub's 6-hour limit! Stopping gracefully and committing progress...")
                executor.shutdown(wait=False, cancel_futures=True)
                break

            try:
                result = future.result()
            except Exception:
                continue
            if not result:
                continue

            scanned_count += 1
            extracted_jobs, base_url, _name, career_url, current_hash, checked_ts, changed = result
            updates_to_make.append((career_url, current_hash, checked_ts, base_url))

            if changed:
                clubs_to_clear.append((base_url, career_url))
                if extracted_jobs:
                    print(f"Found {len(extracted_jobs)} jobs at {base_url}")
                    for j in extracted_jobs:
                        jobs_to_insert.append((
                            j["job_reference"], j["title"], j["company"], j["apply_url"],
                            j["description"], j["location"], j["category"], j["job_type"],
                            j["remote"], j["pubDate"], j["salary_min"], j["salary_max"],
                            j["currency"], j["interval"], j["club_url"],
                        ))

            if scanned_count % 250 == 0:
                _flush_batch()

    _flush_batch()
    build_rss(conn)

    total_active = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    conn.close()
    print(f"Scan complete ({scanned_count} clubs checked). Wrote {total_active} active jobs to {OUTPUT_XML}")


if __name__ == "__main__":
    main()
