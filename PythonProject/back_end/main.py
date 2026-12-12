from flask import Flask, jsonify, request, send_from_directory

from recommendations import rank_properties
from listing_preparation import prepare_search_listings
from property_scoring import filter_by_budget, score_listing_features, estimate_market_price
from demo_dataset import parse_apartment_text_content

from pathlib import Path
from assistant_service import process_message
from apartment_ai_service import analyze_apartment_with_gemini, analyze_apartment_comparison_with_gemini
from database import db, init_database
from neighborhood_service import analyze_neighborhood, NeighborhoodServiceError
from neighborhood_ai_service import analyze_neighborhood_with_gemini
from listing_metadata import validate_listing_metadata

from apartment_model import Apartment
from sqlalchemy.exc import SQLAlchemyError
from uuid import uuid4
from math import radians, sin, cos, asin, sqrt
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone



# Географический центр FAIR: Дом Правительства Республики Марий Эл,
# Ленинский проспект, 29, Йошкар-Ола.
GOVERNMENT_CENTER = (56.6307, 47.8848)
GEO_EDUCATION_RADIUS_M = 500
NEIGHBORHOOD_CACHE_TTL = timedelta(days=14)
NEIGHBORHOOD_FETCH_WORKERS = 12


def _distance_to_government_center_km(latitude, longitude):
    """Расстояние по прямой от координат дома до Дома Правительства, км."""
    if latitude is None or longitude is None:
        return None
    try:
        lat1, lon1 = radians(float(latitude)), radians(float(longitude))
        lat2, lon2 = radians(GOVERNMENT_CENTER[0]), radians(GOVERNMENT_CENTER[1])
    except (TypeError, ValueError):
        return None
    dlat, dlon = lat2 - lat1, lon2 - lon1
    haversine = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return round(6371.0088 * 2 * asin(sqrt(haversine)), 3)


FRONTEND_DIR = Path(__file__).resolve().parent.parent / 'front_end'
app = Flask(
    __name__,
    static_folder=str(FRONTEND_DIR / 'assets'),
    static_url_path='/assets'
)
init_database(app)


@app.after_request
def prevent_stale_market_statistics(response):
    # The analytics page and market index must always be fetched fresh.
    if request.path in ("/", "/api/market-stats"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.route('/api/database/check')
def database_check():
    from sqlalchemy import text

    try:
        with db.engine.connect() as connection:
            connection.execute(text("SELECT 1"))

        return jsonify({
            "status": "success",
            "message": "Подключение к PostgreSQL работает!"
        })

    except Exception:
        app.logger.exception("Ошибка подключения к PostgreSQL")
        return jsonify({
            "status": "error",
            "message": "Не удалось подключиться к базе данных."
        }), 500


@app.route('/')
def home():
    return send_from_directory(FRONTEND_DIR, 'index.html')



@app.route('/templates/<path:filename>')
def page_templates(filename):
    """Отдаёт страницы для iframe (ассистент и карта)."""
    return send_from_directory(FRONTEND_DIR / 'templates', filename)



@app.route('/api/market-stats')
def market_stats():
    """Return the committed Restate snapshot; no live polling or external request."""
    import json

    snapshot_path = Path(__file__).resolve().parent / "market_stats_snapshot.json"
    try:
        with snapshot_path.open("r", encoding="utf-8") as snapshot_file:
            snapshot = json.load(snapshot_file)
    except (OSError, json.JSONDecodeError):
        app.logger.exception("Could not read the committed market statistics snapshot")
        return jsonify({"error": "Сохранённый срез статистики недоступен."}), 500

    return jsonify(snapshot)


@app.route('/api/neighborhood/analyze', methods=['POST'])
def neighborhood_analyze():
    """Получает районную аналитику через отдельный Geo-сервис."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ожидается JSON-объект."}), 400
    address = payload.get("address")
    if not isinstance(address, str) or len(address.strip()) < 4:
        return jsonify({"error": "Введите полный адрес: город, улица и номер дома."}), 400
    if len(address) > 300:
        return jsonify({"error": "Адрес слишком длинный."}), 400
    try:
        return jsonify(analyze_neighborhood(address.strip()))
    except NeighborhoodServiceError as exc:
        return jsonify({"error": str(exc)}), exc.status_code


@app.route('/api/neighborhood/report', methods=['POST'])
def neighborhood_report():
    """Build a factual neighborhood dossier and ask Gemini to score it."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ожидается JSON-объект."}), 400
    address = payload.get("address")
    if not isinstance(address, str) or len(address.strip()) < 4:
        return jsonify({"error": "Введите полный адрес: город, улица и номер дома."}), 400
    if len(address) > 300:
        return jsonify({"error": "Адрес слишком длинный."}), 400
    normalized_address = address.strip()
    try:
        geo_data = analyze_neighborhood(normalized_address)
        report = analyze_neighborhood_with_gemini(normalized_address, geo_data)
        return jsonify({
            "address": normalized_address,
            "location": geo_data.get("location"),
            "report": report,
            "geo_data": geo_data,
            "sources": {
                "geodata": geo_data.get("source", "OpenStreetMap"),
                "reviews": (geo_data.get("review_signals") or {}).get("source"),
                "review_status": (geo_data.get("review_signals") or {}).get("status", "unavailable"),
            },
        }), 200
    except NeighborhoodServiceError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception:
        app.logger.exception("FAIR neighborhood Gemini report failed")
        return jsonify({"error": "Не удалось сформировать оценку района."}), 500




