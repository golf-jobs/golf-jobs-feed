#!/usr/bin/env python3
"""
Golf Jobs — master XML feed generator for JBoard.
Enforces strict single-brand resolution, location normalization, JBoard taxonomy mapping,
anti-keyword filtering, full job descriptions (>=100 plain-text chars), 30-day freshness,
and XML 1.0 safety using only the Python 3.12 standard library.
"""

import argparse
import email.utils
import gzip
import html
import http.cookiejar
import json
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib import error, request
from xml.sax.saxutils import escape

REQUEST_TIMEOUT = 25
RETRIES = 3
RETRY_BACKOFF = 3
USER_AGENT = "Mozilla/5.0 (compatible; golf-jobs-feed/2.0; +https://www.golf-jobs.com)"
MIN_DESC_CHARS = 100
MAX_AGE_DAYS = 30

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

GLOBAL_TITLE_ANTI_KEYWORDS = [
    "tennis", "spa therapist", "spa attendant", "spa manager", "spa receptionist",
    "massage", "yoga", "ski ", "ski-", "snowboard", "esthetician", "hair stylist",
    "nail technician", "childcare", "nanny", "lifeguard", "pool attendant",
    "casual pool", "swim instructor", "equestrian"
]

STRICT_FILTER_ANTI_KEYWORDS = GLOBAL_TITLE_ANTI_KEYWORDS + [
    "spa ", "spa,", "pool ", "swim", "housekeeper", "room attendant", "laundry"
]

GOLF_KEYWORDS = [
    "golf", "pga", "lpga", "greenkeep", "agronom", "turf", "caddie", "caddy",
    "clubhouse", "pro shop", "course superintendent", "irrigation", "links",
    "titleist", "footjoy", "scotty cameron", "vokey", "taylormade", "callaway",
    "odyssey", "travismathew", "ogio", "cobra golf", "puma golf", "srixon",
    "cleveland golf", "xxio", "trackman", "foresight", "skytrak", "golftec",
    "golfnow", "golfpass", "putting", "driving range", "whistling straits",
    "blackwolf run", "bandon dunes", "sand valley", "st andrews", "turnberry",
    "gleneagles", "adare manor", "celtic manor", "quinta do lago", "la cala"
]

_BOILERPLATE_MARKERS = [
    "portfolio of global brands",
    "callaway, odyssey",
    "odyssey, travismathew",
    "callaway golf, travismathew",
    "titleist and footjoy are names",
    "titleist, footjoy, scotty cameron",
    "footjoy, scotty cameron, and vokey",
    "both peter millar & g/fore",
    "both peter millar and g/fore",
    "take a look at peter millar opportunities",
    "at dick's sporting goods, we believe",
    "achieving success at dick's sporting goods",
    "equal opportunity employer",
    "equal employment opportunity",
]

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


def _clean_html(text):
    if not text:
        return ""
    cleaned = _XML_ILLEGAL_RE.sub("", str(text)).strip()
    cleaned = re.sub(r"<(script|style|noscript|iframe)[^>]*>.*?</\1>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return cleaned.strip()


def _has_real_description(desc):
    if not desc:
        return False
    plain = _plain_text(desc)
    if len(plain) < MIN_DESC_CHARS:
        return False
    lower = plain.lower()
    if "view full job details" in lower or "view full details and apply" in lower:
        return False
    return True


# --- STRICT TAXONOMY MAPPERS ---
def map_category(raw_cat, title, desc):
    search_text = f"{str(raw_cat)} {str(title)}".lower()
    if any(k in search_text for k in ["agronomy", "turf", "greenkeep", "grounds", "landscap", "course maintenance", "mechanic", "superintendent", "irrigation"]):
        return "Greenkeeping"
    if any(k in search_text for k in ["food", "beverage", "f&b", "culinary", "chef", "cook", "bartender", "barista", "server", "restaurant", "hospitality", "kitchen", "waiter", "waitress", "banquet", "sommelier"]):
        return "Hospitality"
    if any(k in search_text for k in ["pga", "teaching", "instructor", "assistant pro", "head pro", "golf professional", "coach", "club fitter", "fitting specialist", "performance fitter", "master fitter"]):
        return "PGA Professional"
    if any(k in search_text for k in ["general manager", "director of golf", "club manager", "operations manager", "resort manager"]):
        return "Club Management"
    if any(k in search_text for k in ["retail", "merchandis", "buyer", "store manager", "store assistant", "shop assistant", "sales associate"]):
        return "Retail"
    if any(k in search_text for k in ["pro shop", "golf shop", "outside service", "bag drop", "cart attendant", "starter", "ranger", "marshal", "golfers assistant", "golf operations"]):
        return "Pro Shop"
    if any(k in search_text for k in ["sales", "account executive", "account manager", "business development", "commercial"]):
        return "Sales"
    if any(k in search_text for k in ["marketing", "social media", "content", "pr ", "communications", "brand", "graphic design", "creative"]):
        return "Marketing"
    if any(k in search_text for k in ["finance", "accountant", "accounting", "financial", "controller", "audit", "tax", "payroll"]):
        return "Finance"
    if any(k in search_text for k in ["hr ", "human resources", "talent", "recruit", "people "]):
        return "Human Resources"
    if any(k in search_text for k in ["tech", "software", "developer", "it ", "data", "cyber", "information security", "systems administrator", "product manager", "plm"]):
        return "Technology"
    if any(k in search_text for k in ["caddie", "caddy"]):
        return "Caddie"
    if any(k in search_text for k in ["event", "tournament", "wedding", "championship"]):
        return "Events"
    if any(k in search_text for k in ["customer service", "guest service", "member service", "reception", "front desk", "concierge", "reservations"]):
        return "Customer Service"
    if any(k in search_text for k in ["manufactur", "production", "assembl", "factory", "molder", "machinist", "millwright", "extrusion", "packaging"]):
        return "Manufacturing"
    if any(k in search_text for k in ["logistic", "warehouse", "supply chain", "shipping", "distribution", "demand planner", "order management", "inventory", "procurement"]):
        return "Logistics"
    if any(k in search_text for k in ["leisure", "fitness", "recreation"]):
        return "Leisure"
    if any(k in search_text for k in ["legal", "counsel", "compliance", "paralegal"]):
        return "Legal"
    if any(k in search_text for k in ["travel", "tour consultant"]):
        return "Travel"
    if any(k in search_text for k in ["construction"]):
        return "Construction"
    if any(k in search_text for k in ["driving range", "topgolf", "bay host"]):
        return "Driving Range"
    if any(k in search_text for k in ["business", "strategy", "analyst"]):
        return "Business"
    if any(k in search_text for k in ["engineer", "r&d"]):
        return "Engineering"
    return ""


def map_job_type(raw_type, title):
    """Maps any raw ATS, JSON-LD, or AI job type strictly to the 5 Google-synced JBoard Job Types (or blank)."""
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


# --- LOCATION NORMALIZATION & SINGLE-BRAND RESOLUTION ---
_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC"
}


