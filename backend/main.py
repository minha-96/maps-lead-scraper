import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from google import genai
from google.genai import types
import httpx
from pydantic import BaseModel, Field

load_dotenv()

QUERY_SYNONYMS = {
    "mall": ["mall", "shopping mall", "shopping centre", "shopping center", "plaza", "galleria"],
    "malls": ["mall", "shopping mall", "shopping centre", "shopping center", "plaza", "galleria"],
}

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

APP_USERNAME = os.getenv("APP_USERNAME", "admin")
APP_PASSWORD = os.getenv("APP_PASSWORD", "change-me")
AUTH_SECRET = os.getenv("AUTH_SECRET", "dev-secret-change-in-prod")
AUTH_REQUIRED = os.getenv("REQUIRE_AUTH", "false").lower() in ("1", "true", "yes")

# Set GOOGLE_MAPS_API_KEY in your environment/Render secrets (do not hardcode keys in source)
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()


def resolve_maps_api_key(x_maps_api_key: str | None = None) -> str:
    custom = (x_maps_api_key or "").strip()
    return custom or GOOGLE_MAPS_API_KEY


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
    "magicbricks.com", "99acres.com", "indiarailinfo.com", "nic.in", "gov.in",
    "saudidirectory.net", "arabdirectories.com", "yellowpages.com.sa",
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


async def _google_geocode(query_text: str, api_key: str | None = None) -> dict[str, Any] | None:
    active_key = resolve_maps_api_key(api_key)
    if not active_key or not query_text.strip():
        return None
    try:
        async with httpx.AsyncClient(timeout=8.0) as http:
            resp = await http.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": query_text.strip(), "key": active_key},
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


async def _geocode_query(q: str, api_key: str | None = None) -> dict[str, Any]:
    cleaned_q = _normalize_location_query(q)
    if not cleaned_q:
        raise HTTPException(status_code=400, detail="Location query is required")

    g_res = await _google_geocode(cleaned_q, api_key=api_key)
    if g_res:
        return g_res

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


async def _google_places_search(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    active_key = resolve_maps_api_key(api_key)
    if not active_key:
        return []
    unlimited_mode = limit is None or int(limit) <= 0
    target_limit = 10000 if unlimited_mode else max(1, int(limit))
    base_query = f"{query} in {location}".strip() if location else query.strip()
    radius_m = max(100.0, min(float(radius_km or 10.0) * 1000.0, 50000.0))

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
        "X-Goog-Api-Key": active_key,
        "X-Goog-FieldMask": (
            "places.displayName,places.formattedAddress,places.location,"
            "places.nationalPhoneNumber,places.internationalPhoneNumber,"
            "places.websiteUri,places.primaryTypeDisplayName,nextPageToken"
        ),
    }
    normalized: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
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
                    resp = await http.post(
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


# --- KEEP YOUR EXISTING _run_overpass_query, _photon_fallback_places,
#     _nominatim_fallback_places, AND _process_single_lead FUNCTIONS HERE ---


async def fetch_maps_places(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    _gp = await _google_places_search(query, location, lat, lng, radius_km, limit, api_key=api_key)
    if _gp:
        return _gp
    # ... keep the rest of your existing fetch_maps_places body here ...
    return []


@app.get("/api/geocode")
async def geocode_route(
    q: str,
    x_maps_api_key: str | None = Header(default=None),
    _user: str = Depends(verify_auth),
) -> dict[str, Any]:
    maps_key = resolve_maps_api_key(x_maps_api_key)
    return await _geocode_query(q, api_key=maps_key)


@app.post("/api/search-stream")
async def search_stream_route(
    req: SearchRequest,
    x_maps_api_key: str | None = Header(default=None),
    _user: str = Depends(verify_auth),
) -> StreamingResponse:
    maps_key = resolve_maps_api_key(x_maps_api_key)
    lat = req.lat
    lng = req.lng
    if lat is None or lng is None:
        geo = await _geocode_query(req.location, api_key=maps_key)
        lat = geo["lat"]
        lng = geo["lng"]

    async def event_generator():
        yield json.dumps({"type": "meta", "center": {"lat": lat, "lng": lng}}) + "\n"
        try:
            places = await fetch_maps_places(
                query=req.query,
                location=req.location,
                lat=lat,
                lng=lng,
                radius_km=req.radius_km,
                limit=req.limit or 25,
                api_key=maps_key,
            )
            # --- If you have _process_single_lead in your file, wire it here ---
            count = 0
            for place in places:
                if req.only_with_website and not place.get("website"):
                    continue
                if req.only_with_email and not place.get("email"):
                    continue
                yield json.dumps({"type": "lead", "lead": place}) + "\n"
                count += 1
                if req.limit and count >= req.limit:
                    break
        except Exception as exc:
            yield json.dumps({"type": "error", "detail": str(exc)}) + "\n"

    return StreamingResponse(event_generator(), media_type="application/x-ndjson")