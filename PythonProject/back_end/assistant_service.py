"""Rule-based Russian-language apartment search assistant.

This is a deterministic parser, not an LLM. It extracts explicit constraints,
keeps conversational filters between turns and never invents missing listing data.
"""
import re

from sqlalchemy.exc import SQLAlchemyError

from apartment_model import Apartment


NUMBER_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одну": 1, "первый": 1, "первом": 1,
    "два": 2, "две": 2, "двушку": 2, "второй": 2, "втором": 2,
    "три": 3, "трех": 3, "трёх": 3, "третьем": 3, "третий": 3,
    "четыре": 4, "четырех": 4, "четырёх": 4, "четвертом": 4,
    "пять": 5, "пяти": 5, "пятый": 5, "пятом": 5, "пятого": 5, "пятому": 5, "четвертого": 4, "третьего": 3, "третьему": 3, "четвертый": 4, "четвертом": 4,
    "шесть": 6, "шести": 6, "семь": 7, "семи": 7,
    "восемь": 8, "восьми": 8, "девять": 9, "девяти": 9,
    "десять": 10, "десяти": 10, "одиннадцать": 11,
    "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14,
    "пятнадцать": 15, "двадцать": 20, "тридцать": 30,
    "сорок": 40, "пятьдесят": 50, "шестьдесят": 60,
    "семьдесят": 70, "восемьдесят": 80, "девяносто": 90,
}


def _number(value):
    """Parse a numeric token or a common Russian number word."""
    token = str(value).strip().lower().replace(",", ".")
    if token in NUMBER_WORDS:
        return float(NUMBER_WORDS[token])
    try:
        return float(token.replace(" ", ""))
    except (TypeError, ValueError):
        return None


def _first_number(pattern, text):
    match = re.search(pattern, text)
    return _number(match.group(1)) if match else None


