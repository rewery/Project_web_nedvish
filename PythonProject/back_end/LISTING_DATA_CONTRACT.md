# FAIR listing data contract

This contract prepares FAIR for a future listing source adapter. It does **not** scrape Avito, Cian, Domclick, or any other site. A source may be connected only after its permitted access method and terms are confirmed.

## Apartment fields

Required fields for creating a listing:

- `city`: city name
- `rooms`: integer; `0` means studio
- `price`: total price in RUB
- `area`: total area in m²

Optional property fields:

- `floor`, `total_floors`
- `address`, `district`
- `building_type`, `year_built`
- `building_condition`, `description`
- `latitude`, `longitude`

Source and media fields:

- `source`: one of `manual`, `demo`, `import`, `avito`, `cian`, `domclick`
- `source_id`: stable identifier from the source, when permitted
- `listing_url`: canonical listing page URL
- `photos`: up to 20 HTTP(S) URLs, or objects like `{"url":"https://...","alt":"Кухня"}`
- `listing_status`: `active`, `inactive`, `sold`, or `archived`

## API

- `GET /api/apartments` — list catalog entries.
- `POST /api/apartments` — create a listing. Required fields above plus optional metadata.
- `GET /api/apartments/{id}` — fetch one listing.
- `PUT /api/apartments/{id}` — update listing fields and metadata.
- `POST /api/neighborhood/analyze` — obtain a neighborhood report for an address through the separate Property Geo service.

## Example payload

```json
{
  "city": "Йошкар-Ола",
  "rooms": 2,
  "price": 5400000,
  "area": 54.2,
  "floor": 5,
  "total_floors": 9,
  "address": "Ленинский проспект, 24",
  "district": "Центральная часть",
  "building_type": "Панельный",
  "year_built": 2018,
  "source": "import",
  "source_id": "provider-listing-id",
  "listing_url": "https://example.org/listing/123",
  "photos": [
    "https://cdn.example.org/listing/123/photo-1.jpg"
  ],
  "listing_status": "active"
}
```

Photo links are validated as HTTP(S) URLs. FAIR stores references; it does not download or mirror source images. A source adapter must respect the source's terms, image rights, rate limits, and attribution requirements.
