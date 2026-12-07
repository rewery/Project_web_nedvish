"""One-off, rate-limited live Nominatim smoke test for Yoshkar-Ola addresses."""
from __future__ import annotations

import json
import time
from pathlib import Path

import requests

from property_intelligence.geography.geocoding import (
    NOMINATIM_URL, USER_AGENT, parse_nominatim_result,
)

CASES = [
    {
        "label": "Эшкинина, 6",
        "variants": ["ул. Эшкинина, 6"],
        "city": "Йошкар-Ола",
    },
    {
        "label": "бульвар Чавайна, 19А",
        "variants": [
            "б-р Чавайна, 19А",
            "бульвар Чавайна, 19А",
            "Чавайна, 19А",
        ],
        "city": "Йошкар-Ола",
    },
]


def main() -> None:
    report = []
    request_count = 0
    with requests.Session() as session:
        for case in CASES:
            attempts = []
            selected = {"status": "not_found"}
            for variant in case["variants"]:
                if request_count:
                    time.sleep(1.2)  # Nominatim public API: max one request/second.
                request_count += 1
                response = session.get(
                    NOMINATIM_URL,
                    params={
                        "q": f'{variant}, {case["city"]}, Россия',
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
                parsed = parse_nominatim_result(rows, variant, case["city"])
                attempts.append({
                    "query": f'{variant}, {case["city"]}, Россия',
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
                    "parsed": parsed,
                })
                selected = parsed
                if parsed.get("precision") in {"building", "street"}:
                    break
            report.append({
                "label": case["label"],
                "attempt_count": len(attempts),
                "attempts": attempts,
                "selected": selected,
            })

    output_path = Path("nominatim-live-smoke.json")
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"Report written to {output_path.resolve()}")


if __name__ == "__main__":
    main()
