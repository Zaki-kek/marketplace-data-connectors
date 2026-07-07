"""marketplace-data-connectors - resilient connectors to public marketplace APIs.

Public modules:
- wb_public      : Wildberries public JSON API (search, card, sales).
- wordstat       : Yandex Wordstat (manual YAML + Cloud Search API mode).
- google_trends  : Google Trends via pytrends (unofficial).
- ozon_public    : Ozon public data (manual YAML mode).

Each connector emits a single JSON contract to stdout, uses TTL-cache
plus backoff on 429/5xx, and falls back to a YAML template when an API
is unavailable.
"""

from __future__ import annotations

__all__ = [
    "wb_public",
    "wordstat",
    "google_trends",
    "ozon_public",
]

__version__ = "0.1.0"
