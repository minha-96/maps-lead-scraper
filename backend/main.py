import asyncio
import csv
import hashlib
import hmac
import io
import math
import os
import re
import time
import uuid
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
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

app = FastAPI(title="Worldwide Maps Lead Scraper API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

JOBS: dict[str, dict[str, Any]] = {}
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_REGEX = re.compile(r"(?:\+?\d[\d\s\-().]{6,}\d)")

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
    "mall": '[shop~"mall|department_store"]',
    "malls": '[shop~"mall|department_store"]',
    "shopping mall": '[shop~"mall|department_store"]',
    "shopping malls": '[shop~"mall|department_store"]',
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
    "mall": ("mall", "مول", "shopping", "plaza", "centre", "center", "department_store"),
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
}

NOISE_TYPES = {
    "city", "state", "country", "district", "suburb", "neighbourhood",
    "administrative", "station", "railway", "bus_stop", "tram_stop", "fuel",
}

SKIP_DOMAINS = (
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
    "youtube.com", "justdial.com", "indiamart.com", "zaubacorp.com", "tofler.in",
    "glassdoor.com", "ambitionbox.com", "yelp.com", "tripadvisor.com", "mapquest.com",
    "wikipedia.org", "openstreetmap.org", "google.com", "duckduckgo.com",
)


class LoginRequest(BaseModel):
    username: str
    password: str


class ScrapeRequest(BaseModel):
    query: str = Field(default="IT companies")
    location: str = Field(default="Kochi, India")
    lat: float = Field(default=9.9312)
    lng: float = Field(default=76.2673)
    radius_km: float = Field(default=10.0, ge=1.0, le=200.0)
    limit: int = Field(default=30, ge=1, le=100)
    selected_fields: list[str] = Field(
        default=[
            "business_name",
            "category",
            "sub_niche",
            "email",
            "phone",
            "website",
            "address",
            "country",
            "latitude",
            "longitude",
            "maps_url",
            "rating",
            "lead_score",
        ]
    )
    has_email_only: bool = False
    has_phone_only: bool = False
    min_rating: float = 0.0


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
    return {"token": _sign_token(req.username), "user": req.username, "auth_required": str(AUTH_REQUIRED).lower()}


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
    name_low = (name or "").strip().lower()
    if re.search(r"\bjunction\b", name_low):
        return True
    if not niche:
        return False
    if any(k in q for k in ("it ", "software", "infotech", "tech")) or q == "it":
        return niche in EXCLUDED_NICHES_BY_QUERY["it"]
    if any(k in q for k in ("cafe", "coffee", "tea")):
        return niche in EXCLUDED_NICHES_BY_QUERY["cafe"]
    return False


def matches_query_relevance(query: str, name: str, sub_niche: str, osm_type: str = "") -> bool:
    osm_t = (osm_type or "").lower()
    if osm_t in NOISE_TYPES:
        return False
    if is_excluded_niche(query, sub_niche, name):
        return False

    q_clean = (query or "").strip().lower()
    if not q_clean:
        return True

    tokens = get_category_tokens(q_clean)
    haystack = f"{name or ''} {sub_niche or ''} {osm_type or ''}".lower()

    if tokens:
        return any(tok in haystack for tok in tokens)
    return q_clean in haystack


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


@app.get("/api/geocode")
async def geocode_location(q: str) -> dict[str, Any]:
    cleaned_q = re.sub(r"\bdamam\b", "Dammam", q or "", flags=re.IGNORECASE)
    headers = {"User-Agent": "WorldwideLeadScraper/1.0"}
    async with httpx.AsyncClient(timeout=8.0, headers=headers) as http:
        res = await http.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": cleaned_q, "format": "json", "limit": 1},
        )
        data = res.json() if res.status_code == 200 else []
    if not data:
        raise HTTPException(status_code=404, detail="Location not found on map")
    top = data[0]
    return {
        "display_name": top.get("display_name", cleaned_q),
        "lat": float(top["lat"]),
        "lng": float(top["lon"]),
    }


