"""Преобразование характеристик объявлений в оценки и ценовую аналитику.

Ценовой балл рассчитывается по медиане цены за м² внутри одной из десяти категорий.
Приоритет у аналогов района; при нехватке данных используется категория города.
"""
from __future__ import annotations

from statistics import median
from typing import Any

PRICE_WARNING_THRESHOLD = 40.0
PRICE_SCORE_SLOPE = 1.25  # 40% дешевле рынка = 100; 40% дороже = 0.
AREA_FULL_SCORE_TOLERANCE = 5.0
AREA_POINTS_PER_EXTRA_SQM = 5.0


def filter_by_budget(properties: list[dict[str, Any]], budget: dict[str, Any] | None) -> tuple[list[dict[str, Any]], int]:
    """Режим max_price ИЛИ price_range; пустой режим не фильтрует."""
    budget = budget or {}
    mode = budget.get("mode", "none")
    minimum = _positive_number(budget.get("min_price"))
    maximum = _positive_number(budget.get("max_price"))
    if mode == "max_price":
        if maximum is None:
            raise ValueError("Для режима max_price укажите max_price.")
        lower, upper = None, maximum
    elif mode == "price_range":
        if minimum is None or maximum is None or minimum > maximum:
            raise ValueError("Для price_range укажите корректные min_price и max_price.")
        lower, upper = minimum, maximum
    elif mode == "min_price":
        if minimum is None:
            raise ValueError("Для режима min_price укажите min_price.")
        lower, upper = minimum, None
    elif mode == "none":
        lower, upper = None, None
    else:
        raise ValueError("budget.mode должен быть none, min_price, max_price или price_range.")

    kept = []
    for item in properties:
        price = _positive_number(item.get("price"))
        if price is None:
            # Неизвестную цену нельзя достоверно проверить по бюджету.
            continue
        if lower is not None and price < lower:
            continue
        if upper is not None and price > upper:
            continue
        kept.append(item)
    return kept, len(properties) - len(kept)


def area_score(actual_area: Any, target_area: Any) -> float | None:
    actual, target = _positive_number(actual_area), _positive_number(target_area)
    if actual is None or target is None:
        return None
    deviation_outside_band = max(0.0, abs(actual - target) - AREA_FULL_SCORE_TOLERANCE)
    return round(max(0.0, 100.0 - deviation_outside_band * AREA_POINTS_PER_EXTRA_SQM), 1)


def proximity_score(minutes_or_km: Any, *, unit: str) -> float | None:
    """Шкала близости; нулевая дистанция/время является валидным значением."""
    try:
        value = float(minutes_or_km)
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    # Линейная шкала MVP: 0 = 100, 30 минут / 10 км = 0.
    limit = 30.0 if unit == "minutes" else 10.0 if unit == "km" else 1000.0 if unit == "meters" else None
    if limit is None:
        raise ValueError("unit должен быть minutes, km или meters.")
    return round(max(0.0, min(100.0, 100.0 * (1.0 - value / limit))), 1)


