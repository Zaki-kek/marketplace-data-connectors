#!/usr/bin/env python3
"""
connectors/google_trends.py - Google Trends data source.

Использует pytrends (неофициальный API, эмуляция веб-запросов).
Без логина и токенов. Иногда rate-limit на 429 - есть retry + backoff.

Что собирает:
  - interest_over_time за 5 лет (для past-линзы и сезонности)
  - interest_over_time за 12 мес (для текущей динамики)
  - related_queries (top + rising)
  - interest_by_region (топ регионов РФ)

Usage:
  python connectors/google_trends.py --analyze "запрос"
  python connectors/google_trends.py --list-cache
  python connectors/google_trends.py --analyze "запрос" --geo US   # сравнить с US

Output: JSON в stdout.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path

# pandas внутри pytrends плюётся FutureWarning'ами - глушим, чтобы
# stderr был чистым и не путал bash-pipeline.
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

# Monkey-patch для совместимости с urllib3 2.x.
# pytrends 4.9.2 использует устаревший параметр method_whitelist.
from urllib3.util.retry import Retry as _Retry
_orig_init = _Retry.__init__


def _patched_init(self, *args, **kwargs):
    if "method_whitelist" in kwargs:
        kwargs["allowed_methods"] = kwargs.pop("method_whitelist")
    return _orig_init(self, *args, **kwargs)


_Retry.__init__ = _patched_init

try:
    import yaml
except ImportError:
    print("PyYAML не установлен. pip install pyyaml", file=sys.stderr)
    sys.exit(1)

try:
    from pytrends.request import TrendReq
except ImportError:
    print("pytrends не установлен. pip install pytrends", file=sys.stderr)
    sys.exit(1)

DATA_DIR = Path(__file__).resolve().parent / "gtrends_data"
CACHE_TTL_HOURS = 24
INTER_REQUEST_SLEEP = 1.5  # пауза между запросами к Google


def slug(s: str, geo: str = "RU") -> str:
    s = s.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", "_", s)
    return f"{s[:90] or 'unnamed'}__{geo.lower()}"


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def hours_since(iso_string) -> float | None:
    if not iso_string:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_string).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except (ValueError, TypeError):
        return None


def emit_json(payload, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return code


# ===================== Pytrends helpers =====================

def _df_to_dict_indexed(df, value_col: str) -> dict:
    """DataFrame с date-index → {date_iso: value}.
    pytrends может вернуть колонку с лишними пробелами или в др регистре -
    ищем по точному совпадению, fallback на первую числовую колонку."""
    if df is None or df.empty:
        return {}
    # Найти подходящую колонку
    actual_col = None
    if value_col in df.columns:
        actual_col = value_col
    else:
        # Точное совпадение без пробелов и регистра
        norm_target = value_col.strip().lower()
        for c in df.columns:
            if str(c).strip().lower() == norm_target:
                actual_col = c
                break
        # Fallback: первая числовая колонка кроме isPartial
        if actual_col is None:
            for c in df.columns:
                if c != "isPartial":
                    actual_col = c
                    break
    if actual_col is None:
        return {}
    out = {}
    for idx, row in df.iterrows():
        try:
            out[idx.strftime("%Y-%m-%d")] = int(row[actual_col])
        except (ValueError, TypeError):
            continue
    return out


def _related_to_lists(related_dict, keyword: str):
    """pytrends.related_queries() → ({top: [...], rising: [...]}).
    Каждый элемент: {query, value}."""
    section = (related_dict or {}).get(keyword) or {}
    out = {"top": [], "rising": []}
    for kind in ("top", "rising"):
        df = section.get(kind)
        # df может быть None ИЛИ пустым DataFrame ИЛИ невалидным объектом
        if df is None:
            continue
        try:
            if hasattr(df, "empty") and df.empty:
                continue
            for _, row in df.iterrows():
                out[kind].append({
                    "query": row.get("query"),
                    "value": int(row.get("value", 0) or 0),
                })
        except (AttributeError, ValueError, TypeError):
            pass
    return out


def fetch_gtrends(keyword: str, geo: str = "RU") -> dict:
    """Собирает 4 блока данных: 5y dynamics, 12m dynamics, related,
    regions. Возвращает структурированный dict."""
    pt = TrendReq(
        hl="ru-RU" if geo == "RU" else "en-US",
        tz=180,
        retries=2,
        backoff_factor=2.0,
    )

    result = {
        "keyword": keyword,
        "geo": geo,
        "collected_at": iso_now(),
        "source": "google_trends",
    }
    errors = []

    # 1. Dynamics 5y (для past-линзы и сезонности)
    try:
        pt.build_payload([keyword], geo=geo, timeframe="today 5-y")
        df = pt.interest_over_time()
        result["dynamics_5y"] = _df_to_dict_indexed(df, keyword)
        time.sleep(INTER_REQUEST_SLEEP)
    except Exception as e:
        errors.append({"stage": "dynamics_5y", "error": str(e)[:200]})

    # 2. Dynamics 12m (для текущей динамики и MoM)
    try:
        pt.build_payload([keyword], geo=geo, timeframe="today 12-m")
        df = pt.interest_over_time()
        result["dynamics_12m"] = _df_to_dict_indexed(df, keyword)
        time.sleep(INTER_REQUEST_SLEEP)
    except Exception as e:
        errors.append({"stage": "dynamics_12m", "error": str(e)[:200]})

    # 3. Related queries (top + rising)
    try:
        rq = pt.related_queries()
        result["related_queries"] = _related_to_lists(rq, keyword)
    except Exception as e:
        errors.append({"stage": "related_queries", "error": str(e)[:200]})
        result["related_queries"] = {"top": [], "rising": []}

    time.sleep(INTER_REQUEST_SLEEP)

    # 4. Interest by region (топ-15)
    try:
        df_reg = pt.interest_by_region(
            resolution="REGION", inc_low_vol=False, inc_geo_code=False
        )
        if df_reg is not None and not df_reg.empty:
            df_reg = df_reg.sort_values(by=keyword, ascending=False).head(15)
            result["regions_top15"] = [
                {"region": idx, "score": int(row[keyword])}
                for idx, row in df_reg.iterrows()
                if row[keyword] > 0
            ]
        else:
            result["regions_top15"] = []
    except Exception as e:
        errors.append({"stage": "regions", "error": str(e)[:200]})
        result["regions_top15"] = []

    # Статистический расчёт
    d12 = result.get("dynamics_12m") or {}
    d5y = result.get("dynamics_5y") or {}
    if d12:
        vals = list(d12.values())
        result["stats"] = {
            "max_12m": max(vals) if vals else 0,
            "mean_12m": round(sum(vals) / len(vals), 1) if vals else 0,
            "last_4w_avg": (
                round(sum(vals[-4:]) / min(4, len(vals)), 1) if vals else 0
            ),
            "first_4w_avg": (
                round(sum(vals[:4]) / min(4, len(vals)), 1) if vals else 0
            ),
        }
    if d5y:
        vals_5y = list(d5y.values())
        result["stats"] = result.get("stats") or {}
        result["stats"]["max_5y"] = max(vals_5y) if vals_5y else 0
        result["stats"]["mean_5y"] = (
            round(sum(vals_5y) / len(vals_5y), 1) if vals_5y else 0
        )

    if errors:
        result["partial_errors"] = errors
    return result


# ===================== Cache =====================

def cache_path(keyword: str, geo: str) -> Path:
    return DATA_DIR / f"{slug(keyword, geo)}.yaml"


def cache_read(keyword: str, geo: str) -> dict | None:
    p = cache_path(keyword, geo)
    if not p.exists():
        return None
    try:
        return yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return None


def cache_write(keyword: str, geo: str, data: dict) -> Path:
    """Атомарная запись (см. wb_public.cache_write)."""
    import os, tempfile
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    p = cache_path(keyword, geo)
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


def cache_fresh(data: dict | None) -> bool:
    if not data:
        return False
    age = hours_since(data.get("collected_at"))
    return age is not None and age < CACHE_TTL_HOURS


# ===================== Commands =====================

def cmd_analyze(keyword: str, geo: str, force: bool) -> int:
    cached = cache_read(keyword, geo)
    if cached and cache_fresh(cached) and not force:
        return emit_json({
            "status": "ok_cached",
            "age_hours": round(hours_since(cached["collected_at"]) or 0, 1),
            "data": cached,
        })

    try:
        data = fetch_gtrends(keyword, geo)
    except Exception as e:
        return emit_json({
            "error": "fetch_failed",
            "keyword": keyword,
            "geo": geo,
            "details": str(e)[:300],
        }, code=2)

    cache_write(keyword, geo, data)
    return emit_json({"status": "ok_fetched", "data": data})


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
                "keyword": d.get("keyword"),
                "geo": d.get("geo"),
                "collected_at": d.get("collected_at"),
                "max_12m": stats.get("max_12m"),
                "mean_12m": stats.get("mean_12m"),
            })
        except yaml.YAMLError as e:
            items.append({"file": f.name, "error": f"yaml_invalid: {e}"})
    return emit_json({"items": items, "count": len(items)})


def main() -> int:
    p = argparse.ArgumentParser(description="Google Trends data source.")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--analyze", metavar="KEYWORD",
                   help="Собрать данные по запросу.")
    g.add_argument("--list-cache", action="store_true",
                   help="Что в кеше.")
    p.add_argument("--geo", default="RU",
                   help="Регион (RU, US, DE и т.д.). Default RU.")
    p.add_argument("--force", action="store_true",
                   help="Перезаписать кеш, не использовать TTL.")
    args = p.parse_args()

    if args.list_cache:
        return cmd_list_cache()
    if args.analyze:
        return cmd_analyze(args.analyze, args.geo.upper(), args.force)
    return 1


if __name__ == "__main__":
    sys.exit(main())
