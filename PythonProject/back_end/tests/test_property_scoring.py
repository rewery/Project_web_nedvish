import unittest

from property_scoring import estimate_market_price


class FairPriceCategoryTests(unittest.TestCase):
    def setUp(self):
        self.segments = [
            (0, 30, "studio"),
            (1, 30, "1_small"),
            (1, 40, "1_medium"),
            (1, 50, "1_large"),
            (2, 40, "2_small"),
            (2, 55, "2_medium"),
            (2, 70, "2_large"),
            (3, 55, "3plus_small"),
            (3, 70, "3plus_medium"),
            (3, 90, "3plus_large"),
        ]

    def test_all_ten_segments_calculate_expected_reference_price(self):
        for index, (rooms, area, category) in enumerate(self.segments):
            with self.subTest(category=category):
                peers = [
                    {"id": f"{category}-{n}", "city": "Йошкар-Ола", "district": "Центр",
                     "rooms": rooms, "area": area, "price": int(area * rate)}
                    for n, rate in enumerate((100_000, 102_000, 98_000), start=1)
                ]
                subject = {
                    "id": f"subject-{index}", "city": "Йошкар-Ола",
                    "district": "Другой район", "rooms": rooms,
                    "area": area, "price": int(area * 120_000),
                }
                result = estimate_market_price(subject, peers + [subject])
                self.assertEqual(result["status"], "estimated")
                self.assertEqual(result["category"], category)
                self.assertEqual(result["scope"], "город · категория")
                self.assertEqual(result["market_price"], area * 100_000)
                self.assertEqual(result["comparable_count"], 3)
                self.assertAlmostEqual(result["deviation_percent"], 20.0)

    def test_prefers_district_peers_when_at_least_three_exist(self):
        subject = {"id": "s", "city": "Йошкар-Ола", "district": "Центр",
                   "rooms": 1, "area": 40, "price": 4_800_000}
        peers = [
            {"id": str(i), "city": "Йошкар-Ола", "district": "Центр",
             "rooms": 1, "area": 40, "price": 4_000_000}
            for i in range(3)
        ]
        peers += [
            {"id": "other", "city": "Йошкар-Ола", "district": "Сомбатхей",
             "rooms": 1, "area": 40, "price": 8_000_000}
        ]
        result = estimate_market_price(subject, peers + [subject])
        self.assertEqual(result["scope"], "район · категория")
        self.assertEqual(result["market_price"], 4_000_000)

    def test_ignores_extreme_price_outlier(self):
        subject = {"id": "s", "city": "Йошкар-Ола", "rooms": 1,
                   "area": 40, "price": 4_000_000}
        peers = [
            {"id": str(i), "city": "Йошкар-Ола", "rooms": 1,
             "area": 40, "price": int(40 * rate)}
            for i, rate in enumerate((100_000, 101_000, 99_000, 1_000_000))
        ]
        result = estimate_market_price(subject, peers + [subject])
        self.assertEqual(result["status"], "estimated")
        self.assertEqual(result["market_price"], 4_000_000)

    def test_does_not_depend_on_unrelated_cities(self):
        subject = {"id": "s", "city": "Йошкар-Ола", "rooms": 2,
                   "area": 55, "price": 5_500_000}
        peers = [
            {"id": str(i), "city": "Казань", "rooms": 2,
             "area": 55, "price": 100_000_000}
            for i in range(4)
        ]
        result = estimate_market_price(subject, peers + [subject])
        self.assertEqual(result["status"], "insufficient_data")


if __name__ == "__main__":
    unittest.main()