async def _run_overpass_query(overpass_ql: str) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=12.0) as http_client:
        for endpoint in OVERPASS_ENDPOINTS:
            try:
                resp = await http_client.post(
                    endpoint,
                    data={"data": overpass_ql},
                    headers={
                        "User-Agent": "WorldwideMapsLeadScraper/1.0 (contact@example.com)",
                        "Accept": "application/json",
                    },
                )
                body_text = (resp.text or "").strip()
                if resp.status_code == 200 and body_text.startswith("{"):
                    elements = resp.json().get("elements", [])
                    if elements:
                        return elements
            except Exception:
                continue
    return []


async def _photon_fallback_places(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
    default_country: str,
    grid_cells_count: int,
) -> list[dict[str, Any]]:
    q_lower = (query or "").strip().lower()
    city_part = (location or "").split(",")[0].strip()
    tokens = get_category_tokens(q_lower)
    clean_category = format_clean_category(query)

    search_terms: list[str] = []
    if tokens:
        search_terms.extend(list(tokens[:3]))
    if q_lower and q_lower not in search_terms:
        search_terms.append(q_lower)
    if city_part and city_part not in search_terms:
        search_terms.append(city_part)

    headers = {
        "User-Agent": "WorldwideMapsLeadScraper/1.0 (minha@example.com)",
        "Accept": "application/json",
    }

    strict_matches: list[dict[str, Any]] = []
    relaxed_matches: list[dict[str, Any]] = []
    seen: set[str] = set()

    async with httpx.AsyncClient(timeout=8.0, headers=headers, follow_redirects=True) as http_client:
        for term in search_terms:
            try:
                resp = await http_client.get(
                    "https://photon.komoot.io/api/",
                    params={"q": term, "lat": lat, "lon": lng, "limit": 50},
                )
                if resp.status_code != 200:
                    continue
                features = (resp.json() or {}).get("features") or []
            except Exception:
                continue

            for idx, feat in enumerate(features):
                props = feat.get("properties") or {}
                coords = (feat.get("geometry") or {}).get("coordinates") or []
                if len(coords) < 2:
                    continue
                el_lng, el_lat = float(coords[0]), float(coords[1])

                name = (props.get("name") or "").strip()
                if not name or name.lower() == city_part.lower():
                    continue
                if haversine_km(lat, lng, el_lat, el_lng) > radius_km:
                    continue

                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)

                osm_val = str(props.get("osm_value") or "").strip()
                ptype = str(props.get("type") or "").strip()
                if ptype.lower() in NOISE_TYPES or osm_val.lower() in NOISE_TYPES:
                    continue
                sub_niche = osm_val or ptype or clean_category
                if is_excluded_niche(query, sub_niche, name):
                    continue

                addr_parts = [
                    props.get("street"),
                    props.get("city") or props.get("district") or props.get("state"),
                    props.get("country") or default_country,
                ]
                address = ", ".join(p.strip() for p in addr_parts if p and str(p).strip()) or location
                country = (props.get("country") or default_country or "").strip()

                row = {
                    "place_id": f"pho_{props.get('osm_id', idx + 1)}",
                    "business_name": name,
                    "category": clean_category,
                    "sub_niche": sub_niche,
                    "email": "",
                    "phone": "",
                    "website": "",
                    "address": address,
                    "country": country,
                    "latitude": round(el_lat, 6),
                    "longitude": round(el_lng, 6),
                    "maps_url": f"https://www.google.com/maps/search/?api=1&query={el_lat},{el_lng}",
                    "rating": 0.0,
                    "location_searched": location,
                    "grid_cells_count": grid_cells_count,
                }

                if matches_query_relevance(query, name, sub_niche, ptype):
                    strict_matches.append(row)
                elif len(relaxed_matches) < limit:
                    relaxed_matches.append(row)

            if len(strict_matches) >= limit:
                break

    chosen = strict_matches if strict_matches else relaxed_matches
    return chosen[:limit]


