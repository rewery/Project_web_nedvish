"""One-off, rate-limited live Nominatim smoke test for two Yoshkar-Ola addresses."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import requests

from property_intelligence.geography.geocoding import (
    NOMINATIM_URL, USER_AGENT, parse_nominatim_result,
)

ADDRESSES = [
    {"label": "Эшкинина, 6", "address": "ул. Эшкинина, 6", "city": "Йошкар-Ола"},
    {"label": "бульвар Чавайна, 19А", "address": "б-р Чавайна, 19А", "city": "Йошкар-Ола"},
]


def main() -> None:
    output = []
    with requests.Session() as session:
        for index, item in enumerate(ADDRESSES):
            if index:
                time.sleep(1.2)  # Nominatim public API: max one request/second.
            response = session.get(
                NOMINATIM_URL,
                params={
                    "q": f'{item["address"]}, {item["city"]}, Россия',
                    "format": "jsonv2",
                    "addressdetails": 1,
                    "limit": 5,
                    "countrycodes": "ru",
                },
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=(10, 25),
            )
            response.raise_for_status()
            rows = response.json()
            parsed = parse_nominatim_result(rows, item["address"], item["city"])
            output.append({
                "label": item["label"],
                "query": f'{item["address"]}, {item["city"]}, Россия',
                "http_status": response.status_code,
                "candidate_count": len(rows),
                "candidates": [
                    {
                        "display_name": row.get("display_name"),
                        "lat": row.get("lat"),
                        "lon": row.get("lon"),
                        "addresstype": row.get("addresstype"),
                        "address": row.get("address"),
                    } for row in rows
                ],
                "selected": parsed,
            })
    Path(os.getenv("GITHUB_WORKSPACE", ".")).joinpath(
        "nominatim-live-smoke.json"
    ).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
