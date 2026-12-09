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

GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY")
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


class ScrapeRequest(BaseModel):
    query: str = Field(default="IT companies")
    location: str = Field(default="Kochi, India")
    lat: float = Field(default=9.9312)
    lng: float = Field(default=76.2673)
    radius_km: float = Field(default=10.0, ge=1.0, le=200.0)
    limit: int = Field(default=10, ge=1, le=50)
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


def build_map_grid(lat: float, lng: float, radius_km: float, grid_size: int = 3) -> list[dict[str, float]]:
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


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r_earth = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2
    )
    return 2 * r_earth * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def extract_country(address: str, location: str) -> str:
    if address and "," in address:
        return address.split(",")[-1].strip()
    if "," in location:
        return location.split(",")[-1].strip()
    return location


def expected_country_keywords(location: str) -> list[str]:
    loc_l = location.lower()
    if re.search(r"\b(saudi|arabia|ksa)\b", loc_l):
        return ["saudi arabia", "saudi", "ksa"]
    if re.search(r"\b(india)\b", loc_l):
        return ["india"]
    if re.search(r"\b(uae|emirates)\b", loc_l):
        return ["united arab emirates", "uae"]
    return []


@app.get("/api/geocode")
async def geocode_location(q: str) -> dict[str, Any]:
    query_clean = q.replace(",", ", ").strip()
    lower_q = q.lower()
    parts = [p.strip() for p in q.split(",") if p.strip()]
    raw_city = (
        re.sub(r"\bindia\b", "", parts[0] if parts else q, flags=re.IGNORECASE).strip()
        or (parts[0] if parts else q)
    )
    city_lower = raw_city.lower()

    wants_india = bool(re.search(r"\bindia\b", lower_q)) or any(p.lower() == "in" for p in parts)
    wants_saudi = bool(re.search(r"\b(saudi|arabia|ksa)\b", lower_q))

    region_tokens = [
        tok for tok in re.split(r"[\s,]+", lower_q)
        if len(tok) > 1 and tok not in {"india", "in", "saudi", "arabia", "ksa"}
    ]
    country_words = {
        "india", "in", "saudi", "arabia", "ksa",
        "uae", "emirates", "qatar", "oman", "bahrain", "kuwait", "uk", "usa"
    }
    non_country_tokens = [tok for tok in region_tokens if tok not in country_words]

    city_candidates: list[str] = []
    for cand in [
        q.strip(),
        query_clean,
        raw_city,
        " ".join(non_country_tokens),
        " ".join(reversed(non_country_tokens)),
    ]:
        cleaned = cand.strip()
        if cleaned and cleaned.lower() not in {c.lower() for c in city_candidates}:
            city_candidates.append(cleaned)

    def is_india_item(item: dict[str, Any]) -> bool:
        cc = str(item.get("country_code") or "").upper()
        country = str(item.get("country") or "").lower()
        display = str(item.get("display_name") or "").lower()
        name = str(item.get("name") or "").lower()
        admin1 = str(item.get("admin1") or "").lower()
        lat_v = item.get("lat") if item.get("lat") is not None else item.get("latitude")
        lng_v = (
            item.get("lon")
            if item.get("lon") is not None
            else (item.get("lng") if item.get("lng") is not None else item.get("longitude"))
        )
        in_bbox = False
        try:
            if lat_v is not None and lng_v is not None:
                f_lat, f_lng = float(lat_v), float(lng_v)
                in_bbox = 6.0 <= f_lat <= 38.0 and 68.0 <= f_lng <= 98.0
        except (TypeError, ValueError):
            in_bbox = False
        return (
            cc == "IN"
            or "india" in country
            or "india" in display
            or "india" in name
            or "india" in admin1
            or in_bbox
        )

    def is_saudi_item(item: dict[str, Any]) -> bool:
        cc = str(item.get("country_code") or "").upper()
        country = str(item.get("country") or "").lower()
        display = str(item.get("display_name") or "").lower()
        return cc == "SA" or "saudi arabia" in country or "saudi arabia" in display

    def matches_country_constraint(item: dict[str, Any]) -> bool:
        if wants_india:
            return is_india_item(item)
        if wants_saudi:
            return is_saudi_item(item)
        return True

    headers = {"User-Agent": "WorldwideLeadScraper/1.0 (contact@example.com)"}
    coord_match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", q)

    async with httpx.AsyncClient(timeout=8.0, headers=headers) as http:
        if coord_match:
            lat_val = float(coord_match.group(1))
            lng_val = float(coord_match.group(2))
            try:
                res = await http.get(
                    "https://nominatim.openstreetmap.org/reverse",
                    params={"lat": lat_val, "lon": lng_val, "format": "json"},
                )
                if res.status_code == 200 and isinstance(res.json(), dict):
                    data = res.json()
                    return {
                        "display_name": data.get("display_name", f"{lat_val:.4f}, {lng_val:.4f}"),
                        "lat": lat_val,
                        "lng": lng_val,
                    }
            except httpx.HTTPError:
                pass
            return {"display_name": f"{lat_val:.4f}, {lng_val:.4f}", "lat": lat_val, "lng": lng_val}

        for candidate in city_candidates:
            try:
                params: dict[str, Any] = {"q": candidate, "format": "json", "limit": 8}
                if wants_india:
                    params["countrycodes"] = "in"
                elif wants_saudi:
                    params["countrycodes"] = "sa"
                res = await http.get("https://nominatim.openstreetmap.org/search", params=params)
                data = res.json() if res.status_code == 200 else []
                if isinstance(data, list) and data:
                    filtered = [d for d in data if matches_country_constraint(d)]
                    if filtered:
                        top = filtered[0]
                        return {
                            "display_name": top.get("display_name", q),
                            "lat": float(top["lat"]),
                            "lng": float(top["lon"]),
                            "country_code": "IN" if wants_india else ("SA" if wants_saudi else top.get("country_code", "")),
                        }
            except httpx.HTTPError:
                continue

        cc_modes = [True, False] if (wants_india or wants_saudi) else [False]
        for candidate in city_candidates:
            for with_cc in cc_modes:
                try:
                    om_params: dict[str, Any] = {
                        "name": candidate,
                        "count": 10,
                        "language": "en",
                        "format": "json",
                    }
                    if with_cc and wants_india:
                        om_params["countryCode"] = "IN"
                    elif with_cc and wants_saudi:
                        om_params["countryCode"] = "SA"

                    om_res = await http.get("https://geocoding-api.open-meteo.com/v1/search", params=om_params)
                    om_list = om_res.json().get("results") or [] if om_res.status_code == 200 else []
                    om_list = [item for item in om_list if matches_country_constraint(item)]
                    if om_list:
                        matched = (
                            next(
                                (
                                    item for item in om_list
                                    if non_country_tokens
                                    and all(
                                        tok in f"{item.get('name', '')} {item.get('admin1', '')} {item.get('country', '')}".lower()
                                        for tok in non_country_tokens
                                    )
                                ),
                                None,
                            )
                            or next(
                                (
                                    item for item in om_list
                                    if any(
                                        len(tok) > 2 and tok in f"{item.get('admin1', '')} {item.get('country', '')}".lower()
                                        for tok in non_country_tokens
                                    )
                                ),
                                None,
                            )
                            or om_list[0]
                        )

                        parts_out = [p for p in [matched.get("name"), matched.get("admin1"), matched.get("country")] if p]
                        return {
                            "display_name": ", ".join(parts_out) or q,
                            "lat": float(matched["latitude"]),
                            "lng": float(matched["longitude"]),
                            "country_code": matched.get(
                                "country_code",
                                "IN" if wants_india else ("SA" if wants_saudi else ""),
                            ),
                        }
                except httpx.HTTPError:
                    continue

    if wants_india and city_lower in {"kochi", "cochin"}:
        return {
            "display_name": "Kochi, Kerala, India",
            "lat": 9.9312,
            "lng": 76.2673,
            "country_code": "IN",
        }

    raise HTTPException(status_code=404, detail="Location not found on map")


