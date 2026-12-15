QUERY_SYNONYMS = {
    "mall": ["mall", "shopping mall", "shopping centre", "shopping center", "plaza", "galleria"],
    "malls": ["mall", "shopping mall", "shopping centre", "shopping center", "plaza", "galleria"],
}
import asyncio
import hashlib
import json
import hmac
import math
import os
import re
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

APP_USERNAME = os.getenv("APP_USERNAME", "admin")
APP_PASSWORD = os.getenv("APP_PASSWORD", "change-me")
AUTH_SECRET = os.getenv("AUTH_SECRET", "dev-secret-change-in-prod")
AUTH_REQUIRED = os.getenv("REQUIRE_AUTH", "false").lower() in ("1", "true", "yes")

app = FastAPI(title="GlobeLeads API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://maps-lead-scraper.minharafeek96.workers.dev",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DATE_REGEX = re.compile(
    r"\b(?:\d{1,4}[./-]\d{1,2}[./-]\d{2,4}|\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{2,4})\b",
    re.IGNORECASE,
)
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_REGEX = re.compile(r"(?:\+\d{1,3}[\s\-().]*)?(?:\(?\d{2,5}\)?[\s\-().]+){1,4}\d{2,5}")

OVERPASS_ENDPOINTS = [
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.ru/api/interpreter",
]

OSM_TAG_MAP: dict[str, str] = {
    "cafe": '[amenity~"cafe|coffee_shop"]',
    "cafes": '[amenity~"cafe|coffee_shop"]',
    "coffee": '[amenity~"cafe|coffee_shop"]',
    "coffee shop": '[amenity~"cafe|coffee_shop"]',
    "coffee shops": '[amenity~"cafe|coffee_shop"]',
    "restaurant": '[amenity~"restaurant|fast_food"]',
    "restaurants": '[amenity~"restaurant|fast_food"]',
    "hotel": '[tourism~"hotel|guest_house|hostel"]',
    "hotels": '[tourism~"hotel|guest_house|hostel"]',
    "mall": '[shop="mall"]',
    "malls": '[shop="mall"]',
    "shopping mall": '[shop="mall"]',
    "shopping malls": '[shop="mall"]',
    "hospital": '[amenity~"hospital|clinic"]',
    "hospitals": '[amenity~"hospital|clinic"]',
    "clinic": '[amenity~"clinic|doctors|hospital"]',
    "pharmacy": '[amenity="pharmacy"]',
    "pharmacies": '[amenity="pharmacy"]',
    "school": '[amenity~"school|college|university"]',
    "schools": '[amenity~"school|college|university"]',
    "gym": '[leisure~"fitness_centre|sports_centre"]',
    "gyms": '[leisure~"fitness_centre|sports_centre"]',
    "salon": '[shop~"hairdresser|beauty"]',
    "salons": '[shop~"hairdresser|beauty"]',
    "supermarket": '[shop~"supermarket|convenience|department_store"]',
    "supermarkets": '[shop~"supermarket|convenience|department_store"]',
    "bank": '[amenity="bank"]',
    "banks": '[amenity="bank"]',
    "it": '[office~"it|company|software|telecommunication"]',
    "it companies": '[office~"it|company|software|telecommunication"]',
    "it company": '[office~"it|company|software|telecommunication"]',
    "software": '[office~"it|software|company"]',
    "company": '[office~"company|it|commercial"]',
    "companies": '[office~"company|it|commercial"]',
}

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "mall": ("mall", "مول", "plaza", "galleria", "arcade", "shopping centre", "shopping center"),
    "cafe": ("cafe", "coffee", "espresso", "bakery", "tea", "bistro", "roastery", "مقهى", "كافيه", "قهوة"),
    "restaurant": ("restaurant", "food", "dining", "grill", "steak", "burger", "kitchen", "مطعم"),
    "hotel": ("hotel", "resort", "inn", "lodge", "suites", "فندق"),
    "hospital": ("hospital", "clinic", "medical", "health", "مستشفى", "عيادة"),
    "pharmacy": ("pharmacy", "drugstore", "صيدلية"),
    "gym": ("gym", "fitness", "sport", "health club", "نادي"),
    "bank": ("bank", "exchange", "transfer", "بنك"),
    "it": ("it", "software", "tech", "infotech", "systems", "solutions", "digital", "technologies", "cyber", "cloud"),
}

EXCLUDED_NICHES_BY_QUERY: dict[str, set[str]] = {
    "it": {"restaurant", "fast_food", "cafe", "coffee_shop", "bar", "pub", "hotel", "guest_house", "hostel"},
    "cafe": {"clothes", "clothing", "shoe", "shoes", "bank", "atm", "pharmacy", "hospital"},
    "mall": {"suburb", "quarter", "neighbourhood", "village", "hamlet", "railway", "station", "pitch", "park"},
}

