@app.get("/api/geocode")
async def geocode_location(q: str) -> dict[str, Any]:
    """Converts a location name into map latitude and longitude."""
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