def parse_message(message):
    """Extract explicit apartment constraints from conversational Russian."""
    text = str(message or "").lower().replace("ё", "е")
    filters = {}

    # Rooms: "двушка", "двухкомнатная", "3 комнаты", "студия".
    room_patterns = [
        (r"\b(?:студи[яюи]|студия)\b", 0),
        (r"\b(?:однушк\w*|однокомнатн\w*)\b", 1),
        (r"\b(?:двушк\w*|двухкомнатн\w*)\b", 2),
        (r"\b(?:трешк\w*|трехкомнатн\w*)\b", 3),
        (r"\b(?:четырехкомнатн\w*|четырёхкомнатн\w*)\b", 4),
    ]
    for pattern, rooms in room_patterns:
        if re.search(pattern, text):
            filters["rooms"] = rooms
            break
    if "rooms" not in filters:
        match = re.search(r"\b([0-5])\s*(?:-\s*)?(?:комнат\w*|комн\.?\b)", text)
        if match:
            filters["rooms"] = int(match.group(1))

    # Budget supports max/min/range and million/thousand shorthand.
    budget_match = re.search(
        r"(?P<op>до|не дороже|максимум|не более|от|начиная с|дороже)\s*"
        r"(?P<num>\d[\d\s.,]*)\s*(?P<unit>млн\w*|миллион\w*|тыс\w*|тысяч\w*|руб\w*|₽)",
        text,
    )
    if budget_match:
        value = _number(budget_match.group("num"))
        unit = budget_match.group("unit") or ""
        if value is not None:
            if unit.startswith(("млн", "миллион")):
                value *= 1_000_000
            elif unit.startswith(("тыс", "тысяч")):
                value *= 1_000
            if value > 0:
                if budget_match.group("op") in ("от", "начиная с", "дороже"):
                    filters["min_price"] = int(value)
                    filters.pop("max_price", None)
                else:
                    filters["max_price"] = int(value)
                    filters.pop("min_price", None)

    # Area: upper/lower bounds, ranges, or an approximate target.
    area_unit = r"(?:м\s*(?:²|2|кв\.?\s*м)?|квадрат\w*|кв\.?\s*м)"
    range_match = re.search(
        r"(?:площад\w*\s*)?(\d+(?:[.,]\d+)?)\s*(?:-|до|—)\s*(\d+(?:[.,]\d+)?)\s*" + area_unit,
        text,
    )
    if range_match:
        filters["min_area"] = float(range_match.group(1).replace(",", "."))
        filters["max_area"] = float(range_match.group(2).replace(",", "."))
    else:
        area_match = re.search(
            r"(?:площадью|площадь)?\s*(?P<op>до|не более|не больше|максимум|от|больше|выше|не меньше|около|примерно|приблизительно)?\s*"
            r"(?P<num>\d+(?:[.,]\d+)?|сорок|пятьдесят|шестьдесят|тридцать|двадцать)\s*(?P<unit>" + area_unit + r")",
            text,
        )
        if area_match:
            value = _number(area_match.group("num"))
            op = area_match.group("op") or ""
            if op in ("от", "больше", "выше", "не меньше"):
                filters["min_area"] = value
                filters.pop("max_area", None)
            elif op in ("до", "не более", "не больше", "максимум"):
                filters["max_area"] = value
                filters.pop("min_area", None)
            elif op in ("около", "примерно", "приблизительно"):
                filters["target_area"] = value
                filters["area_tolerance"] = 5
            else:
                filters["min_area"] = value

    # Floor of the apartment vs total storeys of the building are separate.
    floor_num = r"(\d+|первом|первый|первого|втором|второй|второго|третьем|третий|третьего|четвертом|четвертый|четвертого|пятый|пятом|пятого)"
    if re.search(r"не\s+(?:на\s+)?перв\w*\s+этаж", text):
        filters["exclude_first_floor"] = True
    if re.search(r"не\s+(?:на\s+)?последн\w*\s+этаж", text):
        filters["exclude_last_floor"] = True
    exact_floor = re.search(r"(?:на\s+)?(?:\bэтаж\s*)?" + floor_num + r"\s*(?:-м\s*)?этаж(?:е)?\b", text)
    if exact_floor and not filters.get("exclude_first_floor") and not filters.get("exclude_last_floor"):
        value = _number(exact_floor.group(1))
        if value is not None:
            filters["floor"] = int(value)
    else:
        higher = re.search(r"(?:выше|начиная с|не ниже)\s*" + floor_num + r"\s*(?:-го\s*)?(?:этажа|этаж\w*)", text)
        lower = re.search(r"(?:ниже|не выше|максимум)\s*" + floor_num + r"\s*(?:-го\s*)?(?:этажа|этаж\w*)", text)
        if higher:
            value = _number(higher.group(1))
            if value is not None:
                filters["min_floor"] = int(value)
        if lower:
            value = _number(lower.group(1))
            if value is not None:
                filters["max_floor"] = int(value)

    building = re.search(
        r"(?:в|не хочу|не рассматриваю)\s*(\d+|пяти|девяти|десяти|двенадцати|шестнадцати)\s*-?этаж\w*|"
        r"\b(пяти|девяти|десяти|двенадцати|шестнадцати)этаж\w*",
        text,
    )
    if building:
        value = _number(building.group(1) or building.group(2))
        if value is not None:
            filters["total_floors"] = int(value)

    # Explicit removal of a previously set constraint.
    if re.search(r"(?:этаж\w*).{0,20}(?:неважно|не важно|убери|сними|без огранич)", text):
        for key in ("floor", "min_floor", "max_floor", "exclude_first_floor", "exclude_last_floor"):
            filters[key] = None
    if re.search(r"(?:площад\w*).{0,20}(?:неважно|не важно|убери|сними|без огранич)", text):
        for key in ("min_area", "max_area", "target_area", "area_tolerance"):
            filters[key] = None
    if re.search(r"(?:комнат\w*|двушк\w*|однушк\w*).{0,20}(?:неважно|не важно|убери|сними)", text):
        filters["rooms"] = None

    # City is recognized only when the user explicitly names it.
    if "йошкар" in text:
        filters["city"] = "Йошкар-Ола"

    return filters


def _has_floor_constraints(filters):
    return any(filters.get(key) is not None for key in (
        "floor", "min_floor", "max_floor", "total_floors"
    )) or bool(filters.get("exclude_first_floor") or filters.get("exclude_last_floor"))


def search_apartments(filters):
    """Query PostgreSQL with supported structured constraints."""
    query = Apartment.query
    if filters.get("max_price") is not None:
        query = query.filter(Apartment.price <= filters["max_price"])
    if filters.get("min_price") is not None:
        query = query.filter(Apartment.price >= filters["min_price"])
    if filters.get("rooms") is not None:
        query = query.filter(Apartment.rooms == filters["rooms"])
    if filters.get("min_area") is not None:
        query = query.filter(Apartment.area >= filters["min_area"])
    if filters.get("max_area") is not None:
        query = query.filter(Apartment.area <= filters["max_area"])
    if filters.get("target_area") is not None:
        tolerance = filters.get("area_tolerance", 5)
        query = query.filter(
            Apartment.area >= filters["target_area"] - tolerance,
            Apartment.area <= filters["target_area"] + tolerance,
        )
    if filters.get("city"):
        query = query.filter(Apartment.city.ilike("%" + filters["city"] + "%"))

    if filters.get("floor") is not None:
        query = query.filter(Apartment.floor == filters["floor"])
    if filters.get("min_floor") is not None:
        query = query.filter(Apartment.floor >= filters["min_floor"])
    if filters.get("max_floor") is not None:
        query = query.filter(Apartment.floor <= filters["max_floor"])
    if filters.get("total_floors") is not None:
        query = query.filter(Apartment.total_floors == filters["total_floors"])
    if filters.get("exclude_first_floor"):
        query = query.filter(Apartment.floor > 1)
    if filters.get("exclude_last_floor"):
        query = query.filter(Apartment.floor < Apartment.total_floors)

    return [
        apartment.to_dict()
        for apartment in query.order_by(Apartment.price.asc()).limit(10).all()
    ]


