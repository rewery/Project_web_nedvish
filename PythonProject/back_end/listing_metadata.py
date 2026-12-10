"""Validation helpers for apartment listing metadata supplied by importers or admins."""
from __future__ import annotations

from urllib.parse import urlparse


MAX_PHOTOS_PER_LISTING = 20
MAX_PHOTO_URL_LENGTH = 2048
MAX_LISTING_URL_LENGTH = 2048
MAX_DESCRIPTION_LENGTH = 12000


def _http_url(value: object, field: str, max_length: int = MAX_LISTING_URL_LENGTH) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Поле {field} должно содержать ссылку.")
    url = value.strip()
    parsed = urlparse(url)
    if len(url) > max_length or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Поле {field} должно содержать корректную ссылку HTTP или HTTPS.")
    return url


def validate_photos(value: object) -> list:
    """Accept a list of HTTP(S) photo URLs or objects containing a URL."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Поле photos должно быть списком ссылок на фотографии.")
    if len(value) > MAX_PHOTOS_PER_LISTING:
        raise ValueError(f"Можно добавить не более {MAX_PHOTOS_PER_LISTING} фотографий.")

    normalized = []
    for index, photo in enumerate(value):
        if isinstance(photo, str):
            normalized.append(_http_url(photo, f"photos[{index}]", MAX_PHOTO_URL_LENGTH))
        elif isinstance(photo, dict) and set(photo).issubset({"url", "alt"}) and "url" in photo:
            item = {"url": _http_url(photo["url"], f"photos[{index}].url", MAX_PHOTO_URL_LENGTH)}
            alt = photo.get("alt")
            if alt is not None:
                if not isinstance(alt, str):
                    raise ValueError(f"Поле photos[{index}].alt должно быть строкой.")
                item["alt"] = alt.strip()[:160]
            normalized.append(item)
        else:
            raise ValueError(f"Некорректный формат фотографии photos[{index}].")
    return normalized


def validate_listing_metadata(data: dict) -> dict:
    """Validate and normalize optional listing fields before database writes."""
    result = {}
    text_limits = {
        "address": 500,
        "district": 160,
        "building_type": 120,
        "description": MAX_DESCRIPTION_LENGTH,
        "source_id": 160,
    }
    for field, limit in text_limits.items():
        if field not in data:
            continue
        value = data[field]
        if value is None:
            result[field] = None
            continue
        if not isinstance(value, str):
            raise ValueError(f"Поле {field} должно быть строкой.")
        result[field] = value.strip()[:limit]

    if "listing_url" in data:
        value = data["listing_url"]
        result["listing_url"] = None if value is None or value == "" else _http_url(value, "listing_url")

    if "photos" in data:
        result["photos"] = validate_photos(data["photos"])

    if "year_built" in data:
        value = data["year_built"]
        if value is None:
            result["year_built"] = None
        elif isinstance(value, bool) or not isinstance(value, int) or not 1600 <= value <= 2200:
            raise ValueError("Год постройки должен быть целым числом от 1600 до 2200.")
        else:
            result["year_built"] = value

    for field, low, high in (
        ("latitude", -90.0, 90.0),
        ("longitude", -180.0, 180.0),
    ):
        if field not in data:
            continue
        value = data[field]
        if value is None:
            result[field] = None
            continue
        if isinstance(value, bool):
            raise ValueError(f"Поле {field} должно быть числом.")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Поле {field} должно быть числом.") from exc
        if not low <= number <= high:
            raise ValueError(f"Поле {field} выходит за допустимые географические границы.")
        result[field] = number

    if "source" in data:
        source = data["source"]
        allowed_sources = {"manual", "demo", "import", "avito", "cian", "domclick"}
        if source not in allowed_sources:
            raise ValueError("source должен быть manual, demo, import, avito, cian или domclick.")
        result["source"] = source

    if "listing_status" in data:
        status = data["listing_status"]
        if status not in {"active", "inactive", "sold", "archived"}:
            raise ValueError("listing_status должен быть active, inactive, sold или archived.")
        result["listing_status"] = status

    return result