NOISE_TYPES = {
    "city", "state", "country", "district", "suburb", "quarter", "neighbourhood",
    "village", "hamlet", "locality", "administrative", "station", "railway",
    "bus_stop", "tram_stop", "fuel", "pitch", "park",
}

NOISE_NAME_PATTERN = re.compile(
    r"\b(junction|grounds?|ground|railway\s*station|metro\s*station|bus\s*station|station|redevelopment|layout|extension|nagar|palya|halli|ward|sector|phase\s*\d+|underpass|overpass|flyover|road|rd|line|lane|marg|street|st|temple|swamy|church|mosque|masjid|dental|clinic|cleaners?|dry\s*clean)\b",
    re.IGNORECASE,
)

YEAR_RANGE_PATTERN = re.compile(r"^\s*(?:19|20)\d{2}\s*[\-–—/]+\s*(?:19|20)\d{2}\s*$")

SKIP_DOMAINS = (
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
    "youtube.com", "justdial.com", "indiamart.com", "zaubacorp.com", "tofler.in",
    "glassdoor.com", "ambitionbox.com", "yelp.com", "tripadvisor.com", "mapquest.com",
    "wikipedia.org", "openstreetmap.org", "google.com", "duckduckgo.com",
    "magicbricks.com", "99acres.com", "indiarailinfo.com", "nic.in", "gov.in", "saudidirectory.net", "arabdirectories.com", "yellowpages.com.sa",
)

STOP_WORDS = {
    "the", "and", "for", "with", "of", "in", "at", "by", "to", "from",
    "mall", "malls", "shopping", "centre", "center", "cafe", "coffee",
    "hotel", "hospital", "clinic", "store", "shop", "company", "companies",
    "india", "saudi", "arabia", "bangalore", "bengaluru", "kochi", "mumbai", "dammam",
}


class LoginRequest(BaseModel):
    username: str
    password: str


class SearchRequest(BaseModel):
    query: str = Field(default="IT companies")
    location: str = Field(default="Kochi, India")
    lat: float | None = Field(default=None)
    lng: float | None = Field(default=None)
    radius_km: float = Field(default=10.0, ge=1.0, le=200.0)
    limit: int | None = Field(default=None, ge=0)
    scrape_emails: bool = True
    only_with_website: bool = False
    only_with_email: bool = False


class EnrichedContact(BaseModel):
    emails: list[str] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    website: str = Field(default="")
    sub_niche: str = Field(default="General Business")
    lead_score: int = Field(default=50, ge=0, le=100)


