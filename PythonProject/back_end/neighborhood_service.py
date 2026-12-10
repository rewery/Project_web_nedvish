"""Интеграция FAIR с отдельным сервисом геоаналитики Property Geo MVP."""
from __future__ import annotations

import os
from typing import Any

import requests


DEFAULT_GEO_SERVICE_URL = "https://property-geo-mvp.onrender.com"


class NeighborhoodServiceError(RuntimeError):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def analyze_neighborhood(address: str) -> dict[str, Any]:
    """Запрашивает геокодирование и POI у принадлежащего проекту Geo-сервиса."""
    base_url = os.getenv("GEO_SERVICE_URL", DEFAULT_GEO_SERVICE_URL).rstrip("/")
    try:
        response = requests.post(
            f"{base_url}/api/analyze",
            json={"address": address},
            headers={"Accept": "application/json"},
            timeout=(5, 28),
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

    return {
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
