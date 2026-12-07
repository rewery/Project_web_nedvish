"""Пробный сбор POI вокруг контрольных точек Йошкар-Олы через OpenStreetMap.

Запуск из PythonProject/back_end:
    python -m property_intelligence.geography.overpass_probe --radius 1000

Результат сохраняется в JSON. Скрипт предназначен для аудита покрытия,
а не для production-нагрузки на публичные Overpass-серверы.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

# Yoshkar-Ola is east of the Europe/Asia extract boundary used by
# ovp.dresel.systems. Start with its Asia database, then use global instances.
OVERPASS_ENDPOINTS = (
    "https://ovp.dresel.systems/api-as/interpreter",
    "https://maps.vk.com/osm/tools/overpass/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass-api.de/api/interpreter",
)
USER_AGENT = "ProjectWebNedvish-GeoProbe/0.1 (MVP research; see repository)"

# Ориентиры микрорайонов, не адреса конкретных квартир.
SAMPLE_POINTS = {
    "center": {"label": "Центр — площадь Ленина", "lat": 56.631281, "lon": 47.888814},
    "sombathey": {"label": "Сомбатхей — Ленинский проспект", "lat": 56.6276465, "lon": 47.9065975},
    "shiryaykovo": {"label": "Ширяйково", "lat": 56.613668, "lon": 47.903830},
}

CATEGORY_FILTERS = {
    "schools": '["amenity"="school"]',
    "kindergartens": '["amenity"="kindergarten"]',
    "pharmacies": '["amenity"="pharmacy"]',
    "shops": '["shop"]',
    "supermarkets": '["shop"="supermarket"]',
    "grocery": '["shop"~"^(convenience|greengrocer|butcher|seafood|dairy|farm)$"]',
    "bakeries": '["shop"="bakery"]',
    "other_shops": '["shop"]',
    "parks": '["leisure"~"^(park|garden)$"]',
    "playgrounds": '["leisure"="playground"]',
    "public_transport": '["highway"="bus_stop"]',
    "medical": '["amenity"~"^(hospital|clinic|doctors|dentist)$"]',
}


def build_query(lat: float, lon: float, radius_m: int) -> str:
    """Создаёт один Overpass-запрос сразу для всех MVP-категорий."""
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise ValueError("Координаты вне допустимого диапазона")
    if radius_m <= 0 or radius_m > 5000:
        raise ValueError("Радиус должен быть от 1 до 5000 метров")
    selectors = "\n".join(
        f"  nwr(around:{radius_m},{lat},{lon}){tag_filter};"
        for tag_filter in CATEGORY_FILTERS.values()
    )
    return f"[out:json][timeout:60];\n(\n{selectors}\n);\nout center tags;"


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние по дуге большого круга в метрах."""
    earth_radius_m = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi, d_lambda = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * earth_radius_m * math.asin(math.sqrt(a))


def element_coordinates(element: dict[str, Any]) -> tuple[float, float] | None:
    if "lat" in element and "lon" in element:
        return float(element["lat"]), float(element["lon"])
    center = element.get("center")
    if center and "lat" in center and "lon" in center:
        return float(center["lat"]), float(center["lon"])
    return None


def classify(tags: dict[str, str]) -> set[str]:
    result: set[str] = set()
    amenity, leisure = tags.get("amenity"), tags.get("leisure")
    if amenity == "school":
        result.add("schools")
    if amenity == "kindergarten":
        result.add("kindergartens")
    if amenity == "pharmacy":
        result.add("pharmacies")
    shop = tags.get("shop")
    if shop:
        result.add("shops")
        if shop == "supermarket":
            result.add("supermarkets")
        elif shop in {"convenience", "greengrocer", "butcher", "seafood", "dairy", "farm"}:
            result.add("grocery")
        elif shop == "bakery":
            result.add("bakeries")
        else:
            result.add("other_shops")
    if leisure in {"park", "garden"}:
        result.add("parks")
    if leisure == "playground":
        result.add("playgrounds")
    if tags.get("highway") == "bus_stop":
        result.add("public_transport")
    if amenity in {"hospital", "clinic", "doctors", "dentist"}:
        result.add("medical")
    return result


def normalize_elements(elements: list[dict[str, Any]], origin_lat: float,
                       origin_lon: float, radius_m: int) -> dict[str, list[dict[str, Any]]]:
    result = {category: [] for category in CATEGORY_FILTERS}
    seen: set[tuple[str, int, str]] = set()
    for element in elements:
        tags = element.get("tags") or {}
        coords = element_coordinates(element)
        if not coords:
            continue
        lat, lon = coords
        distance = haversine_m(origin_lat, origin_lon, lat, lon)
        if distance > radius_m:
            continue
        osm_type, osm_id = str(element.get("type", "unknown")), int(element.get("id", 0))
        name = tags.get("name") or tags.get("name:ru") or tags.get("brand")
        for category in classify(tags):
            key = (osm_type, osm_id, category)
            if key in seen:
                continue
            seen.add(key)
            address = " ".join(part for part in (tags.get("addr:street"), tags.get("addr:housenumber")) if part)
            result[category].append({
                "osm_type": osm_type, "osm_id": osm_id, "name": name,
                "category": category, "lat": lat, "lon": lon,
                "distance_m": round(distance), "address": address or None,
                "website": tags.get("website"), "opening_hours": tags.get("opening_hours"),
            })
    for items in result.values():
        items.sort(key=lambda item: item["distance_m"])
    return result