def _sign_token(username: str) -> str:
    exp = int(time.time()) + 86400
    payload = f"{username}:{exp}"
    sig = hmac.new(AUTH_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_auth(authorization: str | None = Header(default=None)) -> str:
    if not AUTH_REQUIRED:
        return APP_USERNAME
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Login required")
    token = authorization.removeprefix("Bearer ").strip()
    parts = token.split(":")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Invalid token")
    username, exp_str, sig = parts
    expected_sig = hmac.new(
        AUTH_SECRET.encode(), f"{username}:{exp_str}".encode(), hashlib.sha256
    ).hexdigest()
    try:
        expired = int(exp_str) < int(time.time())
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid token")
    if not hmac.compare_digest(sig, expected_sig) or expired:
        raise HTTPException(status_code=401, detail="Session expired")
    return username


@app.post("/api/login")
async def login(req: LoginRequest) -> dict[str, str]:
    if req.username != APP_USERNAME or req.password != APP_PASSWORD:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {
        "token": _sign_token(req.username),
        "user": req.username,
        "auth_required": str(AUTH_REQUIRED).lower(),
    }


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    earth_radius_km = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lng / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def extract_clean_phones(raw_text: str, location: str = "") -> list[str]:
    if not raw_text:
        return []
    if YEAR_RANGE_PATTERN.match(raw_text.strip()):
        return []
    text_no_dates = DATE_REGEX.sub(" ", raw_text)
    text_no_dates = re.sub(r"\b(?:19|20)\d{2}\s*[\-–—/]+\s*(?:19|20)\d{2}\b", " ", text_no_dates)
    phones: list[str] = []
    for match in PHONE_REGEX.finditer(text_no_dates):
        candidate = re.sub(r"\s+", " ", match.group(0)).strip()
        if YEAR_RANGE_PATTERN.match(candidate):
            continue
        digits = re.sub(r"\D", "", candidate)
        if len(digits) < 8 or len(digits) > 13:
            continue
        if len(digits) == 8 and re.fullmatch(r"(?:19|20)\d{2}(?:19|20)\d{2}", digits):
            continue
        has_phone_marker = candidate.startswith("+") or any(ch in candidate for ch in ("-", "(", ")"))
        if not has_phone_marker and len(digits) == 8:
            continue
        loc_l = (location or "").lower()
        if candidate.startswith("+"):
            if any(k in loc_l for k in ("saudi", "arabia", "ksa", "dammam", "damam", "riyadh", "khobar", "dhahran", "jeddah")):
                if not re.match(r"^\+\s*966\b", candidate):
                    continue
            elif any(k in loc_l for k in ("india", "kochi", "cochin", "kerala", "bengaluru", "bangalore", "mumbai", "chennai", "delhi")):
                if not re.match(r"^\+\s*91\b", candidate):
                    continue
        if candidate not in phones:
            phones.append(candidate)
    return phones[:5]


def _business_name_tokens(business_name: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (business_name or "").lower())
    return [w for w in words if len(w) >= 3 and w not in STOP_WORDS]


def _url_matches_business(url: str, business_name: str) -> bool:
    if not url:
        return False
    host = (urlparse(url).netloc or "").lower().removeprefix("www.")
    if not host or any(bad in host for bad in SKIP_DOMAINS):
        return False
    host_slug = re.sub(r"[^a-z0-9]", "", host.split(".")[0])
    tokens = _business_name_tokens(business_name)
    if not tokens:
        return True
    return any(tok in host_slug or tok in host for tok in tokens)


def expected_country_keywords(location: str) -> list[str]:
    loc_lower = (location or "").lower()
    if any(k in loc_lower for k in ("saudi", "arabia", "ksa", "dammam", "damam", "riyadh", "khobar", "jeddah")):
        return ["saudi arabia", "saudi", "ksa", "kingdom of saudi arabia"]
    if any(k in loc_lower for k in ("india", "kochi", "cochin", "kerala", "bengaluru", "bangalore", "mumbai", "chennai", "delhi")):
        return ["india"]
    if any(k in loc_lower for k in ("uae", "united arab emirates", "dubai", "abu dhabi", "sharjah")):
        return ["united arab emirates", "uae", "dubai", "abu dhabi", "sharjah"]
    parts = [p.strip().lower() for p in (location or "").split(",") if p.strip()]
    return [parts[-1]] if parts else []


def format_clean_category(query: str) -> str:
    q = re.sub(r"\s+", " ", (query or "").strip())
    if not q:
        return "Business"
    q_low = q.lower()
    if any(k in q_low for k in ("cafe", "coffee", "espresso", "tea", "bistro", "roastery")):
        return "Cafe"
    if any(k in q_low for k in ("mall", "shopping")):
        return "Shopping Mall"
    if any(k in q_low for k in ("it ", "software", "infotech", "tech")) or q_low == "it":
        return "IT Companies"
    if "restaurant" in q_low or "food" in q_low:
        return "Restaurant"
    if "hotel" in q_low:
        return "Hotel"
    return q.title()


def get_category_tokens(query: str) -> tuple[str, ...]:
    q = (query or "").strip().lower()
    for base_cat, tokens in CATEGORY_KEYWORDS.items():
        if re.search(rf"\b{re.escape(base_cat)}\b", q) or any(t in q for t in tokens):
            return tokens
    words = [w for w in re.findall(r"[a-z0-9\u0600-\u06FF]+", q) if len(w) > 2]
    return tuple(words)


def is_excluded_niche(query: str, sub_niche: str, name: str = "") -> bool:
    q = (query or "").strip().lower()
    niche = (sub_niche or "").strip().lower()
    name_clean = (name or "").strip()

    if NOISE_NAME_PATTERN.search(name_clean):
        return True
    if niche in NOISE_TYPES:
        return True
    if not niche:
        return False
    if any(k in q for k in ("it ", "software", "infotech", "tech")) or q == "it":
        return niche in EXCLUDED_NICHES_BY_QUERY["it"]
    if any(k in q for k in ("cafe", "coffee", "tea")):
        return niche in EXCLUDED_NICHES_BY_QUERY["cafe"]
    if any(k in q for k in ("mall", "shopping")):
        return niche in EXCLUDED_NICHES_BY_QUERY["mall"]
    return False


def matches_query_relevance(query: str, name: str, sub_niche: str, osm_type: str = "") -> bool:
    osm_t = (osm_type or "").lower()
    niche_t = (sub_niche or "").strip().lower()
    if osm_t in NOISE_TYPES or niche_t in NOISE_TYPES:
        return False
    if is_excluded_niche(query, sub_niche, name):
        return False

    q_clean = (query or "").strip().lower()
    if not q_clean:
        return True

    name_l = (name or "").strip().lower()
    haystack = f"{name_l} {niche_t} {osm_t}".strip()

    if q_clean in ("mall", "malls", "shopping mall", "shopping malls", "shopping centre", "shopping center"):
        if niche_t in ("mall", "shopping_centre", "shopping_center", "department_store"):
            return True
        return bool(re.search(r"\b(malls?|shopping\s*cent(?:re|er)|plaza|galleria)\b", name_l))

    tokens = get_category_tokens(q_clean)
    if tokens:
        return any(re.search(rf"\b{re.escape(tok)}\b", haystack) for tok in tokens if tok.isascii()) or any(
            tok in haystack for tok in tokens if not tok.isascii()
        )
    return bool(re.search(rf"\b{re.escape(q_clean)}\b", haystack))


def build_map_grid(lat: float, lng: float, radius_km: float, grid_size: int = 2) -> list[dict[str, float]]:
    lat_delta = radius_km / 111.0
    cos_lat = max(math.cos(math.radians(lat)), 0.1)
    lng_delta = radius_km / (111.0 * cos_lat)

    if grid_size <= 1:
        return [{"lat": round(lat, 6), "lng": round(lng, 6)}]

    steps = [i / (grid_size - 1) * 2 - 1 for i in range(grid_size)]
    return [
        {"lat": round(lat + row * lat_delta, 6), "lng": round(lng + col * lng_delta, 6)}
        for row in steps
        for col in steps
    ]


def build_overpass_filter(query: str) -> str:
    q_clean = re.sub(r"\s+", " ", (query or "").strip().lower())
    if q_clean in OSM_TAG_MAP:
        tag_part = OSM_TAG_MAP[q_clean]
        if any(w in q_clean for w in ("it", "company", "companies", "software")):
            return (
                f'nwr{tag_part}(around:{{radius}},{{lat}},{{lng}});'
                f'nwr["name"~"(it|tech|infotech|software|digital|systems|solutions)",i](around:{{radius}},{{lat}},{{lng}});'
            )
        if q_clean in ("mall", "malls", "shopping mall", "shopping malls"):
            return (
                f'nwr{tag_part}(around:{{radius}},{{lat}},{{lng}});'
                f'nwr["shop"="department_store"]["name"~"mall",i](around:{{radius}},{{lat}},{{lng}});'
            )
        return f"nwr{tag_part}(around:{{radius}},{{lat}},{{lng}});"

    for key, tag_expr in OSM_TAG_MAP.items():
        if key in q_clean.split():
            return f"nwr{tag_expr}(around:{{radius}},{{lat}},{{lng}});"

    safe_kw = re.escape(q_clean)
    return (
        f'nwr["name"~"{safe_kw}",i](around:{{radius}},{{lat}},{{lng}});'
        f'nwr["name:en"~"{safe_kw}",i](around:{{radius}},{{lat}},{{lng}});'
        f'nwr["office"~"{safe_kw}",i](around:{{radius}},{{lat}},{{lng}});'
        f'nwr["shop"~"{safe_kw}",i](around:{{radius}},{{lat}},{{lng}});'
        f'nwr["amenity"~"{safe_kw}",i](around:{{radius}},{{lat}},{{lng}});'
    )


def _normalize_location_query(raw_q: str) -> str:
    cleaned = re.sub(r"\bdamam\b", "Dammam", raw_q or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(bamgalore|banglore)\b", "Bangalore", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?<=[a-zA-Z])\.(?=[a-zA-Z])", ", ", cleaned)
    cleaned = re.sub(r"\s*,\s*", ", ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


async def _geocode_query(q: str) -> dict[str, Any]:
    cleaned_q = _normalize_location_query(q)
    if not cleaned_q:
        raise HTTPException(status_code=400, detail="Location query is required")

    candidates = [cleaned_q]
    if "bangalore" in cleaned_q.lower():
        candidates.append(re.sub(r"\bbangalore\b", "Bengaluru", cleaned_q, flags=re.IGNORECASE))
        candidates.append("Bengaluru, Karnataka, India")
    elif "bengaluru" in cleaned_q.lower():
        candidates.append("Bengaluru, Karnataka, India")

    headers = {
        "User-Agent": "GlobeLeads/1.0 (contact@example.com)",
        "Accept": "application/json",
    }

    async with httpx.AsyncClient(timeout=8.0, headers=headers) as http:
        for candidate_q in candidates:
            try:
                res = await http.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={"q": candidate_q, "format": "json", "limit": 5},
                )
                data = res.json() if res.status_code == 200 else []
            except Exception:
                data = []

            if data:
                preferred = next(
                    (
                        item
                        for item in data
                        if str(item.get("class") or "").lower() in ("place", "boundary")
                        and str(item.get("type") or "").lower() in ("city", "town", "municipality", "administrative")
                    ),
                    data[0],
                )
                return {
                    "display_name": preferred.get("display_name", candidate_q),
                    "lat": float(preferred["lat"]),
                    "lng": float(preferred["lon"]),
                }

    try:
        async with httpx.AsyncClient(timeout=8.0, headers=headers, follow_redirects=True) as http:
            for candidate_q in candidates:
                res = await http.get(
                    "https://photon.komoot.io/api/",
                    params={"q": candidate_q, "limit": 5},
                )
                if res.status_code == 200:
                    feats = (res.json() or {}).get("features") or []
                    if feats:
                        props = feats[0].get("properties") or {}
                        coords = (feats[0].get("geometry") or {}).get("coordinates") or []
                        if len(coords) >= 2:
                            label = ", ".join(
                                x for x in [props.get("name"), props.get("state"), props.get("country")] if x
                            ) or candidate_q
                            return {
                                "display_name": label,
                                "lat": float(coords[1]),
                                "lng": float(coords[0]),
                            }
    except Exception:
        pass

    raise HTTPException(status_code=404, detail="Location not found on map")



GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()


async def _google_geocode(query_text: str) -> dict[str, Any] | None:
    if not GOOGLE_MAPS_API_KEY or not query_text.strip():
        return None
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": query_text.strip(), "key": GOOGLE_MAPS_API_KEY},
            )
            data = resp.json()
            if data.get("status") == "OK" and data.get("results"):
                first = data["results"][0]
                loc = first["geometry"]["location"]
                return {
                    "lat": float(loc["lat"]),
                    "lng": float(loc["lng"]),
                    "display_name": first.get("formatted_address", query_text.strip()),
                }
    except Exception:
        return None
    return None


