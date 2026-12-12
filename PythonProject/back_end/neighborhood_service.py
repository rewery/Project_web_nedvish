"""Интеграция FAIR с отдельным сервисом геоаналитики Property Geo MVP."""
from __future__ import annotations

import copy
import difflib
import re
import os
import threading
import time
from urllib.parse import quote
from typing import Any

import requests


DEFAULT_GEO_SERVICE_URL = "https://property-geo-mvp.onrender.com"
NEIGHBORHOOD_CACHE_TTL_SECONDS = 86400
NEIGHBORHOOD_CACHE_MAX_ENTRIES = 512
_neighborhood_cache = {}
_neighborhood_cache_lock = threading.Lock()


def clear_neighborhood_cache():
    with _neighborhood_cache_lock:
        _neighborhood_cache.clear()



class NeighborhoodServiceError(RuntimeError):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def _fetch_2gis_review_texts(place_id: str, api_key: str) -> list[dict[str, Any]]:
    """Fetch a small, bounded sample of public review texts through API.SH."""
    try:
        response = requests.get(
            "https://api.api.sh/2gis/v1/reviews",
            params={"id": str(place_id), "limit": 5, "rated_only": "false"},
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=(3, 8),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError, TypeError):
        return []

    raw_reviews = payload.get("reviews") if isinstance(payload, dict) else None
    if not isinstance(raw_reviews, list) and isinstance(payload, dict):
        raw_reviews = (payload.get("result") or {}).get("reviews")
    if not isinstance(raw_reviews, list):
        return []

    normalized = []
    for raw in raw_reviews[:5]:
        if not isinstance(raw, dict):
            continue
        review_text = str(raw.get("text") or raw.get("review_text") or "").strip()
        if not review_text:
            continue
        rating = raw.get("rating")
        try:
            rating = float(rating) if rating is not None else None
        except (TypeError, ValueError):
            rating = None
        normalized.append({
            "text": review_text[:1200],
            "rating": rating,
            "reviewer": str(raw.get("reviewer") or raw.get("reviewer_name") or raw.get("name") or raw.get("author") or "Пользователь")[:80],
            "date": str(raw.get("date") or raw.get("created_at") or raw.get("published_at") or "")[:40],
            "owner_reply": str(raw.get("owner_reply") or raw.get("reply") or "")[:800],
            "source": str(raw.get("source") or "2GIS")[:40],
            "verified": bool(raw.get("verified", raw.get("is_verified", False))),
        })
    return normalized


def _normalize_place_name(value: Any) -> str:
    value = str(value or "").casefold().replace("ё", "е")
    value = re.sub(r"[^0-9a-zа-я]+", " ", value)
    return " ".join(value.split())


def _place_coordinates(place: dict[str, Any]) -> tuple[float, float] | None:
    point = place.get("point") if isinstance(place.get("point"), dict) else {}
    lat = place.get("lat", place.get("latitude", point.get("lat")))
    lon = place.get("lon", place.get("lng", place.get("longitude", point.get("lon"))))
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _distance_between_points_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1 = a
    lat2, lon2 = b
    mean_lat = (lat1 + lat2) / 2
    return (((lat2 - lat1) * 111320) ** 2 + ((lon2 - lon1) * 111320 * max(0.1, abs(__import__("math").cos(__import__("math").radians(mean_lat))))) ** 2) ** 0.5


def _place_name_similarity(left: str, right: str) -> float:
    a, b = _normalize_place_name(left), _normalize_place_name(right)
    if not a or not b:
        return 0.0
    if a == b or a in b or b in a:
        return 1.0
    seq = difflib.SequenceMatcher(None, a, b).ratio()
    at, bt = set(a.split()), set(b.split())
    token = len(at & bt) / max(1, len(at | bt))
    return max(seq, token)