def clean_location(raw_loc):
    if not raw_loc:
        return ""
    loc = re.sub(r"\s+", " ", str(raw_loc)).strip()

    if re.fullmatch(r"\d+\s+Locations?", loc, flags=re.IGNORECASE):
        return ""

    if re.search(r"\bCGC\b.*Carlsbad", loc, re.IGNORECASE):
        return "Carlsbad, CA"
    if re.search(r"\bTM\s*[-–]\s*HQ\s*[-–]\s*Huntington Beach", loc, re.IGNORECASE):
        return "Huntington Beach, CA"
    if re.search(r"\bNADC\b.*Ft\.?\s*Worth", loc, re.IGNORECASE):
        return "Fort Worth, TX"
    if re.fullmatch(r"CG\s*[-–]\s*DC\s*[-–]\s*NADC.*", loc, re.IGNORECASE):
        return "Fort Worth, TX"

    loc = re.sub(
        r"^(?:JP\s+Callaway|Callaway|CGC|CG|TM|OGIO)\s*[-–]\s*(?:Operations\s*[-–]\s*|CGBO,\s*|Field\s*[-–]\s*|HQ\s*[-–]\s*)?",
        "",
        loc,
        flags=re.IGNORECASE,
    ).strip()
    if re.match(r"^Remote\s*[-–]\s*", loc, re.IGNORECASE):
        loc = re.sub(r"^Remote\s*[-–]\s*", "Remote, ", loc, flags=re.IGNORECASE)

    m_pm = re.match(r"^([A-Z]{2})\.([A-Za-z\s\.\-]+?)(?:\s+(?:PM|GF|GFORE)\s+RTL.*)?$", loc)
    if m_pm and m_pm.group(1) in _US_STATES:
        return f"{m_pm.group(2).strip()}, {m_pm.group(1)}"

    m_store = re.match(r"^Store\s*\d+\s+(.+?)\s+([A-Z]{2})$", loc)
    if m_store and m_store.group(2) in _US_STATES:
        return f"{m_store.group(1).strip().rstrip(',')}, {m_store.group(2)}"

    loc = re.sub(r"^Store\s*\d+\s*[-–:]?\s*", "", loc, flags=re.IGNORECASE).strip()
    return loc.strip(" -–,")


def _strip_corporate_boilerplate(desc_html):
    plain = _plain_text(desc_html)
    if not plain:
        return ""
    chunks = re.split(r"(?<=[\.\!\?])\s+|\s*\*\s+|\n+", plain)
    kept = []
    for chunk in chunks:
        low = chunk.lower().strip()
        if not low:
            continue
        if any(marker in low for marker in _BOILERPLATE_MARKERS):
            continue
        if (
            ("callaway" in low and "travismathew" in low)
            or ("titleist" in low and "footjoy" in low)
            or ("peter millar" in low and "g/fore" in low)
        ):
            continue
        kept.append(chunk.strip())
        if sum(len(x) for x in kept) >= 700:
            break
    return " ".join(kept)[:700].lower()


def resolve_single_brand(src, title, apply_url, raw_location, description):
    slug = src.get("slug", "")
    default_company = src.get("company", slug)
    t_low = (title or "").lower()
    u_low = (apply_url or "").lower()
    loc_raw = raw_location or ""
    loc_low = loc_raw.lower()
    primary = f"{t_low} {u_low}"
    lead = _strip_corporate_boilerplate(description)

    if slug == "travismathew":
        return "TravisMathew"
    if slug == "callaway":
        if re.match(r"^TM\s*[-–]", loc_raw):
            return "TravisMathew"
        if re.search(r"\bogio\b", primary) or re.search(r"\bogio\b", lead):
            return "OGIO"
        if re.search(r"\bodyssey\b", primary) or re.search(r"\bodyssey\b", lead):
            return "Odyssey"
        if ("travismathew" in primary or "travis mathew" in primary) and not re.match(r"^(?:CG|CGC)\s*[-–]", loc_raw):
            return "TravisMathew"
        return "Callaway Golf"

    if slug in ("acushnet", "acushnet-trades"):
        if "|" in (title or ""):
            pipe_brand = title.rsplit("|", 1)[-1].strip().lower()
            if "scotty cameron" in pipe_brand:
                return "Scotty Cameron"
            if "vokey" in pipe_brand:
                return "Vokey"
            if "footjoy" in pipe_brand:
                return "FootJoy"
            if "kjus" in pipe_brand:
                return "KJUS"
            if "titleist" in pipe_brand:
                return "Titleist"
            if "acushnet" in pipe_brand:
                return "Acushnet"

        for text_probe in (primary, lead):
            if "scotty cameron" in text_probe:
                return "Scotty Cameron"
            if re.search(r"\bvokey\b", text_probe):
                return "Vokey"
            if "footjoy" in text_probe or re.search(r"\bfj\b", text_probe):
                return "FootJoy"
            if re.search(r"\bkjus\b", text_probe):
                return "KJUS"
            if "titleist" in text_probe or "ball plant" in text_probe:
                return "Titleist"
        return "Titleist" if slug == "acushnet-trades" else "Acushnet"

    if slug == "gfore":
        return "G/FORE"
    if slug == "peter-millar":
        if "g/fore" in primary or "gfore" in primary or " GF RTL" in loc_raw:
            return "G/FORE"
        return "Peter Millar"

    if slug == "dsg-golfgalaxy":
        if "golf galaxy" in primary or "golf-galaxy" in primary or "golfgalaxy" in primary or "golf galaxy" in lead:
            return "Golf Galaxy"
        return "DICK'S Sporting Goods"

    if slug == "srixon":
        for text_probe in (primary, lead):
            if "cleveland golf" in text_probe or (re.search(r"\bcleveland\b", text_probe) and "cleveland, oh" not in text_probe):
                return "Cleveland Golf"
            if re.search(r"\bxxio\b", text_probe):
                return "XXIO"
            if "asics" in text_probe:
                return "ASICS Golf"
        return "Srixon"

    if slug == "puma-cobra":
        if re.search(r"\bcobra\b", primary) or re.search(r"\bcobra\b", lead):
            return "Cobra Golf"
        return "PUMA Golf"

    if slug == "nbc-golf":
        for text_probe in (primary, lead):
            if "golfnow" in text_probe or "golf now" in text_probe:
                return "GolfNow"
            if "golfpass" in text_probe or "golf pass" in text_probe:
                return "GolfPass"
        return "Golf Channel"

    if slug == "comcast":
        for text_probe in (primary, lead):
            if "golfnow" in text_probe:
                return "GolfNow"
            if "golf channel" in text_probe:
                return "Golf Channel"
        return "Sky Sports"

    if slug == "golftec":
        if "skytrak" in primary or "sky trak" in primary or "skytrak" in lead:
            return "SkyTrak"
        return "GOLFTEC"

    if slug == "dream-golf":
        probe = f"{primary} {loc_low} {lead}"
        if "bandon" in probe:
            return "Bandon Dunes Golf Resort"
        if "sand valley" in probe:
            return "Sand Valley"
        if "rodeo dunes" in probe:
            return "Rodeo Dunes"
        if "old shores" in probe:
            return "Old Shores"
        return "Dream Golf"

    if slug == "kohler":
        probe = f"{primary} {loc_low} {lead}"
        if "whistling straits" in probe:
            return "Whistling Straits"
        if "blackwolf run" in probe:
            return "Blackwolf Run"
        if "old course hotel" in probe or "st andrews" in probe:
            return "Old Course Hotel"
        return "Destination Kohler"

    if slug == "future-plc":
        return "Golf Monthly" if ("golf monthly" in primary or "golf monthly" in lead) else "Future plc"
    if slug == "endeavor":
        return "IMG" if (re.search(r"\bimg\b", primary) or re.search(r"\bimg\b", lead)) else "Endeavor"

    return default_company