async def _google_places_search(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
) -> list[dict[str, Any]]:
    if not GOOGLE_MAPS_API_KEY:
        return []
    unlimited_mode = limit is None or int(limit) <= 0
    target_limit = 10000 if unlimited_mode else max(1, int(limit))
    base_query = f"{query} in {location}".strip() if location else query.strip()
    radius_m = max(100.0, min(float(radius_km or 10.0) * 1000.0, 50000.0))

    # Build search centers: primary point first, then grid cells if target_limit > 20
    centers = [{"lat": float(lat), "lng": float(lng), "radius": radius_m}]
    r_km = float(radius_km or 10.0)
    if target_limit > 20 or r_km > 12.0:
        g_size = 4 if r_km > 12.0 else 3
        grid_cells = build_map_grid(float(lat), float(lng), min(r_km, 35.0), grid_size=g_size)
        sub_radius = max(600.0, min((radius_m / g_size) * 1.15, 25000.0))
        for cell in grid_cells:
            centers.append({"lat": float(cell["lat"]), "lng": float(cell["lng"]), "radius": sub_radius})

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
        "X-Goog-FieldMask": (
            "places.displayName,places.formattedAddress,places.location,"
            "places.nationalPhoneNumber,places.internationalPhoneNumber,"
            "places.websiteUri,places.primaryTypeDisplayName,nextPageToken"
        ),
    }
    normalized: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            for c in centers:
                if len(normalized) >= target_limit:
                    break
                page_token: str | None = None
                for _ in range(3):
                    if len(normalized) >= target_limit:
                        break
                    payload: dict[str, Any] = {
                        "textQuery": base_query,
                        "maxResultCount": min(20, target_limit - len(normalized)),
                        "locationBias": {
                            "circle": {
                                "center": {"latitude": c["lat"], "longitude": c["lng"]},
                                "radius": c["radius"],
                            }
                        },
                    }
                    if page_token:
                        payload["pageToken"] = page_token
                    resp = await client.post(
                        "https://places.googleapis.com/v1/places:searchText",
                        headers=headers,
                        json=payload,
                    )
                    if resp.status_code != 200:
                        break
                    data = resp.json()
                    for item in (data.get("places") or []):
                        loc = item.get("location") or {}
                        if "latitude" not in loc or "longitude" not in loc:
                            continue
                        display_name = ((item.get("displayName") or {}).get("text") or "").strip()
                        if not display_name:
                            continue
                        addr = (item.get("formattedAddress") or "").strip()
                        dedup_key = (display_name.lower(), addr.lower())
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)
                        category = ((item.get("primaryTypeDisplayName") or {}).get("text") or query).strip()
                        phone = item.get("nationalPhoneNumber") or item.get("internationalPhoneNumber") or ""
                        normalized.append(
                            {
                                "business_name": display_name,
                                "name": display_name,
                                "category": category,
                                "address": addr,
                                "phone": phone,
                                "website": item.get("websiteUri") or "",
                                "lat": float(loc["latitude"]),
                                "lng": float(loc["longitude"]),
                            }
                        )
                        if len(normalized) >= target_limit:
                            break
                    page_token = data.get("nextPageToken")
                    if not page_token:
                        break
    except Exception:
        return normalized
    return normalized[:target_limit]

