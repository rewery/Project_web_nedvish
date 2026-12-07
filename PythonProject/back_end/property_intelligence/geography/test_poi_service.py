import unittest
from unittest.mock import patch

from property_intelligence.geography import poi_service


class PoiServiceTests(unittest.TestCase):
    def setUp(self):
        poi_service._RESULT_CACHE.clear()

    def test_requires_one_to_five_selected_properties(self):
        with self.assertRaises(ValueError):
            poi_service.analyze_selected_properties([])
        with self.assertRaises(ValueError):
            poi_service.analyze_selected_properties([{}] * 6)

    def test_rejects_invalid_radius(self):
        with self.assertRaises(ValueError):
            poi_service.analyze_selected_properties([{}], radius_m=6000)

    def test_missing_coordinates_are_reported_without_network_request(self):
        with patch("property_intelligence.geography.poi_service.fetch_overpass") as fetch:
            result = poi_service.analyze_selected_properties([{"id": "flat-1", "title": "Квартира"}])
        self.assertEqual(result[0]["status"], "missing_coordinates")
        fetch.assert_not_called()

    def test_returns_nearby_pois_and_caches_nonempty_result(self):
        payload = {
            "elements": [{
                "type": "node", "id": 101, "lat": 56.6312, "lon": 47.8889,
                "tags": {"amenity": "school", "name": "Школа"},
            }],
            "osm3s": {"timestamp_osm_base": "2026-12-07T00:00:00Z"},
            "_probe_endpoint": "mock-endpoint",
            "_probe_attempts": [{"endpoint": "mock-endpoint", "outcome": "non_empty"}],
        }
        prop = {"id": "flat-1", "title": "Тестовый дом", "latitude": 56.631281, "longitude": 47.888814}
        with patch("property_intelligence.geography.poi_service.fetch_overpass", return_value=payload) as fetch:
            first = poi_service.analyze_selected_properties([prop])
            second = poi_service.analyze_selected_properties([{**prop, "id": "flat-2"}])

        self.assertEqual(first[0]["status"], "success")
        self.assertEqual(first[0]["counts"]["schools"], 1)
        self.assertEqual(first[0]["objects"]["schools"][0]["name"], "Школа")
        self.assertFalse(first[0]["cached"])
        self.assertTrue(second[0]["cached"])
        self.assertEqual(second[0]["id"], "flat-2")
        fetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