@app.route('/api/apartments/compare-ai', methods=['POST'])
def apartments_compare_ai():
    """Gemini explains differences between two to four locally saved listing snapshots."""
    payload = request.get_json(silent=True) or {}
    apartments = payload.get("apartments")
    preferences = payload.get("preferences", {})
    if not isinstance(apartments, list) or not 2 <= len(apartments) <= 4:
        return jsonify({"error": "Для сравнения выберите от двух до четырёх квартир."}), 400
    if not isinstance(preferences, dict):
        return jsonify({"error": "Некорректные пожелания покупателя."}), 400
    if any(not isinstance(item, dict) or item.get("id") is None for item in apartments):
        return jsonify({"error": "В списке сравнения есть некорректная карточка квартиры."}), 400
    try:
        return jsonify(analyze_apartment_comparison_with_gemini(apartments, preferences)), 200
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception:
        app.logger.exception("FAIR Gemini apartment comparison failed")
        return jsonify({"error": "Не удалось сравнить выбранные квартиры."}), 500


@app.route('/api/apartments/<string:apartment_id>/ai-analysis', methods=['POST'])
def apartment_ai_analysis(apartment_id):
    """Gemini evaluates one active listing against the buyer's current preferences."""
    payload = request.get_json(silent=True) or {}
    preferences = payload.get("preferences", {})
    if not isinstance(preferences, dict):
        return jsonify({"error": "Некорректные пожелания покупателя."}), 400
    try:
        # Resolve only active rows. Catalogue cards normally send the DB id,
        # but imported cards may also carry a source ID or listing URL.
        apartment = Apartment.query.filter_by(
            id=apartment_id, listing_status="active"
        ).first()

        source_id = payload.get("source_id")
        listing_url = payload.get("listing_url")
        if apartment is None and hasattr(Apartment, "source_id"):
            candidates = [apartment_id, source_id]
            for candidate in candidates:
                if candidate is None or not str(candidate).strip():
                    continue
                apartment = Apartment.query.filter_by(
                    source_id=str(candidate), listing_status="active"
                ).first()
                if apartment is not None:
                    break

        if apartment is None and isinstance(listing_url, str) and listing_url.strip():
            apartment = Apartment.query.filter_by(
                listing_url=listing_url.strip(), listing_status="active"
            ).first()

        if apartment is None:
            app.logger.warning(
                "FAIR AI analysis listing not found: path_id=%s source_id=%s listing_url_present=%s",
                apartment_id, source_id, bool(listing_url)
            )
            return jsonify({"error": "Активная квартира не найдена. Обновите каталог и попробуйте снова."}), 404
        row = apartment.to_dict()
        row["neighborhood_data"] = apartment.neighborhood_data
        row["neighborhood_checked_at"] = (
            apartment.neighborhood_checked_at.isoformat()
            if apartment.neighborhood_checked_at else None
        )
        row["center_km"] = _distance_to_government_center_km(
            apartment.latitude, apartment.longitude
        )
        catalog = [
            item.to_dict() for item in Apartment.query.filter(
                Apartment.listing_status == "active",
                Apartment.city == apartment.city,
            ).all()
        ]
        market_analysis = estimate_market_price(row, catalog)
        result = analyze_apartment_with_gemini(row, market_analysis, preferences)
        return jsonify({
            "apartment_id": apartment_id,
            "analysis": result,
            "market_analysis": market_analysis,
        }), 200
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except SQLAlchemyError:
        app.logger.exception("FAIR apartment AI analysis database failure")
        return jsonify({"error": "Не удалось получить данные квартиры из базы."}), 500
    except Exception:
        app.logger.exception("FAIR apartment AI analysis failed")
        return jsonify({"error": "Не удалось выполнить ИИ-анализ квартиры."}), 500