def fetch_overpass(query: str, session: requests.Session | None = None) -> dict[str, Any]:
    """Получает данные, не принимая пустой ответ регионального зеркала за отсутствие POI."""
    client = session or requests.Session()
    errors: list[str] = []
    empty_endpoints: list[str] = []
    attempts: list[dict[str, str]] = []
    last_empty_payload: dict[str, Any] | None = None
    for endpoint in OVERPASS_ENDPOINTS:
        try:
            response = client.post(endpoint, data={"data": query},
                                   headers={"User-Agent": USER_AGENT}, timeout=(10, 75))
            response.raise_for_status()
            payload = response.json()
            if "elements" not in payload:
                raise ValueError("Overpass вернул JSON без поля elements")
            if payload["elements"]:
                attempts.append({"endpoint": endpoint, "outcome": "non_empty"})
                payload["_probe_endpoint"] = endpoint
                payload["_probe_empty_endpoints"] = empty_endpoints
                payload["_probe_errors"] = errors
                payload["_probe_attempts"] = attempts
                return payload
            # Некоторые региональные серверы отвечают HTTP 200 + [] на запрос
            # за пределами своей зоны. Проверяем другие источники, прежде чем
            # считать пустую выдачу реальным результатом.
            empty_endpoints.append(endpoint)
            attempts.append({"endpoint": endpoint, "outcome": "empty"})
            last_empty_payload = payload
        except (requests.RequestException, ValueError) as exc:
            message = f"{endpoint}: {exc}"
            errors.append(message)
            attempts.append({"endpoint": endpoint, "outcome": "error", "detail": str(exc)})
    if last_empty_payload is not None:
        last_empty_payload["_probe_endpoint"] = empty_endpoints[-1]
        last_empty_payload["_probe_empty_endpoints"] = empty_endpoints
        last_empty_payload["_probe_errors"] = errors
        last_empty_payload["_probe_attempts"] = attempts
        return last_empty_payload
    raise RuntimeError("Не удалось получить данные Overpass: " + " | ".join(errors))


def run_probe(radius_m: int = 1000, pause_s: float = 1.5) -> dict[str, Any]:
    report: dict[str, Any] = {
        "city": "Йошкар-Ола", "source": "OpenStreetMap via Overpass API",
        "attribution": "© OpenStreetMap contributors",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "radius_m": radius_m, "points": [],
    }
    with requests.Session() as session:
        for index, (point_id, point) in enumerate(SAMPLE_POINTS.items()):
            payload = fetch_overpass(build_query(point["lat"], point["lon"], radius_m), session)
            categories = normalize_elements(payload["elements"], point["lat"], point["lon"], radius_m)
            report["points"].append({
                "id": point_id, **point,
                "counts": {key: len(value) for key, value in categories.items()},
                "objects": categories,
                "osm_base_timestamp": payload.get("osm3s", {}).get("timestamp_osm_base"),
                "source_endpoint": payload.get("_probe_endpoint"),
                "empty_response_endpoints": payload.get("_probe_empty_endpoints", []),
                "endpoint_errors": payload.get("_probe_errors", []),
                "endpoint_attempts": payload.get("_probe_attempts", []),
                "coverage_warning": (
                    "Все доступные endpoints вернули пустой результат; это не доказывает "
                    "отсутствие объектов в реальности или полноту OSM."
                    if not payload["elements"] else None
                ),
                "query_element_count": len(payload["elements"]),
            })
            if index < len(SAMPLE_POINTS) - 1:
                time.sleep(max(0.0, pause_s))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка покрытия OSM в Йошкар-Оле")
    parser.add_argument("--radius", type=int, default=1000, help="Радиус в метрах")
    parser.add_argument("--pause", type=float, default=1.5, help="Пауза между запросами")
    parser.add_argument("--output", default="artifacts/yoshkar_ola_geo_probe.json")
    args = parser.parse_args()
    try:
        report = run_probe(args.radius, args.pause)
    except Exception as exc:
        print(f"Geo probe failed: {exc}", file=sys.stderr)
        return 1
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Город: {report['city']} | радиус: {report['radius_m']} м")
    for point in report["points"]:
        print(f"\n{point['label']} ({point['lat']}, {point['lon']})")
        for category, count in point["counts"].items():
            print(f"  {category}: {count}")
    print(f"\nJSON сохранён: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
