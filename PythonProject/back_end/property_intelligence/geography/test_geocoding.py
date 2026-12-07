import unittest

from property_intelligence.geography.geocoding import (
    build_query_variants, normalize_query, parse_nominatim_result,
)


def nominatim_row(**overrides):
    row = {
        "lat": "56.631281", "lon": "47.888814",
        "display_name": "улица Советская, 10, Йошкар-Ола",
        "addresstype": "house", "type": "house",
        "osm_type": "way", "osm_id": 123,
        "address": {
            "house_number": "10",
            "road": "улица Советская",
            "city": "Йошкар-Ола",
            "country": "Россия",
            "country_code": "ru",
        },
    }
    row.update(overrides)
    return row


class GeocodingTests(unittest.TestCase):
    def test_normalizes_address_query(self):
        self.assertEqual(
            normalize_query("  ул. Советская   10 ", "Йошкар-Ола"),
            "ул. советская 10, йошкар-ола, россия",
        )

    def test_query_variants_expand_boulevard_abbreviation(self):
        self.assertEqual(
            build_query_variants("б-р Чавайна, 19А"),
            ["б-р Чавайна, 19А", "бульвар Чавайна, 19А", "Чавайна, 19А"],
        )

    def test_query_variants_expand_street_abbreviation(self):
        self.assertEqual(
            build_query_variants("ул. Эшкинина, 6"),
            ["ул. Эшкинина, 6", "улица Эшкинина, 6", "Эшкинина, 6"],
        )

    def test_marks_house_as_building_only_when_all_address_parts_match(self):
        result = parse_nominatim_result(
            [nominatim_row()], "ул. Советская, 10", "Йошкар-Ола"
        )
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["precision"], "building")
        self.assertFalse(result["is_approximate"])
        self.assertEqual(result["address_match"]["status"], "match")
        self.assertEqual(result["structured_address"]["house_number"], "10")
        self.assertAlmostEqual(result["latitude"], 56.631281)

    def test_matches_cyrillic_house_suffix_case_insensitively(self):
        row = nominatim_row(address={
            "house_number": "19А", "road": "бульвар Чавайна", "city": "Йошкар-Ола"
        })
        result = parse_nominatim_result([row], "б-р Чавайна, 19а", "Йошкар-Ола")
        self.assertEqual(result["precision"], "building")

    def test_street_match_is_usable_but_approximate_when_house_number_missing(self):
        row = {
            "lat": "56.63", "lon": "47.89", "addresstype": "road",
            "address": {"road": "улица Советская", "city": "Йошкар-Ола"},
        }
        result = parse_nominatim_result([row], "ул. Советская, 10", "Йошкар-Ола")
        self.assertEqual(result["precision"], "street")
        self.assertEqual(result["confidence"], "medium")
        self.assertTrue(result["coordinates_usable"])
        self.assertTrue(result["is_approximate"])

    def test_street_name_matches_when_nominatim_omits_street_type(self):
        row = {
            "lat": "56.63", "lon": "47.89", "addresstype": "road",
            "address": {"road": "Эшкинина", "city": "Йошкар-Ола"},
        }
        result = parse_nominatim_result([row], "ул. Эшкинина, 6", "Йошкар-Ола")
        self.assertEqual(result["precision"], "street")
        self.assertTrue(result["coordinates_usable"])

    def test_city_only_result_is_not_used_for_nearby_poi(self):
        row = {
            "lat": "56.63", "lon": "47.89", "addresstype": "city",
            "address": {"city": "Йошкар-Ола"},
        }
        result = parse_nominatim_result([row], "неизвестный адрес, 10", "Йошкар-Ола")
        self.assertEqual(result["precision"], "locality")
        self.assertEqual(result["confidence"], "low")
        self.assertFalse(result["coordinates_usable"])

    def test_selects_street_match_over_first_wrong_candidate(self):
        wrong = nominatim_row(address={
            "house_number": "99", "road": "улица Советская", "city": "Йошкар-Ола"
        })
        street = {
            "lat": "56.63", "lon": "47.89", "addresstype": "road",
            "address": {"road": "улица Советская", "city": "Йошкар-Ола"},
        }
        result = parse_nominatim_result(
            [wrong, street], "ул. Советская, 10", "Йошкар-Ола"
        )
        self.assertEqual(result["precision"], "street")

    def test_compound_house_number_is_not_truncated(self):
        row = nominatim_row(address={
            "house_number": "19а/2", "road": "бульвар Чавайна", "city": "Йошкар-Ола"
        })
        result = parse_nominatim_result([row], "б-р Чавайна, 19а/1", "Йошкар-Ола")
        self.assertEqual(result["precision"], "needs_review")

    def test_wrong_house_number_requires_review(self):
        result = parse_nominatim_result(
            [nominatim_row()], "ул. Советская, 12", "Йошкар-Ола"
        )
        self.assertEqual(result["precision"], "needs_review")
        self.assertEqual(result["address_match"]["status"], "mismatch")
        self.assertIn("house_number", result["address_match"]["checks"])
        self.assertTrue(result["is_approximate"])

    def test_wrong_street_requires_review(self):
        row = nominatim_row(address={
            "house_number": "10", "road": "улица Ленина", "city": "Йошкар-Ола"
        })
        result = parse_nominatim_result([row], "ул. Советская, 10", "Йошкар-Ола")
        self.assertEqual(result["precision"], "needs_review")

    def test_wrong_city_requires_review(self):
        row = nominatim_row(address={
            "house_number": "10", "road": "улица Советская", "city": "Казань"
        })
        result = parse_nominatim_result([row], "ул. Советская, 10", "Йошкар-Ола")
        self.assertEqual(result["precision"], "needs_review")

    def test_street_only_result_is_approximate(self):
        result = parse_nominatim_result([{
            "lat": "56.63", "lon": "47.89", "addresstype": "road",
            "address": {"road": "улица Советская", "city": "Йошкар-Ола"},
        }], "ул. Советская, 10", "Йошкар-Ола")
        self.assertEqual(result["precision"], "street")
        self.assertEqual(result["confidence"], "medium")
        self.assertTrue(result["coordinates_usable"])
        self.assertTrue(result["is_approximate"])

    def test_missing_structured_address_is_not_building_precision(self):
        result = parse_nominatim_result([{
            "lat": "56.631", "lon": "47.888", "addresstype": "house"
        }], "ул. Советская, 10", "Йошкар-Ола")
        self.assertEqual(result["precision"], "approximate")
        self.assertEqual(result["address_match"]["status"], "incomplete")

    def test_returns_not_found_for_empty_result(self):
        self.assertEqual(parse_nominatim_result([]), {"status": "not_found"})

    def test_rejects_out_of_range_coordinates(self):
        with self.assertRaises(ValueError):
            parse_nominatim_result([{"lat": "120", "lon": "47"}])


if __name__ == "__main__":
    unittest.main()
