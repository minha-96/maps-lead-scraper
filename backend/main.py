import csv
import io
import math
import os
import re
import uuid
from typing import Any

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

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
    sub_niche: str = Field(default="General Business")
    lead_score: int = Field(default=50, ge=0, le=100)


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


def build_map_grid(lat: float, lng: float, radius_km: float, grid_size: int = 2) -> list[dict[str, float]]:
    lat_delta = radius_km / 111.0
    cos_lat = max(math.cos(math.radians(lat)), 0.1)
    lng_delta = radius_km / (111.0 * cos_lat)

    if grid_size <= 1:
        return [{"lat": round(lat, 6), "lng": round(lng, 6)}]

    steps = [i / (grid_size - 1) * 2 - 1 for i in range(grid_size)]
    cells: list[dict[str, float]] = []
    for row in steps:
        for col in steps:
            cells.append({
                "lat": round(lat + row * lat_delta, 6),
                "lng": round(lng + col * lng_delta, 6),
            })
    return cells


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
    async with httpx.AsyncClient(timeout=10.0, headers=headers) as http:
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
    async with httpx.AsyncClient(timeout=25.0) as http_client:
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
                print(f"[Overpass] {endpoint} -> HTTP {resp.status_code}, len={len(body_text)}")
                if resp.status_code == 200 and body_text.startswith("{"):
                    elements = resp.json().get("elements", [])
                    print(f"[Overpass] Elements returned: {len(elements)}")
                    if elements:
                        return elements
                elif resp.status_code == 200:
                    print(f"[Overpass] Non-JSON 200 body preview: {body_text[:120]!r}")
            except Exception as exc:
                print(f"[Overpass] Error on {endpoint}: {exc}")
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

    queries_to_try: list[str] = []
    if query and city_part:
        queries_to_try.append(f"{query} {city_part}".strip())
    if query and query.strip() not in queries_to_try:
        queries_to_try.append(query.strip())
    if city_part and city_part not in queries_to_try:
        queries_to_try.append(city_part)

    cafe_tokens = ("cafe", "coffee", "espresso", "bakery", "tea", "bistro", "roastery", "مقهى", "كافيه", "قهوة")
    is_cafe_query = any(k in q_lower for k in ("cafe", "coffee"))
    skip_types = {"city", "state", "country", "district", "suburb", "neighbourhood", "administrative"}

    headers = {
        "User-Agent": "WorldwideMapsLeadScraper/1.0 (minha@example.com)",
        "Accept": "application/json",
    }

    features: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, headers=headers, follow_redirects=True) as http_client:
        for search_q in queries_to_try:
            try:
                resp = await http_client.get(
                    "https://photon.komoot.io/api/",
                    params={
                        "q": search_q,
                        "lat": lat,
                        "lon": lng,
                        "limit": 50,
                    },
                )
                print(f"[Photon Fallback] '{search_q}' -> HTTP {resp.status_code}")
                if resp.status_code == 200:
                    got = (resp.json() or {}).get("features") or []
                    if got:
                        features = got
                        break
            except Exception as exc:
                print(f"[Photon Fallback] Error on '{search_q}': {exc}")

    strict_matches: list[dict[str, Any]] = []
    relaxed_matches: list[dict[str, Any]] = []
    seen: set[str] = set()

    for idx, feat in enumerate(features):
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        el_lng = float(coords[0])
        el_lat = float(coords[1])

        name = (props.get("name") or "").strip()
        if not name:
            continue
        if haversine_km(lat, lng, el_lat, el_lng) > radius_km:
            continue

        key = name.lower()
        if key in seen:
            continue
        seen.add(key)

        osm_val = str(props.get("osm_value") or "").lower()
        osm_key = str(props.get("osm_key") or "").lower()
        ptype = str(props.get("type") or "").lower()
        combined_meta = f"{name.lower()} {osm_val} {osm_key} {ptype}"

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
            "category": query,
            "sub_niche": props.get("osm_value") or props.get("type") or query,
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

        if is_cafe_query:
            if any(tok in combined_meta for tok in cafe_tokens):
                strict_matches.append(row)
            elif ptype not in skip_types and osm_val not in skip_types:
                relaxed_matches.append(row)
        else:
            if not q_lower or q_lower in combined_meta:
                strict_matches.append(row)
            elif ptype not in skip_types and osm_val not in skip_types:
                relaxed_matches.append(row)

    chosen = strict_matches if strict_matches else relaxed_matches
    out = chosen[:limit]
    print(f"[Photon Fallback] Strict={len(strict_matches)}, Relaxed={len(relaxed_matches)}, Kept={len(out)}")
    return out

    strict_matches: list[dict[str, Any]] = []
    relaxed_matches: list[dict[str, Any]] = []
    seen: set[str] = set()

    for idx, feat in enumerate(features):
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        el_lng = float(coords[0])
        el_lat = float(coords[1])

        name = (props.get("name") or "").strip()
        if not name:
            continue
        if haversine_km(lat, lng, el_lat, el_lng) > radius_km:
            continue

        key = name.lower()
        if key in seen:
            continue
        seen.add(key)

        osm_val = str(props.get("osm_value") or "").lower()
        osm_key = str(props.get("osm_key") or "").lower()
        ptype = str(props.get("type") or "").lower()
        combined_meta = f"{name.lower()} {osm_val} {osm_key} {ptype}"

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
            "category": query,
            "sub_niche": props.get("osm_value") or props.get("type") or query,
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

        if is_cafe_query:
            if any(tok in combined_meta for tok in cafe_tokens):
                strict_matches.append(row)
            elif ptype not in skip_types and osm_val not in skip_types:
                relaxed_matches.append(row)
        else:
            if not q_lower or q_lower in combined_meta:
                strict_matches.append(row)
            elif ptype not in skip_types and osm_val not in skip_types:
                relaxed_matches.append(row)

    chosen = strict_matches if strict_matches else relaxed_matches
    out = chosen[:limit]
    print(f"[Photon Fallback] Strict={len(strict_matches)}, Relaxed={len(relaxed_matches)}, Kept={len(out)}")
    return out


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
    queries_to_try = [f"{query} in {city_part}".strip() if city_part else query]
    if location and f"{query} in {location}".strip() not in queries_to_try:
        queries_to_try.append(f"{query} in {location}".strip())

    headers = {
        "User-Agent": "WorldwideMapsLeadScraper/1.0 (minha@example.com)",
        "Referer": "https://maps-lead-scraper.minharafeek96.workers.dev/",
        "Accept": "application/json",
    }

    items: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=12.0, headers=headers, follow_redirects=True) as http_client:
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
                print(f"[Nominatim Fallback] '{search_q}' -> HTTP {resp.status_code}")
                if resp.status_code == 200:
                    items = resp.json()
                    if items:
                        break
            except Exception as exc:
                print(f"[Nominatim Fallback] Error on '{search_q}': {exc}")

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

        addr_obj = item.get("address") or {}
        country = addr_obj.get("country") or default_country
        address = item.get("display_name") or location
        out.append(
            {
                "place_id": f"nom_{item.get('place_id', idx + 1)}",
                "business_name": name,
                "category": query,
                "sub_niche": item.get("type") or query,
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

    print(f"[Nominatim Fallback] Leads kept: {len(out)}")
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

    union_clauses = "\n      ".join(
        filter_template.format(radius=cell_radius_m, lat=cell["lat"], lng=cell["lng"])
        for cell in grid_cells
    )
    overpass_ql = f"""
    [out:json][timeout:20];
    (
      {union_clauses}
    );
    out center 150;
    """

    elements = await _run_overpass_query(overpass_ql)

    if not elements:
        fallback_ql = f"""
        [out:json][timeout:20];
        (
          nwr["name"](around:{cell_radius_m},{lat},{lng});
        );
        out center 100;
        """
        print("[Overpass] Primary query empty/failed, running single-center named-POI fallback...")
        elements = await _run_overpass_query(fallback_ql)

    expected_countries = expected_country_keywords(location)
    loc_parts = [p.strip() for p in (location or "").split(",") if p.strip()]
    if any(k in (location or "").lower() for k in ("saudi", "arabia", "ksa", "dammam", "damam", "riyadh", "khobar", "jeddah")):
        default_country = "Saudi Arabia"
    elif any(k in (location or "").lower() for k in ("india", "kochi", "cochin", "kerala", "bengaluru", "bangalore", "mumbai", "chennai", "delhi")):
        default_country = "India"
    else:
        default_country = loc_parts[-1] if loc_parts else ""

    results: list[dict[str, Any]] = []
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

        street = " ".join(
            filter(None, [tags.get("addr:housenumber"), tags.get("addr:street")])
        )
        city = tags.get("addr:city") or tags.get("addr:suburb") or ""
        country = tags.get("addr:country") or default_country
        address = ", ".join(filter(None, [street, city, country])) or location

        if expected_countries:
            combined_loc = f"{address} {country}".lower()
            has_country_tag = bool(tags.get("addr:country") or tags.get("addr:city"))
            if has_country_tag and not any(kw in combined_loc for kw in expected_countries):
                continue

        phone = (
            tags.get("phone")
            or tags.get("contact:phone")
            or tags.get("mobile")
            or ""
        ).strip()
        website = (
            tags.get("website")
            or tags.get("contact:website")
            or tags.get("url")
            or ""
        ).strip()
        email = (tags.get("email") or tags.get("contact:email") or "").strip()
        sub_niche = (
            tags.get("cuisine")
            or tags.get("office")
            or tags.get("amenity")
            or tags.get("shop")
            or query
        )

        results.append(
            {
                "place_id": f"osm_{el.get('type', 'n')}_{el.get('id', len(results) + 1)}",
                "business_name": name,
                "category": query,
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
        )

        if len(results) >= limit:
            break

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

    print(f"[Overpass] Final filtered leads: {len(results)}")
    return results


async def crawl_website_emails(website_url: str) -> tuple[str, list[str]]:
    if not website_url:
        return "", []
    found: set[str] = set()
    snippets: list[str] = []
    base = website_url.rstrip("/")
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as http:
        for path in ["", "/contact", "/contact-us", "/about"]:
            try:
                res = await http.get(f"{base}{path}")
                if res.status_code != 200:
                    continue
                soup = BeautifulSoup(res.text, "html.parser")
                for a in soup.select("a[href^='mailto:']"):
                    mail = a.get("href", "").replace("mailto:", "").split("?")[0].strip().lower()
                    if mail:
                        found.add(mail)
                text = soup.get_text(" ", strip=True)
                for m in EMAIL_REGEX.findall(text):
                    found.add(m.lower())
                snippets.append(text[:2000])
            except httpx.HTTPError:
                continue
    return "\n".join(snippets)[:6000], sorted(found)


async def enrich_lead(place: dict[str, Any], text: str, emails: list[str], query: str) -> EnrichedContact:
    fallback_score = 75 if emails else (50 if place.get("phone") else 25)
    if not client or not text:
        return EnrichedContact(
            emails=emails,
            phones=[place["phone"]] if place.get("phone") else [],
            sub_niche=place.get("sub_niche") or query,
            lead_score=fallback_score,
        )
    prompt = f"""
Query: {query}
Business: {place.get("business_name")}
Found emails: {emails}
Website text: {text}
Return JSON with emails, phones, sub_niche, and lead_score (0-100).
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
        return parsed
    except Exception:
        return EnrichedContact(
            emails=emails,
            phones=[place["phone"]] if place.get("phone") else [],
            sub_niche=place.get("sub_niche") or query,
            lead_score=fallback_score,
        )


@app.post("/api/scrape")
async def scrape_leads(req: ScrapeRequest) -> dict[str, Any]:
    places = await fetch_maps_places(
        req.query, req.location, req.lat, req.lng, req.radius_km, req.limit
    )
    results: list[dict[str, Any]] = []

    for place in places:
        text, emails = await crawl_website_emails(place.get("website", ""))
        enriched = await enrich_lead(place, text, emails, req.query)
        lead = {
            **place,
            "email": place.get("email") or (enriched.emails[0] if enriched.emails else ""),
            "phone": place.get("phone") or (enriched.phones[0] if enriched.phones else ""),
            "sub_niche": enriched.sub_niche or place.get("sub_niche") or req.query,
            "lead_score": enriched.lead_score,
        }
        if req.has_email_only and not lead["email"]:
            continue
        if req.has_phone_only and not lead["phone"]:
            continue
        if req.min_rating > 0 and float(lead.get("rating") or 0) < req.min_rating:
            continue

        results.append({k: lead.get(k, "") for k in req.selected_fields if k in lead})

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
async def export_csv(job_id: str) -> StreamingResponse:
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