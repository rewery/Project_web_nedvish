"""Gemini-backed Russian-language apartment search assistant.

Gemini interprets conversational requests into validated structured criteria;
the backend remains responsible for filtering, ranking and catalogue facts.
A deterministic parser is retained only as a visible fallback when Gemini is unavailable.
"""
import json
import logging
import os
import re
import urllib.error
import urllib.request
import urllib.parse
import random
import time

from sqlalchemy.exc import SQLAlchemyError

from apartment_model import Apartment
from property_scoring import estimate_market_price


NUMBER_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одну": 1, "одного": 1, "первый": 1, "первом": 1,
    "два": 2, "две": 2, "двух": 2, "двушку": 2, "второй": 2, "втором": 2,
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



_ALLOWED_FILTERS = {
    "rooms", "min_price", "max_price", "min_area", "max_area", "target_area",
    "area_tolerance", "floor", "min_floor", "max_floor", "total_floors",
    "exclude_first_floor", "exclude_last_floor", "city",
}
_ALLOWED_SOFT_FILTERS = {
    "rooms", "floor", "min_floor", "max_floor", "total_floors",
    "exclude_first_floor", "exclude_last_floor", "target_area", "min_area",
    "max_price", "city_center", "school_nearby", "kindergarten_nearby",
}


def _llm_enabled():
    # Gemini API free tier: only the user's API key is required.
    return bool(os.getenv("FAIR_LLM_API_KEY"))


def _validate_llm_interpretation(payload):
    """Whitelist and type-check model output before it can affect database queries."""
    if not isinstance(payload, dict):
        return None
    intent = payload.get("intent", "search")
    allowed_intents = {"search", "market_overpriced", "market_underpriced", "question", "reset", "clarification"}
    if intent not in allowed_intents:
        intent = "clarification"
    raw_filters = payload.get("filters", {})
    if not isinstance(raw_filters, dict):
        raw_filters = {}
    filters = {}
    numeric_limits = {
        "rooms": (0, 5), "min_price": (100_000, 500_000_000),
        "max_price": (100_000, 500_000_000), "min_area": (10, 500),
        "max_area": (10, 500), "target_area": (10, 500),
        "area_tolerance": (1, 50), "floor": (1, 100),
        "min_floor": (1, 100), "max_floor": (1, 100),
        "total_floors": (1, 100),
    }
    for key, value in raw_filters.items():
        if key not in _ALLOWED_FILTERS:
            continue
        if key in ("exclude_first_floor", "exclude_last_floor"):
            if isinstance(value, bool):
                filters[key] = value
        elif key == "city":
            if isinstance(value, str) and 1 <= len(value.strip()) <= 120:
                filters[key] = value.strip()
        elif key in numeric_limits:
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            low, high = numeric_limits[key]
            if low <= number <= high:
                filters[key] = int(number) if key in ("rooms", "floor", "min_floor", "max_floor", "total_floors") else number
    raw_soft = payload.get("soft_preferences", {})
    if isinstance(raw_soft, dict):
        soft = {}
        for key, value in raw_soft.items():
            if key not in _ALLOWED_SOFT_FILTERS:
                continue
            if key in ("city_center", "school_nearby", "kindergarten_nearby", "exclude_first_floor", "exclude_last_floor"):
                if isinstance(value, bool):
                    soft[key] = value
            elif key in numeric_limits:
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    continue
                low, high = numeric_limits[key]
                if low <= number <= high:
                    soft[key] = int(number) if key in ("rooms", "floor", "min_floor", "max_floor", "total_floors") else number
        if soft:
            filters["soft_preferences"] = soft
    remove = payload.get("remove_filters", [])
    if not isinstance(remove, list):
        remove = []
    remove = [key for key in remove if key in _ALLOWED_FILTERS or key == "soft_preferences"]
    reply = payload.get("reply", "")
    if not isinstance(reply, str):
        reply = ""
    return {
        "intent": intent,
        "filters": filters,
        "soft_preferences": filters.pop("soft_preferences", {}),
        "remove_filters": remove,
        "reply": reply[:1200],
    }



def _request_gemini_native(model, api_key, messages, timeout=8):
    """Call the native Gemini Developer API as a transport fallback."""
    system_text = ""
    contents = []
    for item in messages:
        role = item.get("role")
        content = item.get("content", "")
        if role == "system":
            system_text = content
            continue
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        contents.append({
            "role": "model" if role == "assistant" else "user",
            "parts": [{"text": content}],
        })
    payload = {
        "contents": contents,
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    if system_text:
        payload["systemInstruction"] = {"parts": [{"text": system_text}]}
    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + urllib.parse.quote(model, safe="-._")
        + ":generateContent"
    )
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        native = json.loads(response.read().decode("utf-8"))
    parts = native["candidates"][0]["content"]["parts"]
    text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
    return {"choices": [{"message": {"content": text}}]}


def _provider_error_details(exc):
    """Extract a short, non-secret provider diagnostic from an HTTP error."""
    try:
        raw = exc.read(4096).decode("utf-8", errors="replace")
        payload = json.loads(raw)
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        message = error.get("message", "") if isinstance(error, dict) else ""
        status = error.get("status", "") if isinstance(error, dict) else ""
        code = error.get("code", exc.code) if isinstance(error, dict) else exc.code
        return str(code), str(status), str(message)[:400]
    except Exception:
        return str(exc.code), "", ""


def _try_native_gemini_models(models, api_key, messages, timeout=8):
    """Try native Gemini inference across the configured primary/fallback models."""
    logger = logging.getLogger(__name__)
    for candidate_model in models:
        try:
            native_result = _request_gemini_native(candidate_model, api_key, messages, timeout=timeout)
            native_content = native_result["choices"][0]["message"]["content"]
            validated = _validate_llm_interpretation(json.loads(native_content))
            if validated is None:
                raise ValueError("invalid_native_model_payload")
            logger.warning(
                "Gemini native API inference succeeded; model=%s",
                candidate_model,
            )
            return validated, candidate_model
        except urllib.error.HTTPError as exc:
            code, provider_status, provider_message = _provider_error_details(exc)
            logger.error(
                "Gemini native model attempt failed: status=%s provider_code=%s provider_status=%s provider_message=%s model=%s",
                exc.code, code, provider_status, provider_message, candidate_model,
            )
        except Exception as exc:
            logger.error(
                "Gemini native model attempt failed: category=%s model=%s",
                type(exc).__name__, candidate_model,
            )
    return None, None