def building_condition_score(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold()
    scores = {
        "отличное": 100.0,
        "после капитального ремонта": 95.0,
        "хорошее": 80.0,
        "удовлетворительное": 55.0,
        "требует косметического ремонта": 35.0,
        "требует ремонта": 15.0,
    }
    return scores.get(normalized)


def price_score_from_market_deviation(deviation_percent: Any) -> float | None:
    """Переводит отклонение от рыночной цены в балл 0–100.

    Чем ниже цена относительно сопоставимых объектов, тем выше балл.
    При -40% и ниже балл ограничивается 100, при +40% и выше — 0.
    Если рыночное отклонение неизвестно, балл не выдумывается.
    """
    try:
        deviation = float(deviation_percent)
    except (TypeError, ValueError):
        return None
    if not (-float("inf") < deviation < float("inf")):
        return None
    return round(max(0.0, min(100.0, 50.0 - deviation * PRICE_SCORE_SLOPE)), 1)


def _market_category(rooms: Any, area: Any) -> str | None:
    """One of ten transparent room-count/area segments used for price comparisons."""
    try:
        room_count = float(rooms)
        sqm = float(area)
    except (TypeError, ValueError):
        return None
    if room_count < 0 or sqm <= 0 or not room_count < float("inf") or not sqm < float("inf"):
        return None
    room_count = int(room_count)
    if room_count == 0:
        return "studio"
    if room_count == 1:
        return "1_small" if sqm <= 35 else "1_medium" if sqm <= 45 else "1_large"
    if room_count == 2:
        return "2_small" if sqm <= 45 else "2_medium" if sqm <= 60 else "2_large"
    return "3plus_small" if sqm <= 60 else "3plus_medium" if sqm <= 80 else "3plus_large"


def _robust_median(values: list[float]) -> float:
    """Median price/m² with extreme outliers removed using the MAD rule."""
    center = median(values)
    deviations = [abs(value - center) for value in values]
    mad = median(deviations)
    if mad <= 0:
        return center
    limit = 3.0 * 1.4826 * mad
    kept = [value for value in values if abs(value - center) <= limit]
    return median(kept or values)


def estimate_market_price(property_item: dict[str, Any], all_properties: list[dict[str, Any]]) -> dict[str, Any]:
    """Estimate a listing against its room/area segment, preferring same-district peers.

    Ten segments are used: studio; three area bands for 1-room, 2-room and 3+-room
    apartments. District segment peers are preferred, then city segment peers, then
    a broader same-room-count city group within +/-30% area. The subject is excluded.
    """
    area = _positive_number(property_item.get("area"))
    price = _positive_number(property_item.get("price"))
    category = _market_category(property_item.get("rooms"), area)
    city = str(property_item.get("city") or "").strip().casefold()
    district = str(property_item.get("district") or "").strip().casefold()
    if area is None or price is None or category is None or (not city and not district):
        return _market_unavailable("Не хватает города/района, комнатности, площади или цены.")

    city_peers = []
    district_peers = []
    room_peers = []
    subject_id = property_item.get("id")
    for candidate in all_properties:
        if candidate is property_item or (subject_id is not None and candidate.get("id") == subject_id):
            continue
        candidate_city = str(candidate.get("city") or "").strip().casefold()
        candidate_district = str(candidate.get("district") or "").strip().casefold()
        if city and candidate_city != city:
            continue
        if not city and (not district or candidate_district != district):
            continue
        candidate_area = _positive_number(candidate.get("area"))
        candidate_price = _positive_number(candidate.get("price"))
        if candidate_area is None or candidate_price is None:
            continue
        candidate_category = _market_category(candidate.get("rooms"), candidate_area)
        price_per_sqm = candidate_price / candidate_area
        if candidate_category == category:
            city_peers.append(price_per_sqm)
            if district and str(candidate.get("district") or "").strip().casefold() == district:
                district_peers.append(price_per_sqm)
        try:
            candidate_rooms = float(candidate.get("rooms"))
            subject_rooms = float(property_item.get("rooms"))
        except (TypeError, ValueError):
            candidate_rooms = subject_rooms = None
        if (candidate_rooms is not None and subject_rooms is not None
                and 0 <= candidate_rooms < float("inf") and 0 <= subject_rooms < float("inf")
                and int(candidate_rooms) == int(subject_rooms)
                and abs(candidate_area - area) / area <= 0.30):
            room_peers.append(price_per_sqm)

    if len(district_peers) >= 3:
        peers, scope = district_peers, "район · категория"
    elif len(city_peers) >= 3:
        peers, scope = city_peers, "город · категория"
    elif len(room_peers) >= 3:
        peers, scope = room_peers, "город · комнатность и площадь"
    else:
        return _market_unavailable(
            "Недостаточно аналогов в категории: нужно минимум 3 объявления.",
            max(len(district_peers), len(city_peers), len(room_peers)),
        )

    reference_per_sqm = _robust_median(peers)
    market_price = reference_per_sqm * area
    deviation = (price - market_price) / market_price * 100.0
    warning = None
    if deviation > PRICE_WARNING_THRESHOLD:
        warning = {"code": "possibly_overpriced", "label": "Возможно завышенная цена"}
    elif deviation < -PRICE_WARNING_THRESHOLD:
        warning = {"code": "possibly_underpriced", "label": "Возможно заниженная стоимость"}
    return {
        "status": "estimated",
        "market_price": round(market_price),
        "reference_per_sqm": round(reference_per_sqm),
        "category": category,
        "scope": scope,
        "deviation_percent": round(deviation, 1),
        "warning": warning,
        "comparable_count": len(peers),
        "price_score": price_score_from_market_deviation(deviation),
    }

def score_listing_features(item: dict[str, Any], profile: dict[str, Any]) -> dict[str, float]:
    """Считает доступные оценки критериев, не подменяя отсутствующие данные нулями."""
    scores: dict[str, float] = {}
    target_area = profile.get("target_area")
    calculated_area = area_score(item.get("area"), target_area)
    if calculated_area is not None:
        scores["area"] = calculated_area
    condition = building_condition_score(item.get("building_condition"))
    if condition is not None:
        scores["building_condition"] = condition
    metro = item.get("metro_minutes")
    if metro is not None:
        score = proximity_score(metro, unit="minutes")
        if score is not None:
            scores["metro"] = score
    kindergarten_distance = item.get("kindergarten_distance_m")
    if kindergarten_distance is not None:
        kindergarten = proximity_score(kindergarten_distance, unit="meters")
    elif item.get("kindergarten_geo_checked") is True:
        kindergarten = 0.0
    else:
        kindergarten = proximity_score(item.get("kindergarten_minutes"), unit="minutes")
    if kindergarten is not None:
        scores["kindergarten"] = kindergarten
    school_distance = item.get("school_distance_m")
    if school_distance is not None:
        school = proximity_score(school_distance, unit="meters")
    elif item.get("school_geo_checked") is True:
        school = 0.0
    else:
        school = proximity_score(item.get("school_minutes"), unit="minutes")
    if school is not None:
        scores["school"] = school
    center = proximity_score(item.get("center_km"), unit="km")
    if center is not None:
        scores["city_center"] = center
    return scores


def _positive_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _market_unavailable(reason: str, comparable_count: int = 0) -> dict[str, Any]:
    return {"status": "insufficient_data", "market_price": None, "deviation_percent": None,
            "warning": None, "comparable_count": comparable_count, "price_score": None, "reason": reason}