@app.route('/api/assistant/chat', methods=['POST'])
def assistant_chat():
    """Принимает сообщение и возвращает ответ ассистента."""

    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify({"error": "Ожидается JSON-объект."}), 400

    message = payload.get("message")
    filters = payload.get("filters", {})
    history = payload.get("history", [])

    if not isinstance(message, str) or not message.strip():
        return jsonify({"error": "Введите сообщение."}), 400

    if len(message) > 2000:
        return jsonify({"error": "Сообщение слишком длинное."}), 400

    if not isinstance(filters, dict):
        return jsonify({"error": "Некорректные параметры поиска."}), 400
    if not isinstance(history, list) or len(history) > 12:
        return jsonify({"error": "Некорректная история диалога."}), 400
    safe_history = [
        {"role": item.get("role"), "content": item.get("content", "")[:1200]}
        for item in history
        if isinstance(item, dict)
        and item.get("role") in ("user", "assistant")
        and isinstance(item.get("content"), str)
    ]

    try:
        result = process_message(message, filters, safe_history)
        return jsonify(result)

    except (TypeError, ValueError) as exc:
        app.logger.exception("Ошибка обработки сообщения")
        return jsonify({
            "error": "Не удалось обработать сообщение."
        }), 500


@app.route('/api/recommendations/rank', methods=['POST'])
def recommendations_rank():
    """Принимает профиль приоритетов и нормализованные оценки объявлений."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ожидается JSON-объект."}), 400

    profile = payload.get('profile')
    properties = payload.get('properties')
    if not isinstance(profile, dict) or not isinstance(profile.get('priorities'), dict):
        return jsonify({"error": "В profile должен быть объект priorities."}), 400
    if not isinstance(properties, list):
        return jsonify({"error": "В properties должен быть список объявлений."}), 400

    try:
        ranked = rank_properties(profile, properties)
    except (AttributeError, TypeError, ValueError) as exc:
        return jsonify({"error": "Не удалось обработать входные данные.", "details": str(exc)}), 400

    return jsonify({"results": ranked, "count": len(ranked)})


@app.route('/api/recommendations/prepare', methods=['POST'])
def recommendations_prepare():
    """Нормализует исходные объявления одного города перед оценкой."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ожидается JSON-объект."}), 400
    city = payload.get('city')
    listings = payload.get('listings')
    if not isinstance(city, str) or not city.strip():
        return jsonify({"error": "Укажите город в поле city."}), 400
    if not isinstance(listings, list):
        return jsonify({"error": "В listings должен быть список объявлений."}), 400
    if not all(isinstance(item, dict) for item in listings):
        return jsonify({"error": "Каждое объявление должно быть JSON-объектом."}), 400
    prepared = prepare_search_listings(listings, city)
    return jsonify({
        "city": city,
        "results": prepared,
        "count": len(prepared),
        "rejected_other_city": len(listings) - len(prepared),
        "note": "Текстовые признаки извлечены эвристически; неизвестные значения не заменяются нулями."
    })