# --- CONSERVATIVE SALARY EXTRACTOR ---
_CURRENCY_MAP = {"$": "USD", "£": "GBP", "€": "EUR", "USD": "USD", "GBP": "GBP", "EUR": "EUR"}


def _extract_salary_from_text(desc_html):
    plain = _plain_text(desc_html)
    if not plain:
        return "", "", "", ""

    m = re.search(
        r"(?:([$£€])\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{2,5}(?:\.\d{1,2})?))"
        r"(?:\s*(?:-|–|to)\s*[$£€]?\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{2,5}(?:\.\d{1,2})?))?"
        r"\s*(per\s+annum|per\s+year|annually|/yr|/year|p\.a\.|per\s+hour|hourly|/hr|/hour|per\s+month|monthly)",
        plain,
        flags=re.IGNORECASE,
    )
    if m:
        cur = _CURRENCY_MAP.get(m.group(1), "")
        s_min = m.group(2).replace(",", "")
        s_max = (m.group(3) or m.group(2)).replace(",", "")
        unit = m.group(4).lower()
        interval = "HOURLY" if ("hour" in unit or "/hr" in unit) else ("MONTHLY" if "month" in unit else "YEARLY")
        return s_min, s_max, cur, interval

    m2 = re.search(
        r"\b(\d{2,3}(?:,\d{3})+|\d{2,3}\.\d{2})\s*-\s*(?:\d{2,3}(?:,\d{3})+|\d{2,3}\.\d{2}\s*-\s*)?(\d{2,3}(?:,\d{3})+|\d{2,3}\.\d{2})\s+(USD|GBP|EUR)\s+(Hourly|Annual|Annually|Yearly)",
        plain,
        flags=re.IGNORECASE,
    )
    if m2:
        s_min = m2.group(1).replace(",", "")
        s_max = m2.group(2).replace(",", "")
        cur = m2.group(3).upper()
        interval = "HOURLY" if "hour" in m2.group(4).lower() else "YEARLY"
        return s_min, s_max, cur, interval

    return "", "", "", ""


