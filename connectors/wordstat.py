#!/usr/bin/env python3
"""
connectors/wordstat.py - Yandex Wordstat data source.

Two modes:

  1. MANUAL (работает сразу, без токенов):
     - `--template "запрос"` создаёт YAML-шаблон в connectors/wordstat_data/.
     - шаблон заполняется вручную из wordstat.yandex.ru (5 мин/ключ).
     - `--fetch "запрос"` читает YAML и выводит JSON в stdout.

  2. API (заглушка, доделать когда будет токен и схема):
     - `--api "запрос"` вызовет Yandex Wordstat API beta.
     - Требует YANDEX_CLOUD_API_KEY и YANDEX_CLOUD_FOLDER_ID
       в окружении (см. .env.example).
     - Эндпоинт и схема - TODO. Заполнить из официальной документации.

Usage:
  python connectors/wordstat.py --list
  python connectors/wordstat.py --template "антистресс кнопка"
  python connectors/wordstat.py --fetch "антистресс кнопка"
  python connectors/wordstat.py --api "антистресс кнопка"     # TODO

Output: JSON в stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import yaml
except ImportError:
    print("PyYAML не установлен. Установи: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).resolve().parent / "wordstat_data"

# Автоматически подгружаем .env из корня проекта, если переменные ещё
# не в окружении. Это нужно чтобы парсер можно было вызывать из bash
# без ручного source .env.
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=False)
except ImportError:
    pass  # dotenv опционален, без него работает с уже установленными env

# Yandex Cloud Search API (Wordstat).
# API-key + folder_id из Cloud Console; сервисному аккаунту нужна роль
# search-api.user (или executor).
API_KEY_ENV = "YANDEX_CLOUD_API_KEY"
FOLDER_ID_ENV = "YANDEX_CLOUD_FOLDER_ID"
API_BASE = "https://searchapi.api.cloud.yandex.net/v2/wordstat"

TEMPLATE_YAML = """\
# Yandex Wordstat - заполни цифры из браузера: https://wordstat.yandex.ru/
# Регион: Россия (по умолчанию). Окно: 30 дней (default Wordstat).
# Все поля со значением null - заполнить или оставить null если данных нет.

keyword: {keyword!r}
collected_at: "{date}"
source: manual

# Главная цифра - «Показы в месяц» по запросу в РФ.
total_shows_per_month: null

# Правая колонка «Что искали со словом ...» - топ-15 связанных запросов.
# Берёшь как минимум первые 5-10. Цифры из той же колонки.
related_queries:
  - {{ query: "<полный запрос>", shows_per_month: null }}
  - {{ query: "<...>", shows_per_month: null }}

# Колонка «Запросы, похожие на ...» - синонимичные запросы.
synonyms:
  - {{ query: "<синоним>", shows_per_month: null }}

# Вкладка «История запросов» в Wordstat - помесячная динамика за 24 мес.
# Если включил - копируешь по месяцам. Если нет - оставь все null.
dynamics_24m:
  # формат: "YYYY-MM": <int>
  # пример: "2024-04": 12500

# Вкладка «По регионам» - доля показов по топ-10 регионов.
regional_top10:
  - {{ region: "Москва", shows_pct: null }}
  - {{ region: "Санкт-Петербург", shows_pct: null }}

