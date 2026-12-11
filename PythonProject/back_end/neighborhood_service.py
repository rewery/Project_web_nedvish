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

    # FAIR добавляет компактную сводку, не меняя исходные данные OSM.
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
        "total": payload.get("total", len(places)),
        "counts": counts,
        "places": places,
        "grouped": grouped,
        "closest_by_category": closest,
        "source": payload.get("source", "OpenStreetMap"),
        "methodology": {
            "distance": "По прямой, не пеший и не автомобильный маршрут.",
            "coverage": "Отсутствие объекта на карте не доказывает его отсутствие на местности.",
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
