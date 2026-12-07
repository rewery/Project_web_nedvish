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
            {"pharmacies", "shops", "other_shops"},
        )

    def test_splits_retail_categories(self):
        self.assertIn("supermarkets", classify({"shop": "supermarket"}))
        self.assertIn("grocery", classify({"shop": "convenience"}))
        self.assertIn("bakeries", classify({"shop": "bakery"}))
        self.assertIn("playgrounds", classify({"leisure": "playground"}))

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

    def test_empty_regional_endpoint_falls_back_to_nonempty_source(self):
        from unittest.mock import patch
        from property_intelligence.geography.overpass_probe import fetch_overpass

        class Response:
            def __init__(self, elements):
                self.elements = elements
            def raise_for_status(self):
                pass
            def json(self):
                return {"elements": self.elements}

        class Session:
            def __init__(self):
                self.calls = []
            def post(self, endpoint, **kwargs):
                self.calls.append(endpoint)
                return Response([] if len(self.calls) == 1 else [
                    {"type": "node", "id": 7, "lat": 56.63, "lon": 47.89, "tags": {"amenity": "school"}}
                ])

        session = Session()
        with patch("property_intelligence.geography.overpass_probe.OVERPASS_ENDPOINTS", ("regional", "global")):
            payload = fetch_overpass("query", session)
        self.assertEqual(session.calls, ["regional", "global"])
        self.assertEqual(len(payload["elements"]), 1)
        self.assertEqual(payload["_probe_endpoint"], "global")
        self.assertEqual(payload["_probe_empty_endpoints"], ["regional"])

    def test_all_empty_endpoints_are_marked_for_manual_review(self):
        from unittest.mock import patch
        from property_intelligence.geography.overpass_probe import fetch_overpass

        class Response:
            def raise_for_status(self):
                pass
            def json(self):
                return {"elements": []}

        class Session:
            def post(self, endpoint, **kwargs):
                return Response()

        with patch("property_intelligence.geography.overpass_probe.OVERPASS_ENDPOINTS", ("regional", "global")):
            payload = fetch_overpass("query", Session())
        self.assertEqual(payload["elements"], [])
        self.assertEqual(payload["_probe_empty_endpoints"], ["regional", "global"])
        self.assertEqual(payload["_probe_endpoint"], "global")

    def test_endpoint_errors_are_recorded_when_fallback_succeeds(self):
        from unittest.mock import patch
        import requests
        from property_intelligence.geography.overpass_probe import fetch_overpass

        class Response:
            def raise_for_status(self):
                pass
            def json(self):
                return {"elements": [
                    {"type": "node", "id": 8, "lat": 56.63, "lon": 47.89, "tags": {"amenity": "school"}}
                ]}

        class Session:
            def __init__(self):
                self.calls = 0
            def post(self, endpoint, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise requests.Timeout("slow endpoint")
                return Response()

        with patch("property_intelligence.geography.overpass_probe.OVERPASS_ENDPOINTS", ("slow", "working")):
            payload = fetch_overpass("query", Session())
        self.assertEqual(payload["_probe_endpoint"], "working")
        self.assertEqual(payload["_probe_attempts"][0]["outcome"], "error")
        self.assertEqual(payload["_probe_attempts"][1]["outcome"], "non_empty")
        self.assertIn("slow endpoint", payload["_probe_errors"][0])


if __name__ == "__main__":
    unittest.main()