def _describe_filters(filters):
    parts = []
    if filters.get("rooms") is not None:
        parts.append("студия" if filters["rooms"] == 0 else str(filters["rooms"]) + "-комнатная")
    if filters.get("max_price") is not None:
        parts.append("до " + format(filters["max_price"] / 1_000_000, ".2f").rstrip("0").rstrip(".") + " млн ₽")
    if filters.get("min_price") is not None:
        parts.append("от " + format(filters["min_price"] / 1_000_000, ".2f").rstrip("0").rstrip(".") + " млн ₽")
    if filters.get("min_area") is not None and filters.get("max_area") is not None:
        parts.append(f"{filters['min_area']:g}–{filters['max_area']:g} м²")
    elif filters.get("min_area") is not None:
        parts.append("от " + f"{filters['min_area']:g}" + " м²")
    elif filters.get("max_area") is not None:
        parts.append("до " + f"{filters['max_area']:g}" + " м²")
    elif filters.get("target_area") is not None:
        parts.append("около " + f"{filters['target_area']:g}" + " м²")
    if filters.get("floor") is not None:
        parts.append(str(filters["floor"]) + " этаж")
    elif filters.get("exclude_first_floor"):
        parts.append("не первый этаж")
    if filters.get("exclude_last_floor"):
        parts.append("не последний этаж")
    if filters.get("total_floors") is not None:
        parts.append("дом в " + str(filters["total_floors"]) + " этажей")
    return parts


def process_message(message, previous_filters=None):
    """Merge a new turn into the user's search and return matching listings."""
    filters = dict(previous_filters or {})
    filters.update(parse_message(message))
    filters = {key: value for key, value in filters.items() if value is not None}

    if not filters:
        return {
            "reply": (
                "Привет! Опиши квартиру обычными словами: например, "
                "«двушка до 5 млн, от 45 квадратов, не первый этаж». "
                "Я распознаю комнатность, цену, площадь и этажные ограничения."
            ),
            "filters": {},
            "listings": [],
            "understood": [],
            "data_limitations": [],
        }

    limitations = []
    search_filters = dict(filters)
    if _has_floor_constraints(filters):
        floor_data_count = Apartment.query.filter(
            Apartment.floor.isnot(None)
        ).count()
        if floor_data_count == 0:
            limitations.append(
                "В текущем каталоге пока нет заполненных данных об этажах и этажности домов. "
                "Показываю совпадения по остальным параметрам, но этаж проверить нельзя."
            )
            for key in (
                "floor", "min_floor", "max_floor", "total_floors",
                "exclude_first_floor", "exclude_last_floor"
            ):
                search_filters.pop(key, None)

    try:
        apartments = search_apartments(search_filters)
    except SQLAlchemyError:
        return {
            "reply": "Не удалось загрузить каталог из PostgreSQL. Попробуй позже.",
            "filters": filters,
            "listings": [],
            "understood": _describe_filters(filters),
            "data_limitations": [],
        }

    understood = _describe_filters(filters)
    if apartments:
        reply = "Понял запрос" + (": " + ", ".join(understood) if understood else "") + f". Нашёл вариантов: {len(apartments)}."
        if limitations:
            reply += " " + limitations[0]
    elif limitations:
        # Keep supported matches visible; explain that floor criteria could not be verified.
        reply = "Параметры понял" + (": " + ", ".join(understood) if understood else "") + ". Но по этажам пока нет данных в каталоге, поэтому этот критерий нельзя проверить. Попробуй поиск без него или добавь объявления с этажами."
    else:
        reply = "Понял запрос" + (": " + ", ".join(understood) if understood else "") + ". Совпадений пока нет — можно ослабить один из фильтров."

    return {
        "reply": reply,
        "filters": filters,
        "listings": apartments,
        "understood": understood,
        "data_limitations": limitations,
    }