# --- HTTP & PARSING HELPERS ---
def _http(url, method="GET", data=None, headers=None):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = json.dumps(data).encode("utf-8") if data is not None else None
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    last_err = None
    for attempt in range(1, RETRIES + 1):
        try:
            req = request.Request(url, data=body, headers=hdrs, method=method)
            with request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read()
                text = gzip.decompress(raw).decode("utf-8", "replace") if resp.headers.get("Content-Encoding") == "gzip" else raw.decode("utf-8", "replace")
                return json.loads(text)
        except (error.HTTPError, error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last_err = e
            if isinstance(e, error.HTTPError) and e.code in (401, 403, 404, 410):
                break
            if attempt < RETRIES:
                time.sleep(RETRY_BACKOFF * attempt)
    raise RuntimeError(f"request failed: {url} :: {last_err}")


def _http_text(url, headers=None):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    if headers:
        hdrs.update(headers)
    last_err = None
    for attempt in range(1, RETRIES + 1):
        try:
            with request.urlopen(request.Request(url, headers=hdrs), timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read()
                return gzip.decompress(raw).decode("utf-8", "replace") if resp.headers.get("Content-Encoding") == "gzip" else raw.decode("utf-8", "replace")
        except (error.HTTPError, error.URLError, TimeoutError) as e:
            last_err = e
            if isinstance(e, error.HTTPError) and e.code in (401, 403, 404, 410):
                break
            if attempt < RETRIES:
                time.sleep(RETRY_BACKOFF * attempt)
    raise RuntimeError(f"text request failed: {url} :: {last_err}")


def _extract_js_object(text, marker):
    """String-aware brace-balancing JSON object extractor (used by UKG/UltiPro detail pages)."""
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx + len(marker))
    if start == -1:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except Exception:
                        return None
    return None


def _extract_jsonld_job(page_html):
    """Extracts schema.org JobPosting fields when embedded in <script type='application/ld+json'>."""
    for m in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', page_html, re.IGNORECASE | re.DOTALL):
        raw = m.group(1).strip().replace("<![CDATA[", "").replace("]]>", "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            nodes = item.get("@graph", [item]) if isinstance(item.get("@graph"), list) else [item]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                ntype = node.get("@type", "")
                if ntype == "JobPosting" or (isinstance(ntype, list) and "JobPosting" in ntype):
                    loc_str = ""
                    jloc = node.get("jobLocation")
                    if isinstance(jloc, list) and jloc:
                        jloc = jloc[0]
                    if isinstance(jloc, dict):
                        addr = jloc.get("address") or {}
                        if isinstance(addr, str):
                            loc_str = addr
                        elif isinstance(addr, dict):
                            country_val = addr.get("addressCountry")
                            country_str = country_val if isinstance(country_val, str) else (country_val or {}).get("name", "")
                            loc_str = ", ".join(filter(None, [addr.get("addressLocality"), addr.get("addressRegion"), country_str]))
                    sal_min, sal_max, cur, interval = "", "", "", ""
                    bsal = node.get("baseSalary")
                    if isinstance(bsal, dict):
                        cur = bsal.get("currency", "")
                        val = bsal.get("value")
                        if isinstance(val, dict):
                            sal_min = val.get("minValue") or val.get("value") or ""
                            sal_max = val.get("maxValue") or val.get("value") or ""
                            interval = val.get("unitText", "")
                        elif isinstance(val, (int, float, str)):
                            sal_min = sal_max = str(val)
                    emp_type = node.get("employmentType", "")
                    if isinstance(emp_type, list):
                        emp_type = ", ".join(str(x) for x in emp_type)
                    return {
                        "title": html.unescape(str(node.get("title", ""))).strip(),
                        "description": html.unescape(str(node.get("description", ""))).strip(),
                        "location": loc_str,
                        "posted": node.get("datePosted", ""),
                        "job_type": str(emp_type),
                        "remote": "telecommute" in str(node.get("jobLocationType", "")).lower(),
                        "salary_min": sal_min,
                        "salary_max": sal_max,
                        "currency": cur,
                        "interval": interval,
                    }
    return None


def _parse_posted_dt(value):
    if not value:
        return None
    now = datetime.now(timezone.utc)
    if isinstance(value, (int, float)):
        ts = value / 1000.0 if value > 1e12 else float(value)
        return datetime.fromtimestamp(ts, tz=timezone.utc)

    p_str = str(value).strip()
    if not p_str:
        return None

    low = p_str.lower()
    if "today" in low:
        return now
    if "yesterday" in low:
        return now - timedelta(days=1)
    if "30+" in low:
        return now - timedelta(days=MAX_AGE_DAYS + 5)
    m_rel = re.search(r"posted\s+(\d+)\s+days?\s+ago", low)
    if m_rel:
        return now - timedelta(days=int(m_rel.group(1)))

    try:
        if "," in p_str or " GMT" in p_str or " +" in p_str or " -" in p_str[-6:]:
            try:
                dt = email.utils.parsedate_to_datetime(p_str)
                return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                pass
        iso = p_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def make_job(
    source_slug,
    native_id,
    title,
    company,
    apply_url,
    description="",
    location="",
    category="",
    job_type="",
    remote=False,
    posted=None,
    salary_min="",
    salary_max="",
    currency="",
    interval="",
    src=None,
):
    if not _has_real_description(description):
        return None

    now = datetime.now(timezone.utc)
    dt = _parse_posted_dt(posted)
    if dt is not None:
        if (now - dt).total_seconds() > (MAX_AGE_DAYS * 86400):
            return None
        pub_rfc822 = dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
    else:
        pub_rfc822 = now.strftime("%a, %d %b %Y %H:%M:%S GMT")

    raw_loc = location or ""
    resolved_company = resolve_single_brand(
        src or {"slug": source_slug, "company": company}, title, apply_url, raw_loc, description
    )
    cleaned_loc = clean_location(raw_loc)
    is_remote = bool(remote) or ("remote" in (title or "").lower()) or ("remote" in cleaned_loc.lower())

    if not salary_min and not salary_max:
        salary_min, salary_max, currency, interval = _extract_salary_from_text(description)

    return {
        "job_reference": f"{source_slug}-{native_id}",
        "title": html.unescape(str(title or "")).strip(),
        "company": resolved_company or company or source_slug,
        "apply_url": str(apply_url or "").strip(),
        "description": _clean_html(description),
        "location": cleaned_loc,
        "category": category or "",
        "job_type": job_type or "",
        "remote": is_remote,
        "pubDate": pub_rfc822,
        "salary_min": str(salary_min) if salary_min else "",
        "salary_max": str(salary_max) if salary_max else "",
        "currency": str(currency).upper() if currency else "",
        "interval": str(interval).upper() if interval else "",
    }


# --- ADAPTERS ---
def fetch_greenhouse(src):
    data = _http(f"https://boards-api.greenhouse.io/v1/boards/{src['token']}/jobs?content=true")
    jobs = []
    for j in data.get("jobs", []):
        dept = j["departments"][0].get("name", "") if j.get("departments") else ""
        loc = (j.get("location") or {}).get("name", "")
        jobs.append(
            make_job(
                src["slug"], j["id"], j.get("title"), src["company"], j.get("absolute_url"),
                html.unescape(j.get("content", "")), loc, dept,
                posted=j.get("updated_at") or j.get("first_published"), src=src
            )
        )
    return jobs


def fetch_lever(src):
    data = _http(f"https://api.lever.co/v0/postings/{src['token']}?mode=json")
    jobs = []
    for j in data:
        sal_min, sal_max, cur, interval = "", "", "", ""
        sr = j.get("salaryRange")
        if isinstance(sr, dict):
            sal_min = sr.get("min", "")
            sal_max = sr.get("max", "")
            cur = sr.get("currency", "")
            interval = sr.get("interval", "")

        parts = []
        if j.get("description"):
            parts.append(j["description"])
        for lst in j.get("lists") or []:
            heading = lst.get("text", "")
            content = lst.get("content", "")
            if heading or content:
                parts.append(f"<h3>{escape(heading)}</h3><ul>{content}</ul>" if heading else f"<ul>{content}</ul>")
        if j.get("additional"):
            parts.append(j["additional"])
        desc_html = "\n".join(parts) or j.get("descriptionPlain", "")

        cats = j.get("categories") or {}
        remote = j.get("workplaceType") == "remote"
        jobs.append(
            make_job(
                src["slug"], j["id"], j.get("text"), src["company"], j.get("hostedUrl") or j.get("applyUrl"),
                desc_html, cats.get("location", ""), cats.get("department") or cats.get("team", ""),
                cats.get("commitment", ""), remote=remote, posted=j.get("createdAt"),
                salary_min=sal_min, salary_max=sal_max, currency=cur, interval=interval, src=src
            )
        )
    return jobs


def fetch_recruitee(src):
    data = _http(f"https://{src['token']}.recruitee.com/api/offers/")
    jobs = []
    for j in data.get("offers", []):
        desc = (j.get("description") or "") + ("\n" + j["requirements"] if j.get("requirements") else "")
        jobs.append(
            make_job(
                src["slug"], j["id"], j.get("title"), src["company"], j.get("careers_url"),
                desc, j.get("location", ""), j.get("department", ""), j.get("employment_type_code", ""),
                bool(j.get("remote")), j.get("published_at") or j.get("created_at"), src=src
            )
        )
    return jobs


def fetch_smartrecruiters(src):
    base = f"https://api.smartrecruiters.com/v1/companies/{src['token']}/postings"
    q_param = "&q=golf" if src.get("golf_only") else ""
    jobs, offset, limit = [], 0, 100
    while True:
        content = _http(f"{base}?limit={limit}&offset={offset}{q_param}").get("content", [])
        for p in content:
            loc = p.get("location", {}) or {}
            desc_parts = []
            apply_url = f"https://jobs.smartrecruiters.com/{src['token']}/{p['id']}"
            try:
                time.sleep(0.15)
                detail = _http(f"{base}/{p['id']}")
                apply_url = detail.get("postingUrl") or apply_url
                sections = (detail.get("jobAd") or {}).get("sections") or {}
                for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
                    sec = sections.get(key) or {}
                    text = sec.get("text", "")
                    if text:
                        sec_title = sec.get("title", "")
                        desc_parts.append(f"<h3>{escape(sec_title)}</h3>{text}" if sec_title else text)
            except Exception:
                pass
            desc_html = "\n".join(desc_parts)
            loc_str = ", ".join(filter(None, [loc.get("city"), loc.get("region"), loc.get("country")]))
            jobs.append(
                make_job(
                    src["slug"], p["id"], p.get("name"), src["company"], apply_url, desc_html,
                    loc_str, (p.get("function") or {}).get("label", ""),
                    (p.get("typeOfEmployment") or {}).get("label", ""),
                    remote=bool(loc.get("remote")), posted=p.get("releasedDate"), src=src
                )
            )
        if len(content) < limit:
            break
        offset += limit
    return jobs


def fetch_ashby(src):
    data = _http(f"https://api.ashbyhq.com/posting-api/job-board/{src['token']}?includeCompensation=true")
    jobs = []
    for j in data.get("jobs", []):
        sal_min, sal_max, cur, interval = "", "", "", ""
        comp = j.get("compensationTier") or j.get("compensation") or {}
        if isinstance(comp, dict):
            sal_min = comp.get("compensationMin", "")
            sal_max = comp.get("compensationMax", "")
            cur = comp.get("currencyCode", "")
            interval = comp.get("interval", "")
        jobs.append(
            make_job(
                src["slug"], j["id"], j.get("title"), src["company"], j.get("jobUrl") or j.get("applyUrl"),
                j.get("descriptionHtml", ""), j.get("location", ""), j.get("department", ""),
                j.get("employmentType", ""), bool(j.get("isRemote")), j.get("publishedAt"),
                salary_min=sal_min, salary_max=sal_max, currency=cur, interval=interval, src=src
            )
        )
    return jobs


def fetch_workable(src):
    data = _http(f"https://apply.workable.com/api/v1/widget/accounts/{src['token']}?details=true")
    jobs = []
    for j in data.get("jobs", []):
        desc = "\n".join(filter(None, [j.get("description", ""), j.get("requirements", ""), j.get("benefits", "")]))
        loc = ", ".join(filter(None, [(j.get("location") or {}).get("city"), (j.get("location") or {}).get("region"), (j.get("location") or {}).get("country")]))
        jobs.append(
            make_job(
                src["slug"], j.get("shortcode") or j.get("id"), j.get("title"), src["company"], j.get("url"),
                desc, loc, j.get("department", ""), j.get("employment_type", ""),
                remote=bool(j.get("telecommuting")), posted=j.get("published_on"), src=src
            )
        )
    return jobs


def fetch_workday(src):
    host, tenant, site = src["host"], src["tenant"], src["site"]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    queries = src.get("search_terms") or (["golf"] if src.get("golf_only") else [""])

    jobs, seen_paths = [], set()
    for search_query in queries:
        offset, total = 0, None
        while offset < 1000:
            data = _http(
                f"{base}/jobs",
                method="POST",
                data={"limit": 20, "offset": offset, "searchText": search_query, "appliedFacets": {}},
            )
            if total is None:
                total = int(data.get("total") or 0)
            postings = data.get("jobPostings") or []
            if not postings:
                break

            for p in postings:
                ext = p.get("externalPath", "")
                if not ext or ext in seen_paths:
                    continue
                seen_paths.add(ext)

                posted_summary = str(p.get("postedOn") or "")
                if "30+" in posted_summary.lower():
                    continue

                apply_url = f"https://{host}/en-US/{site}{ext}"
                native = ext.rsplit("/", 1)[-1]
                desc_html, start_date, time_type, remote_flag = "", "", "", False
                raw_loc = p.get("locationsText", "")

                try:
                    time.sleep(0.22)
                    info = _http(f"{base}{ext}", method="GET").get("jobPostingInfo") or {}
                    desc_html = info.get("jobDescription", "")
                    start_date = info.get("startDate", "")
                    time_type = info.get("timeType", "")
                    remote_flag = "remote" in str(info.get("remoteType", "")).lower()
                    if info.get("location") and (not raw_loc or "location" in raw_loc.lower()):
                        raw_loc = info.get("location")
                    if info.get("externalUrl"):
                        apply_url = info["externalUrl"]
                except Exception:
                    continue

                jobs.append(
                    make_job(
                        src["slug"], native, p.get("title"), src["company"], apply_url,
                        desc_html, raw_loc, job_type=time_type, remote=remote_flag,
                        posted=start_date or posted_summary, src=src
                    )
                )

            offset += len(postings)
            if total and offset >= total:
                break
    return jobs


def fetch_teamtailor(src):
    host = src.get("host") or f"{src['token']}.teamtailor.com"
    text = _http_text(
        f"https://{host}/jobs.rss?per_page=200",
        headers={"Accept": "application/rss+xml, application/xml, text/xml"},
    )
    root = ET.fromstring(text)
    channel = root.find("channel")
    jobs = []
    for item in (channel.findall("item") if channel is not None else []):
        link = item.findtext("link", "") or ""
        m_id = re.search(r"/jobs/(\d+)", link)
        native = m_id.group(1) if m_id else (item.findtext("guid") or link.rsplit("/", 1)[-1])

        dept, role, remote_status, loc_list = "", "", "", []
        for child in item:
            local = child.tag.split("}")[-1]
            if local == "department" and child.text:
                dept = child.text.strip()
            elif local == "role" and child.text:
                role = child.text.strip()
            elif local == "remoteStatus" and child.text:
                remote_status = child.text.strip().lower()
            elif local == "locations":
                for loc_node in child:
                    if loc_node.tag.split("}")[-1] == "location":
                        city, country, name = "", "", ""
                        for sub in loc_node:
                            slocal = sub.tag.split("}")[-1]
                            if slocal == "city" and sub.text:
                                city = sub.text.strip()
                            elif slocal == "country" and sub.text:
                                country = sub.text.strip()
                            elif slocal == "name" and sub.text:
                                name = sub.text.strip()
                        formatted = ", ".join(filter(None, [city or name, country]))
                        if formatted and formatted not in loc_list:
                            loc_list.append(formatted)

        jobs.append(
            make_job(
                src["slug"], native, item.findtext("title"), src["company"], link,
                item.findtext("description", ""), " | ".join(loc_list),
                f"{dept} {role}".strip(), "", remote=(remote_status == "fully"),
                posted=item.findtext("pubDate"), src=src
            )
        )
    return jobs


def fetch_dayforce(src):
    ns, board, culture = src["token"], src.get("job_board_code", "CANDIDATEPORTAL"), src.get("culture", "en-US")
    base_hdr = {"User-Agent": USER_AGENT}
    cj = http.cookiejar.CookieJar()
    opener = request.build_opener(request.HTTPCookieProcessor(cj))
    opener.open(request.Request(f"https://jobs.dayforcehcm.com/{culture}/{ns}/{board}", headers=base_hdr), timeout=REQUEST_TIMEOUT).read()

    csrf_token = ""
    try:
        csrf_raw = opener.open(request.Request("https://jobs.dayforcehcm.com/api/auth/csrf", headers=base_hdr), timeout=REQUEST_TIMEOUT).read().decode("utf-8")
        csrf_token = (json.loads(csrf_raw) or {}).get("csrfToken", "")
    except Exception:
        pass

    post_hdrs = {**base_hdr, "Content-Type": "application/json", "Accept": "application/json"}
    if csrf_token:
        post_hdrs["X-CSRF-Token"] = csrf_token

    url, jobs, offset = f"https://jobs.dayforcehcm.com/api/geo/{ns}/jobposting/search", [], 0
    while True:
        payload = {"clientNamespace": ns, "jobBoardCode": board, "cultureCode": culture, "distanceUnit": 0, "paginationStart": offset}
        req = request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=post_hdrs, method="POST")
        data = json.loads(opener.open(req, timeout=REQUEST_TIMEOUT).read().decode("utf-8"))
        postings = data.get("jobPostings") or []
        for p in postings:
            locs = p.get("postingLocations") or []
            loc_str = ""
            if locs and isinstance(locs[0], dict):
                l0 = locs[0]
                loc_str = ", ".join(filter(None, [l0.get("cityName"), l0.get("stateCode") or l0.get("regionName"), l0.get("countryCode")]))
            elif p.get("location"):
                loc_str = str(p["location"])
            jobs.append(
                make_job(
                    src["slug"], p.get("jobPostingId"), p.get("jobTitle"), src["company"],
                    f"https://jobs.dayforcehcm.com/{culture}/{ns}/{board}/jobs/{p.get('jobPostingId')}",
                    p.get("jobDescription", ""), loc_str, posted=p.get("postingStartTimestampUTC"), src=src
                )
            )
        offset += 25
        if offset >= int(data.get("maxCount") or 0) or not postings:
            break
    return jobs


def fetch_cornerstone(src):
    try:
        root = ET.fromstring(_http_text(f"https://{src['host']}/ats/careersite/rss.aspx?site={src.get('token', '1')}"))
        channel = root.find("channel")
    except Exception:
        return []
    jobs = []
    for item in (channel.findall("item") if channel is not None else []):
        link = item.findtext("link", "") or ""
        jid = link.split("id=")[-1] if "id=" in link else (item.findtext("guid") or link)
        jobs.append(
            make_job(
                src["slug"], jid, item.findtext("title"), src["company"], link,
                html.unescape(item.findtext("description", "")), posted=item.findtext("pubDate"), src=src
            )
        )
    return jobs


def fetch_networx(src):
    """Adapter for Networx / IRIS current-vacancies.com portals (e.g., St Andrews Links, The Grove)."""
    host = src["host"]
    entry_urls = []
    if src.get("url"):
        entry_urls.append(src["url"])
    entry_urls.append(f"https://{host}/Jobs/Search")

    advert_links, seen_ids = [], set()
    for entry in entry_urls:
        try:
            listing_html = _http_text(entry)
        except Exception:
            continue
        for m in re.finditer(r'<a[^>]+href=["\']((?:https?://[^"\']+)?/Jobs/Advert/(\d+)[^"\']*)["\'][^>]*>(.*?)</a>', listing_html, re.IGNORECASE | re.DOTALL):
            adv_id = m.group(2)
            if adv_id in seen_ids:
                continue
            anchor_txt = _plain_text(m.group(3))
            if anchor_txt and anchor_txt.lower() in ("apply", "apply now"):
                continue
            seen_ids.add(adv_id)
            full_url = urllib.parse.urljoin(f"https://{host}", html.unescape(m.group(1)))
            advert_links.append((adv_id, full_url, anchor_txt))
        if advert_links:
            break

    jobs = []
    for adv_id, adv_url, fallback_title in advert_links:
        try:
            time.sleep(0.2)
            detail_html = _http_text(adv_url)
        except Exception:
            continue

        ld = _extract_jsonld_job(detail_html)
        if ld and _has_real_description(ld["description"]):
            jobs.append(
                make_job(
                    src["slug"], adv_id, ld["title"] or fallback_title, src["company"], adv_url,
                    ld["description"], ld["location"], job_type=ld["job_type"], remote=ld["remote"],
                    posted=ld["posted"], salary_min=ld["salary_min"], salary_max=ld["salary_max"],
                    currency=ld["currency"], interval=ld["interval"], src=src
                )
            )
            continue

        title = fallback_title
        if not title:
            m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", detail_html, re.IGNORECASE | re.DOTALL)
            if m_h1:
                title = _plain_text(m_h1.group(1))

        body_html = detail_html
        m_start = re.search(r"(?:The Vacancy|Job Description|About the [Rr]ole)", body_html)
        if m_start:
            body_html = body_html[max(0, m_start.start() - 40) :]
        else:
            m_main = re.search(r"<main[^>]*>(.*?)</main>", body_html, re.IGNORECASE | re.DOTALL)
            if m_main:
                body_html = m_main.group(1)

        for cutoff_marker in ("Privacy Statement", "Return To Application", "Already Applied", "<footer"):
            cut_idx = body_html.find(cutoff_marker)
            if cut_idx != -1:
                body_html = body_html[:cut_idx]

        plain_header = _plain_text(detail_html[:8000])
        loc_match = re.search(r"Location\s+([^\.]+?)(?:\s+This is a\s+|\s+The Vacancy|\s+Salary\s+)", plain_header)
        location = loc_match.group(1).strip() if loc_match else ""
        type_match = re.search(r"This is a\s+([A-Za-z\s,\-]+?)\s+vacancy", plain_header, re.IGNORECASE)
        job_type = type_match.group(1).strip() if type_match else ""

        jobs.append(
            make_job(
                src["slug"], adv_id, title, src["company"], adv_url,
                body_html, location, job_type=job_type, src=src
            )
        )
    return jobs


def fetch_harri(src):
    """Adapter for Harri hospitality portals (supports sub-brand commas & detail page extraction)."""
    brand_url = f"https://harri.com/{src['token']}"
    try:
        listing_html = _http_text(brand_url)
    except Exception:
        return []

    links, seen = [], set()
    for m in re.finditer(r'href=["\'](/[^/"\']+/job/(\d+)-([^"\'?#]+))["\']', listing_html, re.IGNORECASE):
        jid = m.group(2)
        if jid in seen:
            continue
        seen.add(jid)
        slug_title = urllib.parse.unquote(m.group(3)).replace("-", " ").strip().title()
        links.append((jid, f"https://harri.com{m.group(1)}", slug_title))

    jobs = []
    for jid, detail_url, slug_title in links:
        try:
            time.sleep(0.2)
            detail_html = _http_text(detail_url)
        except Exception:
            continue

        ld = _extract_jsonld_job(detail_html)
        if ld and _has_real_description(ld["description"]):
            jobs.append(
                make_job(
                    src["slug"], jid, ld["title"] or slug_title, src["company"], detail_url,
                    ld["description"], ld["location"], job_type=ld["job_type"], remote=ld["remote"],
                    posted=ld["posted"], salary_min=ld["salary_min"], salary_max=ld["salary_max"],
                    currency=ld["currency"], interval=ld["interval"], src=src
                )
            )
            continue

        desc_html = ""
        m_desc = re.search(
            r'<div[^>]+class=["\'][^"\']*(?:job-description|description-content|position-description)[^"\']*["\'][^>]*>(.*?)</div>',
            detail_html,
            re.IGNORECASE | re.DOTALL,
        )
        if m_desc:
            desc_html = m_desc.group(1)
        if not _has_real_description(desc_html):
            m_meta = re.search(
                r'<meta[^>]+(?:name|property)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']+)["\']',
                detail_html,
                re.IGNORECASE,
            )
            if m_meta:
                desc_html = f"<p>{html.unescape(m_meta.group(1)).strip()}</p>"

        jobs.append(make_job(src["slug"], jid, slug_title, src["company"], detail_url, desc_html, src=src))
    return jobs


