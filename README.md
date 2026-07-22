# marketplace-data-connectors

[![CI](https://github.com/Zaki-kek/marketplace-data-connectors/actions/workflows/ci.yml/badge.svg)](https://github.com/Zaki-kek/marketplace-data-connectors/actions/workflows/ci.yml)

Resilient data connectors to PUBLIC marketplace and search-demand APIs, built for analyst pipelines. Four connectors - Wildberries, Yandex Wordstat, Google Trends, Ozon - each exposing the same JSON contract on stdout so they can be chained from a shell or wrapped by an agent.

No seller logins, no scraping of protected pages. Everything runs against public JSON endpoints or a manual YAML fallback that a human fills in from the browser.

## Why it exists

Market research needs several noisy sources normalized into one shape. These connectors do the boring part:

- one JSON contract for every source, so downstream code parses once;
- a TTL cache on disk (YAML), so repeated runs do not hammer the APIs;
- backoff and retry on 429 / 5xx / transient network errors;
- a YAML template fallback for sources that cannot be fetched headlessly, so the pipeline never hard-blocks.

## Connectors

| Connector | Source | Mode | Auth |
|-----------|--------|------|------|
| `wb_public` | Wildberries public JSON API (search, card, sales) | live fetch + cache | none |
| `wordstat` | Yandex Wordstat | manual YAML, or Cloud Search API | API key optional |
| `google_trends` | Google Trends (via `pytrends`, unofficial) | live fetch + cache | none |
| `ozon_public` | Ozon public data | manual YAML | none |

`wb_public` and `google_trends` fetch live and cache the result. `wordstat` and `ozon_public` default to a manual YAML template (Ozon is behind a JS challenge, Wordstat needs a Cloud account) and can be upgraded to live API mode when credentials are available.

## Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Only `pyyaml` is strictly required. `pytrends` + `urllib3` are needed for the Google Trends connector; `python-dotenv` is optional (auto-loads `.env` for Wordstat API mode).

## Usage

Every command prints JSON to stdout and exits non-zero on failure.

### Wildberries

```bash
# top-N products for a query plus aggregate stats
python -m connectors.wb_public --analyze "антистресс кнопка" --n 100

# raw card details plus sales quantity
python -m connectors.wb_public --card 100000001

# what is already cached
python -m connectors.wb_public --list-cache
```

### Google Trends

```bash
python -m connectors.google_trends --analyze "антистресс кнопка"
python -m connectors.google_trends --analyze "fidget toy" --geo US
python -m connectors.google_trends --list-cache
```

### Yandex Wordstat

```bash
# create a YAML template to fill by hand from wordstat.yandex.ru
python -m connectors.wordstat --template "антистресс кнопка"

# read the filled template back as JSON
python -m connectors.wordstat --fetch "антистресс кнопка"

# live mode (needs YANDEX_CLOUD_API_KEY + YANDEX_CLOUD_FOLDER_ID)
python -m connectors.wordstat --api "антистресс кнопка"
```

### Ozon

```bash
python -m connectors.ozon_public --template "антистресс кнопка"
python -m connectors.ozon_public --fetch "антистресс кнопка"
python -m connectors.ozon_public --list
```

## JSON contract

All connectors return one of two envelope shapes:

Success:

```json
{ "status": "ok_fetched", "data": { "...": "source-specific payload" } }
```

Cached hit (within TTL):

```json
{ "status": "ok_cached", "age_hours": 3.1, "data": { "...": "..." } }
```

Failure:

```json
{ "error": "search_failed", "query": "...", "details": [ { "...": "..." } ] }
```

The `data` payload carries a `stats` block with comparable fields across sources (median price, unique sellers / brands, feedbacks, concentration proxies) so an analyst can line up Wildberries and Ozon side by side.

## Resilience details

- TTL cache: WB 6h, Google Trends 24h, Wordstat API 24h. Set `--force` to bypass.
- Cache is written atomically (temp file plus `os.replace`) to survive concurrent writers and crashes.
- Backoff: exponential sleep on HTTP 429 and 5xx, on empty 200 bodies, and on socket errors, with a bounded retry count.
- Error bodies are read with a hard size cap to avoid oversized-response issues.
- Google Trends monkey-patches `urllib3` `Retry` for `pytrends` compatibility with `urllib3` 2.x.

## Caching layout

Each connector writes YAML cache files into its own data directory next to the code:

```
connectors/wb_data/
connectors/gtrends_data/
connectors/wordstat_data/
connectors/ozon_data/
```

These directories are gitignored - real collected data never enters version control.

## Testing

Tests are fully offline: the network layer is mocked and fixtures are synthetic.

```bash
pip install -r requirements.txt
pytest -q
```

## Legal note

These connectors read publicly available endpoints and respect polite pacing (inter-request sleeps, TTL cache). You are responsible for complying with each service's terms of use and applicable law in your jurisdiction.

## License

MIT - see [LICENSE](LICENSE).
