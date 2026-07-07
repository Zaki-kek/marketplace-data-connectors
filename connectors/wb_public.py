#!/usr/bin/env python3
"""
connectors/wb_public.py - WB public JSON parser.

Без логина и токенов. Использует публичный JSON-API WB:
  - search.wb.ru/exactmatch/ru/common/v4/search   - поиск по запросу
  - card.wb.ru/cards/detail                        - детали карточки
  - product-order-qnt.wildberries.ru/by-nm/        - продажи (qnt)

Что собирает:
  - active_sellers, unique_brands в топ-N
  - cr30_proxy через долю feedbacks топ-30 (proxy CR30)
  - china_pop_share_top30 - эвристика по supplier name
  - median price, avg feedbacks
  - top1_age косвенно через feedbacks (без отдельного запроса)

Usage:
  python connectors/wb_public.py --search "запрос" [--n 100]
  python connectors/wb_public.py --analyze "запрос" [--n 100]
  python connectors/wb_public.py --card <nm_id>
  python connectors/wb_public.py --list-cache

Output: JSON в stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except ImportError:
    print("PyYAML не установлен. pip install pyyaml", file=sys.stderr)
    sys.exit(1)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).resolve().parent / "wb_data"

DEFAULT_DEST = -1257786  # Москва - главный warehouse-default WB
CACHE_TTL_HOURS = 6
PAGE_SLEEP_SEC = 1.0  # пауза между страницами поиска
RETRY_429_SLEEP_SEC = 5.0
MAX_PAGES = 100  # WB ограничение

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/51.0.2704.103 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "ru,en;q=0.5",
}

SEARCH_URL = "https://search.wb.ru/exactmatch/ru/common/v4/search"
CARD_URL = "https://card.wb.ru/cards/detail"
SALES_URL = "https://product-order-qnt.wildberries.ru/by-nm/"


# ===================== HTTP / cache helpers =====================

def http_get_json(url: str, retries: int = 4) -> dict | list:
    """GET с retry на 429, пустой ответ и сетевые ошибки.
    Возвращает распарсенный JSON либо {error, http_code}.

    Retry-логика покрывает:
    - HTTP 429 / 5xx - экспоненциальный backoff
    - пустой 200 OK body (transient network issue)
    - socket.timeout, ConnectionResetError, BrokenPipeError
    """
    import socket
    last_err = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data_bytes = resp.read()
                if not data_bytes:
                    last_err = {"error": "empty_body", "url": url}
                    if attempt < retries:
                        time.sleep(RETRY_429_SLEEP_SEC * (attempt + 1))
                        continue
                    break
                return json.loads(data_bytes.decode("utf-8"))
        except urllib.error.HTTPError as e:
            # 429 и 5xx ретраим, остальные - фейл сразу
            if (e.code == 429 or 500 <= e.code < 600) and attempt < retries:
                time.sleep(RETRY_429_SLEEP_SEC * (attempt + 1))
                continue
            # Ограниченное чтение тела ошибки - защита от DoS-ответов
            try:
                body = e.read(10240).decode("utf-8", errors="replace")
            except Exception:
                body = ""
            last_err = {
                "error": "http",
                "http_code": e.code,
                "url": url,
                "body": body[:500] if body else "",
            }
        except urllib.error.URLError as e:
            last_err = {"error": "network", "reason": str(e.reason), "url": url}
            if attempt < retries:
                time.sleep(RETRY_429_SLEEP_SEC * (attempt + 1))
                continue
        except (socket.timeout, ConnectionResetError, BrokenPipeError, OSError) as e:
            last_err = {
                "error": "socket",
                "reason": f"{type(e).__name__}: {e}",
                "url": url,
            }
            if attempt < retries:
                time.sleep(RETRY_429_SLEEP_SEC * (attempt + 1))
                continue
        except json.JSONDecodeError as e:
            last_err = {"error": "json_invalid", "reason": str(e), "url": url}
        break
    return last_err or {"error": "unknown", "url": url}


def slug(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", "_", s)
    return s[:100] or "unnamed"


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def hours_since(iso_string) -> float | None:
    if not iso_string:
        return None
    try:
        s = str(iso_string).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except (ValueError, TypeError):
        return None


def emit_json(payload, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return code


# ===================== WB API calls =====================

def search_page(query: str, page: int = 1, sort: str = "popular",
                dest: int = DEFAULT_DEST, spp: int = 24) -> dict:
    params = {
        "appType": "1",
        "curr": "rub",
        "dest": str(dest),
        "page": str(page),
        "query": query,
        "resultset": "catalog",
        "sort": sort,
        "spp": str(spp),
        "suppressSpellcheck": "false",
    }
    url = f"{SEARCH_URL}?{urllib.parse.urlencode(params)}"
    return http_get_json(url)


def search_top_n(query: str, n: int = 100, sort: str = "popular") -> dict:
    """Собирает топ-N товаров через мульти-страничный поиск.
    Возвращает {products, total, pages_fetched, errors}."""
    products: list[dict] = []
    total = None
    errors: list[dict] = []
    page = 1
    while len(products) < n and page <= MAX_PAGES:
        data = search_page(query, page=page, sort=sort)
        if isinstance(data, dict) and "error" in data:
            errors.append({"page": page, **data})
            break
        if total is None:
            total = data.get("total")
        items = data.get("products") or data.get("data", {}).get("products", [])
        if not items:
            break
        products.extend(items)
        if len(items) < 100:
            break  # последняя страница
        page += 1
        if page <= MAX_PAGES and len(products) < n:
            time.sleep(PAGE_SLEEP_SEC)
    return {
        "products": products[:n],
        "total": total,
        "pages_fetched": page if products else 0,
        "errors": errors,
    }


def card_detail(nm_id: int, dest: int = DEFAULT_DEST) -> dict:
    params = {
        "appType": "1",
        "curr": "rub",
        "dest": str(dest),
        "spp": "24",
        "nm": str(nm_id),
    }
    url = f"{CARD_URL}?{urllib.parse.urlencode(params)}"
    return http_get_json(url)


def sales_by_nm(nm_id: int) -> dict:
    """Возвращает {nm_id, qnt, ...} либо ошибку."""
    url = f"{SALES_URL}?nm={nm_id}"
    data = http_get_json(url)
    if isinstance(data, list):
        return data[0] if data else {"nmId": nm_id, "qnt": 0}
    return data


# ===================== Normalize / analyze =====================

def normalize_product(p: dict) -> dict:
    """Из сырого WB-product → плоская структура.

    Защита: первый size может отсутствовать или быть пустым dict без поля
    price; все ключи опциональны и не должны падать с TypeError.
    """
    sizes = p.get("sizes") or []
    first_size = sizes[0] if (sizes and isinstance(sizes[0], dict)) else {}
    price = first_size.get("price") if isinstance(first_size.get("price"), dict) else {}
    if price is None:
        price = {}

    basic_kop = price.get("basic")
    product_kop = price.get("product")
    return {
        "nm_id": p.get("id"),
        "root": p.get("root"),
        "name": p.get("name"),
        "brand": p.get("brand"),
        "brand_id": p.get("brandId"),
        "supplier": p.get("supplier"),
        "supplier_id": p.get("supplierId"),
        "supplier_rating": p.get("supplierRating"),
        "entity": p.get("entity"),
        "subject_id": p.get("subjectId"),
        "subject_parent_id": p.get("subjectParentId"),
        "rating": p.get("rating"),
        "review_rating": p.get("reviewRating"),
        "nm_review_rating": p.get("nmReviewRating"),
        "feedbacks": p.get("feedbacks") or 0,
        "nm_feedbacks": p.get("nmFeedbacks") or 0,
        "is_new": p.get("isNew", False),
        "pics": p.get("pics"),
        "colors_count": len(p.get("colors") or []),
        "price_basic_rub": basic_kop // 100 if basic_kop else None,
        "price_product_rub": product_kop // 100 if product_kop else None,
        "discount_pct": (
            round((1 - product_kop / basic_kop) * 100, 1)
            if basic_kop and product_kop and basic_kop > 0
            else None
        ),
    }


# Эвристика «китайский селлер»: только латиница без кириллицы.
# Не идеально (Periodika, Magnetik и т.п. - российские с латиницей),
# но работает на ~80% случаев. Используется как proxy с поправкой
# через rationale.
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def looks_chinese(supplier: str | None) -> bool:
    if not supplier:
        return False
    s = supplier.strip()
    if _CYRILLIC_RE.search(s):
        return False
    if _LATIN_RE.search(s):
        return True
    return False  # только цифры/символы - не классифицируем


def analyze_products(query: str, products: list[dict], total: int | None,
                     pages_fetched: int) -> dict:
    """Высокоуровневый анализ топ-N."""
    if not products:
        return {
            "query": query,
            "collected_at": iso_now(),
            "n_collected": 0,
            "total_in_niche": total,
            "products": [],
            "stats": None,
            "warning": "no_products_returned",
        }

    norm = [normalize_product(p) for p in products]

    feedbacks = [p["feedbacks"] for p in norm]
    prices = [p["price_product_rub"] for p in norm if p["price_product_rub"]]

    by_feedbacks = sorted(norm, key=lambda x: x["feedbacks"], reverse=True)
    top30 = by_feedbacks[:30]
    top10 = by_feedbacks[:10]
    top3 = by_feedbacks[:3]

    sum_feedbacks = sum(feedbacks) or 1  # avoid div/0
    cr30 = round(sum(p["feedbacks"] for p in top30) / sum_feedbacks * 100, 1)
    cr10 = round(sum(p["feedbacks"] for p in top10) / sum_feedbacks * 100, 1)
    cr3 = round(sum(p["feedbacks"] for p in top3) / sum_feedbacks * 100, 1)

    suppliers_top30 = [p["supplier"] for p in top30 if p["supplier"]]
    chinese_top30 = sum(1 for s in suppliers_top30 if looks_chinese(s))
    china_pop_share = round(
        chinese_top30 / max(len(suppliers_top30), 1) * 100, 1
    )

    new_in_top30 = sum(1 for p in top30 if p.get("is_new"))

    return {
        "query": query,
        "collected_at": iso_now(),
        "n_collected": len(norm),
        "pages_fetched": pages_fetched,
        "total_in_niche": total,
        "stats": {
            "unique_suppliers": len(set(
                p["supplier_id"] for p in norm if p["supplier_id"]
            )),
            "unique_brands": len(set(
                p["brand_id"] for p in norm if p["brand_id"]
            )),
            "median_price_rub": (
                int(statistics.median(prices)) if prices else None
            ),
            "avg_price_rub": (
                int(statistics.mean(prices)) if prices else None
            ),
            "min_price_rub": min(prices) if prices else None,
            "max_price_rub": max(prices) if prices else None,
            "median_feedbacks": int(statistics.median(feedbacks)) if feedbacks else None,
            "avg_feedbacks": int(statistics.mean(feedbacks)) if feedbacks else None,
            "max_feedbacks": max(feedbacks) if feedbacks else None,
            "feedbacks_top1": top30[0]["feedbacks"] if top30 else 0,
            "rating_top10_avg": round(
                statistics.mean([
                    p["rating"] for p in top10 if p.get("rating")
                ]) if any(p.get("rating") for p in top10) else 0, 2
            ),
            "cr3_proxy_pct": cr3,
            "cr10_proxy_pct": cr10,
            "cr30_proxy_pct": cr30,
            "china_pop_share_top30_pct": china_pop_share,
            "new_in_top30": new_in_top30,
        },
        "products": norm,
    }


# ===================== Cache I/O =====================

def cache_path(query: str) -> Path:
    return DATA_DIR / f"{slug(query)}.yaml"


def cache_read(query: str) -> dict | None:
    p = cache_path(query)
    if not p.exists():
        return None
    try:
        return yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return None


def cache_write(query: str, data: dict) -> Path:
    """Атомарная запись через temp + os.replace - защита от гонки и
    повреждённых кешей при одновременной записи двумя процессами."""
    import os, tempfile
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    p = cache_path(query)
    yaml_text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(yaml_text)
        os.replace(tmp_path, p)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return p


def cache_fresh(data: dict | None, ttl_h: int = CACHE_TTL_HOURS) -> bool:
    if not data:
        return False
    age = hours_since(data.get("collected_at"))
    return age is not None and age < ttl_h


# ===================== Commands =====================

def cmd_search(query: str, n: int, force: bool, sort: str) -> int:
    cached = cache_read(query)
    if cached and cache_fresh(cached) and not force:
        return emit_json({
            "status": "ok_cached",
            "age_hours": round(hours_since(cached["collected_at"]) or 0, 1),
            "data": cached,
        })

    result = search_top_n(query, n=n, sort=sort)
    if result["errors"] and not result["products"]:
        return emit_json({
            "error": "search_failed",
            "query": query,
            "details": result["errors"],
        }, code=2)

    analyzed = analyze_products(
        query, result["products"], result["total"], result["pages_fetched"]
    )
    cache_write(query, analyzed)
    return emit_json({"status": "ok_fetched", "data": analyzed})


def cmd_analyze(query: str, n: int, force: bool) -> int:
    """Тот же search но с явным фокусом на stats."""
    return cmd_search(query, n, force, sort="popular")


def cmd_card(nm_id: int) -> int:
    detail = card_detail(nm_id)
    if isinstance(detail, dict) and "error" in detail:
        return emit_json({"error": "card_failed", "details": detail}, code=2)
    sales = sales_by_nm(nm_id)
    return emit_json({
        "status": "ok",
        "nm_id": nm_id,
        "card": detail,
        "sales": sales,
    })


def cmd_list_cache() -> int:
    if not DATA_DIR.exists():
        return emit_json({"items": [], "count": 0})
    items = []
    for f in sorted(DATA_DIR.glob("*.yaml")):
        try:
            d = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            stats = d.get("stats") or {}
            items.append({
                "file": f.name,
                "query": d.get("query"),
                "collected_at": d.get("collected_at"),
                "n_collected": d.get("n_collected"),
                "total_in_niche": d.get("total_in_niche"),
                "median_price_rub": stats.get("median_price_rub"),
                "cr30_proxy_pct": stats.get("cr30_proxy_pct"),
            })
        except yaml.YAMLError as e:
            items.append({"file": f.name, "error": f"yaml_invalid: {e}"})
    return emit_json({"items": items, "count": len(items)})


# ===================== Main =====================

def main() -> int:
    p = argparse.ArgumentParser(description="WB public JSON parser.")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--search", metavar="QUERY",
                   help="Топ-N товаров по запросу + статистика.")
    g.add_argument("--analyze", metavar="QUERY",
                   help="Алиас для --search с фокусом на stats.")
    g.add_argument("--card", metavar="NM_ID", type=int,
                   help="Детали карточки + продажи.")
    g.add_argument("--list-cache", action="store_true",
                   help="Что собрано в кеше.")
    p.add_argument("--n", type=int, default=100,
                   help="Сколько товаров собрать (default 100, max 1000).")
    p.add_argument("--force", action="store_true",
                   help="Перезаписать кеш, не использовать TTL.")
    p.add_argument("--sort", default="popular",
                   choices=["popular", "priceup", "pricedown", "newly", "rate"],
                   help="Сортировка WB.")
    args = p.parse_args()

    if args.list_cache:
        return cmd_list_cache()
    n = max(1, min(args.n, 1000))
    if args.search:
        return cmd_search(args.search, n, args.force, args.sort)
    if args.analyze:
        return cmd_analyze(args.analyze, n, args.force)
    if args.card is not None:
        return cmd_card(args.card)
    return 1


if __name__ == "__main__":
    sys.exit(main())
