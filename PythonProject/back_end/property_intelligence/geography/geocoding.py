"""Адресное геокодирование выбранных объявлений через Nominatim.

Запрос выполняется только по действию пользователя в Property Intelligence.
Кэш и общий межпроцессный лимит хранятся в PostgreSQL, а не в браузере.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any

import requests
from sqlalchemy import text

NOMINATIM_URL = os.getenv("PROPERTY_GEOCODER_URL", "https://nominatim.openstreetmap.org/search")
USER_AGENT = (
    "ProjectWebNedvish/0.1 "
    "(property-intelligence research; https://github.com/rewery/Project_web_nedvish)"
)
ADVISORY_LOCK_KEY = 7319052107
MIN_REQUEST_INTERVAL_SECONDS = 1.05

_STREET_KEYS = ("road", "street", "pedestrian", "residential", "footway", "path")
_CITY_KEYS = ("city", "town", "village", "municipality", "hamlet", "suburb")
_STREET_ALIASES = {
    "ул": "улица", "улица": "улица",
    "б р": "бульвар", "б-р": "бульвар", "бул": "бульвар", "бульвар": "бульвар",
    "пр": "проспект", "пр т": "проспект", "пр-т": "проспект", "проспект": "проспект",
    "пер": "переулок", "переулок": "переулок",
    "пл": "площадь", "площадь": "площадь",
    "ш": "шоссе", "шоссе": "шоссе",
}


def normalize_query(address: str, city: str) -> str:
    value = unicodedata.normalize("NFKC", f"{address.strip()}, {city.strip()}, Россия")
    return re.sub(r"\s+", " ", value).strip().casefold()

def build_query_variants(address: str) -> list[str]:
    """Build a few safe spelling variants without changing the house number."""
    original = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", address)).strip()
    variants = [original]

    expanded = original
    replacements = (
        (r"^б\s*[-.]?\s*р\.?\s*", "бульвар "),
        (r"^б-р\s*", "бульвар "),
        (r"^ул\.?\s*", "улица "),
        (r"^пр-т\s*", "проспект "),
        (r"^пр\.?\s*", "проспект "),
        (r"^пер\.?\s*", "переулок "),
        (r"^пл\.?\s*", "площадь "),
        (r"^ш\.?\s*", "шоссе "),
    )
    for pattern, replacement in replacements:
        candidate = re.sub(pattern, replacement, expanded, flags=re.IGNORECASE)
        if candidate != expanded:
            expanded = candidate
            break
    if expanded not in variants:
        variants.append(expanded)

    without_type = re.sub(
        r"^(?:бульвар|улица|проспект|переулок|площадь|шоссе)\s+",
        "",
        expanded,
        flags=re.IGNORECASE,
    ).strip()
    if without_type and without_type not in variants:
        variants.append(without_type)
    return variants[:3]


def _respect_nominatim_rate_limit(engine) -> None:
    """Reserve the next request slot across all workers sharing PostgreSQL."""
    with engine.begin() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": ADVISORY_LOCK_KEY},
        )
        state = connection.execute(
            text("SELECT last_request_at FROM property_geocoding_state WHERE id = 1 FOR UPDATE")
        ).mappings().first()
        last_request_at = state["last_request_at"] if state else None
        if last_request_at is not None:
            elapsed = (datetime.now(timezone.utc) - last_request_at).total_seconds()
            if elapsed < MIN_REQUEST_INTERVAL_SECONDS:
                time.sleep(MIN_REQUEST_INTERVAL_SECONDS - max(0.0, elapsed))
        connection.execute(
            text("UPDATE property_geocoding_state SET last_request_at = clock_timestamp() WHERE id = 1")
        )


def _clean(value: Any) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def _house_number(value: Any) -> str | None:
    if value is None:
        return None
    value = unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е")
    value = re.sub(r"\b(?:корпус|корп|к|строение|стр)\.?\s*\d+.*$", "", value)
    value = re.sub(r"\s+", "", value)
    value = value.strip(".,;")
    match = re.match(r"^(\d+[а-яa-z]?)(?:[/\\-]\d+[а-яa-z]?)?$", value)
    return match.group(0).replace("-", "/") if match else None


def _requested_house_number(address: str | None) -> str | None:
    if not address:
        return None
    value = unicodedata.normalize("NFKC", address).casefold().replace("ё", "е")
    # Ignore apartment/office details after the building address.
    value = re.split(r"[,;]\s*(?:кв|квартира|апт|офис|подъезд|под)\b", value)[0]
    value = re.sub(r"[,;]\s*(?:корпус|корп|к|строение|стр)\.?\s*\d+.*$", "", value)
    matches = re.findall(r"(?<!\w)(\d+[а-яa-z]?(?:[/\\-]\d+[а-яa-z]?)?)(?!\w)", value)
    return _house_number(matches[-1]) if matches else None


def _requested_street(address: str) -> str | None:
    tokens = _clean(address).split()
    if not tokens:
        return None
    prefix = []
    if tokens[:2] == ["б", "р"]:
        prefix, tokens = ["бульвар"], tokens[2:]
    elif tokens[0] in {"ул", "улица", "пр", "проспект", "пер", "переулок",
                       "пл", "площадь", "ш", "шоссе"}:
        prefix = [_STREET_ALIASES.get(tokens[0], tokens[0])]
        tokens = tokens[1:]
    for index, token in enumerate(tokens):
        if re.fullmatch(r"\d+[а-яa-z]?(?:[/\\-]\d+[а-яa-z]?)?", token):
            tokens = tokens[:index]
            break
    return " ".join(prefix + tokens) or None


def _normalize_street(value: Any) -> str:
    tokens = _clean(value).split()
    street_types = {"улица", "бульвар", "проспект", "переулок", "площадь", "шоссе"}
    # OSM often returns only the street name ("Эшкинина"), while user input
    # may include its type ("улица Эшкинина"). Compare the name itself.
    tokens = [
        token for token in tokens
        if _STREET_ALIASES.get(token, token) not in street_types
    ]
    return " ".join(tokens)


def _address_match(requested_address: str | None, requested_city: str | None,
                   structured: dict[str, Any]) -> dict[str, Any]:
    requested_house = _requested_house_number(requested_address)
    returned_house = _house_number(structured.get("house_number"))
    requested_street = _requested_street(requested_address or "")
    returned_street_value = next((structured.get(key) for key in _STREET_KEYS if structured.get(key)), None)
    returned_street = _normalize_street(returned_street_value)
    expected_street = _normalize_street(requested_street)
    city_value = next((structured.get(key) for key in _CITY_KEYS if structured.get(key)), None)
    expected_city = _clean(requested_city)
    returned_city = _clean(city_value)

    checks = {
        "house_number": requested_house is not None and returned_house == requested_house,
        "street": bool(expected_street and returned_street and expected_street == returned_street),
        "city": bool(expected_city and returned_city and expected_city == returned_city),
    }
    mismatches = []
    missing = []
    for key, actual in (("house_number", returned_house), ("street", returned_street_value), ("city", city_value)):
        if actual is None:
            missing.append(key)
        elif not checks[key]:
            mismatches.append(key)

    if all(checks.values()):
        status = "match"
        reason = "Номер дома, улица и город совпали со структурированным адресом геокодера."
    elif checks["street"] and checks["city"] and returned_house is None:
        # Street-level geocoding is useful for a coarse surroundings report.
        # It must never be presented as a building-level point.
        status = "street_match"
        reason = "Улица и город совпали; номер дома геокодер не подтвердил. Расстояния будут ориентировочными."
    elif checks["city"] and returned_street_value is None and returned_house is None:
        status = "city_match"
        reason = "Подтверждён только город. Координаты недостаточно точны для анализа ближайших объектов."
    elif mismatches:
        status = "mismatch"
        reason = "Адрес геокодера расходится с запросом по полям: " + ", ".join(mismatches) + "."
    else:
        status = "incomplete"
        reason = "Геокодер не подтвердил все части адреса: " + ", ".join(missing) + "."

    return {
        "status": status,
        "requested": {"house_number": requested_house, "street": requested_street, "city": requested_city},
        "matched": {"house_number": returned_house, "street": returned_street_value, "city": city_value},
        "checks": checks,
        "reason": reason,
    }


def _parse_row(row: dict[str, Any], requested_address: str | None,
               requested_city: str | None) -> dict[str, Any]:
    try:
        latitude = float(row["lat"])
        longitude = float(row["lon"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Nominatim вернул результат без корректных координат.") from exc

    if not math.isfinite(latitude) or not math.isfinite(longitude):
        raise ValueError("Nominatim вернул некорректные координаты.")
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        raise ValueError("Nominatim вернул координаты вне допустимого диапазона.")

    structured = row.get("address") if isinstance(row.get("address"), dict) else {}
    address_match = _address_match(requested_address, requested_city, structured)
    address_type = str(row.get("addresstype") or row.get("type") or "unknown")
    is_house = address_type in {"house", "building"}
    is_exact_address = address_match["status"] == "match"
    if is_house and is_exact_address:
        precision = "building"
    elif address_match["status"] == "street_match":
        precision = "street"
    elif address_match["status"] == "city_match":
        precision = "locality"
    elif address_match["status"] == "mismatch":
        precision = "needs_review"
    else:
        precision = "approximate"
    if is_house and not is_exact_address:
        address_match["reason"] = "Тип объекта похож на дом, но точность до дома не подтверждена. " + address_match["reason"]
    coordinates_usable = precision in {"building", "street"}
    confidence = {"building": "high", "street": "medium", "locality": "low",
                  "approximate": "low", "needs_review": "untrusted"}[precision]

    return {
        "status": "found",
        "latitude": latitude,
        "longitude": longitude,
        "display_name": row.get("display_name"),
        "structured_address": structured,
        "address_match": address_match,
        "osm_type": row.get("osm_type"),
        "osm_id": row.get("osm_id"),
        "place_type": row.get("type"),
        "address_type": address_type,
        "importance": row.get("importance"),
        "precision": precision,
        "confidence": confidence,
        "coordinates_usable": coordinates_usable,
        "is_approximate": precision != "building",
        "reason": None if precision == "building" else address_match["reason"],
    }


def parse_nominatim_result(rows: list[dict[str, Any]], requested_address: str | None = None,
                           requested_city: str | None = None) -> dict[str, Any]:
    if not rows:
        return {"status": "not_found"}

    parsed = [_parse_row(row, requested_address, requested_city) for row in rows]
    # Prefer the most useful trustworthy result, not simply Nominatim's first row.
    priority = {"building": 4, "street": 3, "locality": 1,
                "approximate": 0, "needs_review": -1}
    return max(parsed, key=lambda item: priority.get(item["precision"], -2))


def _cache_row(connection, query_hash: str) -> dict[str, Any] | None:
    row = connection.execute(
        text("""
            SELECT status, latitude, longitude, display_name, structured_address,
                   address_match, osm_type, osm_id, place_type, address_type,
                   importance, coordinate_precision AS precision
            FROM property_geocoding_cache
            WHERE query_hash = :query_hash AND expires_at > now()
        """),
        {"query_hash": query_hash},
    ).mappings().first()
    if not row:
        return None
    cached = dict(row)
    precision = cached.get("precision")
    address_match = cached.get("address_match") or {}
    cached["confidence"] = {
        "building": "high", "street": "medium", "locality": "low",
        "approximate": "low", "needs_review": "untrusted",
    }.get(precision, "untrusted")
    cached["coordinates_usable"] = (
        (precision == "building" and address_match.get("status") == "match")
        or (precision == "street" and address_match.get("status") == "street_match")
    )
    cached["is_approximate"] = precision != "building"
    cached["reason"] = (
        None if precision == "building"
        else address_match.get("reason") or "Точность адреса не подтверждена."
    )
    return cached


def geocode_address(
    address: str | None,
    city: str | None,
    engine,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Геокодирует адрес одного выбранного объекта с общим лимитом 1 req/s."""
    if not isinstance(address, str) or not address.strip():
        return {"status": "not_requested", "reason": "В объявлении нет адреса."}
    if not isinstance(city, str) or not city.strip():
        return {"status": "not_requested", "reason": "Не указан город объявления."}

    query = normalize_query(address, city)
    query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()

    with engine.connect() as connection:
        cached = _cache_row(connection, query_hash)
    if cached:
        return {**cached, "cached": True}

    client = session or requests.Session()
    best_result = None
    attempts = []
    priority = {"building": 4, "street": 3, "locality": 1,
                "approximate": 0, "needs_review": -1}
    try:
        for query_variant in build_query_variants(address):
            _respect_nominatim_rate_limit(engine)
            response = client.get(
                NOMINATIM_URL,
                params={
                    "q": f"{query_variant}, {city.strip()}, Россия",
                    "format": "jsonv2",
                    "addressdetails": 1,
                    "limit": 5,
                    "countrycodes": "ru",
                },
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=(5, 15),
            )
            response.raise_for_status()
            rows = response.json()
            candidate = parse_nominatim_result(rows, address, city)
            attempts.append({
                "query_variant": query_variant,
                "candidate_count": len(rows),
                "precision": candidate.get("precision"),
                "display_name": candidate.get("display_name"),
            })
            if candidate.get("status") == "found":
                if best_result is None or priority.get(candidate.get("precision"), -2) > priority.get(best_result.get("precision"), -2):
                    best_result = candidate
                if candidate.get("precision") == "building":
                    break
        result = best_result or {"status": "not_found"}
        result["query_attempts"] = attempts
        if best_result:
            result["query_used"] = next(
                attempt["query_variant"] for attempt in attempts
                if attempt["precision"] == best_result.get("precision")
                and attempt["display_name"] == best_result.get("display_name")
            )
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Геокодер временно недоступен: {exc}") from exc
    finally:
        if session is None:
            client.close()

    expires_days = 30 if result["status"] == "found" else 1
    with engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO property_geocoding_cache (
                    query_hash, status, latitude, longitude, display_name, structured_address,
                    address_match, osm_type, osm_id, place_type, address_type, importance,
                    coordinate_precision, fetched_at, expires_at
                ) VALUES (
                    :query_hash, :status, :latitude, :longitude, :display_name,
                    CAST(:structured_address AS jsonb), CAST(:address_match AS jsonb),
                    :osm_type, :osm_id, :place_type, :address_type, :importance, :precision,
                    now(), now() + make_interval(days => :expires_days)
                )
                ON CONFLICT (query_hash) DO UPDATE SET
                    status = EXCLUDED.status,
                    latitude = EXCLUDED.latitude,
                    longitude = EXCLUDED.longitude,
                    display_name = EXCLUDED.display_name,
                    structured_address = EXCLUDED.structured_address,
                    address_match = EXCLUDED.address_match,
                    osm_type = EXCLUDED.osm_type,
                    osm_id = EXCLUDED.osm_id,
                    place_type = EXCLUDED.place_type,
                    address_type = EXCLUDED.address_type,
                    importance = EXCLUDED.importance,
                    coordinate_precision = EXCLUDED.coordinate_precision,
                    fetched_at = now(),
                    expires_at = EXCLUDED.expires_at
            """),
            {
                "query_hash": query_hash,
                "status": result["status"],
                "latitude": result.get("latitude"),
                "longitude": result.get("longitude"),
                "display_name": result.get("display_name"),
                "structured_address": json.dumps(result.get("structured_address") or {}, ensure_ascii=False),
                "address_match": json.dumps(result.get("address_match") or {}, ensure_ascii=False),
                "osm_type": result.get("osm_type"),
                "osm_id": result.get("osm_id"),
                "place_type": result.get("place_type"),
                "address_type": result.get("address_type"),
                "importance": result.get("importance"),
                "precision": result.get("precision"),
                "expires_days": expires_days,
            },
        )

    return {**result, "cached": False}