async def _nominatim_fallback_places(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
    default_country: str,
    grid_cells_count: int,
) -> list[dict[str, Any]]:
    city_part = (location or "").split(",")[0].strip()
    clean_category = format_clean_category(query)
    queries_to_try = [f"{query} in {city_part}".strip() if city_part else query]
    if location and f"{query} in {location}".strip() not in queries_to_try:
        queries_to_try.append(f"{query} in {location}".strip())

    headers = {
        "User-Agent": "WorldwideMapsLeadScraper/1.0 (minha@example.com)",
        "Referer": "https://maps-lead-scraper.minharafeek96.workers.dev/",
        "Accept": "application/json",
    }

    items: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=8.0, headers=headers, follow_redirects=True) as http_client:
        for search_q in queries_to_try:
            try:
                resp = await http_client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={
                        "q": search_q,
                        "format": "jsonv2",
                        "addressdetails": 1,
                        "limit": min(max(limit, 10), 40),
                    },
                )
                if resp.status_code == 200:
                    items = resp.json()
                    if items:
                        break
            except Exception:
                continue

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(items):
        name = (item.get("name") or (item.get("display_name") or "").split(",")[0]).strip()
        if not name:
            continue
        el_lat = float(item["lat"])
        el_lng = float(item["lon"])
        if haversine_km(lat, lng, el_lat, el_lng) > radius_km:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)

        sub_niche = str(item.get("type") or clean_category).strip()
        if is_excluded_niche(query, sub_niche, name):
            continue

        addr_obj = item.get("address") or {}
        country = addr_obj.get("country") or default_country
        address = item.get("display_name") or location
        out.append(
            {
                "place_id": f"nom_{item.get('place_id', idx + 1)}",
                "business_name": name,
                "category": clean_category,
                "sub_niche": sub_niche,
                "email": "",
                "phone": "",
                "website": "",
                "address": address,
                "country": country,
                "latitude": round(el_lat, 6),
                "longitude": round(el_lng, 6),
                "maps_url": f"https://www.google.com/maps/search/?api=1&query={el_lat},{el_lng}",
                "rating": 0.0,
                "location_searched": location,
                "grid_cells_count": grid_cells_count,
            }
        )
        if len(out) >= limit:
            break

    return out