async def fetch_maps_places(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
) -> list[dict[str, Any]]:
    _gp = await _google_places_search(query, location, lat, lng, radius_km, limit)
    if _gp:
        return _gp

    grid_cells = build_map_grid(lat, lng, min(radius_km, 20.0), grid_size=2)
    cell_radius_m = int(min(max(radius_km * 1000 * 0.65, 3000.0), 30000.0))
    filter_template = build_overpass_filter(query)
    clean_category = format_clean_category(query)

    union_clauses = "\n      ".join(
        filter_template.format(radius=cell_radius_m, lat=cell["lat"], lng=cell["lng"])
        for cell in grid_cells
    )
    overpass_ql = f"""
    [out:json][timeout:6];
    (
      {union_clauses}
    );
    out center 120;
    """

    elements = await _run_overpass_query(overpass_ql)

    expected_countries = expected_country_keywords(location)
    loc_parts = [p.strip() for p in (location or "").split(",") if p.strip()]
    if any(k in (location or "").lower() for k in ("saudi", "arabia", "ksa", "dammam", "damam", "riyadh", "khobar", "jeddah")):
        default_country = "Saudi Arabia"
    elif any(k in (location or "").lower() for k in ("india", "kochi", "cochin", "kerala", "bengaluru", "bangalore", "mumbai", "chennai", "delhi")):
        default_country = "India"
    else:
        default_country = loc_parts[-1] if loc_parts else ""

    strict_results: list[dict[str, Any]] = []
    seen: set[tuple[str, float, float]] = set()

    for el in elements:
        tags = el.get("tags", {}) or {}
        name = (
            tags.get("name:en")
            or tags.get("official_name")
            or tags.get("brand")
            or tags.get("name")
            or ""
        ).strip()
        if name.lower() in ("mall", "shopping mall", "shopping centre", "shopping center"):
            raw_site = (tags.get("website") or tags.get("contact:website") or tags.get("url") or "").strip()
            host = (urlparse(raw_site if raw_site.startswith("http") else f"https://{raw_site}").netloc or "").lower().removeprefix("www.")
            root_host = host.split(".")[0] if host else ""
            if root_host and root_host not in ("mall", "shopping", "www"):
                readable = re.sub(r"[-_]+", " ", root_host).title()
                if "mall" not in readable.lower() and "mall" in name.lower():
                    readable = f"{readable} Mall"
                name = readable
        if not name:
            continue

        center = el.get("center") or {}
        el_lat = el.get("lat") if el.get("lat") is not None else center.get("lat")
        el_lng = el.get("lon") if el.get("lon") is not None else center.get("lon")
        if el_lat is None or el_lng is None:
            continue

        el_lat = float(el_lat)
        el_lng = float(el_lng)

        if haversine_km(lat, lng, el_lat, el_lng) > radius_km:
            continue

        dedup_key = (name.lower(), round(el_lat, 4), round(el_lng, 4))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        street = " ".join(filter(None, [tags.get("addr:housenumber"), tags.get("addr:street")]))
        city = tags.get("addr:city") or tags.get("addr:suburb") or ""
        country = tags.get("addr:country") or default_country
        address = ", ".join(filter(None, [street, city, country])) or location

        if expected_countries:
            combined_loc = f"{address} {country}".lower()
            has_country_tag = bool(tags.get("addr:country") or tags.get("addr:city"))
            if has_country_tag and not any(kw in combined_loc for kw in expected_countries):
                continue

        raw_phone = (tags.get("phone") or tags.get("contact:phone") or tags.get("mobile") or "").strip()
        clean_phones = extract_clean_phones(raw_phone, location)
        phone = clean_phones[0] if clean_phones else ""

        website = (tags.get("website") or tags.get("contact:website") or tags.get("url") or "").strip()
        if website and not website.startswith(("http://", "https://")):
            website = f"https://{website}"
        email = (tags.get("email") or tags.get("contact:email") or "").strip()
        sub_niche = (
            tags.get("cuisine")
            or tags.get("office")
            or tags.get("amenity")
            or tags.get("shop")
            or clean_category
        )

        if not matches_query_relevance(query, name, sub_niche, str(el.get("type", ""))):
            continue

        strict_results.append(
            {
                "place_id": f"osm_{el.get('type', 'n')}_{el.get('id', len(strict_results) + 1)}",
                "name": name,
                "business_name": name,
                "category": clean_category,
                "sub_niche": sub_niche,
                "email": email,
                "phone": phone,
                "website": website,
                "address": address,
                "country": country,
                "lat": round(el_lat, 6),
                "lng": round(el_lng, 6),
                "latitude": round(el_lat, 6),
                "longitude": round(el_lng, 6),
                "maps_url": f"https://www.google.com/maps/search/?api=1&query={el_lat},{el_lng}",
                "rating": 0.0,
                "location_searched": location,
                "grid_cells_count": len(grid_cells),
            }
        )
        if len(strict_results) >= limit:
            break

    results = strict_results

    if not results:
        results = await _photon_fallback_places(
            query=query,
            location=location,
            lat=lat,
            lng=lng,
            radius_km=radius_km,
            limit=limit,
            default_country=default_country,
            grid_cells_count=len(grid_cells),
        )

    if not results:
        results = await _nominatim_fallback_places(
            query=query,
            location=location,
            lat=lat,
            lng=lng,
            radius_km=radius_km,
            limit=limit,
            default_country=default_country,
            grid_cells_count=len(grid_cells),
        )

    return results


