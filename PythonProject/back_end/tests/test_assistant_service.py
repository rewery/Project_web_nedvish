import io
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from assistant_service import (
    parse_message, _describe_filters, process_message, _validate_llm_interpretation,
    _try_native_gemini_models,
)


class AssistantParserTests(unittest.TestCase):
    def test_combined_room_budget_area_and_floor(self):
        parsed = parse_message("Ищу двушку до 5 млн, до 40 квадратов, не выше пятого этажа")
        self.assertEqual(parsed.get("rooms"), 2)
        self.assertEqual(parsed.get("max_price"), 5_000_000)
        self.assertEqual(parsed.get("max_area"), 40)
        self.assertEqual(parsed.get("max_floor"), 5)
        self.assertNotIn("floor", parsed)

    def test_budget_in_millions_is_not_parsed_as_area(self):
        parsed = parse_message("Какие варианты до 7 млн ₽?")
        self.assertEqual(parsed.get("max_price"), 7_000_000)
        self.assertNotIn("max_area", parsed)
        self.assertNotIn("min_area", parsed)

    def test_market_question_is_a_separate_intent(self):
        from assistant_service import detect_intent
        self.assertEqual(detect_intent("Какие квартиры сейчас переоценены?"), "market_overpriced")

    def test_generic_question_does_not_create_search_filters(self):
        parsed = parse_message("Какие квартиры сейчас переоценены?")
        self.assertEqual(parsed, {})

    def test_area_range_is_not_mistaken_for_budget_range(self):
        parsed = parse_message("Квартира площадью от 40 до 50 м²")
        self.assertEqual(parsed.get("min_area"), 40)
        self.assertEqual(parsed.get("max_area"), 50)
        self.assertNotIn("min_price", parsed)
        self.assertNotIn("max_price", parsed)

    def test_budget_range_with_shared_unit(self):
        parsed = parse_message("Бюджет от 3 до 6 млн")
        self.assertEqual(parsed.get("min_price"), 3_000_000)
        self.assertEqual(parsed.get("max_price"), 6_000_000)

    def test_floor_lower_bound(self):
        parsed = parse_message("Не ниже пятого этажа")
        self.assertEqual(parsed.get("min_floor"), 5)
        self.assertNotIn("floor", parsed)

    def test_not_above_floor_is_only_an_upper_bound(self):
        parsed = parse_message("Не выше пятого этажа")
        self.assertEqual(parsed.get("max_floor"), 5)
        self.assertNotIn("min_floor", parsed)

    def test_not_below_floor_is_only_a_lower_bound(self):
        parsed = parse_message("Не ниже пятого этажа")
        self.assertEqual(parsed.get("min_floor"), 5)
        self.assertNotIn("max_floor", parsed)

    def test_building_storeys_are_separate_from_apartment_floor(self):
        parsed = parse_message("В девятиэтажном доме")
        self.assertEqual(parsed.get("total_floors"), 9)
        self.assertNotIn("floor", parsed)

    def test_soft_preferences_do_not_become_hard_filters(self):
        parsed = parse_message("Желательно двушку около 45 м², не выше пятого этажа, поближе к центру")
        preferences = parsed.get("soft_preferences", {})
        self.assertEqual(preferences.get("rooms"), 2)
        self.assertEqual(preferences.get("target_area"), 45)
        self.assertEqual(preferences.get("max_floor"), 5)
        self.assertTrue(preferences.get("city_center"))
        self.assertNotIn("rooms", parsed)
        self.assertNotIn("max_floor", parsed)

    def test_preference_cue_only_softens_following_criteria(self):
        parsed = parse_message("Ищу двушку до 5 млн, желательно не выше пятого этажа")
        self.assertEqual(parsed.get("rooms"), 2)
        self.assertEqual(parsed.get("max_price"), 5_000_000)
        self.assertNotIn("rooms", parsed.get("soft_preferences", {}))
        self.assertNotIn("max_price", parsed.get("soft_preferences", {}))
        self.assertEqual(parsed.get("soft_preferences", {}).get("max_floor"), 5)

    def test_strict_criterion_after_soft_preference_stays_hard(self):
        parsed = parse_message("Желательно не выше пятого этажа, но строго до 5 млн")
        self.assertEqual(parsed.get("max_price"), 5_000_000)
        self.assertEqual(parsed.get("soft_preferences", {}).get("max_floor"), 5)
        self.assertNotIn("max_price", parsed.get("soft_preferences", {}))

    def test_spoken_budget_number(self):
        parsed = parse_message("Ищу квартиру до пяти миллионов")
        self.assertEqual(parsed.get("max_price"), 5_000_000)

    def test_nearby_school_is_a_soft_preference(self):
        parsed = parse_message("Ищу квартиру рядом со школой")
        self.assertTrue(parsed.get("soft_preferences", {}).get("school_nearby"))
        self.assertNotIn("school_nearby", parsed)

    def test_nearby_kindergarten_is_a_soft_preference(self):
        parsed = parse_message("Хочу, чтобы детский сад был в шаговой доступности")
        self.assertTrue(parsed.get("soft_preferences", {}).get("kindergarten_nearby"))
        self.assertNotIn("kindergarten_nearby", parsed)

    def test_school_and_kindergarten_preferences_can_be_combined(self):
        parsed = parse_message("Желательно рядом со школой и детским садом")
        preferences = parsed.get("soft_preferences", {})
        self.assertTrue(preferences.get("school_nearby"))
        self.assertTrue(preferences.get("kindergarten_nearby"))

    def test_budget_range_summary_is_clear(self):
        parsed = parse_message("Бюджет от 3 до 6 млн")
        self.assertIn("бюджет от 3 до 6 млн ₽", _describe_filters(parsed))

    def test_school_after_noun_is_recognized(self):
        parsed = parse_message("Школа должна быть рядом")
        self.assertTrue(parsed.get("soft_preferences", {}).get("school_nearby"))

    def test_unrelated_question_does_not_repeat_old_search_as_new_result(self):
        previous = {"rooms": 2, "max_price": 7_000_000}
        result = process_message("А что лучше выбрать?", previous)
        self.assertEqual(result.get("intent"), "clarification")
        self.assertEqual(result.get("filters"), previous)
        self.assertEqual(result.get("listings"), [])

    def test_llm_output_is_whitelisted_and_range_checked(self):
        result = _validate_llm_interpretation({
            "intent": "search",
            "filters": {"rooms": 99, "max_price": 7_000_000, "unknown_sql": "DROP TABLE"},
            "soft_preferences": {"school_nearby": True, "min_floor": 200},
            "remove_filters": ["max_price", "unknown_sql"],
            "reply": "Понял.",
        })
        self.assertEqual(result["filters"], {"max_price": 7_000_000})
        self.assertEqual(result["soft_preferences"], {"school_nearby": True})
        self.assertEqual(result["remove_filters"], ["max_price"])

    def test_llm_unknown_intent_fails_to_clarification(self):
        result = _validate_llm_interpretation({"intent": "execute_code", "filters": {}})
        self.assertEqual(result["intent"], "clarification")



    def test_native_model_failover_uses_second_gemini_model(self):
        unavailable = HTTPError(
            "https://generativelanguage.googleapis.com", 503, "Unavailable", {},
            io.BytesIO(b'{"error":{"code":503,"status":"UNAVAILABLE","message":"busy"}}'),
        )
        valid_response = {
            "choices": [{
                "message": {
                    "content": (
                        '{"intent":"search","filters":{"rooms":2},'
                        '"soft_preferences":{"city_center":true},'
                        '"remove_filters":[],"reply":""}'
                    )
                }
            }]
        }
        with patch(
            "assistant_service._request_gemini_native",
            side_effect=[unavailable, valid_response],
        ) as request:
            parsed, active_model = _try_native_gemini_models(
                ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"],
                "test-key",
                [],
            )
        self.assertEqual(active_model, "gemini-3.5-flash-lite")
        self.assertEqual(parsed["filters"]["rooms"], 2)
        self.assertTrue(parsed["soft_preferences"]["city_center"])
        self.assertEqual(request.call_count, 2)



if __name__ == "__main__":
    unittest.main()