async def fetch_maps_places(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
) -> list[dict[str, Any]]:
    grid_cells = build_map_grid(lat, lng, min(radius_km, 20.0), grid_size=2)
    cell_radius_m = int(min(max(radius_km * 1000 * 0.65, 3000.0), 30000.0))
    filter_template = build_overpass_filter(query)
    clean_category = format_clean_category(query)

    union_clauses = "\n      ".join(
        filter_template.format(radius=cell_radius_m, lat=cell["lat"], lng=cell["lng"])
        for cell in grid_cells
    )
    overpass_ql = f"""
    [out:json][timeout:12];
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
    relaxed_results: list[dict[str, Any]] = []
    seen: set[tuple[str, float, float]] = set()

    for el in elements:
        tags = el.get("tags", {}) or {}
        name = (tags.get("name:en") or tags.get("name") or "").strip()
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

        phone = (tags.get("phone") or tags.get("contact:phone") or tags.get("mobile") or "").strip()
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

        record = {
            "place_id": f"osm_{el.get('type', 'n')}_{el.get('id', len(strict_results) + len(relaxed_results) + 1)}",
            "business_name": name,
            "category": clean_category,
            "sub_niche": sub_niche,
            "email": email,
            "phone": phone,
            "website": website,
            "address": address,
            "country": country,
            "latitude": round(el_lat, 6),
            "longitude": round(el_lng, 6),
            "maps_url": f"https://www.google.com/maps/search/?api=1&query={el_lat},{el_lng}",
            "rating": 0.0,
            "location_searched": location,
            "grid_cells_count": len(grid_cells),
        }

        if matches_query_relevance(query, name, sub_niche, str(el.get("type", ""))):
            strict_results.append(record)
            if len(strict_results) >= limit:
                break
        elif (
            str(el.get("type", "")).lower() not in NOISE_TYPES
            and not is_excluded_niche(query, sub_niche, name)
            and len(relaxed_results) < limit
        ):
            relaxed_results.append(record)

    results = strict_results if strict_results else relaxed_results[:limit]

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
    cleaned = re.sub(
        r"\b(pvt|private|ltd|limited|llc|inc|corp|technologies|technology|solutions|systems|infotech|digital|it|company|co)\b",
        " ",
        (business_name or "").lower(),
    )
    slug = re.sub(r"[^a-z0-9]+", "", cleaned)
    if len(slug) < 3:
        return ""
    loc_lower = (location or "").lower()
    tlds = [".com", ".in"] if any(k in loc_lower for k in ("india", "kochi", "kerala")) else [".com", ".com.sa", ".sa"]
    for tld in tlds:
        url = f"https://www.{slug}{tld}"
        try:
            res = await http.get(url)
            if res.status_code < 400 and res.text:
                return f"{urlparse(str(res.url)).scheme}://{urlparse(str(res.url)).netloc}"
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
                    domain = href.split("/")[2].lower()
                    if any(bad in domain for bad in SKIP_DOMAINS):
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
                for p in PHONE_REGEX.findall(text):
                    cleaned_p = re.sub(r"\s+", " ", p).strip()
                    digits_only = re.sub(r"\D", "", cleaned_p)
                    if 7 <= len(digits_only) <= 15 and cleaned_p not in phones:
                        phones.append(cleaned_p)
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
Extract valid contact emails, phone numbers, official website if mentioned, sub_niche, and lead_score (0-100).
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
        parsed = EnrichedContact.model_validate_json(resp.text or "{}")
        parsed.emails = sorted(set(emails + [e.lower().strip() for e in parsed.emails if "@" in e]))
        merged_phones = list(phones)
        for p in parsed.phones:
            p_clean = p.strip()
            if p_clean and p_clean not in merged_phones:
                merged_phones.append(p_clean)
        parsed.phones = merged_phones
        if not parsed.website and place.get("website"):
            parsed.website = place["website"]
        return parsed
    except Exception:
        return EnrichedContact(
            emails=emails,
            phones=phones or ([place["phone"]] if place.get("phone") else []),
            website=place.get("website") or "",
            sub_niche=sub_niche_default,
            lead_score=fallback_score,
        )


async def _process_single_place(place: dict[str, Any], req: ScrapeRequest, sem: asyncio.Semaphore) -> dict[str, Any] | None:
    async with sem:
        website = (place.get("website") or "").strip()
        if not website:
            website = await find_official_website(place.get("business_name", ""), req.location)

        if website:
            text, emails, phones = await crawl_website_contacts(website)
            enriched = await enrich_lead({**place, "website": website}, text, emails, phones, req.query)
        else:
            fallback_score = 75 if place.get("email") else (50 if place.get("phone") else 25)
            enriched = EnrichedContact(
                emails=[place["email"]] if place.get("email") else [],
                phones=[place["phone"]] if place.get("phone") else [],
                website="",
                sub_niche=place.get("sub_niche") or format_clean_category(req.query),
                lead_score=fallback_score,
            )

        lead = {
            **place,
            "email": place.get("email") or (enriched.emails[0] if enriched.emails else ""),
            "phone": place.get("phone") or (enriched.phones[0] if enriched.phones else ""),
            "website": website or enriched.website or "",
            "sub_niche": enriched.sub_niche or place.get("sub_niche") or format_clean_category(req.query),
            "lead_score": enriched.lead_score,
        }
        if req.has_email_only and not lead["email"]:
            return None
        if req.has_phone_only and not lead["phone"]:
            return None
        if req.min_rating > 0 and float(lead.get("rating") or 0) < req.min_rating:
            return None
        return {k: lead.get(k, "") for k in req.selected_fields if k in lead}


@app.post("/api/scrape")
async def scrape_leads(req: ScrapeRequest, _: str = Depends(verify_auth)) -> dict[str, Any]:
    places = await fetch_maps_places(
        req.query, req.location, req.lat, req.lng, req.radius_km, req.limit
    )
    sem = asyncio.Semaphore(6)
    processed = await asyncio.gather(*[_process_single_place(p, req, sem) for p in places])
    results = [r for r in processed if r is not None]

    job_id = str(uuid.uuid4())
    JOBS[job_id] = {
        "job_id": job_id,
        "center": {"lat": req.lat, "lng": req.lng, "radius_km": req.radius_km},
        "columns": req.selected_fields,
        "count": len(results),
        "leads": results,
    }
    return JOBS[job_id]


@app.get("/api/export/{job_id}")
async def export_csv(job_id: str, _: str = Depends(verify_auth)) -> StreamingResponse:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=job["columns"], extrasaction="ignore")
    writer.writeheader()
    writer.writerows(job["leads"])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="leads_{job_id[:8]}.csv"'},
    )