def fetch_quintadolago(src):
    """Scrapes Quinta do Lago's career hub and individual /en/careers/<slug>/ detail pages."""
    hub_url = "https://www.quintadolago.com/en/careers/"
    try:
        hub_html = _http_text(hub_url)
    except Exception:
        return []

    sub_urls, seen = [], set()
    for m in re.finditer(r'href=["\']((?:https?://www\.quintadolago\.com)?/en/careers/([a-z0-9\-]+)/?)["\']', hub_html, re.IGNORECASE):
        slug_part = m.group(2).lower()
        if slug_part in ("", "careers", "en") or slug_part in seen:
            continue
        seen.add(slug_part)
        sub_urls.append((slug_part, urllib.parse.urljoin(hub_url, m.group(1))))

    jobs = []
    for slug_part, detail_url in sub_urls:
        try:
            time.sleep(0.2)
            page_html = _http_text(detail_url)
        except Exception:
            continue

        title = ""
        m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.IGNORECASE | re.DOTALL)
        if m_h1:
            title = _plain_text(m_h1.group(1))
        if not title or title.lower() in ("career opportunities", "careers"):
            m_title = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
            if m_title:
                title = _plain_text(m_title.group(1)).split(" - Quinta do Lago")[0].strip()

        dept = ""
        m_dept = re.search(r"Department\s*[:—\-]\s*([^\.<\n]+)", _plain_text(page_html), re.IGNORECASE)
        if m_dept:
            dept = m_dept.group(1).strip()

        body = page_html
        m_main = re.search(r"<(?:main|article)[^>]*>(.*?)</(?:main|article)>", page_html, re.IGNORECASE | re.DOTALL)
        if m_main:
            body = m_main.group(1)
        for form_cutoff in ("Select a position:", "Attach your CV", "<form"):
            idx = body.find(form_cutoff)
            if idx != -1:
                body = body[:idx]

        jobs.append(
            make_job(
                src["slug"], slug_part, title or slug_part.replace("-", " ").title(),
                src["company"], detail_url, body, "Quinta do Lago, Algarve, Portugal",
                category=dept, src=src
            )
        )
    return jobs