@app.route('/api/recommendations/evaluate', methods=['POST'])
def recommendations_evaluate():
    """Полный MVP-конвейер: бюджет -> признаки -> рынок -> взвешенный рейтинг."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ожидается JSON-объект."}), 400
    profile = payload.get('profile')
    properties = payload.get('properties')
    if not isinstance(profile, dict) or not isinstance(profile.get('priorities'), dict):
        return jsonify({"error": "В profile должен быть объект priorities."}), 400
    if not isinstance(properties, list) or not all(isinstance(row, dict) for row in properties):
        return jsonify({"error": "В properties должен быть список объектов."}), 400
    try:
        filtered, rejected = filter_by_budget(properties, payload.get('budget') or profile.get('budget'))
        enriched = []
        for item in filtered:
            row = dict(item)
            row['criterion_scores'] = score_listing_features(row, profile)
            row['market_analysis'] = estimate_market_price(row, properties)
            price_score = row['market_analysis'].get('price_score')
            if price_score is not None:
                row['criterion_scores']['price'] = price_score
            enriched.append(row)
        ranked = rank_properties(profile, enriched)
        by_id = {row.get('id'): row for row in enriched}
        for result in ranked:
            source = by_id.get(result.get('id'), {})
            result['market_analysis'] = source.get('market_analysis')
            result['price'] = source.get('price')
            result['area'] = source.get('area')
            result['rooms'] = source.get('rooms')
        return jsonify({
            "results": ranked,
            "count": len(ranked),
            "rejected_by_budget": rejected,
            "price_scoring_status": "market_relative_when_comparable_data_exists",
            "note": "Ценовой балл рассчитывается при наличии минимум трёх аналогов в категории: сначала район, затем город; иначе критерий не учитывается."
        })
    except (AttributeError, TypeError, ValueError) as exc:
        return jsonify({"error": "Не удалось обработать входные данные.", "details": str(exc)}), 400



@app.route('/api/recommendations/evaluate-catalog', methods=['POST'])
@app.route('/api/recommendations/evaluate-demo', methods=['POST'])
def recommendations_evaluate_demo():
    """Выполняет подбор по объявлениям из основной базы FAIR в PostgreSQL."""

    payload = request.get_json(silent=True)

    if not isinstance(payload, dict) or not isinstance(payload.get('profile'), dict):
        return jsonify({
            "error": "Передайте профиль пользователя в поле profile."
        }), 400

    if not isinstance(payload['profile'].get('priorities'), dict):
        return jsonify({
            "error": "В profile должен быть объект priorities."
        }), 400

    try:
        # Получаем квартиры из PostgreSQL.
        apartments = Apartment.query.filter(
            Apartment.listing_status == "active"
        ).order_by(Apartment.source_updated_at.desc().nullslast(), Apartment.id.asc()).all()

        # Все характеристики, включая адреса и фотографии, берём из новой базы.
        properties = []
        for apartment in apartments:
            row = apartment.to_dict()
            row["neighborhood_data"] = apartment.neighborhood_data
            row["neighborhood_checked_at"] = apartment.neighborhood_checked_at.isoformat() if apartment.neighborhood_checked_at else None
            # Не используем старое текстовое поле center_km как географический факт:
            # центр вычисляется только по координатам геокодированного адреса.
            row["center_km"] = _distance_to_government_center_km(
                apartment.latitude, apartment.longitude
            )
            properties.append(row)

        profile = payload['profile']

        # Фильтрация по бюджету.
        filtered, rejected = filter_by_budget(
            properties,
            profile.get('budget')
        )

        # Гео-проверка школ/садов включается только при активном приоритете.
        # Успешные ответы сохраняются в PostgreSQL на 14 дней.
        priorities = profile.get("priorities") or {}
        school_enabled = bool((priorities.get("school") or {}).get("weight", 0))
        kindergarten_enabled = bool((priorities.get("kindergarten") or {}).get("weight", 0))
        geo_checked = 0
        geo_failed = 0
        if school_enabled or kindergarten_enabled:
            now = datetime.now(timezone.utc)
            geo_by_address = {}
            addresses_to_fetch = {}
            for row in filtered:
                address = row.get("address")
                if not address:
                    geo_failed += 1
                    continue
                address_key = " ".join(
                    str(part) for part in (row.get("city"), address) if part
                ).casefold()
                cached_data = row.get("neighborhood_data")
                checked_at = row.get("neighborhood_checked_at")
                is_fresh = False
                if isinstance(cached_data, dict) and checked_at:
                    try:
                        checked_time = datetime.fromisoformat(checked_at)
                        if checked_time.tzinfo is None:
                            checked_time = checked_time.replace(tzinfo=timezone.utc)
                        is_fresh = now - checked_time < NEIGHBORHOOD_CACHE_TTL
                    except (TypeError, ValueError):
                        is_fresh = False
                if is_fresh:
                    geo_by_address[address_key] = cached_data
                else:
                    addresses_to_fetch[address_key] = ", ".join(
                        str(part) for part in (row.get("city"), address) if part
                    )

            # Ограниченная параллельность сокращает время первого геоподбора.
            if addresses_to_fetch:
                with ThreadPoolExecutor(max_workers=NEIGHBORHOOD_FETCH_WORKERS) as executor:
                    future_to_key = {
                        executor.submit(analyze_neighborhood, address): key
                        for key, address in addresses_to_fetch.items()
                    }
                    for future in as_completed(future_to_key):
                        key = future_to_key[future]
                        try:
                            geo_by_address[key] = future.result()
                        except NeighborhoodServiceError:
                            app.logger.warning("Geo lookup failed for one FAIR listing", exc_info=True)
                        except Exception:
                            app.logger.exception("Unexpected Geo lookup failure for one FAIR listing")

            for row in filtered:
                if not row.get("address"):
                    row["school_distance_m"] = None
                    row["kindergarten_distance_m"] = None
                    row["school_geo_checked"] = False
                    row["kindergarten_geo_checked"] = False
                    row["school_minutes"] = None
                    row["kindergarten_minutes"] = None
                    continue
                address_key = " ".join(
                    str(part) for part in (row.get("city"), row.get("address")) if part
                ).casefold()
                geo = geo_by_address.get(address_key)
                if not isinstance(geo, dict):
                    geo_failed += 1
                    row["school_distance_m"] = None
                    row["kindergarten_distance_m"] = None
                    row["school_geo_checked"] = False
                    row["kindergarten_geo_checked"] = False
                    row["school_minutes"] = None
                    row["kindergarten_minutes"] = None
                    continue

                try:
                    location = geo["location"]
                    geo_latitude = float(location["lat"])
                    geo_longitude = float(location["lon"])
                    if row.get("latitude") is None:
                        row["latitude"] = geo_latitude
                    if row.get("longitude") is None:
                        row["longitude"] = geo_longitude
                    row["center_km"] = _distance_to_government_center_km(row.get("latitude"), row.get("longitude"))
                    row["neighborhood_data"] = geo
                    row["neighborhood_checked_at"] = now.isoformat()
                    geo_checked += 1

                    school_distances = [
                        int(place["distance_m"]) for place in geo.get("places", [])
                        if place.get("education_type") == "school"
                        and isinstance(place.get("distance_m"), (int, float))
                        and 0 <= place["distance_m"] <= GEO_EDUCATION_RADIUS_M
                    ]
                    kindergarten_distances = [
                        int(place["distance_m"]) for place in geo.get("places", [])
                        if place.get("education_type") == "kindergarten"
                        and isinstance(place.get("distance_m"), (int, float))
                        and 0 <= place["distance_m"] <= GEO_EDUCATION_RADIUS_M
                    ]
                    row["school_distance_m"] = min(school_distances) if school_distances else None
                    row["kindergarten_distance_m"] = min(kindergarten_distances) if kindergarten_distances else None
                    row["school_geo_checked"] = True
                    row["kindergarten_geo_checked"] = True
                    row["school_minutes"] = None
                    row["kindergarten_minutes"] = None

                    apartment = db.session.get(Apartment, str(row.get("id")))
                    if apartment is not None:
                        apartment.neighborhood_data = geo
                        apartment.neighborhood_checked_at = now
                        if apartment.latitude is None:
                            apartment.latitude = geo_latitude
                        if apartment.longitude is None:
                            apartment.longitude = geo_longitude
                except (KeyError, TypeError, ValueError):
                    geo_failed += 1
                    row["school_distance_m"] = None
                    row["kindergarten_distance_m"] = None
                    row["school_geo_checked"] = False
                    row["kindergarten_geo_checked"] = False
                    row["school_minutes"] = None
                    row["kindergarten_minutes"] = None

            try:
                db.session.commit()
            except SQLAlchemyError:
                db.session.rollback()
                app.logger.exception("Could not persist FAIR neighborhood cache and geocoded coordinates")

        # Расчёт оценок критериев.
        enriched = []

        for item in filtered:
            row = dict(item)

            row['criterion_scores'] = score_listing_features(
                row,
                profile
            )

            row['market_analysis'] = estimate_market_price(
                row,
                properties
            )

            price_score = row['market_analysis'].get('price_score')

            if price_score is not None:
                row['criterion_scores']['price'] = price_score

            enriched.append(row)

        # Сортировка квартир по приоритетам пользователя.
        ranked = rank_properties(profile, enriched)

        by_id = {
            row.get('id'): row
            for row in enriched
        }

        # Добавляем характеристики в результаты.
        for result in ranked:
            source = by_id.get(result.get('id'), {})

            for field in (
                "price", "area", "rooms", "market_analysis", "city",
                "address", "district", "description", "photos", "listing_url",
                "source", "source_id", "floor", "total_floors", "building_type",
                "year_built", "latitude", "longitude", "center_km",
                "kindergarten_minutes", "school_minutes", "building_condition",
                "school_distance_m", "kindergarten_distance_m",
                "school_geo_checked", "kindergarten_geo_checked",
            ):
                result[field] = source.get(field)

        return jsonify({
            "results": ranked,
            "count": len(ranked),
            "catalog_total": len(properties),
            "rejected_by_budget": rejected,
            "price_scoring_status": "market_relative_when_comparable_data_exists",
            "center_distance_method": "Haversine: address coordinates to Government of Mari El, Leninsky Prospekt 29",
            "center_unavailable": sum(1 for row in properties if row.get("center_km") is None),
            "geo_education_checked": geo_checked,
            "geo_education_failed": geo_failed,
            "geo_education_radius_m": GEO_EDUCATION_RADIUS_M
        })

    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception(
            "Ошибка получения квартир из PostgreSQL"
        )

        return jsonify({
            "error": "Не удалось загрузить квартиры из PostgreSQL."
        }), 500

    except (ValueError, TypeError) as exc:
        app.logger.exception(
            "Ошибка обработки рекомендаций"
        )

        return jsonify({
            "error": "Не удалось обработать рекомендации.",
            "details": str(exc)
        }), 400


@app.route("/api/apartments", methods=["GET", "POST"])
def add_apartment():
    if request.method == "GET":
        try:
            apartments = Apartment.query.filter(
                Apartment.listing_status == "active"
            ).order_by(Apartment.source_updated_at.desc().nullslast(), Apartment.id.asc()).all()

            rows = []
            for apartment in apartments:
                row = apartment.to_dict()
                row["center_km"] = _distance_to_government_center_km(
                    apartment.latitude, apartment.longitude
                )
                rows.append(row)

            app.logger.info(
                "FAIR catalogue API returned %s active listings (%s with photos)",
                len(rows), sum(1 for row in rows if row.get("photos"))
            )
            return jsonify({
                "total": len(rows),
                "apartments": rows,
                "source": "PostgreSQL / apartments",
                "only_active": True
            }), 200

        except SQLAlchemyError:
            return jsonify({
                "status": "error",
                "message": "Ошибка загрузки квартир из базы данных."
            }), 500

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "status": "error",
            "message": "Ожидается JSON с данными квартиры."
        }), 400

    required_fields = ["city", "rooms", "price", "area"]

    missing_fields = [
        field for field in required_fields
        if field not in data or data[field] is None
    ]

    if missing_fields:
        return jsonify({
            "status": "error",
            "message": "Не заполнены обязательные поля.",
            "fields": missing_fields
        }), 400

    try:
        city = str(data["city"]).strip()
        rooms = int(data["rooms"])
        price = int(data["price"])
        area = float(data["area"])

        if not city:
            raise ValueError("Город не может быть пустым.")

        if rooms < 0 or price <= 0 or area <= 0:
            raise ValueError(
                "Проверь количество комнат, цену и площадь."
            )

        apartment_id = str(data.get("id") or uuid4())

        if Apartment.query.filter_by(id=apartment_id).first():
            return jsonify({
                "status": "error",
                "message": "Квартира с таким ID уже существует."
            }), 409

        metadata = validate_listing_metadata(data)
        apartment = Apartment(
            id=apartment_id,
            city=city,
            rooms=rooms,
            price=price,
            area=area,
            building_condition=data.get("building_condition"),
            metro_note=data.get("metro_note"),
            floor=data.get("floor"),
            total_floors=data.get("total_floors"),
            kindergarten_minutes=data.get("kindergarten_minutes"),
            school_minutes=data.get("school_minutes"),
            center_km=data.get("center_km"),
            metro_minutes=data.get("metro_minutes"),
            source=metadata.pop("source", "manual"),
            **metadata
        )

        db.session.add(apartment)
        db.session.commit()

        return jsonify({
            "status": "success",
            "message": "Квартира успешно добавлена.",
            "apartment": apartment.to_dict()
        }), 201

    except (ValueError, TypeError) as error:
        return jsonify({
            "status": "error",
            "message": str(error)
        }), 400

    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({
            "status": "error",
            "message": "Ошибка при сохранении квартиры в базе данных."
        }), 500


@app.route("/api/apartments/<string:apartment_id>", methods=["PUT"])
def update_apartment(apartment_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict) or not data:
        return jsonify({
            "status": "error",
            "message": "Передай JSON с данными для изменения."
        }), 400

    try:
        apartment = db.session.get(Apartment, apartment_id)

        if apartment is None:
            return jsonify({
                "status": "error",
                "message": "Квартира не найдена."
            }), 404

        # Разрешённые поля и типы данных
        field_types = {
            "city": str,
            "rooms": int,
            "price": int,
            "area": float,
            "building_condition": str,
            "metro_note": str,
            "kindergarten_minutes": int,
            "school_minutes": int,
            "center_km": float,
            "metro_minutes": int,
            "floor": int,
            "total_floors": int
        }
        metadata_fields = {
            "address", "district", "building_type", "year_built",
            "description", "photos", "listing_url", "source_id", "source",
            "latitude", "longitude", "listing_status"
        }

        nullable_fields = {
            "building_condition",
            "metro_note",
            "kindergarten_minutes",
            "school_minutes",
            "center_km",
            "metro_minutes",
            "floor",
            "total_floors"
        }

        # Проверяем неизвестные поля
        unknown_fields = set(data.keys()) - set(field_types.keys()) - metadata_fields

        if unknown_fields:
            return jsonify({
                "status": "error",
                "message": "Переданы неизвестные поля.",
                "fields": list(unknown_fields)
            }), 400

        metadata = validate_listing_metadata(data)
        original_geo_address = (apartment.city, apartment.address)
        for field, value in data.items():
            if field in metadata_fields:
                continue
            if value is None:
                if field not in nullable_fields:
                    raise ValueError(
                        f"Поле {field} не может быть пустым."
                    )

                setattr(apartment, field, None)
                continue

            expected_type = field_types[field]

            if expected_type == str:
                if not isinstance(value, str):
                    raise ValueError(
                        f"Поле {field} должно быть строкой."
                    )

                value = value.strip()

                if not value and field == "city":
                    raise ValueError("Город не может быть пустым.")

            elif expected_type == int:
                if isinstance(value, bool):
                    raise ValueError(
                        f"Поле {field} должно быть целым числом."
                    )

                if isinstance(value, float) and not value.is_integer():
                    raise ValueError(
                        f"Поле {field} должно быть целым числом."
                    )

                value = int(value)

            elif expected_type == float:
                if isinstance(value, bool):
                    raise ValueError(
                        f"Поле {field} должно быть числом."
                    )

                value = float(value)

            if field == "rooms" and value < 0:
                raise ValueError("Количество комнат не может быть отрицательным.")

            if field == "price" and value <= 0:
                raise ValueError("Цена должна быть больше нуля.")

            if field == "area" and value <= 0:
                raise ValueError("Площадь должна быть больше нуля.")

            if field in {
                "kindergarten_minutes",
                "school_minutes",
                "metro_minutes",
                "center_km",
                "floor",
                "total_floors"
            } and value < 0:
                raise ValueError(
                    f"Поле {field} не может быть отрицательным."
                )

            setattr(apartment, field, value)

        for field, value in metadata.items():
            setattr(apartment, field, value)

        if (apartment.city, apartment.address) != original_geo_address:
            apartment.neighborhood_data = None
            apartment.neighborhood_checked_at = None
            apartment.latitude = None
            apartment.longitude = None
            apartment.center_km = None

        db.session.commit()

        return jsonify({
            "status": "success",
            "message": "Квартира успешно обновлена.",
            "apartment": apartment.to_dict()
        }), 200

    except (ValueError, TypeError, OverflowError) as error:
        db.session.rollback()

        return jsonify({
            "status": "error",
            "message": str(error)
        }), 400

    except SQLAlchemyError:
        db.session.rollback()

        return jsonify({
            "status": "error",
            "message": "Ошибка при обновлении квартиры в базе данных."
        }), 500


@app.route("/api/apartments/<string:apartment_id>/center-distance", methods=["POST"])
def apartment_center_distance(apartment_id):
    """Geocode an apartment address through the FAIR Geo service and persist its coordinates."""
    apartment = db.session.get(Apartment, apartment_id)
    if apartment is None:
        return jsonify({"error": "Квартира не найдена."}), 404
    if not apartment.address:
        return jsonify({"error": "У объявления нет адреса для геокодирования."}), 400
    try:
        geo = analyze_neighborhood(", ".join(
            part for part in (apartment.city, apartment.address) if part
        ))
        location = geo["location"]
        latitude, longitude = float(location["lat"]), float(location["lon"])
        distance = _distance_to_government_center_km(latitude, longitude)
        if distance is None:
            return jsonify({"error": "Не удалось рассчитать расстояние до центра."}), 502
        apartment.latitude = latitude
        apartment.longitude = longitude
        apartment.center_km = distance
        db.session.commit()
        return jsonify({
            "apartment_id": apartment.id,
            "latitude": latitude,
            "longitude": longitude,
            "center_km": distance,
            "center_name": "Дом Правительства Республики Марий Эл, Ленинский проспект, 29",
            "method": "geocoded_address_haversine"
        })
    except NeighborhoodServiceError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), exc.status_code
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("Could not save geocoded apartment coordinates")
        return jsonify({"error": "Не удалось сохранить координаты квартиры."}), 500


@app.route("/api/apartments/<string:apartment_id>", methods=["GET"])
def get_apartment(apartment_id):
    try:
        apartment = db.session.get(Apartment, apartment_id)

        if apartment is None:
            return jsonify({
                "status": "error",
                "message": "Квартира не найдена."
            }), 404

        return jsonify({
            "status": "success",
            "apartment": apartment.to_dict()
        }), 200

    except SQLAlchemyError:
        db.session.rollback()

        return jsonify({
            "status": "error",
            "message": "Не удалось получить квартиру из базы данных."
        }), 500


@app.route("/api/apartments/<string:apartment_id>", methods=["DELETE"])
def delete_apartment(apartment_id):
    try:
        apartment = db.session.get(Apartment, apartment_id)

        if apartment is None:
            return jsonify({
                "status": "error",
                "message": "Квартира не найдена."
            }), 404

        db.session.delete(apartment)
        db.session.commit()

        return jsonify({
            "status": "success",
            "message": "Квартира успешно удалена.",
            "deleted_id": apartment_id
        }), 200

    except SQLAlchemyError:
        db.session.rollback()

        return jsonify({
            "status": "error",
            "message": "Ошибка при удалении квартиры из базы данных."
        }), 500



def initialize_database():
    """Create schema and keep the real FAIR listings as the only public catalogue."""
    from sqlalchemy import text

    with app.app_context():
        db.create_all()
        # Additive migration for apartment floor data; existing records stay NULL.
        with db.engine.begin() as connection:
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS floor INTEGER"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS total_floors INTEGER"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS district VARCHAR(160)"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS building_type VARCHAR(120)"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS year_built INTEGER"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS description TEXT"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS photos JSON NOT NULL DEFAULT '[]'::json"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS listing_url TEXT"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS source_id VARCHAR(160)"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS listing_status VARCHAR(30) NOT NULL DEFAULT 'active'"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS neighborhood_data JSON"))
            connection.execute(text("ALTER TABLE apartments ADD COLUMN IF NOT EXISTS neighborhood_checked_at TIMESTAMPTZ"))
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_apartments_source_external_id ON apartments (source, source_id) WHERE source_id IS NOT NULL"))
        # Remove only the known synthetic sample IDs. Imported numeric listing IDs,
        # manually added records, and their Supabase photo URLs are preserved.
        with db.engine.begin() as connection:
            connection.execute(text("SELECT pg_advisory_xact_lock(20261210)"))
            removed_synthetic = connection.execute(
                text("DELETE FROM apartments WHERE id LIKE 'yola-%'")
            ).rowcount
            total = connection.execute(
                text("SELECT COUNT(*) FROM apartments")
            ).scalar_one()
            with_photos = connection.execute(text("""
                SELECT COUNT(*)
                FROM apartments
                WHERE photos IS NOT NULL
                  AND photos::text NOT IN ('[]', 'null')
            """)).scalar_one()
            app.logger.warning(
                "FAIR production catalogue initialized: apartments=%s synthetic_removed=%s with_photos=%s",
                total, removed_synthetic, with_photos,
            )


initialize_database()


if __name__ == '__main__':
    app.run(debug=True)