async def _probe_domain_candidates(business_name: str, location: str, http: httpx.AsyncClient) -> str:
    tokens = _business_name_tokens(business_name)
    slug = "".join(tokens[:2]) if tokens else ""
    if len(slug) < 3:
        return ""
    loc_lower = (location or "").lower()
    tlds = [".com", ".in"] if any(k in loc_lower for k in ("india", "kochi", "kerala")) else [".com", ".com.sa", ".sa"]
    for tld in tlds:
        url = f"https://www.{slug}{tld}"
        try:
            res = await http.get(url)
            final_url = str(res.url)
            if res.status_code < 400 and res.text and _url_matches_business(final_url, business_name):
                parsed = urlparse(final_url)
                return f"{parsed.scheme}://{parsed.netloc}"
        except Exception:
            continue
    return ""


async def find_official_website(business_name: str, location: str) -> str:
    city = (location or "").split(",")[0].strip()
    search_q = f"{business_name} {city} official website".strip()
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    try:
        async with httpx.AsyncClient(timeout=4.5, headers=headers, follow_redirects=True) as http:
            res = await http.post("https://html.duckduckgo.com/html/", data={"q": search_q})
            if res.status_code == 200 and res.text:
                soup = BeautifulSoup(res.text, "html.parser")
                for a in soup.select("a.result__a"):
                    href = (a.get("href") or "").strip()
                    if "uddg=" in href:
                        qs = parse_qs(urlparse(href).query)
                        href = unquote(qs.get("uddg", [""])[0])
                    if not href.startswith(("http://", "https://")):
                        continue
                    if not _url_matches_business(href, business_name):
                        continue
                    parts = href.split("/")
                    return f"{parts[0]}//{parts[2]}"
            return await _probe_domain_candidates(business_name, location, http)
    except Exception:
        return ""