# Свободный текст: что заметил, странности, накрутка, сезонные пики.
notes: ""
"""


def slug(keyword: str) -> str:
    """Filesystem-safe slug from keyword (UTF-8 кириллица сохраняется)."""
    s = keyword.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", "_", s)
    return s[:100] or "unnamed"


def emit_json(payload: dict, code: int = 0) -> int:
    """Pretty JSON to stdout, exit with code."""
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return code


def cmd_template(keyword: str, force: bool) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fpath = DATA_DIR / f"{slug(keyword)}.yaml"
    if fpath.exists() and not force:
        print(f"Файл уже существует: {fpath}", file=sys.stderr)
        print("Используй --force для перезаписи.", file=sys.stderr)
        return 1
    content = TEMPLATE_YAML.format(
        keyword=keyword,
        date=datetime.now().strftime("%Y-%m-%d"),
    )
    fpath.write_text(content, encoding="utf-8")
    print(f"Создан шаблон: {fpath}", file=sys.stderr)
    print(
        "Открой в редакторе, заполни цифры из wordstat.yandex.ru, сохрани.",
        file=sys.stderr,
    )
    return 0


def cmd_list() -> int:
    if not DATA_DIR.exists():
        return emit_json({"items": [], "data_dir": str(DATA_DIR)})
    items = []
    for f in sorted(DATA_DIR.glob("*.yaml")):
        try:
            data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            filled = data.get("total_shows_per_month") is not None
            items.append({
                "file": f.name,
                "keyword": data.get("keyword"),
                "collected_at": data.get("collected_at"),
                "filled": filled,
                "total_shows_per_month": data.get("total_shows_per_month"),
            })
        except yaml.YAMLError as e:
            items.append({"file": f.name, "error": f"yaml_invalid: {e}"})
    return emit_json({"items": items, "count": len(items)})


def cmd_fetch_manual(keyword: str) -> int:
    fpath = DATA_DIR / f"{slug(keyword)}.yaml"
    if not fpath.exists():
        return emit_json(
            {
                "error": "not_collected",
                "keyword": keyword,
                "expected_path": str(fpath),
                "hint": (
                    f"Сначала: python connectors/wordstat.py --template "
                    f"'{keyword}'"
                ),
            },
            code=2,
        )
    try:
        data = yaml.safe_load(fpath.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        return emit_json(
            {"error": "yaml_invalid", "keyword": keyword, "details": str(e)},
            code=3,
        )

    if data.get("total_shows_per_month") is None:
        return emit_json(
            {
                "error": "not_filled",
                "keyword": keyword,
                "path": str(fpath),
                "hint": (
                    "Шаблон создан, но total_shows_per_month=null. "
                    "Заполни цифры из wordstat.yandex.ru."
                ),
            },
            code=4,
        )

    return emit_json({"status": "ok", "data": data})


def _api_request(endpoint: str, body: dict, api_key: str) -> dict:
    """POST к Yandex Cloud Search API. Возвращает распарсенный JSON
    либо словарь {error, http_code, raw}."""
    url = f"{API_BASE}/{endpoint}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Api-Key {api_key}",
            "Content-Type": "application/json",
        },
    )
    import socket
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data_bytes = resp.read()
            if not data_bytes:
                return {
                    "_http_error": 0,
                    "_endpoint": endpoint,
                    "raw": "(empty body)",
                }
            return json.loads(data_bytes.decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Лимит: 10 KB тела ошибки, защита от DoS-ответов
        try:
            raw = e.read(10240).decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw": raw[:1500]}
        return {"_http_error": e.code, "_endpoint": endpoint, **payload}
    except (socket.timeout, ConnectionResetError, BrokenPipeError, OSError) as e:
        return {
            "_http_error": 0,
            "_endpoint": endpoint,
            "raw": f"socket error: {type(e).__name__}: {e}",
        }
    except json.JSONDecodeError as e:
        return {
            "_http_error": 0,
            "_endpoint": endpoint,
            "raw": f"json invalid: {e}",
        }


def _last_complete_month_iso() -> tuple[str, str]:
    """Возвращает (start, end) последнего ПОЛНОСТЬЮ завершённого месяца
    в RFC3339 UTC. API требует toDate = последний день месяца."""
    today = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    first_of_this = today.replace(day=1)
    last_of_prev = first_of_this - timedelta(days=1)
    first_of_prev = last_of_prev.replace(day=1)
    return (
        first_of_prev.isoformat().replace("+00:00", "Z"),
        last_of_prev.replace(hour=23, minute=59, second=59).isoformat().replace(
            "+00:00", "Z"
        ),
    )


def _months_ago_iso(months: int) -> str:
    """Первое число месяца N месяцев назад, в RFC3339 UTC."""
    today = datetime.now(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    year = today.year
    month = today.month - months
    while month <= 0:
        month += 12
        year -= 1
    return today.replace(year=year, month=month).isoformat().replace(
        "+00:00", "Z"
    )


def cmd_fetch_api(keyword: str, force: bool, dynamics_months: int = 24) -> int:
    api_key = os.environ.get(API_KEY_ENV)
    folder_id = os.environ.get(FOLDER_ID_ENV)
    missing = [n for n, v in ((API_KEY_ENV, api_key), (FOLDER_ID_ENV, folder_id))
               if not v]
    if missing:
        return emit_json(
            {
                "error": "missing_credentials",
                "missing": missing,
                "hint": "Заполни в .env. См. .env.example.",
            },
            code=5,
        )

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fpath = DATA_DIR / f"{slug(keyword)}.yaml"
    if fpath.exists() and not force:
        try:
            existing = yaml.safe_load(fpath.read_text(encoding="utf-8")) or {}
            if existing.get("source", "").startswith("api"):
                age_h = _hours_since(existing.get("collected_at"))
                if age_h is not None and age_h < 24:
                    return emit_json(
                        {
                            "status": "ok_cached",
                            "age_hours": round(age_h, 1),
                            "data": existing,
                        }
                    )
        except yaml.YAMLError:
            pass  # битый YAML - перезаписываем

    base_body = {"phrase": keyword, "folderId": folder_id}

    top = _api_request("topRequests", base_body, api_key)
    if "_http_error" in top:
        return emit_json(
            {"error": "api_failure", "stage": "topRequests", "details": top},
            code=6,
        )

    regs = _api_request(
        "regions",
        {**base_body, "regionType": "REGION_TYPE_REGIONS"},
        api_key,
    )
    if "_http_error" in regs:
        return emit_json(
            {"error": "api_failure", "stage": "regions", "details": regs},
            code=6,
        )

    from_iso = _months_ago_iso(dynamics_months)
    _, to_iso = _last_complete_month_iso()
    dyn = _api_request(
        "dynamics",
        {
            **base_body,
            "period": "PERIOD_MONTHLY",
            "fromDate": from_iso,
            "toDate": to_iso,
        },
        api_key,
    )
    if "_http_error" in dyn:
        return emit_json(
            {"error": "api_failure", "stage": "dynamics", "details": dyn},
            code=6,
        )

    dyn_items = dyn.get("results", [])
    dyn_24m = {
        item["date"][:7]: int(item.get("count", 0))
        for item in dyn_items
        if item.get("date")
    }
    total_last_month = (
        int(dyn_items[-1].get("count", 0)) if dyn_items else None
    )

    related = [
        {"query": x.get("phrase"), "shows_per_month": int(x.get("count", 0))}
        for x in top.get("results", [])[:15]
    ]
    synonyms = [
        {"query": x.get("phrase"), "shows_per_month": int(x.get("count", 0))}
        for x in (top.get("associations") or [])[:10]
    ]

    reg_items = regs.get("results", [])[:10]
    regional_top10 = [
        {
            "region_id": int(x.get("region", 0)),
            "shows_count": int(x.get("count", 0)),
            "share_pct": round(float(x.get("share", 0)) * 100, 4),
            "affinity_index": round(float(x.get("affinityIndex", 0)), 1),
        }
        for x in reg_items
    ]

    payload = {
        "keyword": keyword,
        "collected_at": datetime.now(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "source": "api_cloud_search",
        "total_shows_per_month": total_last_month,
        "related_queries": related,
        "synonyms": synonyms,
        "dynamics_24m": dyn_24m,
        "regional_top10": regional_top10,
        "notes": (
            "Собрано через Yandex Cloud Search API. "
            "regional_top10 содержит region_id (Yandex region IDs)."
        ),
    }

    fpath.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    return emit_json({"status": "ok_fetched", "path": str(fpath), "data": payload})


def _hours_since(iso_string) -> float | None:
    if not iso_string:
        return None
    try:
        if isinstance(iso_string, datetime):
            dt = iso_string
        else:
            s = str(iso_string).replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except (ValueError, TypeError):
        return None


def main() -> int:
    p = argparse.ArgumentParser(
        description=("Yandex Wordstat data source."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument(
        "--template",
        metavar="KEYWORD",
        help="Создать YAML-шаблон для ручного заполнения.",
    )
    g.add_argument(
        "--fetch",
        metavar="KEYWORD",
        help="Прочитать YAML по ключу и вернуть JSON.",
    )
    g.add_argument(
        "--api",
        metavar="KEYWORD",
        help="Получить через Yandex Wordstat API (заглушка, TODO).",
    )
    g.add_argument(
        "--list",
        action="store_true",
        help="Показать все собранные ключи.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать существующее (с --template или --api).",
    )
    p.add_argument(
        "--months",
        type=int,
        default=24,
        help="Глубина dynamics в месяцах (только для --api). Default: 24.",
    )
    args = p.parse_args()

    if args.list:
        return cmd_list()
    if args.template:
        return cmd_template(args.template, args.force)
    if args.fetch:
        return cmd_fetch_manual(args.fetch)
    if args.api:
        return cmd_fetch_api(args.api, args.force, args.months)
    return 1


if __name__ == "__main__":
    sys.exit(main())
