"""Evidence-grounded Gemini assessment of a property's surrounding area."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any


_REPORT_CACHE_TTL = 7 * 24 * 60 * 60
_report_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_report_cache_lock = threading.Lock()


def _clean_list(value: Any, limit: int = 5) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip()[:420] for item in value[:limit] if isinstance(item, str) and item.strip()]


def analyze_neighborhood_with_gemini(address: str, geo_data: dict[str, Any]) -> dict[str, Any]:
    """Score only what the supplied POI and review evidence can support."""
    api_key = os.getenv("FAIR_LLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Gemini не настроена: на сервере отсутствует FAIR_LLM_API_KEY.")

    safe_geo = {
        "location": geo_data.get("location") or {},
        "radius_m": geo_data.get("radius_m"),
        "education_radius_m": geo_data.get("education_radius_m"),
        "total": geo_data.get("total", 0),
        "counts": geo_data.get("counts") or {},
        "places": [],
        "review_signals": geo_data.get("review_signals") or {},
        "source": geo_data.get("source") or "OpenStreetMap",
        "methodology": geo_data.get("methodology") or {},
    }
    for place in (geo_data.get("places") or [])[:100]:
        if not isinstance(place, dict):
            continue
        item = {
            key: place.get(key)
            for key in ("name", "category", "distance_m", "address", "osm_url")
            if place.get(key) is not None
        }
        reviews = place.get("reviews")
        if isinstance(reviews, dict):
            item["reviews"] = {
                key: reviews.get(key)
                for key in ("rating", "review_count", "source")
                if reviews.get(key) is not None
            }
            review_items = reviews.get("items")
            if isinstance(review_items, list):
                item["reviews"]["items"] = [
                    {
                        key: review.get(key)
                        for key in ("text", "rating", "reviewer", "date", "owner_reply", "source", "verified")
                        if review.get(key) is not None and review.get(key) != ""
                    }
                    for review in review_items[:5]
                    if isinstance(review, dict) and str(review.get("text") or "").strip()
                ]
        safe_geo["places"].append(item)

    context = {"address": address[:300], "neighborhood_evidence": safe_geo}
    cache_key = hashlib.sha256(
        json.dumps(context, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    now = time.time()
    with _report_cache_lock:
        cached = _report_cache.get(cache_key)
        if cached and now - cached[0] < _REPORT_CACHE_TTL:
            return dict(cached[1])
        if cached:
            _report_cache.pop(cache_key, None)

    model = os.getenv("FAIR_LLM_NEIGHBORHOOD_MODEL", os.getenv("FAIR_LLM_MODEL", "gemini-3.1-flash-lite")).strip()
    fallback_model = os.getenv("FAIR_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite").strip()
    base_url = os.getenv(
        "FAIR_LLM_BASE_URL",
        "https://generativelanguage.googleapis.com/v1beta/openai",
    ).rstrip("/")

    system = (
        "Ты — независимый аналитик городской среды сервиса FAIR. Оцени окружение указанного дома "
        "по переданным структурированным данным. Отвечай только по-русски и верни только JSON. "
        "Не выдумывай объекты, отзывы, безопасность, экологию, шум, преступность, пробки, состояние "
        "дворов или качество дорог: этих фактов может не быть в источниках. Отсутствие объекта в "
        "OpenStreetMap не доказывает его отсутствие на местности. Расстояния distance_m — по прямой, "
        "а не время пешком. Не называй близкий объект доступным пешком без маршрута. "
        "Отзывы и рейтинги относятся только к конкретным организациям, не ко всему району. "
        "Если в данных есть reviews.items[].text, анализируй только эти реальные тексты: выделяй повторяющиеся "
        "плюсы и проблемы, учитывай даты, оценки и размер выборки, не обобщай один отзыв на весь район. "
        "Если текстов нет, не имитируй анализ тональности и явно укажи, что доступны только агрегированные рейтинги. "
        "Не делай вывод о безопасности по отзывам о магазинах/кафе. Используй прозрачную рубрику: 90-100 — очень сильная подтверждённая "
        "обеспеченность; 75-89 — хорошая; 60-74 — приемлемая; 40-59 — ограниченная; 0-39 — слабая. "
        "Оценки категорий должны учитывать количество объектов, их расстояние и достоверность данных. "
        "Если данных мало, снижай confidence и не маскируй неопределённость высоким баллом. "
        "overall_score — взвешенное обобщение доступности повседневных услуг, образования, медицины, "
        "транспорта, торговли и отдыха; не включай субъективную безопасность. Верни JSON с полями: "
        "overall_score (integer 0..100 или null), label (короткая характеристика), summary (2-4 "
        "предложения), category_scores (объект с infrastructure, transport, education, healthcare, "
        "shopping, food, recreation; каждое значение integer 0..100 или null), strengths (массив до 5), "
        "limitations (массив до 5), review_insights (массив до 4), recommendations (массив до 4), "
        "confidence (low|medium|high), confidence_reason (строка), data_gaps (массив до 5). "
        "Каждый вывод должен опираться на факты из JSON. Не добавляй Markdown."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False, default=str)},
    ]

    def request_model(candidate: str) -> dict[str, Any]:
        body = json.dumps({
            "model": candidate,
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
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
        text = payload["choices"][0]["message"]["content"]
        if isinstance(text, list):
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("Gemini вернула неожиданный формат оценки района.")
        return parsed

    try:
        try:
            result = request_model(model)
        except urllib.error.HTTPError as exc:
            if exc.code not in (404, 429, 500, 502, 503, 504) or not fallback_model or fallback_model == model:
                raise
            result = request_model(fallback_model)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Gemini временно недоступна. Попробуйте ещё раз.") from exc
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RuntimeError("Gemini отклонила API-ключ. Проверьте FAIR_LLM_API_KEY.") from exc
        if exc.code == 429:
            raise RuntimeError("Достигнут лимит запросов Gemini. Попробуйте позже.") from exc
        raise RuntimeError("Gemini не смогла оценить район. Попробуйте позже.") from exc
    except (KeyError, IndexError, TypeError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError("Gemini вернула некорректный формат оценки района.") from exc

    def clean_score(value: Any) -> int | None:
        try:
            score = int(value) if value is not None else None
            return score if score is not None and 0 <= score <= 100 else None
        except (TypeError, ValueError):
            return None

    raw_scores = result.get("category_scores")
    if not isinstance(raw_scores, dict):
        raw_scores = {}
    category_scores = {
        key: clean_score(raw_scores.get(key))
        for key in ("infrastructure", "transport", "education", "healthcare", "shopping", "food", "recreation")
    }
    # Never turn missing map coverage into a negative or positive score.
    counts = safe_geo.get("counts") or {}
    category_evidence = {
        "infrastructure": sum(int(value or 0) for value in counts.values()) > 0,
        "transport": int(counts.get("Остановки", 0) or 0) > 0,
        "education": int(counts.get("Образование", 0) or 0) > 0,
        "healthcare": int(counts.get("Медицина", 0) or 0) > 0,
        "shopping": int(counts.get("Магазины", 0) or 0) > 0,
        "food": int(counts.get("Питание", 0) or 0) > 0,
        "recreation": int(counts.get("Спорт", 0) or 0) > 0,
    }
    for key, has_evidence in category_evidence.items():
        if not has_evidence:
            category_scores[key] = None
    has_any_evidence = any(category_evidence.values())
    overall_score = clean_score(result.get("overall_score")) if has_any_evidence else None
    review_signals = safe_geo.get("review_signals") or {}
    review_insights = _clean_list(result.get("review_insights"), 4)
    if not int(review_signals.get("review_texts_count", 0) or 0):
        review_insights = []
    confidence = result.get("confidence")
    if confidence not in ("low", "medium", "high"):
        confidence = "low"

    report = {
        "overall_score": overall_score,
        "label": str(result.get("label") or "Недостаточно данных")[:100],
        "summary": str(result.get("summary") or "")[:1600],
        "category_scores": category_scores,
        "strengths": _clean_list(result.get("strengths")),
        "limitations": _clean_list(result.get("limitations")),
        "review_insights": review_insights,
        "review_evidence_count": int(review_signals.get("review_texts_count", 0) or 0),
        "recommendations": _clean_list(result.get("recommendations"), 4),
        "confidence": confidence,
        "confidence_reason": str(result.get("confidence_reason") or "")[:600],
        "data_gaps": _clean_list(result.get("data_gaps")),
        "engine": "gemini",
        "generated_at": int(time.time()),
        "cache_ttl_seconds": _REPORT_CACHE_TTL,
    }
    with _report_cache_lock:
        if len(_report_cache) >= 512:
            oldest = min(_report_cache, key=lambda key: _report_cache[key][0])
            _report_cache.pop(oldest, None)
        _report_cache[cache_key] = (time.time(), report)
    return dict(report)