def _enrich_places_with_2gis_reviews(places: list[dict[str, Any]], location: dict[str, Any]) -> dict[str, Any]:
    """Match OSM organizations to 2GIS using each POI's own coordinates and a tolerant name score."""
    api_key = (os.getenv("DGIS_API_KEY") or os.getenv("2GIS_API_KEY") or "").strip()
    if not api_key:
        return {
            "status": "not_configured", "source": "2GIS", "reviewed_places": 0,
            "review_texts_count": 0, "review_text_status": "not_configured",
            "note": "Не настроен DGIS_API_KEY: рейтинги организаций 2GIS недоступны.",
        }

    review_text_api_key = os.getenv("APISH_API_KEY", "").strip()
    home_point = _place_coordinates(location)
    candidates = [
        place for place in places
        if isinstance(place, dict) and place.get("name")
        and place.get("category") not in {"Жилые дома", "Образование", "Остановки"}
    ]
    candidates.sort(key=lambda item: item.get("distance_m", 999999))
    reviewed = attempted = review_texts_count = text_requests = 0
    matched_ids: set[str] = set()

    for place in candidates[:20]:
        name = " ".join(str(place.get("name") or "").split())
        if len(name) < 3:
            continue
        poi_point = _place_coordinates(place) or home_point
        if poi_point is None:
            continue
        attempted += 1
        try:
            response = requests.get(
                "https://catalog.api.2gis.com/3.0/items",
                params={
                    "q": name,
                    "location": f"{poi_point[1]},{poi_point[0]}",
                    "radius": 600,
                    "fields": "items.id,items.name,items.point,items.full_name,items.reviews",
                    "key": api_key,
                },
                headers={"Accept": "application/json"},
                timeout=(3, 8),
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or (payload.get("meta") or {}).get("code") != 200:
                continue
            items = (payload.get("result") or {}).get("items", [])
            best_match, best_score = None, -1.0
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                candidate_name = item.get("name") or item.get("full_name") or ""
                similarity = _place_name_similarity(name, candidate_name)
                candidate_point = _place_coordinates(item)
                distance = _distance_between_points_m(poi_point, candidate_point) if candidate_point else 999999
                # A slightly different spelling is acceptable, but the result must be nearby.
                if similarity < 0.58 or distance > 450:
                    continue
                score = similarity - min(distance, 450) / 4500
                if score > best_score:
                    best_match, best_score = item, score
            if not best_match:
                continue

            place_id = str(best_match.get("id") or "")
            if not place_id or place_id in matched_ids:
                continue
            matched_ids.add(place_id)
            stats = best_match.get("reviews") or {}
            rating = stats.get("general_rating", stats.get("rating"))
            count = stats.get("general_review_count", stats.get("review_count", 0))
            try:
                rating = float(rating) if rating is not None else None
                count = int(count or 0)
            except (TypeError, ValueError):
                rating, count = None, 0

            review_items = []
            if review_text_api_key and text_requests < 5:
                text_requests += 1
                review_items = _fetch_2gis_review_texts(place_id, review_text_api_key)
                review_texts_count += len(review_items)

            if rating is None and count <= 0 and not review_items:
                continue
            place["reviews"] = {
                "rating": rating, "review_count": max(0, count),
                "source": "2GIS", "items": review_items,
            }
            place["2gis_id"] = place_id
            place["reviews_url"] = "https://2gis.ru/search/" + quote(name)
            reviewed += 1
        except (requests.RequestException, ValueError, TypeError):
            continue

    if review_text_api_key:
        text_status = "available" if review_texts_count else "no_texts_found"
    else:
        text_status = "not_configured"
    if review_texts_count:
        status = "available"
        note = f"Получены рейтинги {reviewed} организаций и {review_texts_count} текстовых отзывов через API.SH."
    elif reviewed:
        status = "aggregates_only"
        note = "Рейтинги и количество отзывов получены из 2GIS; тексты отзывов через API.SH пока не найдены."
    else:
        status = "no_matches"
        note = f"Проверено организаций: {attempted}. Не удалось найти достаточно близкие совпадения в 2GIS."
    return {
        "status": status, "source": "2GIS",
        "review_text_provider": "API.SH" if review_text_api_key else None,
        "review_text_status": text_status,
        "reviewed_places": reviewed, "review_texts_count": review_texts_count,
        "checked_places": attempted, "review_text_requests": text_requests,
        "note": note,
    }


def _geocode_with_2gis(address: str) -> dict[str, Any] | None:
    """Resolve the address through 2GIS before asking the OSM geo-service."""
    api_key = (os.getenv("DGIS_API_KEY") or os.getenv("2GIS_API_KEY") or "").strip()
    if not api_key:
        return None
    try:
        response = requests.get(
            "https://catalog.api.2gis.com/3.0/items/geocode",
            params={
                "q": address,
                "fields": "items.point,items.full_name,items.search_attributes.dgis_address_details",
                "key": api_key,
            },
            headers={"Accept": "application/json"},
            timeout=(3, 7),
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError, TypeError):
        return None

    if not isinstance(payload, dict) or (payload.get("meta") or {}).get("code") != 200:
        return None
    items = (payload.get("result") or {}).get("items") or []
    # 2GIS can label a valid address result as something other than "building".
    # Prefer buildings, but accept any result with valid coordinates.
    candidates = [item for item in items if isinstance(item, dict)]
    candidates.sort(key=lambda item: 0 if item.get("type") == "building" else 1)
    for item in candidates:
        point = item.get("point") or {}
        try:
            lat, lon = float(point["lat"]), float(point["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        return {
            "lat": lat,
            "lon": lon,
            "display_name": str(item.get("full_name") or item.get("name") or address),
            "geocoder": "2GIS",
        }
    return None


def analyze_neighborhood(address: str) -> dict[str, Any]:
    """Запрашивает геокодирование и POI у принадлежащего проекту Geo-сервиса."""
    base_url = os.getenv("GEO_SERVICE_URL", DEFAULT_GEO_SERVICE_URL).rstrip("/")
    cache_key = (base_url, " ".join(address.split()).casefold())
    now = time.monotonic()
    with _neighborhood_cache_lock:
        cached = _neighborhood_cache.get(cache_key)
        if cached and now - cached[0] < NEIGHBORHOOD_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached[1])
        if cached:
            _neighborhood_cache.pop(cache_key, None)
    try:
        resolved_location = _geocode_with_2gis(address)
        analyze_payload = {"address": address}
        if resolved_location:
            analyze_payload["location"] = resolved_location
        response = requests.post(
            f"{base_url}/api/analyze",
            json=analyze_payload,
            headers={"Accept": "application/json"},
            timeout=(5, 75),
        )
    except requests.Timeout as exc:
        raise NeighborhoodServiceError(
            "Геосервис отвечает слишком долго. Попробуйте повторить запрос.",
            504,
        ) from exc
    except requests.RequestException as exc:
        raise NeighborhoodServiceError(
            "Не удалось связаться с геосервисом. Попробуйте позже.",
            502,
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise NeighborhoodServiceError(
            "Геосервис вернул некорректный ответ.",
            502,
        ) from exc

    if response.status_code >= 400:
        message = payload.get("error") if isinstance(payload, dict) else None
        status = response.status_code if response.status_code in {400, 404, 502, 503, 504} else 502
        raise NeighborhoodServiceError(
            message or "Не удалось получить аналитику окружения.",
            status,
        )

    if not isinstance(payload, dict) or not isinstance(payload.get("location"), dict):
        raise NeighborhoodServiceError("Геосервис вернул неполные данные.", 502)

    location = payload["location"]
    if not isinstance(location.get("lat"), (int, float)) or not isinstance(location.get("lon"), (int, float)):
        raise NeighborhoodServiceError("Геосервис не вернул координаты адреса.", 502)

    places = payload.get("places")
    if not isinstance(places, list):
        raise NeighborhoodServiceError("Геосервис не вернул список объектов.", 502)

    # Optionally enrich named nearby organizations with 2GIS review aggregates.
    review_signals = _enrich_places_with_2gis_reviews(places, location)

    # FAIR adds a compact summary without changing original OSM records.
    counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for place in places:
        if not isinstance(place, dict):
            continue
        category = str(place.get("category") or "Другое")
        grouped.setdefault(category, []).append(place)

    closest = {}
    for category, items in grouped.items():
        valid = [item for item in items if isinstance(item.get("distance_m"), (int, float))]
        if valid:
            closest[category] = min(valid, key=lambda item: item["distance_m"])

    result = {
        "location": location,
        "radius_m": payload.get("radius_m", 500),
        "education_radius_m": payload.get("education_radius_m", 1000),
        "total": payload.get("total", len(places)),
        "counts": counts,
        "places": places,
        "review_signals": review_signals,
        "grouped": grouped,
        "closest_by_category": closest,
        "source": payload.get("source", "OpenStreetMap"),
        "methodology": {
            "distance": "По прямой, не пеший и не автомобильный маршрут.",
            "coverage": "Отсутствие объекта на карте не доказывает его отсутствие на местности.",
            "reviews": "Рейтинги и количество отзывов, если доступны, относятся к конкретным организациям. Тексты отзывов не получаются из текущего 2GIS API-интегратора.",
            "buildings": "Жилые дома показываются только если они нанесены на OpenStreetMap и имеют адрес или название.",
        },
    }
    with _neighborhood_cache_lock:
        expired = [key for key, value in _neighborhood_cache.items() if now - value[0] >= NEIGHBORHOOD_CACHE_TTL_SECONDS]
        for key in expired:
            _neighborhood_cache.pop(key, None)
        if len(_neighborhood_cache) >= NEIGHBORHOOD_CACHE_MAX_ENTRIES:
            oldest_key = min(_neighborhood_cache, key=lambda key: _neighborhood_cache[key][0])
            _neighborhood_cache.pop(oldest_key, None)
        _neighborhood_cache[cache_key] = (time.monotonic(), copy.deepcopy(result))
    return result