async def crawl_website_contacts(website_url: str) -> tuple[str, list[str], list[str]]:
    if not website_url:
        return "", [], []
    emails: set[str] = set()
    phones: list[str] = []
    snippets: list[str] = []
    base = website_url.rstrip("/")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    async with httpx.AsyncClient(timeout=4.5, headers=headers, follow_redirects=True) as http:
        for path in ["", "/contact", "/about"]:
            try:
                res = await http.get(f"{base}{path}")
                if res.status_code != 200 or not res.text:
                    continue
                soup = BeautifulSoup(res.text, "html.parser")
                for a in soup.select("a[href^='mailto:']"):
                    mail = a.get("href", "").replace("mailto:", "").split("?")[0].strip().lower()
                    if mail and "@" in mail:
                        emails.add(mail)
                for a in soup.select("a[href^='tel:']"):
                    tel = re.sub(r"[^\d+]", "", a.get("href", "").replace("tel:", ""))
                    if len(tel) >= 7 and tel not in phones:
                        phones.append(tel)
                text = soup.get_text(" ", strip=True)
                for m in EMAIL_REGEX.findall(text):
                    emails.add(m.lower())
                for p in extract_clean_phones(text):
                    if p not in phones:
                        phones.append(p)
                snippets.append(text[:1200])
            except httpx.HTTPError:
                continue

    return "\n".join(snippets)[:3500], sorted(emails), phones[:5]


async def enrich_lead(
    place: dict[str, Any],
    text: str,
    emails: list[str],
    phones: list[str],
    query: str,
) -> EnrichedContact:
    fallback_score = 80 if (emails and phones) else (70 if (emails or phones) else (45 if place.get("website") else 25))
    sub_niche_default = place.get("sub_niche") or format_clean_category(query)
    if not client or not text:
        return EnrichedContact(
            emails=emails,
            phones=phones or ([place["phone"]] if place.get("phone") else []),
            website=place.get("website") or "",
            sub_niche=sub_niche_default,
            lead_score=fallback_score,
        )
    prompt = f"""
Query: {query}
Business: {place.get("business_name")}
Website: {place.get("website")}
Found emails: {emails}
Found phones: {phones}
Website text: {text}
Extract valid contact emails, phone numbers, official website if mentioned, sub_niche, and lead_score (0-100). Never treat calendar dates as phone numbers.
"""
    try:
        resp = await client.aio.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=EnrichedContact,
                temperature=0.1,
            ),
        )
        if resp.parsed:
            parsed: EnrichedContact = resp.parsed
            cleaned_ai_phones = extract_clean_phones(" ".join(parsed.phones or []))
            valid_ai_website = (
                parsed.website
                if parsed.website and _url_matches_business(parsed.website, str(place.get("business_name") or ""))
                else ""
            )
            return EnrichedContact(
                emails=parsed.emails or emails,
                phones=cleaned_ai_phones or phones or ([place["phone"]] if place.get("phone") else []),
                website=valid_ai_website or place.get("website") or "",
                sub_niche=parsed.sub_niche or sub_niche_default,
                lead_score=parsed.lead_score,
            )
    except Exception:
        pass

    return EnrichedContact(
        emails=emails,
        phones=phones or ([place["phone"]] if place.get("phone") else []),
        website=place.get("website") or "",
        sub_niche=sub_niche_default,
        lead_score=fallback_score,
    )


