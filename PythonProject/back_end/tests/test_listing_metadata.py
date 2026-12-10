import unittest

from listing_metadata import validate_listing_metadata, validate_photos


class ListingMetadataTests(unittest.TestCase):
    def test_normalizes_address_and_photo_urls(self):
        data = validate_listing_metadata({
            "address": "  Ленинский проспект, 24  ",
            "district": "  Центр ",
            "photos": [
                "https://cdn.example.test/photo-1.jpg",
                {"url": "https://cdn.example.test/photo-2.jpg", "alt": "  Кухня  "}
            ],
            "listing_url": "https://example.test/listing/123",
            "latitude": 56.63,
            "longitude": 47.89,
            "year_built": 2018,
        })
        self.assertEqual(data["address"], "Ленинский проспект, 24")
        self.assertEqual(data["district"], "Центр")
        self.assertEqual(data["photos"][1]["alt"], "Кухня")
        self.assertEqual(data["year_built"], 2018)

    def test_rejects_non_http_photo_url(self):
        with self.assertRaises(ValueError):
            validate_photos(["javascript:alert(1)"])

    def test_rejects_too_many_photos(self):
        with self.assertRaises(ValueError):
            validate_photos(["https://example.test/p.jpg"] * 21)

    def test_rejects_invalid_coordinates(self):
        with self.assertRaises(ValueError):
            validate_listing_metadata({"latitude": 120})

    def test_rejects_invalid_listing_status(self):
        with self.assertRaises(ValueError):
            validate_listing_metadata({"listing_status": "maybe"})

    def test_accepts_known_listing_source(self):
        data = validate_listing_metadata({"source": "cian"})
        self.assertEqual(data["source"], "cian")

    def test_rejects_unknown_listing_source(self):
        with self.assertRaises(ValueError):
            validate_listing_metadata({"source": "unknown-site"})

    def test_allows_clearing_optional_fields(self):
        self.assertEqual(
            validate_listing_metadata({"address": None, "listing_url": ""}),
            {"address": None, "listing_url": None},
        )


if __name__ == "__main__":
    unittest.main()
