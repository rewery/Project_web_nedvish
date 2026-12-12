"""Интеграция FAIR с отдельным сервисом геоаналитики Property Geo MVP."""
from __future__ import annotations

import copy
import os
import threading
import time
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


def _enrich_places_with_2gis_reviews(places: list[dict[str, Any]], location: dict[str, Any]) -> dict[str, Any]:
    """Attach 2GIS aggregate ratings where an exact nearby organization match exists.

    The public Catalog API exposes review aggregates here (rating and count), not
    the full text of user reviews. We never infer review sentiment from star scores.
    """
    api_key = (os.getenv("DGIS_API_KEY") or os.getenv("2GIS_API_KEY") or "").strip()
    if not api_key:
        return {
            "status": "not_configured",
            "source": "2GIS",
            "reviewed_places": 0,
            "note": "Для получения рейтингов и статистики отзывов настройте DGIS_API_KEY.",
        }

    lat, lon = location.get("lat"), location.get("lon")
    candidates = [
        place for place in places
        if isinstance(place, dict)
        and place.get("name")
        and place.get("category") not in {"Жилые дома", "Образование", "Остановки"}
    ]
    candidates.sort(key=lambda item: item.get("distance_m", 999999))
    reviewed = 0
    attempted = 0
    for place in candidates[:10]:
        name = " ".join(str(place.get("name") or "").split())
        if len(name) < 3:
            continue
        attempted += 1
        try:
            response = requests.get(
                "https://catalog.api.2gis.com/3.0/items",
                params={
                    "q": name,
                    "location": f"{lon},{lat}",
                    "radius": 400,
                    "fields": "items.id,items.name,items.point,items.reviews",
                    "key": api_key,
                },
                headers={"Accept": "application/json"},
                timeout=(2, 5),
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or (payload.get("meta") or {}).get("code") != 200:
                continue
            items = payload.get("result", {}).get("items", [])
            target = " ".join(name.casefold().replace("ё", "е").split())
            match = None
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                candidate_name = " ".join(str(item.get("name") or "").casefold().replace("ё", "е").split())
                point = item.get("point") or {}
                try:
                    dlat = float(point.get("lat")) - float(lat)
                    dlon = float(point.get("lon")) - float(lon)
                    distance = ((dlat * 111320) ** 2 + (dlon * 111320 * 0.56) ** 2) ** 0.5
                except (TypeError, ValueError):
                    distance = 999999
                if candidate_name == target and distance <= 250:
                    match = item
                    break
            if not match:
                continue
            stats = match.get("reviews") or {}
            rating = stats.get("general_rating", stats.get("rating"))
            count = stats.get("general_review_count", stats.get("review_count", 0))
            try:
                rating = float(rating) if rating is not None else None
                count = int(count or 0)
            except (TypeError, ValueError):
                continue
            if rating is None and count <= 0:
                continue
            place["reviews"] = {
                "rating": rating,
                "review_count": max(0, count),
                "source": "2GIS",
            }
            place["reviews_url"] = "https://2gis.ru/"
            reviewed += 1
        except (requests.RequestException, ValueError, TypeError):
            continue

    return {
        "status": "available" if reviewed else "no_matches",
        "source": "2GIS",
        "reviewed_places": reviewed,
        "checked_places": attempted,
        "note": "Доступны агрегированные рейтинги и количество отзывов; тексты отзывов API не возвращает.",
    }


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
        response = requests.post(
            f"{base_url}/api/analyze",
            json={"address": address},
            headers={"Accept": "application/json"},
            timeout=(3, 10),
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
