import unittest
from unittest.mock import Mock, patch

from neighborhood_service import analyze_neighborhood, NeighborhoodServiceError


class NeighborhoodServiceTests(unittest.TestCase):
    @patch("neighborhood_service.requests.post")
    def test_returns_grouped_places_and_closest_items(self, post):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "location": {"lat": 56.63, "lon": 47.89, "display_name": "Ленинский проспект, 24, Йошкар-Ола"},
            "radius_m": 500,
            "total": 2,
            "counts": {"Питание": 1, "Образование": 1},
            "places": [
                {"id": "node/1", "name": "Кафе", "category": "Питание", "distance_m": 120, "lat": 56.631, "lon": 47.891},
                {"id": "node/2", "name": "Школа", "category": "Образование", "distance_m": 260, "lat": 56.632, "lon": 47.892},
            ],
            "source": "OpenStreetMap",
        }
        post.return_value = response

        result = analyze_neighborhood("Йошкар-Ола, Ленинский проспект, 24")

        self.assertEqual(result["total"], 2)
        self.assertEqual(result["radius_m"], 500)
        self.assertEqual(len(result["grouped"]["Питание"]), 1)
        self.assertEqual(result["closest_by_category"]["Образование"]["name"], "Школа")
        post.assert_called_once()

    @patch("neighborhood_service.requests.post")
    def test_maps_geo_not_found_status(self, post):
        response = Mock()
        response.status_code = 404
        response.json.return_value = {"error": "Адрес не найден."}
        post.return_value = response

        with self.assertRaises(NeighborhoodServiceError) as raised:
            analyze_neighborhood("Несуществующий адрес, 123")

        self.assertEqual(raised.exception.status_code, 404)

    @patch("neighborhood_service.requests.post", side_effect=__import__("requests").Timeout())
    def test_timeout_is_reported_as_gateway_timeout(self, post):
        with self.assertRaises(NeighborhoodServiceError) as raised:
            analyze_neighborhood("Йошкар-Ола, Ленинский проспект, 24")
        self.assertEqual(raised.exception.status_code, 504)


if __name__ == "__main__":
    unittest.main()