def fetch_rezoomo(src):
    """Fetches Rezoomo company listing and follows /job/<id>/ detail pages for full descriptions."""
    list_url = f"https://www.rezoomo.com/company/{src['token']}/jobs/"
    try:
        listing_html = _http_text(list_url)
    except Exception:
        return []

    links, seen = [], set()
    for m in re.finditer(r'<a[^>]+href=["\']((?:https?://www\.rezoomo\.com)?/job/(\d+)/[^"\']*)["\'][^>]*>(.*?)</a>', listing_html, re.IGNORECASE | re.DOTALL):
        jid = m.group(2)
        if jid in seen:
            continue
        seen.add(jid)
        anchor_title = _plain_text(m.group(3))
        links.append((jid, urllib.parse.urljoin("https://www.rezoomo.com", html.unescape(m.group(1))), anchor_title))

    jobs = []
    for jid, detail_url, anchor_title in links:
        try:
            time.sleep(0.2)
            detail_html = _http_text(detail_url)
        except Exception:
            continue

        ld = _extract_jsonld_job(detail_html)
        if ld and _has_real_description(ld["description"]):
            jobs.append(
                make_job(
                    src["slug"], jid, ld["title"] or anchor_title, src["company"], detail_url,
                    ld["description"], ld["location"], job_type=ld["job_type"], remote=ld["remote"],
                    posted=ld["posted"], salary_min=ld["salary_min"], salary_max=ld["salary_max"],
                    currency=ld["currency"], interval=ld["interval"], src=src
                )
            )
            continue

        title = anchor_title
        if not title:
            m_t = re.search(r"<h1[^>]*>(.*?)</h1>", detail_html, re.IGNORECASE | re.DOTALL)
            if m_t:
                title = _plain_text(m_t.group(1))

        body = detail_html
        m_main = re.search(r"<main[^>]*>(.*?)</main>", detail_html, re.IGNORECASE | re.DOTALL)
        if m_main:
            body = m_main.group(1)
        for cut in ("Rezoomo HQ", "<footer"):
            idx = body.find(cut)
            if idx != -1:
                body = body[:idx]

        jobs.append(make_job(src["slug"], jid, title, src["company"], detail_url, body, src=src))
    return jobs


