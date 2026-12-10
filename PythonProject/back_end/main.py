from flask import Flask, jsonify, request, send_from_directory

from recommendations import rank_properties
from listing_preparation import prepare_search_listings
from property_scoring import filter_by_budget, score_listing_features, estimate_market_price
from demo_dataset import parse_apartment_text_content

from pathlib import Path
from assistant_service import process_message
from database import db, init_database
from neighborhood_service import analyze_neighborhood, NeighborhoodServiceError
from listing_metadata import validate_listing_metadata

from apartment_model import Apartment
from sqlalchemy.exc import SQLAlchemyError
from uuid import uuid4


FRONTEND_DIR = Path(__file__).resolve().parent.parent / 'front_end'
app = Flask(
    __name__,
    static_folder=str(FRONTEND_DIR / 'assets'),
    static_url_path='/assets'
)
init_database(app)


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
    """Опубликованные срезы цен предложения по Йошкар-Оле за 2026 год."""
    observations = [
        {"date": "2026-01-14", "new_buildings_price_per_sqm": 115647.7, "secondary_price_per_sqm": 109800.5},
        {"date": "2026-01-29", "new_buildings_price_per_sqm": 117557.4, "secondary_price_per_sqm": 111509.5},
        {"date": "2026-02-10", "new_buildings_price_per_sqm": 117917.5, "secondary_price_per_sqm": 112442.8},
        {"date": "2026-02-24", "new_buildings_price_per_sqm": 117889.3, "secondary_price_per_sqm": 114447.8},
        {"date": "2026-03-10", "new_buildings_price_per_sqm": 118064.6, "secondary_price_per_sqm": 115502.8},
        {"date": "2026-03-24", "new_buildings_price_per_sqm": 132760.7, "secondary_price_per_sqm": 104392.3},
        {"date": "2026-04-07", "new_buildings_price_per_sqm": 125227.4, "secondary_price_per_sqm": 111772.1},
        {"date": "2026-04-21", "new_buildings_price_per_sqm": 122348, "secondary_price_per_sqm": 114030.2},
        {"date": "2026-05-05", "new_buildings_price_per_sqm": 132005.7, "secondary_price_per_sqm": 109142.5},
        {"date": "2026-05-19", "new_buildings_price_per_sqm": 125939.4, "secondary_price_per_sqm": 111141.9},
        {"date": "2026-06-02", "new_buildings_price_per_sqm": 120373.7, "secondary_price_per_sqm": 108862.5},
        {"date": "2026-06-16", "new_buildings_price_per_sqm": 139031, "secondary_price_per_sqm": 122354.2},
        {"date": "2026-06-30", "new_buildings_price_per_sqm": 146023.4, "secondary_price_per_sqm": 121518.7},
        {"date": "2026-07-14", "new_buildings_price_per_sqm": 144649.3, "secondary_price_per_sqm": 121494.4},
        {"date": "2026-07-28", "new_buildings_price_per_sqm": 152527.2, "secondary_price_per_sqm": 123298},
        {"date": "2026-08-12", "new_buildings_price_per_sqm": 148197.6, "secondary_price_per_sqm": 124574.1},
        {"date": "2026-08-26", "new_buildings_price_per_sqm": 150787.3, "secondary_price_per_sqm": 126537.9},
        {"date": "2026-09-09", "new_buildings_price_per_sqm": 148592, "secondary_price_per_sqm": 127529.6},
        {"date": "2026-09-23", "new_buildings_price_per_sqm": 148480.4, "secondary_price_per_sqm": 130361.7},
        {"date": "2026-10-07", "new_buildings_price_per_sqm": 148480.4, "secondary_price_per_sqm": 130412.9},
        {"date": "2026-10-21", "new_buildings_price_per_sqm": 146674.3, "secondary_price_per_sqm": 131710.8},
        {"date": "2026-11-03", "new_buildings_price_per_sqm": 143364.9, "secondary_price_per_sqm": 131462.7},
        {"date": "2026-11-18", "new_buildings_price_per_sqm": 143907.1, "secondary_price_per_sqm": 131607.4},
        {"date": "2026-12-02", "new_buildings_price_per_sqm": 147337.3, "secondary_price_per_sqm": 131664.8}
    ]
    first, latest = observations[0], observations[-1]

    def change_percent(key):
        return round((latest[key] / first[key] - 1) * 100, 2)

    return jsonify({
        "city": "Йошкар-Ола",
        "region": "Республика Марий Эл",
        "period": "14 января — 2 декабря 2026 года",
        "latest_date": latest["date"],
        "metric": "asking_price_per_sqm",
        "metric_label": "Цена предложения в объявлениях, ₽/м²",
        "source_name": "Restate — индекс рынка недвижимости Йошкар-Олы",
        "source_url": "https://yoshkar-ola.restate.ru/graph/",
        "source_update_frequency": "Один раз в две недели",
        "observations": observations,
        "latest": latest,
        "change_from_first_observation_percent": {
            "new_buildings": change_percent("new_buildings_price_per_sqm"),
            "secondary": change_percent("secondary_price_per_sqm")
        },
        "transaction_benchmarks": {
            "source_name": "КвартаЛаб по открытым данным Росреестра",
            "source_url": "https://kvartalab.ru/ceny/goroda/yoshkar-ola",
            "updated_at": "2026-07-29",
            "secondary_market": {
                "2026_q1": {"median_price_per_sqm": 95084, "transactions": 894},
                "2026_q2": {"median_price_per_sqm": 101945, "transactions": 913},
                "rolling_2025_q3_2026_q2": {
                    "median_price_per_sqm": 92661,
                    "independent_observations": 2877,
                    "annual_change_percent": 17
                }
            }
        },
        "methodology_note": (
            "Индекс Restate отражает цены предложения в объявлениях, а не цены "
            "зарегистрированных сделок. Временной ряд содержит опубликованные срезы "
            "с 14 января по 2 декабря 2026 года и не является средним за весь год."
        ),
        "loaded_into_fair": True
    })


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
            row['market_analysis'] = estimate_market_price(row, filtered)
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
            "note": "Ценовой балл рассчитывается только при наличии минимум трёх сопоставимых квартир того же района; иначе критерий не учитывается."
        })
    except (AttributeError, TypeError, ValueError) as exc:
        return jsonify({"error": "Не удалось обработать входные данные.", "details": str(exc)}), 400