async def fetch_maps_places(
    query: str,
    location: str,
    lat: float,
    lng: float,
    radius_km: float,
    limit: int,
) -> list[dict[str, Any]]:
    grid_cells = build_map_grid(lat, lng, radius_km, grid_size=3)
    country_guess = location.split(",")[-1].strip() if "," in location else location
    allowed_country_keys = expected_country_keywords(location)
    max_allowed_km = max(radius_km * 1.35, radius_km + 5.0)
    raw_target = max(limit * 3, 25)

    if GOOGLE_MAPS_API_KEY:
        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
            "X-Goog-FieldMask": (
                "places.id,places.displayName,places.formattedAddress,"
                "places.location,places.rating,places.websiteUri,"
                "places.internationalPhoneNumber,places.googleMapsUri,places.primaryTypeDisplayName"
            ),
        }
        cell_radius_m = max(500.0, min(50000.0, (radius_km / 2.0) * 1000.0))
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        async with httpx.AsyncClient(timeout=12.0) as http:
            for cell in grid_cells:
                if len(collected) >= raw_target:
                    break
                body = {
                    "textQuery": f"{query} in {location}" if location else query,
                    "maxResultCount": 20,
                    "locationBias": {
                        "circle": {
                            "center": {"latitude": cell["lat"], "longitude": cell["lng"]},
                            "radius": cell_radius_m,
                        }
                    },
                }
                try:
                    res = await http.post(
                        "https://places.googleapis.com/v1/places:searchText",
                        headers=headers,
                        json=body,
                    )
                    if res.status_code != 200:
                        continue
                    places_raw = res.json().get("places", [])
                    for p in places_raw:
                        pid = p.get("id") or f"place_{len(collected) + 1}"
                        if pid in seen_ids:
                            continue
                        loc_obj = p.get("location") or {}
                        p_lat = float(loc_obj.get("latitude", cell["lat"]))
                        p_lng = float(loc_obj.get("longitude", cell["lng"]))
                        addr = p.get("formattedAddress", f"Near ({p_lat}, {p_lng}) — {location}")
                        country_val = extract_country(addr, location)

                        if haversine_km(lat, lng, p_lat, p_lng) > max_allowed_km:
                            continue
                        if allowed_country_keys:
                            hay = f"{addr} {country_val}".lower()
                            if not any(k in hay for k in allowed_country_keys):
                                continue

                        seen_ids.add(pid)
                        primary_type = (p.get("primaryTypeDisplayName") or {}).get("text") or query
                        collected.append({
                            "place_id": pid,
                            "business_name": (p.get("displayName") or {}).get("text", "Unknown Business"),
                            "category": primary_type,
                            "phone": p.get("internationalPhoneNumber", ""),
                            "website": p.get("websiteUri", ""),
                            "address": addr,
                            "country": country_val,
                            "latitude": p_lat,
                            "longitude": p_lng,
                            "maps_url": p.get(
                                "googleMapsUri",
                                f"https://www.google.com/maps/search/?api=1&query={p_lat},{p_lng}",
                            ),
                            "rating": p.get("rating", 0.0),
                            "location_searched": location,
                            "grid_cells_count": len(grid_cells),
                        })
                        if len(collected) >= raw_target:
                            break
                except httpx.HTTPError:
                    continue

        if collected:
            return collected

    cell_0 = grid_cells[0]
    cell_1 = grid_cells[-1]
    fallback_places = [
        {
            "place_id": "place_001",
            "business_name": f"{query.title()} Hub — {location}",
            "category": query,
            "phone": "",
            "website": "",
            "address": f"Near ({cell_0['lat']}, {cell_0['lng']}) — {location}",
            "country": country_guess,
            "latitude": cell_0["lat"],
            "longitude": cell_0["lng"],
            "maps_url": f"https://www.google.com/maps/search/?api=1&query={cell_0['lat']},{cell_0['lng']}",
            "rating": 4.2,
        },
        {
            "place_id": "place_002",
            "business_name": f"{query.title()} Center ({cell_1['lat']}, {cell_1['lng']})",
            "category": query,
            "phone": "",
            "website": "",
            "address": f"Near ({cell_1['lat']}, {cell_1['lng']}) — {location}",
            "country": country_guess,
            "latitude": cell_1["lat"],
            "longitude": cell_1["lng"],
            "maps_url": f"https://www.google.com/maps/search/?api=1&query={cell_1['lat']},{cell_1['lng']}",
            "rating": 4.0,
        },
    ]
    return [{**item, "location_searched": location, "grid_cells_count": len(grid_cells)} for item in fallback_places[:limit]]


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
            sub_niche=query,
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
            sub_niche=query,
            lead_score=fallback_score,
        )


@app.post("/api/scrape")
async def scrape_leads(req: ScrapeRequest) -> dict[str, Any]:
    places = await fetch_maps_places(
        req.query, req.location, req.lat, req.lng, req.radius_km, req.limit
    )
    results: list[dict[str, Any]] = []

    for place in places:
        if len(results) >= req.limit:
            break
        text, emails = await crawl_website_emails(place.get("website", ""))
        enriched = await enrich_lead(place, text, emails, req.query)
        lead = {
            **place,
            "email": enriched.emails[0] if enriched.emails else "",
            "phone": place.get("phone") or (enriched.phones[0] if enriched.phones else ""),
            "sub_niche": enriched.sub_niche,
            "lead_score": enriched.lead_score,
        }
        if req.has_email_only and not lead["email"]:
            continue
        if req.has_phone_only and not lead["phone"]:
            continue
        if float(lead.get("rating") or 0) < req.min_rating:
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