def fetch_adidas(src):
    try:
        data = _http("https://careers.adidas-group.com/api/jobs/search?keywords=golf&locale=en&limit=1000")
    except Exception:
        return []
    return [
        make_job(
            src["slug"], str(j.get("id", "")), j.get("title"), src["company"],
            f"https://careers.adidas-group.com/jobs/{j.get('id')}",
            j.get("description", ""), j.get("location", ""), j.get("team", ""),
            posted=j.get("postedDate") or j.get("datePosted"), src=src
        )
        for j in data.get("jobs", [])
    ]


def fetch_ultipro(src):
    """UKG Pro / UltiPro adapter with CandidateOpportunityDetail full-HTML description parser."""
    host, tenant, board = src["host"], src["tenant"], src["token"]
    url = f"https://{host}/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults"
    jobs, skip = [], 0
    while True:
        payload = {
            "opportunitySearch": {
                "Top": 50,
                "Skip": skip,
                "QueryString": "",
                "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
            },
            "matchCriteria": {"LanguageId": 1},
        }
        try:
            data = _http(url, method="POST", data=payload)
        except Exception:
            return jobs

        opportunities = data.get("opportunities") or []
        for p in opportunities:
            jid = p.get("Id")
            if not jid:
                continue
            apply_url = f"https://{host}/{tenant}/JobBoard/{board}/OpportunityDetail?opportunityId={jid}"

            loc_str = ""
            locs = p.get("Locations") or []
            if locs and isinstance(locs[0], dict):
                addr = locs[0].get("Address") or {}
                state = (addr.get("State") or {}).get("Code") or (addr.get("State") or {}).get("Name", "") if isinstance(addr.get("State"), dict) else addr.get("State", "")
                country = (addr.get("Country") or {}).get("Code") or (addr.get("Country") or {}).get("Name", "") if isinstance(addr.get("Country"), dict) else addr.get("Country", "")
                loc_str = ", ".join(filter(None, [addr.get("City", ""), state, country]))

            job_type = "Full-time" if p.get("FullTime") is True else ("Part-time" if p.get("FullTime") is False else "")
            cat = (p.get("JobCategoryName") or "").strip()
            desc_html = p.get("BriefDescription") or ""

            try:
                time.sleep(0.2)
                detail_page = _http_text(apply_url)
                detail_obj = _extract_js_object(detail_page, "CandidateOpportunityDetail")
                if isinstance(detail_obj, dict) and detail_obj.get("Description"):
                    desc_html = detail_obj["Description"]
            except Exception:
                pass

            jobs.append(
                make_job(
                    src["slug"], jid, p.get("Title"), src["company"], apply_url,
                    desc_html, loc_str, category=cat, job_type=job_type,
                    posted=p.get("PostedDate"), src=src
                )
            )
        if len(opportunities) < 50:
            break
        skip += 50
    return jobs