@app.route('/api/recommendations/evaluate-demo', methods=['POST'])
def recommendations_evaluate_demo():
    """Запускает подбор по демонстрационной базе квартир из PostgreSQL."""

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
        apartments = Apartment.query.order_by(Apartment.id.asc()).all()

        # Преобразуем записи базы в обычные словари.
        properties = [
            apartment.to_dict()
            for apartment in apartments
        ]

        profile = payload['profile']

        # Фильтрация по бюджету.
        filtered, rejected = filter_by_budget(
            properties,
            profile.get('budget')
        )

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
                filtered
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
                'price',
                'area',
                'rooms',
                'market_analysis'
            ):
                result[field] = source.get(field)

        return jsonify({
            "results": ranked,
            "count": len(ranked),
            "rejected_by_budget": rejected,
            "price_scoring_status": "market_relative_when_comparable_data_exists"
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


@app.route('/api/recommendations/import-text', methods=['POST'])
def recommendations_import_text():
    """Принимает содержимое TXT и возвращает распознанные объявления для предпросмотра."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get('text'), str):
        return jsonify({"error": "Передайте текстовый файл в поле text."}), 400
    if len(payload['text'].encode('utf-8')) > 2 * 1024 * 1024:
        return jsonify({"error": "Файл слишком большой. Максимальный размер — 2 МБ."}), 413
    city = payload.get('city') or 'Не указан'
    listings, errors = parse_apartment_text_content(payload['text'], city)
    if not listings:
        return jsonify({"error": "Не удалось распознать объявления. Проверьте формат файла: для каждой квартиры нужны как минимум цена и площадь.", "errors": errors}), 422
    return jsonify({"results": listings, "count": len(listings), "errors": errors,
                    "note": "Распознаются структурированные TXT-объявления; отсутствующие характеристики остаются пустыми."})


@app.route("/api/apartments", methods=["GET", "POST"])
def add_apartment():
    if request.method == "GET":
        try:
            apartments = Apartment.query.order_by(Apartment.id).all()

            return jsonify({
                "total": len(apartments),
                "apartments": [
                    apartment.to_dict()
                    for apartment in apartments
                ]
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
    """Create schema and synchronize the explicitly synthetic demo catalogue."""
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
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_apartments_source_external_id ON apartments (source, source_id) WHERE source_id IS NOT NULL"))
        # Serialize idempotent demo upserts across Gunicorn workers. This refreshes
        # existing demo rows too, so newly added floor fields reach an already-seeded DB.
        with db.engine.begin() as connection:
            connection.execute(text("SELECT pg_advisory_xact_lock(20261210)"))
            from import_demo_data import import_apartments
            import_apartments()
            total = db.session.query(Apartment).count()
            complete_floor_data = db.session.query(Apartment).filter(
                Apartment.floor.isnot(None),
                Apartment.total_floors.isnot(None),
            ).count()
            app.logger.warning(
                "FAIR catalogue initialized: apartments=%s complete_floor_data=%s",
                total, complete_floor_data,
            )


initialize_database()


if __name__ == '__main__':
    app.run(debug=True)