def _interpret_with_llm(message, previous_filters=None, history=None):
    """Call Gemini and return (validated interpretation, safe diagnostic code)."""
    if not _llm_enabled():
        return None, "not_configured"
    base_url = os.getenv("FAIR_LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
    model = os.getenv("FAIR_LLM_MODEL", "gemini-3.1-flash-lite")
    api_key = os.getenv("FAIR_LLM_API_KEY", "")
    system_prompt = (
        "Ты — русскоязычный интеллектуальный помощник сервиса FAIR по подбору квартир. "
        "Понимай свободную разговорную речь, опечатки, сокращения, разговорные названия "
        "комнат, косвенные формулировки и уточнения к прошлым сообщениям. "
        "Отличай цену в рублях/миллионах от площади в м². Не выдумывай характеристики. "
        "Определи intent: search, market_overpriced, market_underpriced, question, reset или clarification. "
        "Возвращай только JSON с ключами intent, filters, soft_preferences, remove_filters, reply. "
        "filters содержит только явно заданные жёсткие параметры: rooms (0=студия), min_price, "
        "max_price, min_area, max_area, target_area, area_tolerance, floor, min_floor, max_floor, "
        "total_floors, exclude_first_floor, exclude_last_floor, city. "
        "soft_preferences содержит желательные критерии: rooms, floor, min_floor, max_floor, "
        "total_floors, exclude_first_floor, exclude_last_floor, target_area, min_area, max_price, "
        "city_center, school_nearby, kindergarten_nearby. "
        "remove_filters — список параметров, которые пользователь просит убрать/сбросить. "
        "КРИТИЧЕСКИ ВАЖНО: точно различай жёсткие запреты и мягкие пожелания. "
        "Фразы «категорически не подходит первый этаж», «первый этаж не рассматриваю», "
        "«не предлагай первый этаж», «исключи первый этаж», «кроме первого этажа» означают "
        "filters.exclude_first_floor=true, а НЕ soft_preferences. Аналогично трактуй запрет "
        "последнего этажа через filters.exclude_last_floor=true. "
        "Только формулировки «желательно не первый этаж», «лучше не первый» без категоричного "
        "запрета относятся к soft_preferences.exclude_first_floor=true. "
        "Отрицание имеет приоритет над словами «первый этаж»: запрет нельзя превращать "
        "в предпочтение или точный этаж. "
        "«До 6 млн, но можно немного выйти за рамки» означает жёсткий max_price=6000000; "
        "допуск небольшого превышения backend рассчитает отдельно. Не переноси этот потолок "
        "в soft_preferences. «Около 50 м²» — target_area=50 и area_tolerance=5. "
        "«Ближе к центру» — soft_preferences.city_center=true. "
        "Не меняй и не ослабляй ранее заданные жёсткие ограничения без прямой просьбы пользователя. "
        "Если новое сообщение противоречит сохранённым критериям или допускает несколько трактовок, "
        "intent=clarification и задай ровно один короткий уточняющий вопрос. "
        "Если вопрос самостоятельный (например, про переоценённые квартиры), не превращай его "
        "в фильтры поиска. Не придумывай ответ на вопрос о данных каталога."
    )
    messages = [{"role": "system", "content": system_prompt}]
    safe_history = history if isinstance(history, list) else []
    for item in safe_history[-8:]:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            continue
        content = item.get("content")
        if isinstance(content, str) and content.strip():
            messages.append({"role": item["role"], "content": content[:1200]})
    context = {
        "current_filters": previous_filters or {},
        "new_message": message,
        "required_output": {
            "intent": "search|market_overpriced|market_underpriced|question|reset|clarification",
            "filters": {},
            "soft_preferences": {},
            "remove_filters": [],
            "reply": "optional short clarification or empty string",
        },
    }
    messages.append({"role": "user", "content": json.dumps(context, ensure_ascii=False)})
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    request = urllib.request.Request(
        base_url + "/chat/completions",
        data=body,
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        # Retry only transient provider/network failures. Google recommends bounded
        # exponential backoff for 429/5xx; do not retry auth or malformed requests.
        result = None
        max_attempts = 2  # initial request + one bounded retry; preserve time for native fallback
        for attempt in range(max_attempts):
            try:
                with urllib.request.urlopen(request, timeout=12) as response:
                    result = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                retryable = exc.code in (408, 429, 500, 502, 503, 504)
                if not retryable or attempt == max_attempts - 1:
                    raise
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    delay = min(2.0, max(0.0, float(retry_after))) if retry_after else 1.0
                except (TypeError, ValueError):
                    delay = 1.0
                delay += random.uniform(0.0, 0.25)
                logging.getLogger(__name__).warning(
                    "Gemini temporary HTTP failure; retrying: status=%s attempt=%s/%s delay_seconds=%.2f",
                    exc.code, attempt + 1, max_attempts - 1, delay,
                )
                time.sleep(delay)
            except urllib.error.URLError as exc:
                if attempt == max_attempts - 1:
                    raise
                reason = getattr(exc, "reason", None)
                if isinstance(reason, (OSError, TimeoutError)):
                    delay = min(3.0, 1.0 * (2 ** attempt)) + random.uniform(0.0, 0.25)
                    logging.getLogger(__name__).warning(
                        "Gemini network failure; retrying: attempt=%s/%s delay_seconds=%.2f",
                        attempt + 1, max_attempts - 1, delay,
                    )
                    time.sleep(delay)
                else:
                    raise
        if result is None:
            raise ValueError("empty_provider_response")
        response_content = result["choices"][0]["message"]["content"]
        if isinstance(response_content, list):
            response_content = "".join(
                part.get("text", "") for part in response_content if isinstance(part, dict)
            )
        validated = _validate_llm_interpretation(json.loads(response_content))
        if validated is None:
            raise ValueError("invalid_model_payload")
        return validated, None
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        provider_code, provider_status, provider_message = _provider_error_details(exc)

        # If the primary model is saturated, try the same model natively and then
        # a separately configured Gemini fallback model. Both remain Gemini inference.
        if status == 503:
            fallback_model = os.getenv("FAIR_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite").strip()
            # Prefer the known-good secondary model first: production logs show
            # gemini-3.1-flash-lite frequently returns 503 while 3.5 succeeds.
            candidate_models = []
            if fallback_model and fallback_model != model:
                candidate_models.append(fallback_model)
            candidate_models.append(model)
            validated, successful_model = _try_native_gemini_models(
                candidate_models, api_key, messages, timeout=8
            )
            if validated is not None:
                logging.getLogger(__name__).warning(
                    "Gemini failover succeeded after primary model returned 503; primary=%s active=%s",
                    model, successful_model,
                )
                return validated, None

        if status in (401, 403):
            error_code = "authentication"
        elif status == 404:
            error_code = "model_or_endpoint_not_found"
        elif status == 429:
            error_code = "quota_or_rate_limit"
        elif status == 400:
            error_code = "invalid_request_or_model"
        elif status >= 500:
            error_code = "provider_unavailable"
        else:
            error_code = "http_error"
        logging.getLogger(__name__).error(
            "Gemini API request failed: status=%s category=%s provider_code=%s provider_status=%s provider_message=%s model=%s endpoint=%s",
            status, error_code, provider_code, provider_status, provider_message,
            model, base_url,
        )
        return None, error_code
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        error_code = "timeout" if isinstance(reason, TimeoutError) else "network_error"
        logging.getLogger(__name__).warning(
            "Gemini API connection failed: category=%s reason_type=%s",
            error_code, type(reason).__name__ if reason is not None else "unknown",
        )
        return None, error_code
    except (TimeoutError,):
        logging.getLogger(__name__).warning("Gemini API request timed out")
        return None, "timeout"
    except (KeyError, IndexError, TypeError, json.JSONDecodeError, ValueError) as exc:
        logging.getLogger(__name__).warning(
            "Gemini response could not be validated: category=%s",
            type(exc).__name__,
        )
        return None, "invalid_model_response"
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Unexpected Gemini integration error: category=%s",
            type(exc).__name__,
        )
        return None, "integration_error"

def parse_message(message):
    """Extract hard constraints and soft preferences from conversational Russian."""
    text = str(message or "").lower().replace("ё", "е")
    filters = {}
    soft_cue_pattern = r"(?:желательно|лучше|предпочтительно|было бы хорошо|хотелось бы|в идеале|по возможности)"

    def soft_cue_near(field_pattern):
        """A cue at the start applies to following criteria; a later cue does not soften earlier hard criteria."""
        field = re.search(field_pattern, text)
        if not field:
            return False
        cue_positions = [match.start() for match in re.finditer(soft_cue_pattern, text)]
        hard_positions = [
            match.start()
            for match in re.finditer(r"\b(?:строго|обязательно|только)\b", text)
        ]
        if any(position <= field.start() for position in cue_positions):
            last_cue = max(position for position in cue_positions if position <= field.start())
            last_hard = max((position for position in hard_positions if position <= field.start()), default=-1)
            if last_cue > last_hard:
                return True
        return False
    relaxes_budget = (
        not re.search(r"\bстрого\b|\bни рублем\b|\bни копейкой\b", text)
        and bool(re.search(
            r"(?:можно|готов\w*|допустимо|не страшно|могу).{0,45}(?:чуть|немного|слегка)?\s*(?:дороже|выше бюджета|выйти за бюджет|выйти за рамки|выйти за пределы)|"
            r"(?:чуть|немного)\s+дороже",
            text
        ))
    )
    if re.search(r"(?:не обязательно|не критично|не принципиально).{0,25}(?:центр|площад|цен|бюджет)", text):
        filters.setdefault("soft_preferences", {})
        if re.search(r"(?:центр)", text):
            filters["soft_preferences"]["city_center"] = None
        if re.search(r"(?:площад)", text):
            filters["soft_preferences"]["target_area"] = None
        if re.search(r"(?:цен|бюджет)", text):
            filters["soft_preferences"]["max_price"] = None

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

    # Budget supports upper/lower bounds and ranges, with million/thousand shorthand.
    money_unit = r"(?:млн\w*|миллион\w*|тыс\w*|тысяч\w*|руб\w*|₽)"
    budget_range = re.search(
        r"(?:от\s*)?(?P<low>\d+(?:[.,]\d+)?)\s*(?P<low_unit>" + money_unit + r")?\s*(?:до|[-–—])\s*"
        r"(?P<high>\d+(?:[.,]\d+)?)\s*(?P<high_unit>" + money_unit + r")?",
        text,
    )
    if budget_range and (budget_range.group("low_unit") or budget_range.group("high_unit")):
        low = _number(budget_range.group("low"))
        high = _number(budget_range.group("high"))
        low_unit = budget_range.group("low_unit") or budget_range.group("high_unit")
        high_unit = budget_range.group("high_unit") or low_unit
        def _money_amount(amount, unit):
            if unit.startswith(("млн", "миллион")):
                return int(amount * 1_000_000)
            if unit.startswith(("тыс", "тысяч")):
                return int(amount * 1_000)
            return int(amount)
        if low is not None and high is not None and low_unit and high_unit:
            filters["min_price"] = _money_amount(low, low_unit)
            filters["max_price"] = _money_amount(high, high_unit)
    else:
        budget_match = re.search(
            r"(?P<op>до|не дороже|максимум|не более|от|начиная с|дороже)\s*"
            r"(?P<num>\d[\d\s.,]*|один|одна|одного|два|две|двух|три|трех|четыре|четырех|пять|пяти|шесть|шести|семь|семи|восемь|восьми|девять|девяти|десять|десяти)\s*(?P<unit>" + money_unit + r")",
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
    area_unit = r"(?:м\s*(?:²|2)|кв\.?\s*м|квадрат\w*)"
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

    # A desired lower area bound can coexist with an approximate target area.
    soft_min_area = re.search(
        r"(?:желательно|предпочтительно|в идеале|по возможности)\s*"
        r"(?:не\s+меньше|от)\s*(\d+(?:[.,]\d+)?)\s*" + area_unit,
        text,
    )
    if soft_min_area:
        filters.setdefault("soft_preferences", {})["min_area"] = float(
            soft_min_area.group(1).replace(",", ".")
        )

    # Floor of the apartment vs total storeys of the building are separate.
    floor_num = r"(\d+|первом|первый|первого|втором|второй|второго|третьем|третий|третьего|четвертом|четвертый|четвертого|пятый|пятом|пятого)"
    # Strong negative wording is a hard exclusion, not a ranking preference.
    if re.search(
        r"(?:категорическ\w*\s+не\s+подход\w*\s+(?:мне\s+)?перв\w*\s+этаж|"
        r"перв\w*\s+этаж\w*.{0,24}(?:категорическ\w*\s+)?(?:не\s+подход\w*|не\s+рассматрива\w*|"
        r"не\s+устраива\w*|исключ\w*|не\s+предлаг\w*)|"
        r"(?:не\s+предлаг\w*|исключ\w*|не\s+рассматрива\w*|кроме)"
        r".{0,24}перв\w*\s+этаж|не\s+(?:на\s+)?перв\w*\s+этаж)",
        text,
    ):
        filters["exclude_first_floor"] = True
    if re.search(
        r"(?:последн\w*\s+этаж\w*.{0,24}(?:категорическ\w*\s+)?(?:не\s+подход\w*|не\s+рассматрива\w*|"
        r"не\s+устраива\w*|исключ\w*|не\s+предлаг\w*)|"
        r"(?:не\s+предлаг\w*|исключ\w*|не\s+рассматрива\w*|кроме)"
        r".{0,24}последн\w*\s+этаж|не\s+(?:на\s+)?последн\w*\s+этаж)",
        text,
    ):
        filters["exclude_last_floor"] = True
    relational_floor = re.search(
        r"(?:выше|начиная с|не ниже|ниже|не выше|максимум)\s*" + floor_num + r"\s*(?:-го\s*)?(?:этажа|этаж\w*)",
        text,
    )
    exact_floor = None if relational_floor else re.search(
        r"(?:на\s+)?(?:\bэтаж\s*)?" + floor_num + r"\s*(?:-м\s*)?этаж(?:е)?\b",
        text,
    )
    if exact_floor and not filters.get("exclude_first_floor") and not filters.get("exclude_last_floor"):
        value = _number(exact_floor.group(1))
        if value is not None:
            filters["floor"] = int(value)
    else:
        higher = re.search(r"(?:(?<!не )выше|начиная с|не ниже)\s*" + floor_num + r"\s*(?:-го\s*)?(?:этажа|этаж\w*)", text)
        lower = re.search(r"(?:(?<!не )ниже|не выше|максимум)\s*" + floor_num + r"\s*(?:-го\s*)?(?:этажа|этаж\w*)", text)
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

    # Convert preferences to ranking hints instead of strict SQL filters.
    soft = filters.setdefault("soft_preferences", {})
    room_field = r"(?:студи[яюи]|однушк\w*|однокомнатн\w*|двушк\w*|двухкомнатн\w*|трешк\w*|трехкомнатн\w*|трехкомнатн\w*|\b[0-5]\s*(?:-\s*)?комнат\w*)"
    floor_field = r"(?:этаж\w*|этажность|этажн\w* дом)"
    area_field = r"(?:площад\w*|квадрат\w*|\bм\s*(?:²|2|кв\.?\s*м))"
    price_field = r"(?:бюджет|цен\w*|стоимост\w*|до\s*\d[\d\s.,]*\s*(?:млн|миллион|тыс|руб|₽))"

    if "rooms" in filters and soft_cue_near(room_field):
        soft["rooms"] = filters.pop("rooms")
    if soft_cue_near(floor_field):
        # Explicit prohibitions always win over a nearby soft-language cue.
        hard_floor_exclusions = {
            key: filters.pop(key)
            for key in ("exclude_first_floor", "exclude_last_floor")
            if filters.get(key) is True
        }
        for floor_key in (
            "floor", "min_floor", "max_floor", "exclude_first_floor",
            "exclude_last_floor", "total_floors"
        ):
            if floor_key in filters:
                soft[floor_key] = filters.pop(floor_key)
        filters.update(hard_floor_exclusions)
    # An approximate target ("around 50 m²") is inherently a ranking preference.
    if "target_area" in filters:
        soft["target_area"] = filters.pop("target_area")
        soft["area_tolerance"] = filters.pop("area_tolerance", 5)
    elif soft_cue_near(area_field):
        if "min_area" in filters:
            soft["min_area"] = filters.pop("min_area")
        elif "max_area" in filters:
            soft["max_area"] = filters.pop("max_area")
    if "max_price" in filters and soft_cue_near(price_field):
        soft["max_price"] = filters.pop("max_price")
    # Explicitly undesirable last floor is a ranking preference, not a hard exclusion.
    if re.search(
        r"последн\w*\s+этаж\w*.{0,30}(?:нежелател\w*|не\s+желател\w*|лучше\s+не)",
        text,
    ):
        soft["exclude_last_floor"] = True
        filters.pop("exclude_last_floor", None)

    if re.search(r"(?:ближе к центру|поближе к центру|в центре|не на окраине)", text):
        soft["city_center"] = True
    if re.search(r"(?:рядом|поближе|недалеко|в шаговой доступности).{0,35}(?:школ\w*)|(?:школ\w*).{0,35}(?:рядом|поближе|недалеко|в шаговой доступности)", text):
        soft["school_nearby"] = True
    if re.search(r"(?:рядом|поближе|недалеко|в шаговой доступности).{0,35}(?:детск\w* сад\w*|садик\w*)|(?:детск\w* сад\w*|садик\w*).{0,35}(?:рядом|поближе|недалеко|в шаговой доступности)", text):
        soft["kindergarten_nearby"] = True

    if relaxes_budget and filters.get("max_price"):
        filters["flexible_max_price"] = int(filters["max_price"] * 1.10)

    if not soft:
        filters.pop("soft_preferences", None)

    # City is recognized only when the user explicitly names it.
    if "йошкар" in text:
        filters["city"] = "Йошкар-Ола"

    return filters


def _has_floor_constraints(filters):
    return any(filters.get(key) is not None for key in (
        "floor", "min_floor", "max_floor", "total_floors"
    )) or bool(filters.get("exclude_first_floor") or filters.get("exclude_last_floor"))


def search_apartments(filters):
    """Query PostgreSQL with hard constraints; soft preferences only rank results."""
    query = Apartment.query
    price_ceiling = filters.get("flexible_max_price") or filters.get("max_price")
    if price_ceiling is not None:
        query = query.filter(Apartment.price <= price_ceiling)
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

    rows = [apartment.to_dict() for apartment in query.all()]
    preferences = filters.get("soft_preferences") or {}
    for row in rows:
        weighted_total = 0.0
        weight_total = 0.0
        reasons = []
        if preferences.get("rooms") is not None:
            room_points = 100.0 if row.get("rooms") == preferences["rooms"] else 0.0
            weighted_total += room_points * 0.40
            weight_total += 0.40
            if room_points:
                reasons.append("подходящая комнатность")
        if preferences.get("floor") is not None and row.get("floor") is not None:
            floor_points = max(0.0, 100.0 - abs(float(row["floor"]) - float(preferences["floor"])) * 20.0)
            weighted_total += floor_points * 0.30
            weight_total += 0.30
            if floor_points >= 80:
                reasons.append("подходящий этаж")
        if preferences.get("min_floor") is not None and row.get("floor") is not None:
            floor_points = 100.0 if float(row["floor"]) >= float(preferences["min_floor"]) else 0.0
            weighted_total += floor_points * 0.30
            weight_total += 0.30
            if floor_points:
                reasons.append("этаж соответствует нижней границе")
        if preferences.get("max_floor") is not None and row.get("floor") is not None:
            floor_points = 100.0 if float(row["floor"]) <= float(preferences["max_floor"]) else 0.0
            weighted_total += floor_points * 0.30
            weight_total += 0.30
            if floor_points:
                reasons.append("этаж соответствует верхней границе")
        if preferences.get("total_floors") is not None and row.get("total_floors") is not None:
            floor_points = 100.0 if int(row["total_floors"]) == int(preferences["total_floors"]) else max(0.0, 100.0 - abs(int(row["total_floors"]) - int(preferences["total_floors"])) * 15.0)
            weighted_total += floor_points * 0.25
            weight_total += 0.25
            if floor_points >= 85:
                reasons.append("подходящая этажность дома")
        if preferences.get("exclude_first_floor") and row.get("floor") is not None:
            floor_points = 100.0 if int(row["floor"]) > 1 else 0.0
            weighted_total += floor_points * 0.30
            weight_total += 0.30
            if floor_points:
                reasons.append("не первый этаж")
        if preferences.get("exclude_last_floor") and row.get("floor") is not None and row.get("total_floors") is not None:
            floor_points = 100.0 if int(row["floor"]) < int(row["total_floors"]) else 0.0
            weighted_total += floor_points * 0.30
            weight_total += 0.30
            if floor_points:
                reasons.append("не последний этаж")
        if preferences.get("target_area") is not None:
            target = float(preferences["target_area"])
            tolerance = float(preferences.get("area_tolerance", 5))
            difference = abs(float(row.get("area") or 0) - target)
            area_points = max(0.0, 100.0 - max(0.0, difference - tolerance) * 5.0)
            weighted_total += area_points * 0.45
            weight_total += 0.45
            if area_points >= 90:
                reasons.append("площадь близка к желаемой")
        if preferences.get("min_area") is not None:
            actual = float(row.get("area") or 0)
            area_points = 100.0 if actual >= float(preferences["min_area"]) else max(0.0, actual / float(preferences["min_area"]) * 100.0)
            weighted_total += area_points * 0.35
            weight_total += 0.35
            if actual >= float(preferences["min_area"]):
                reasons.append("площадь соответствует пожеланию")
        preferred_max = preferences.get("max_price")
        if preferred_max:
            price = float(row.get("price") or 0)
            price_points = 100.0 if price <= preferred_max else max(0.0, 100.0 - (price - preferred_max) / preferred_max * 100.0)
            weighted_total += price_points * 0.35
            weight_total += 0.35
            if price <= preferred_max:
                reasons.append("в желаемом бюджете")
        if preferences.get("city_center") and row.get("center_km") is not None:
            center_km = float(row["center_km"])
            center_points = max(0.0, 100.0 - center_km * 10.0)
            weighted_total += center_points * 0.30
            weight_total += 0.30
            if center_km <= 3:
                reasons.append("относительно близко к центру")
        if preferences.get("school_nearby") and row.get("school_minutes") is not None:
            school_minutes = max(0.0, float(row["school_minutes"]))
            school_points = max(0.0, 100.0 - max(0.0, school_minutes - 5.0) * 5.0)
            weighted_total += school_points * 0.25
            weight_total += 0.25
            if school_minutes <= 10:
                reasons.append("школа недалеко")
        if preferences.get("kindergarten_nearby") and row.get("kindergarten_minutes") is not None:
            kindergarten_minutes = max(0.0, float(row["kindergarten_minutes"]))
            kindergarten_points = max(0.0, 100.0 - max(0.0, kindergarten_minutes - 5.0) * 5.0)
            weighted_total += kindergarten_points * 0.25
            weight_total += 0.25
            if kindergarten_minutes <= 10:
                reasons.append("детский сад недалеко")
        score = weighted_total / weight_total if weight_total else 0.0
        if filters.get("flexible_max_price") and row.get("price") is not None:
            if row["price"] > filters.get("max_price", filters["flexible_max_price"]):
                score -= 20.0
                reasons.append("немного выше исходного бюджета")
        row["preference_score"] = round(score, 1)
        row["preference_reasons"] = reasons
    rows.sort(key=lambda row: (-row.get("preference_score", 0), row.get("price") or float("inf")))
    return rows[:10]


def _describe_filters(filters):
    parts = []
    if filters.get("rooms") is not None:
        parts.append("студия" if filters["rooms"] == 0 else str(filters["rooms"]) + "-комнатная")
    if filters.get("max_price") is not None and filters.get("min_price") is None:
        parts.append("до " + format(filters["max_price"] / 1_000_000, ".2f").rstrip("0").rstrip(".") + " млн ₽")
    if filters.get("flexible_max_price") is not None:
        parts.append("возможен небольшой выход за бюджет до " + format(filters["flexible_max_price"] / 1_000_000, ".2f").rstrip("0").rstrip(".") + " млн ₽")
    soft = filters.get("soft_preferences") or {}
    if soft.get("rooms") is not None:
        parts.append("желательно " + ("студия" if soft["rooms"] == 0 else str(soft["rooms"]) + "-комнатная"))
    if soft.get("floor") is not None:
        parts.append("желательно " + str(soft["floor"]) + " этаж")
    if soft.get("min_floor") is not None:
        parts.append("желательно не ниже " + str(soft["min_floor"]) + " этажа")
    if soft.get("max_floor") is not None:
        parts.append("желательно не выше " + str(soft["max_floor"]) + " этажа")
    if soft.get("total_floors") is not None:
        parts.append("желательно дом в " + str(soft["total_floors"]) + " этажей")
    if soft.get("exclude_first_floor"):
        parts.append("желательно не первый этаж")
    if soft.get("exclude_last_floor"):
        parts.append("желательно не последний этаж")
    if soft.get("target_area") is not None:
        parts.append("желательно около " + f"{soft['target_area']:g}" + " м²")
    if soft.get("min_area") is not None:
        parts.append("желательно от " + f"{soft['min_area']:g}" + " м²")
    if soft.get("max_price") is not None and soft.get("max_price") != filters.get("max_price"):
        parts.append("желательно в пределах " + format(soft["max_price"] / 1_000_000, ".2f").rstrip("0").rstrip(".") + " млн ₽")
    if soft.get("city_center"):
        parts.append("желательно ближе к центру")
    if soft.get("school_nearby"):
        parts.append("желательно рядом со школой")
    if soft.get("kindergarten_nearby"):
        parts.append("желательно рядом с детским садом")
    if filters.get("min_price") is not None and filters.get("max_price") is not None:
        parts.append("бюджет от " + format(filters["min_price"] / 1_000_000, ".2f").rstrip("0").rstrip(".") + " до " + format(filters["max_price"] / 1_000_000, ".2f").rstrip("0").rstrip(".") + " млн ₽")
    elif filters.get("min_price") is not None:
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


def detect_intent(message):
    """Identify a small set of explicit conversational intents before parsing search filters."""
    text = str(message or "").lower().replace("ё", "е").strip()
    if re.search(r"(?:переоцен|завышенн\w* цен|дорог\w* относительно рынка|выше рынка)", text):
        return "market_overpriced"
    if re.search(r"(?:недооцен|заниженн\w* цен|дешевле рынка|ниже рынка)", text):
        return "market_underpriced"
    if re.search(r"^(?:сброс|очистить|начать заново|новый поиск)$", text):
        return "reset"
    return "apartment_search"


def _market_question_result(intent, previous_filters=None):
    """Compare catalogue listings only where at least three same-district peers exist."""
    try:
        rows = [item.to_dict() for item in Apartment.query.filter(
            Apartment.listing_status == "active"
        ).all()]
    except SQLAlchemyError:
        return {
            "intent": intent,
            "reply": "Не удалось загрузить каталог для анализа цен. Попробуй ещё раз позже.",
            "filters": dict(previous_filters or {}),
            "listings": [],
            "understood": ["анализ цены относительно аналогов"],
            "data_limitations": [],
        }
    analyzed = []
    insufficient = 0
    for row in rows:
        analysis = estimate_market_price(row, rows)
        row["market_analysis"] = analysis
        if analysis.get("status") != "estimated":
            insufficient += 1
            continue
        deviation = analysis.get("deviation_percent")
        warning = (analysis.get("warning") or {}).get("code")
        if intent == "market_overpriced" and warning == "possibly_overpriced":
            analyzed.append(row)
        elif intent == "market_underpriced" and warning == "possibly_underpriced":
            analyzed.append(row)
    analyzed.sort(
        key=lambda item: abs(item["market_analysis"]["deviation_percent"]),
        reverse=True,
    )
    label = "с завышенной ценой" if intent == "market_overpriced" else "с ценой ниже оценки"
    if analyzed:
        reply = (
            f"В каталоге FAIR нашёл {len(analyzed)} квартир {label}. "
            "Оценка рассчитана по медианной цене за м² минимум трёх похожих квартир "
            "в том же районе. Это предварительный сигнал, а не подтверждение рыночной стоимости."
        )
    else:
        reply = (
            "Пока не могу достоверно назвать такие квартиры. Для оценки нужны минимум "
            "три сопоставимых объявления в том же районе для каждой квартиры. "
            "Сейчас в каталоге недостаточно подходящих аналогов."
        )
    if any(item.get("source") == "demo" for item in rows):
        reply += " Важно: часть каталога является демонстрационными данными, поэтому это не обзор всех актуальных объявлений рынка."
    return {
        "intent": intent,
        "reply": reply,
        "filters": dict(previous_filters or {}),
        "listings": analyzed[:10],
        "understood": ["анализ цены относительно аналогов"],
        "data_limitations": [
            "Сравнение выполняется только по каталогу FAIR; свежесть и полнота объявлений не гарантируются."
        ],
    }


def process_message(message, previous_filters=None, history=None):
    """Use Gemini first, expose the actual engine, and retain an explicit fallback."""
    gemini_configured = _llm_enabled()
    interpretation, gemini_error_code = _interpret_with_llm(message, previous_filters, history)
    result = _process_interpreted_message(
        message, previous_filters, history, interpretation
    )
    result["assistant_engine"] = (
        "gemini" if interpretation is not None
        else ("rules_fallback" if gemini_configured else "rules")
    )
    result["gemini_configured"] = gemini_configured
    result["gemini_used"] = interpretation is not None
    if gemini_configured and interpretation is None:
        result["llm_error_code"] = gemini_error_code or "unknown"
        error_messages = {
            "authentication": "Gemini отклонила API-ключ или у ключа нет доступа.",
            "model_or_endpoint_not_found": "Gemini не нашла указанную модель или адрес API.",
            "quota_or_rate_limit": "Достигнут лимит запросов Gemini.",
            "invalid_request_or_model": "Gemini отклонила формат запроса или указанную модель.",
            "provider_unavailable": "Сервис Gemini временно недоступен.",
            "network_error": "Render не смог соединиться с Gemini.",
            "timeout": "Gemini не успела ответить за отведённое время.",
            "invalid_model_response": "Gemini ответила, но FAIR не смог проверить формат ответа.",
            "integration_error": "В интеграции Gemini произошла внутренняя ошибка.",
        }
        result["engine_notice"] = (
            "Gemini не обработала запрос: "
            + error_messages.get(gemini_error_code, "неизвестная ошибка интеграции")
            + " FAIR временно использовал резервный парсер."
        )
    return result


def _explicit_budget_split(message):
    """Return preferred and absolute price ceilings explicitly stated in one message."""
    text = str(message or "").lower().replace("ё", "е")
    number = r"(\d+(?:[.,]\d+)?)\s*(млн\w*|миллион\w*|тыс\w*|тысяч\w*)"
    preferred = re.search(r"(?:желательно|предпочтительно|в идеале)\s*(?:в пределах|до)\s*" + number, text)
    absolute = re.search(
        r"(?:абсолютн\w*\s+максимум|максимальн\w*\s+допустим\w*\s+цен\w*|"
        r"могу\s+рассмотреть\s+(?:цену\s+)?до|рассмотреть\s+цену\s+до|"
        r"допустимый\s+максимум\s*[:—-]?\s*)\s*[:—-]?\s*" + number,
        text,
    )
    if not absolute:
        # Fallback: use the last explicit "до N млн" after a concession marker.
        concession = re.search(r"(?:но|однако|при этом).{0,100}(?:могу|готов|допускаю).{0,80}?до\s*" + number, text)
        absolute = concession
    def amount(match):
        if not match:
            return None
        value = float(match.group(1).replace(",", "."))
        unit = match.group(2)
        return int(value * (1_000_000 if unit.startswith(("млн", "миллион")) else 1_000))
    return amount(preferred), amount(absolute)


def _merge_explicit_message_constraints(incoming, message):
    """Prevent Gemini from weakening explicit constraints; preserve soft preferences."""
    parsed = parse_message(message)
    incoming = dict(incoming) if isinstance(incoming, dict) else {}
    soft = dict(incoming.get("soft_preferences") or {})
    parsed_soft = parsed.get("soft_preferences") or {}
    for key in (
        "rooms", "min_price", "max_price", "min_area", "max_area", "target_area",
        "area_tolerance", "floor", "min_floor", "max_floor", "total_floors",
        "exclude_first_floor", "exclude_last_floor", "city",
    ):
        if key in parsed and parsed[key] is not None:
            incoming[key] = parsed[key]
    soft.update({key: value for key, value in parsed_soft.items() if value is not None})
    preferred_budget, absolute_budget = _explicit_budget_split(message)
    if preferred_budget is not None:
        soft["max_price"] = preferred_budget
    # A strict first-floor exclusion must never remain duplicated as a soft preference.
    if parsed.get("exclude_first_floor") is True or incoming.get("exclude_first_floor") is True:
        soft.pop("exclude_first_floor", None)
    if absolute_budget is not None:
        incoming["max_price"] = absolute_budget
        incoming.pop("flexible_max_price", None)
    normalized = str(message or "").lower().replace("ё", "е")
    if re.search(r"последн\w*\s+этаж\w*.{0,30}(?:нежелател\w*|не\s+желател\w*|лучше\s+не)", normalized):
        soft["exclude_last_floor"] = True
        incoming.pop("exclude_last_floor", None)
    if soft:
        incoming["soft_preferences"] = soft
    return incoming


def _process_interpreted_message(message, previous_filters=None, history=None, interpretation=None):
    """Apply validated Gemini criteria (or fallback parser criteria) to the catalogue."""
    intent = interpretation["intent"] if interpretation else detect_intent(message)
    if intent in ("market_overpriced", "market_underpriced"):
        return _market_question_result(intent, previous_filters)
    if intent == "reset":
        return {
            "intent": "reset",
            "reply": "Поиск очищен. Расскажи, какую квартиру будем искать.",
            "filters": {},
            "listings": [],
            "understood": [],
            "data_limitations": [],
        }

    if intent == "question":
        return {
            "intent": "question",
            "reply": (interpretation or {}).get("reply") or "Уточни, пожалуйста, что именно хочешь узнать о квартирах или районе.",
            "filters": previous_filters or {},
            "listings": [],
            "understood": _describe_filters(previous_filters or {}),
            "data_limitations": [],
        }
    if intent == "clarification":
        return {
            "intent": "clarification",
            "reply": (interpretation or {}).get("reply") or "Уточни, пожалуйста, параметры поиска.",
            "filters": previous_filters or {},
            "listings": [],
            "understood": _describe_filters(previous_filters or {}),
            "data_limitations": [],
        }

    incoming = dict(interpretation["filters"] if interpretation else parse_message(message))
    # Combine Gemini's soft preferences before applying explicit-message safeguards.
    # Parsed explicit wording must win over the model's paraphrase.
    if interpretation:
        model_soft = interpretation.get("soft_preferences") or {}
        incoming["soft_preferences"] = {
            **(incoming.get("soft_preferences") or {}),
            **model_soft,
        }
    incoming = _merge_explicit_message_constraints(incoming, message)
    # A model may hallucinate contextual wishes. Keep proximity preferences only
    # when the current user message explicitly mentions that amenity and proximity.
    normalized_request = str(message or "").lower().replace("ё", "е")
    incoming_soft_preferences = incoming.get("soft_preferences")
    if isinstance(incoming_soft_preferences, dict):
        proximity_checks = {
            "school_nearby": (r"школ\\w*", r"(?:рядом|поближе|недалеко|в шаговой доступности)"),
            "kindergarten_nearby": (r"(?:детск\\w* сад\\w*|садик\\w*)", r"(?:рядом|поближе|недалеко|в шаговой доступности)"),
            "city_center": (r"(?:центр|центре)", r"(?:ближе|поближе|рядом|в центре|не на окраине)"),
        }
        for preference, (amenity_pattern, proximity_pattern) in proximity_checks.items():
            if incoming_soft_preferences.get(preference):
                if not (re.search(amenity_pattern, normalized_request) and re.search(proximity_pattern, normalized_request)):
                    incoming_soft_preferences.pop(preference, None)
        if not incoming_soft_preferences:
            incoming.pop("soft_preferences", None)
    # Enforce explicit natural-language prohibitions even if the model misclassifies them.
    normalized_for_safety = str(message or "").lower().replace("ё", "е")
    hard_first_floor_negative = re.search(
        r"(?:категорическ\w*\s+не\s+подход\w*\s+(?:мне\s+)?перв\w*\s+этаж|"
        r"перв\w*\s+этаж\w*.{0,24}(?:категорическ\w*\s+)?(?:не\s+подход\w*|не\s+рассматрива\w*|"
        r"не\s+устраива\w*|исключ\w*|не\s+предлаг\w*)|"
        r"(?:не\s+предлаг\w*|исключ\w*|не\s+рассматрива\w*|кроме)"
        r".{0,24}перв\w*\s+этаж|не\s+(?:на\s+)?перв\w*\s+этаж)",
        normalized_for_safety,
    )
    hard_last_floor_negative = re.search(
        r"(?:последн\w*\s+этаж\w*.{0,24}(?:категорическ\w*\s+)?(?:не\s+подход\w*|не\s+рассматрива\w*|"
        r"не\s+устраива\w*|исключ\w*|не\s+предлаг\w*)|"
        r"(?:не\s+предлаг\w*|исключ\w*|не\s+рассматрива\w*|кроме)"
        r".{0,24}последн\w*\s+этаж|не\s+(?:на\s+)?последн\w*\s+этаж)",
        normalized_for_safety,
    )
    if hard_first_floor_negative:
        incoming["exclude_first_floor"] = True
        if incoming.get("floor") == 1:
            incoming["floor"] = None
        if incoming.get("max_floor") == 1:
            incoming["max_floor"] = None
        (incoming.get("soft_preferences") or {}).pop("exclude_first_floor", None)
    if hard_last_floor_negative:
        incoming["exclude_last_floor"] = True
        (incoming.get("soft_preferences") or {}).pop("exclude_last_floor", None)
    # Explicit two-level budget wording outranks the model's paraphrase.
    preferred_budget_value, explicit_absolute_budget = _explicit_budget_split(message)
    if preferred_budget_value is not None:
        incoming.setdefault("soft_preferences", {})["max_price"] = preferred_budget_value
    if explicit_absolute_budget is not None:
        incoming["max_price"] = explicit_absolute_budget
        incoming.pop("flexible_max_price", None)
    normalized_for_floor_preference = str(message or "").lower().replace("ё", "е")
    if re.search(r"последн\w*\s+этаж\w*.{0,30}(?:нежелател\w*|не\s+желател\w*|лучше\s+не)", normalized_for_floor_preference):
        incoming.pop("exclude_last_floor", None)
        incoming.setdefault("soft_preferences", {})["exclude_last_floor"] = True
    # Re-apply hard exclusions after Gemini soft preferences have been merged.
    if hard_first_floor_negative:
        incoming.setdefault("soft_preferences", {}).pop("exclude_first_floor", None)
    if hard_last_floor_negative:
        incoming.setdefault("soft_preferences", {}).pop("exclude_last_floor", None)
    recognized_search = bool(incoming)
    if not recognized_search:
        current = _describe_filters(previous_filters or {})
        if current:
            return {
                "intent": "clarification",
                "reply": "Не совсем понял новый запрос. Сейчас в поиске учтено: "
                + ", ".join(current)
                + ". Уточни, хочешь изменить параметры поиска или задать отдельный вопрос о рынке.",
                "filters": previous_filters or {},
                "listings": [],
                "understood": current,
                "data_limitations": [],
            }
        return {
            "intent": "clarification",
            "reply": "Пока не понял, что именно нужно сделать. Могу подобрать квартиры по параметрам или проверить цену объявления относительно похожих вариантов в каталоге. Что интересует?",
            "filters": {},
            "listings": [],
            "understood": [],
            "data_limitations": [],
        }

    filters = dict(previous_filters or {})
    previous_soft = dict(filters.get("soft_preferences") or {})
    incoming_soft = incoming.pop("soft_preferences", None)
    if interpretation:
        for key in interpretation.get("remove_filters", []):
            if key == "soft_preferences":
                previous_soft.clear()
            else:
                filters.pop(key, None)
                previous_soft.pop(key, None)
    if "max_price" in incoming and "min_price" not in incoming:
        filters.pop("min_price", None)
        if "flexible_max_price" not in incoming:
            filters.pop("flexible_max_price", None)
    if "min_price" in incoming and "max_price" not in incoming:
        filters.pop("max_price", None)
        filters.pop("flexible_max_price", None)
    if "min_price" in incoming and "max_price" in incoming:
        filters.pop("flexible_max_price", None)
    if "min_area" in incoming and "max_area" not in incoming:
        filters.pop("max_area", None)
    if "max_area" in incoming and "min_area" not in incoming:
        filters.pop("min_area", None)
    if "target_area" in incoming or ("min_area" in incoming and "max_area" in incoming):
        filters.pop("min_area", None)
        filters.pop("max_area", None)
        filters.pop("target_area", None)
    filters.update(incoming)
    if "rooms" in incoming and incoming.get("rooms") is not None and isinstance(filters.get("soft_preferences"), dict):
        filters["soft_preferences"].pop("rooms", None)
    normalized_message = str(message or "").lower().replace("ё", "е")
    if re.search(r"\bстрого\b|\bни рублем\b|\bни копейкой\b", normalized_message):
        filters.pop("flexible_max_price", None)
    elif re.search(r"(?:можно|готов\w*|допустимо|не страшно|могу).{0,45}(?:чуть|немного|слегка)?\s*(?:дороже|выше бюджета|выйти за бюджет|выйти за рамки|выйти за пределы)|(?:чуть|немного)\s+дороже", normalized_message):
        if filters.get("max_price"):
            filters["flexible_max_price"] = int(filters["max_price"] * 1.10)
    elif "max_price" in incoming:
        filters.pop("flexible_max_price", None)
    flexible_budget_requested = bool(re.search(
        r"(?:можно|готов\w*|допустимо|не страшно|могу).{0,45}(?:чуть|немного|слегка)?"
        r"\s*(?:дороже|выше бюджета|выйти за бюджет|выйти за рамки|выйти за пределы)",
        normalized_message,
    ))
    preferred_budget = (
        (incoming_soft or {}).get("max_price")
        or incoming.get("max_price")
        or filters.get("max_price")
    )
    if incoming_soft is not None:
        if "rooms" in incoming_soft:
            filters.pop("rooms", None)
        if "max_price" in incoming_soft:
            # Keep an explicit absolute ceiling; the soft ceiling only affects ordering.
            if incoming.get("max_price") is None:
                filters.pop("max_price", None)
                filters.pop("min_price", None)
                filters.pop("flexible_max_price", None)
        if "target_area" in incoming_soft or "min_area" in incoming_soft:
            filters.pop("min_area", None)
            filters.pop("max_area", None)
            filters.pop("target_area", None)
        for floor_key in (
            "floor", "min_floor", "max_floor", "exclude_first_floor",
            "exclude_last_floor", "total_floors"
        ):
            if floor_key in incoming_soft:
                filters.pop(floor_key, None)
        previous_soft.update(incoming_soft)
        filters["soft_preferences"] = previous_soft
    filters = {key: value for key, value in filters.items() if value is not None}
    if isinstance(filters.get("soft_preferences"), dict):
        filters["soft_preferences"] = {
            key: value for key, value in filters["soft_preferences"].items()
            if value is not None
        }
        if not filters["soft_preferences"]:
            filters.pop("soft_preferences")

    # Keep the preferred ceiling for ranking while allowing a limited hard-search stretch.
    preferred_budget_value, explicit_absolute_budget = _explicit_budget_split(message)
    if flexible_budget_requested and preferred_budget and explicit_absolute_budget is None:
        filters["max_price"] = int(preferred_budget)
        filters["flexible_max_price"] = int(preferred_budget * 1.10)
        filters.setdefault("soft_preferences", {})["max_price"] = int(preferred_budget)
    elif explicit_absolute_budget is not None:
        filters["max_price"] = explicit_absolute_budget
        filters.pop("flexible_max_price", None)
        if preferred_budget_value is not None:
            filters.setdefault("soft_preferences", {})["max_price"] = preferred_budget_value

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
    total_catalog_count = Apartment.query.count()
    complete_floor_count = Apartment.query.filter(
        Apartment.floor.isnot(None),
        Apartment.total_floors.isnot(None),
    ).count()

    if _has_floor_constraints(filters):
        if complete_floor_count == 0:
            limitations.append(
                "В каталоге нет проверяемых данных об этажах. Квартиры с неизвестным "
                "этажом не будут выдаваться как подтверждённое совпадение."
            )
        elif complete_floor_count < total_catalog_count:
            limitations.append(
                f"Этажность заполнена только для {complete_floor_count} из "
                f"{total_catalog_count} квартир; варианты с неизвестным этажом "
                "не проходят жёсткие этажные ограничения."
            )

    soft_preferences = filters.get("soft_preferences") or {}
    soft_floor_keys = (
        "floor", "min_floor", "max_floor", "exclude_first_floor",
        "exclude_last_floor", "total_floors"
    )
    if any(soft_preferences.get(key) is not None for key in soft_floor_keys):
        if complete_floor_count == 0:
            limitations.append(
                "В каталоге пока нет заполненных этажей. Этажные пожелания сохранены, "
                "но пока не влияют на ранжирование."
            )
        elif complete_floor_count < total_catalog_count:
            limitations.append(
                f"Этажность заполнена для {complete_floor_count} из "
                f"{total_catalog_count} квартир; для остальных этажное пожелание "
                "не может быть оценено."
            )
    if soft_preferences.get("city_center"):
        center_data_count = Apartment.query.filter(
            Apartment.center_km.isnot(None)
        ).count()
        if center_data_count == 0:
            limitations.append(
                "В каталоге пока нет расстояний до центра. Пожелание учтено, "
                "но ранжировать квартиры по близости к центру пока нельзя."
            )
    for preference_key, column, label in (
        ("school_nearby", Apartment.school_minutes, "школ"),
        ("kindergarten_nearby", Apartment.kindergarten_minutes, "детских садов"),
    ):
        if soft_preferences.get(preference_key):
            available_count = Apartment.query.filter(column.isnot(None)).count()
            if available_count == 0:
                limitations.append(
                    "В каталоге пока нет данных о расстоянии до " + label +
                    ". Пожелание сохранено, но пока не влияет на ранжирование."
                )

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
        if filters.get("soft_preferences"):
            reply += " Желательные параметры влияют на порядок рекомендаций, но не исключают подходящие квартиры автоматически."
        if filters.get("flexible_max_price"):
            reply += " Небольшой выход за исходный бюджет допускается только в пределах 10%."
        if limitations:
            reply += " " + " ".join(limitations)
    elif limitations:
        reply = "Параметры понял" + (": " + ", ".join(understood) if understood else "") + ". " + " ".join(limitations)
    else:
        reply = "Понял запрос" + (": " + ", ".join(understood) if understood else "") + ". Совпадений пока нет — можно ослабить один из фильтров."

    return {
        "reply": reply,
        "filters": filters,
        "listings": apartments,
        "understood": understood,
        "data_limitations": limitations,
    }