async def _process_single_lead(
    place: dict[str, Any],
    query: str,
    location: str,
    scrape_emails: bool,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    async with sem:
        website = place.get("website") or ""
        emails = [place["email"]] if place.get("email") else []
        phones = extract_clean_phones(place.get("phone") or "")
        snippet = ""

        if scrape_emails:
            if not website:
                website = await find_official_website(place["business_name"], location)
            if website:
                snippet, found_emails, found_phones = await crawl_website_contacts(website)
                for m in found_emails:
                    if m not in emails:
                        emails.append(m)
                for p in found_phones:
                    if p not in phones:
                        phones.append(p)

        enriched = await enrich_lead(place, snippet, emails, phones, query)
        final_website = enriched.website or website
        final_emails = enriched.emails or emails
        final_phones = extract_clean_phones(" ".join(enriched.phones or [])) or phones

        return {
            **place,
            "website": final_website,
            "email": final_emails[0] if final_emails else "",
            "emails": final_emails,
            "phone": final_phones[0] if final_phones else "",
            "phones": final_phones,
            "sub_niche": enriched.sub_niche or place.get("sub_niche") or format_clean_category(query),
            "lead_score": enriched.lead_score,
        }


@app.get("/api/geocode")
async def geocode_endpoint(q: str, _user: str = Depends(verify_auth)) -> dict[str, Any]:
    return await _geocode_query(q)

@app.get("/api/maps-config")
async def get_maps_config() -> dict[str, str]:
    return {"googleMapsApiKey": os.getenv("GOOGLE_MAPS_API_KEY") or ""}


@app.post("/api/search-stream")
async def search_leads_stream(
    request: Request,
    req: SearchRequest,
    _user: str = Depends(verify_auth),
):
    async def event_generator():
        emitted = 0
        tasks = []
        try:
            lat = req.lat
            lng = req.lng
            if lat is None or lng is None:
                geo = await _geocode_query(req.location)
                if not geo or geo.get("lat") is None or geo.get("lng") is None:
                    yield json.dumps({"type": "error", "detail": f"Could not geocode location: {req.location}"}) + "\n"
                    return
                lat = geo["lat"]
                lng = geo["lng"]

            yield json.dumps({"type": "meta", "center": {"lat": lat, "lng": lng}}) + "\n"
            places = await fetch_maps_places(
                query=req.query,
                location=req.location,
                lat=lat,
                lng=lng,
                radius_km=req.radius_km,
                limit=req.limit,
            )
            sem = asyncio.Semaphore(6)
            tasks = [
                asyncio.create_task(_process_single_lead(place, req.query, req.location, req.scrape_emails, sem))
                for place in places
            ]
            seen = set()
            for coro in asyncio.as_completed(tasks):
                if await request.is_disconnected():
                    break
                item = await coro
                if not item:
                    continue
                if req.only_with_website and not item.get("website"):
                    continue
                if req.only_with_email and not item.get("email"):
                    continue
                dedup_key = (
                    item.get("place_id")
                    or f"{(item.get('business_name') or '').strip().lower()}|{(item.get('address') or '').strip().lower()}"
                )
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                emitted += 1
                yield json.dumps({"type": "lead", "lead": item, "total": emitted}) + "\n"
                if req.limit and emitted >= req.limit:
                    break
            yield json.dumps({"type": "done", "total": emitted}) + "\n"
        except Exception as exc:
            yield json.dumps({"type": "error", "detail": str(exc) or "Stream error"}) + "\n"
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()

    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/search")
async def search_leads(
    req: SearchRequest,
    _user: str = Depends(verify_auth),
) -> dict[str, Any]:
    lat = req.lat
    lng = req.lng
    if lat is None or lng is None:
        geo = await _geocode_query(req.location)
        lat = geo["lat"]
        lng = geo["lng"]

    places = await fetch_maps_places(
        query=req.query,
        location=req.location,
        lat=lat,
        lng=lng,
        radius_km=req.radius_km,
        limit=req.limit,
    )

    sem = asyncio.Semaphore(6)
    tasks = [
        _process_single_lead(place, req.query, req.location, req.scrape_emails, sem)
        for place in places
    ]
    leads = await asyncio.gather(*tasks) if tasks else []

    if req.only_with_website:
        leads = [item for item in leads if item.get("website")]
    if req.only_with_email:
        leads = [item for item in leads if item.get("email")]

    return {
        "leads": leads[: (req.limit or None)],
        "center": {"lat": lat, "lng": lng},
        "total": len(leads[: (req.limit or None)]),
    }