"""Сервис геоанализа 1–5 выбранных объектов недвижимости.

Запрашивает POI только после явного выбора пользователя. Использует короткий
in-process cache, чтобы повторные открытия отчёта не нагружали публичный Overpass.
Для production следует заменить/дополнить кэш устойчивым хранилищем.
"""
from __future__ import annotations

import time
from typing import Any

import requests

from .overpass_probe import build_query, fetch_overpass, normalize_elements

CACHE_TTL_SECONDS = 24 * 60 * 60
MAX_SELECTED_PROPERTIES = 5
DEFAULT_RADIUS_M = 1000
MAX_RADIUS_M = 5000

# key -> (monotonic expiry, normalized result)
_RESULT_CACHE: dict[tuple[float, float, int], tuple[float, dict[str, Any]]] = {}


def _coordinate(value: Any, minimum: float, maximum: float, field: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Не указана корректная координата {field}.")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Координата {field} должна быть числом.") from exc
    if not minimum <= result <= maximum:
        raise ValueError(f"Координата {field} вне допустимого диапазона.")
    return result


def _cached_result(key: tuple[float, float, int]) -> dict[str, Any] | None:
    entry = _RESULT_CACHE.get(key)
    if entry is None:
        return None
    expires_at, value = entry
    if time.monotonic() >= expires_at:
        _RESULT_CACHE.pop(key, None)
        return None
    return value


def analyze_selected_properties(
    properties: list[dict[str, Any]],
    radius_m: int = DEFAULT_RADIUS_M,
    pause_s: float = 1.5,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Возвращает отдельный геоотчёт для каждого выбранного объекта."""
    if not isinstance(properties, list) or not 1 <= len(properties) <= MAX_SELECTED_PROPERTIES:
        raise ValueError("Для геоанализа выберите от 1 до 5 квартир.")
    if isinstance(radius_m, bool) or not isinstance(radius_m, int) or not 100 <= radius_m <= MAX_RADIUS_M:
        raise ValueError("Радиус должен быть целым числом от 100 до 5000 метров.")

    client = session or requests.Session()
    results: list[dict[str, Any]] = []
    network_queries = 0

    try:
        for index, property_data in enumerate(properties):
            if not isinstance(property_data, dict):
                results.append({"status": "invalid_property", "error": "Объект квартиры должен быть JSON-объектом."})
                continue

            property_id = str(property_data.get("id") or f"selected-{index + 1}")
            title = str(property_data.get("title") or property_data.get("address") or f"Квартира {index + 1}")
            try:
                latitude = _coordinate(property_data.get("latitude"), -90, 90, "latitude")
                longitude = _coordinate(property_data.get("longitude"), -180, 180, "longitude")
            except ValueError as exc:
                results.append({
                    "id": property_id, "title": title, "status": "missing_coordinates",
                    "error": str(exc), "geocoding": property_data.get("geocoding"),
                })
                continue

            key = (round(latitude, 6), round(longitude, 6), radius_m)
            cached = _cached_result(key)
            if cached is not None:
                geocoding = property_data.get("geocoding") or {}
                results.append({
                    **cached, "id": property_id, "title": title,
                    "geocoding": property_data.get("geocoding"), "cached": True,
                    "coordinate_precision": geocoding.get("precision", "listing_coordinates"),
                    "distance_warning": (
                        "Координаты определены по улице, а не по конкретному дому. "
                        "Состав объектов и расстояния ориентировочные."
                        if geocoding.get("precision") == "street" else None
                    ),
                })
                continue

            if network_queries:
                time.sleep(max(0.0, pause_s))
            network_queries += 1
            try:
                payload = fetch_overpass(build_query(latitude, longitude, radius_m), client)
                categories = normalize_elements(payload["elements"], latitude, longitude, radius_m)
                counts = {category: len(items) for category, items in categories.items()}
                has_objects = bool(payload["elements"])
                result = {
                    "id": property_id,
                    "title": title,
                    "latitude": latitude,
                    "longitude": longitude,
                    "radius_m": radius_m,
                    "status": "success" if has_objects else "empty_unverified",
                    "counts": counts,
                    "objects": categories,
                    "query_element_count": len(payload["elements"]),
                    "osm_base_timestamp": payload.get("osm3s", {}).get("timestamp_osm_base"),
                    "source_endpoint": payload.get("_probe_endpoint"),
                    "endpoint_attempts": payload.get("_probe_attempts", []),
                    "endpoint_errors": payload.get("_probe_errors", []),
                    "coverage_warning": None if has_objects else (
                        "Все источники вернули пустую выдачу. Это не доказывает отсутствие объектов "
                        "или полноту OpenStreetMap для этой территории."
                    ),
                    "cached": False,
                    "geocoding": property_data.get("geocoding"),
                    "coordinate_precision": (property_data.get("geocoding") or {}).get("precision", "listing_coordinates"),
                    "distance_warning": (
                        "Координаты определены по улице, а не по конкретному дому. "
                        "Состав объектов и расстояния ориентировочные."
                        if (property_data.get("geocoding") or {}).get("precision") == "street"
                        else None
                    ),
                }
                # Не кэшируем пустые/непроверенные ответы: они могут означать сбой источников.
                if has_objects:
                    _RESULT_CACHE[key] = (time.monotonic() + CACHE_TTL_SECONDS, result)
                results.append(result)
            except Exception as exc:
                results.append({
                    "id": property_id, "title": title, "status": "source_error",
                    "error": str(exc),
                })
    finally:
        if session is None:
            client.close()

    return results
