import unittest

from property_intelligence.geography.overpass_probe import (
    build_query, classify, haversine_m, normalize_elements,
)


class OverpassProbeTests(unittest.TestCase):
    def test_build_query_contains_categories_and_radius(self):
        query = build_query(56.63, 47.89, 1000)
        self.assertIn("around:1000,56.63,47.89", query)
        self.assertIn('"amenity"="school"', query)
        self.assertIn('"shop"', query)
        self.assertIn('"highway"="bus_stop"', query)

    def test_rejects_invalid_radius(self):
        with self.assertRaises(ValueError):
            build_query(56.63, 47.89, 0)
        with self.assertRaises(ValueError):
            build_query(56.63, 47.89, 6000)

    def test_haversine_distance(self):
        self.assertAlmostEqual(haversine_m(0, 0, 0.001, 0), 111.2, delta=1)

    def test_classifies_multiple_categories(self):
        self.assertEqual(
            classify({"amenity": "pharmacy", "shop": "chemist"}),
            {"pharmacies", "shops"},
        )

    def test_normalizes_and_sorts_objects(self):
        elements = [
            {"type": "node", "id": 2, "lat": 56.631, "lon": 47.891,
             "tags": {"amenity": "school", "name": "Школа 2"}},
            {"type": "node", "id": 1, "lat": 56.630, "lon": 47.890,
             "tags": {"amenity": "school", "name": "Школа 1"}},
            {"type": "node", "id": 3, "lat": 56.700, "lon": 47.900,
             "tags": {"amenity": "school", "name": "Далеко"}},
        ]
        result = normalize_elements(elements, 56.63, 47.89, 1000)
        self.assertEqual(len(result["schools"]), 2)
        self.assertEqual(result["schools"][0]["name"], "Школа 1")
        self.assertIsNone(result["schools"][0]["address"])


if __name__ == "__main__":
    unittest.main()