def fetch_rss(src):
    try:
        root = ET.fromstring(_http_text(src["url"]))
        channel = root.find("channel") if root.find("channel") is not None else root
        return [
            make_job(
                src["slug"],
                (item.findtext("guid") or item.findtext("link", "").rstrip("/").split("/")[-1] or str(abs(hash(item.findtext("title", ""))))),
                item.findtext("title", ""), src["company"], item.findtext("link", ""),
                html.unescape(item.findtext("description", "")), posted=item.findtext("pubDate"), src=src
            )
            for item in channel.findall("item")
        ]
    except Exception:
        return []


def fetch_schema_scraper(src):
    try:
        text = _http_text(src["url"])
    except Exception:
        return []
    domain = "/".join(src["url"].split("/")[:3])
    candidates = {src["url"]}
    for m in re.finditer(r'href=["\'](/[^"\']+|https?://[^"\']+)["\']', text, re.IGNORECASE):
        raw_href = m.group(1)
        if any(ext in raw_href.lower() for ext in (".css", ".js", ".png", ".jpg", ".jpeg", ".svg", ".pdf", "#")):
            continue
        full = domain + raw_href if raw_href.startswith("/") else raw_href
        if full.startswith(domain):
            candidates.add(full)

    jobs, seen = [], set()
    for link in list(candidates)[:45]:
        try:
            page_html = text if link == src["url"] else _http_text(link)
        except Exception:
            continue
        ld = _extract_jsonld_job(page_html)
        if ld and ld["title"] and (ld["title"], link) not in seen:
            seen.add((ld["title"], link))
            native = link.rstrip("/").split("/")[-1] or str(abs(hash(ld["title"])))
            jobs.append(
                make_job(
                    src["slug"], native, ld["title"], src["company"], link,
                    ld["description"], ld["location"], job_type=ld["job_type"],
                    remote=ld["remote"], posted=ld["posted"],
                    salary_min=ld["salary_min"], salary_max=ld["salary_max"],
                    currency=ld["currency"], interval=ld["interval"], src=src
                )
            )
    return jobs


ADAPTERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "recruitee": fetch_recruitee,
    "smartrecruiters": fetch_smartrecruiters,
    "ashby": fetch_ashby,
    "workable": fetch_workable,
    "workday": fetch_workday,
    "teamtailor": fetch_teamtailor,
    "dayforce": fetch_dayforce,
    "cornerstone": fetch_cornerstone,
    "networx": fetch_networx,
    "harri": fetch_harri,
    "quintadolago": fetch_quintadolago,
    "rezoomo": fetch_rezoomo,
    "adidas": fetch_adidas,
    "rss": fetch_rss,
    "schema_scraper": fetch_schema_scraper,
    "ultipro": fetch_ultipro,
}


def build_rss(jobs):
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "  <channel>",
        "    <title>Golf Jobs — Aggregated Employer Feed</title>",
        "    <link>https://www.golf-jobs.com</link>",
        "    <description>Live vacancies aggregated from golf employer ATS platforms</description>",
        f"    <lastBuildDate>{now}</lastBuildDate>",
    ]
    for j in jobs:
        mapped_category = map_category(j.get("category", ""), j.get("title", ""), j.get("description", ""))
        mapped_job_type = map_job_type(j.get("job_type", ""), j.get("title", ""))

        out.extend([
            "    <item>",
            f"      <title>{_xml_safe(j['title'])}</title>",
            f"      <company>{_xml_safe(j['company'])}</company>",
            f"      <location>{_xml_safe(j['location'])}</location>",
            f"      <category>{_xml_safe(mapped_category)}</category>",
            f"      <job_type>{_xml_safe(mapped_job_type)}</job_type>",
            f"      <remote>{'true' if j['remote'] else 'false'}</remote>",
            f"      <description><![CDATA[{_cdata_safe(j['description'])}]]></description>",
            f"      <link>{_xml_safe(j['apply_url'])}</link>",
            f"      <apply_url>{_xml_safe(j['apply_url'])}</apply_url>",
            f"      <job_reference>{_xml_safe(j['job_reference'])}</job_reference>",
            f"      <guid isPermaLink=\"false\">{_xml_safe(j['job_reference'])}</guid>",
            f"      <pubDate>{_xml_safe(j['pubDate'])}</pubDate>",
            f"      <salary_min>{_xml_safe(j.get('salary_min', ''))}</salary_min>",
            f"      <salary_max>{_xml_safe(j.get('salary_max', ''))}</salary_max>",
            f"      <salary_currency>{_xml_safe(j.get('currency', ''))}</salary_currency>",
            f"      <salary_interval>{_xml_safe(j.get('interval', ''))}</salary_interval>",
            "    </item>",
        ])
    out.extend(["  </channel>", "</rss>"])
    return "\n".join(out)


def _passes_golf_filters(job, golf_only=False):
    title_low = job.get("title", "").lower()
    anti_list = STRICT_FILTER_ANTI_KEYWORDS if golf_only else GLOBAL_TITLE_ANTI_KEYWORDS
    if any(anti in title_low for anti in anti_list):
        return False
    if not golf_only:
        return True
    # Intentionally excludes job['company'] so employer labels like 'Nike Golf' never auto-pass non-golf roles
    search_blob = f"{title_low} {job.get('apply_url', '').lower()} {job.get('category', '').lower()} {_plain_text(job.get('description', '')).lower()}"
    return any(k in search_blob for k in GOLF_KEYWORDS)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="sources.json")
    ap.add_argument("--out", default="feed.xml")
    args = ap.parse_args()

    with open(args.config, "r", encoding="utf-8") as f:
        sources = json.load(f)["sources"]

    all_jobs, report = [], []
    for src in sources:
        if not isinstance(src, dict) or not src.get("enabled", True):
            continue
        adapter = ADAPTERS.get(src.get("ats", ""))
        if not adapter:
            continue
        try:
            raw_jobs = [j for j in adapter(src) if j is not None]
            golf_only = bool(src.get("golf_only"))
            kept = [j for j in raw_jobs if _passes_golf_filters(j, golf_only=golf_only)]
            if golf_only:
                report.append(f"FILTER {src['company']} ({src['slug']}): kept {len(kept)} of {len(raw_jobs)} jobs")
            else:
                report.append(f"OK     {src['company']} ({src['slug']}): {len(kept)} jobs added")
            all_jobs.extend(kept)
        except Exception as e:
            report.append(f"FAIL   {src['company']} ({src['slug']}): {e}")

    seen_refs, deduped = set(), []
    for j in all_jobs:
        if j["job_reference"] not in seen_refs:
            seen_refs.add(j["job_reference"])
            deduped.append(j)

    xml_payload = build_rss(deduped)
    ET.fromstring(xml_payload)

    with open(args.out, "w", encoding="utf-8") as f:
        f.write(xml_payload)

    print("\n".join(report) + f"\nTOTAL: {len(deduped)} jobs", file=sys.stderr)


if __name__ == "__main__":
    main()
