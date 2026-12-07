import unittest

from property_intelligence.geography.geocoding import normalize_query, parse_nominatim_result


class GeocodingTests(unittest.TestCase):
    def test_normalizes_address_query(self):
        self.assertEqual(
            normalize_query("  ул. Советская   10 ", "Йошкар-Ола"),
            "ул. советская 10, йошкар-ола, россия",
        )

    def test_marks_house_result_as_building_precision(self):
        result = parse_nominatim_result([{
            "lat": "56.631281", "lon": "47.888814",
            "display_name": "ул. Советская, 10, Йошкар-Ола",
            "addresstype": "house", "type": "house",
            "osm_type": "way", "osm_id": 123,
        }])
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["precision"], "building")
        self.assertFalse(result["is_approximate"])
        self.assertAlmostEqual(result["latitude"], 56.631281)

    def test_marks_street_result_as_approximate(self):
        result = parse_nominatim_result([{
            "lat": "56.63", "lon": "47.89", "addresstype": "road",
        }])
        self.assertEqual(result["precision"], "approximate")
        self.assertTrue(result["is_approximate"])

    def test_returns_not_found_for_empty_result(self):
        self.assertEqual(parse_nominatim_result([]), {"status": "not_found"})

    def test_rejects_out_of_range_coordinates(self):
        with self.assertRaises(ValueError):
            parse_nominatim_result([{"lat": "120", "lon": "47"}])


if __name__ == "__main__":
    unittest.main()
