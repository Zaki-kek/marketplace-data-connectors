#!/usr/bin/env python3
"""
connectors/ozon_public.py - Ozon public data source.

Ozon защищён JS-челленджем (fab_chlg) - простой HTTP-парсинг
без headless-браузера не работает. Поэтому на MVP только manual mode.

Modes:

  1. MANUAL (работает сразу):
     - `--template "запрос"` создаёт YAML-шаблон в connectors/ozon_data/.
     - шаблон заполняется вручную с ozon.ru/search/?text=<запрос>.
     - `--fetch "запрос"` читает YAML и выводит JSON в stdout.

  2. HEADLESS (заглушка, TODO):
     - Реализация через Playwright с обходом fab_chlg.
     - +200 МБ зависимостей, медленнее, хрупче.

Usage:
  python connectors/ozon_public.py --list
  python connectors/ozon_public.py --template "антистресс кнопка"
  python connectors/ozon_public.py --fetch "антистресс кнопка"
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except ImportError:
    print("PyYAML не установлен. pip install pyyaml", file=sys.stderr)
    sys.exit(1)

DATA_DIR = Path(__file__).resolve().parent / "ozon_data"

TEMPLATE_YAML = """\
# Ozon - заполни цифры из браузера: https://ozon.ru/search/?text=<запрос>
# Регион: Москва (default Ozon).
# Все поля null - заполнить или оставить null если данных нет.

keyword: {keyword!r}
collected_at: "{date}"
source: manual

# Сколько товаров найдено по запросу - цифра возле сортировки на Ozon.
total_in_niche: null

# Топ-10 карточек по сортировке «Сначала популярные».
# Для каждой карточки скопируй: название, бренд, продавец, цена,
# рейтинг, число отзывов. SKU из URL (число в /product/<name>-<id>/).
top_products:
  - sku: null
    name: ""
    brand: ""
    seller: ""           # «Продавец» в карточке
    price_rub: null      # текущая цена с СПП
    price_basic_rub: null  # перечёркнутая цена (без СПП), null если нет
    rating: null         # ★ 4.5
    feedbacks: null      # число отзывов
    is_new: false
  # повторить для топ-2 ... топ-10

# Цены по топ-10 (для статистического расчёта медианы, опц.):
# можно оставить null, значения берутся из top_products.

# Доля «китайских» селлеров в топ-30 (на глаз: продавцы с латинскими
# названиями, без «ИП» / «ООО» в карточке). Опц.
china_pop_share_top30_pct_estimate: null

# Свободный текст: что заметил, странности, перегретая ли ниша.
notes: ""
"""


def slug(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", "_", s)
    return s[:100] or "unnamed"


def emit_json(payload, code: int = 0) -> int:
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
        date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    )
    fpath.write_text(content, encoding="utf-8")
    print(f"Создан шаблон: {fpath}", file=sys.stderr)
    print(
        "Открой ozon.ru/search/?text=<запрос>, заполни цифры из карточек.",
        file=sys.stderr,
    )
    return 0


def cmd_list() -> int:
    if not DATA_DIR.exists():
        return emit_json({"items": [], "count": 0, "data_dir": str(DATA_DIR)})
    items = []
    for f in sorted(DATA_DIR.glob("*.yaml")):
        try:
            d = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            tp = d.get("top_products") or []
            filled_count = sum(
                1 for p in tp if p.get("sku") is not None
            )
            items.append({
                "file": f.name,
                "keyword": d.get("keyword"),
                "collected_at": d.get("collected_at"),
                "total_in_niche": d.get("total_in_niche"),
                "top_products_filled": filled_count,
            })
        except yaml.YAMLError as e:
            items.append({"file": f.name, "error": f"yaml_invalid: {e}"})
    return emit_json({"items": items, "count": len(items)})


def cmd_fetch(keyword: str) -> int:
    fpath = DATA_DIR / f"{slug(keyword)}.yaml"
    if not fpath.exists():
        return emit_json({
            "error": "not_collected",
            "keyword": keyword,
            "expected_path": str(fpath),
            "hint": (
                f"Сначала: python connectors/ozon_public.py --template "
                f"'{keyword}'"
            ),
        }, code=2)
    try:
        d = yaml.safe_load(fpath.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        return emit_json({
            "error": "yaml_invalid",
            "keyword": keyword,
            "details": str(e),
        }, code=3)

    tp = d.get("top_products") or []
    filled = [p for p in tp if p.get("sku") is not None]
    if not filled:
        return emit_json({
            "error": "not_filled",
            "keyword": keyword,
            "path": str(fpath),
            "hint": "В шаблоне нет ни одной заполненной карточки.",
        }, code=4)

    # Подсчёт базовой статистики из заполненного - чтобы вывод
    # сразу содержал сопоставимые поля с wb_public.
    prices = [p["price_rub"] for p in filled if p.get("price_rub")]
    feedbacks = [p["feedbacks"] for p in filled if p.get("feedbacks") is not None]
    sellers = [p["seller"] for p in filled if p.get("seller")]
    brands = [p["brand"] for p in filled if p.get("brand")]

    stats = {
        "n_collected": len(filled),
        "unique_sellers": len(set(sellers)),
        "unique_brands": len(set(brands)),
        "median_price_rub": (
            int(statistics.median(prices)) if prices else None
        ),
        "min_price_rub": min(prices) if prices else None,
        "max_price_rub": max(prices) if prices else None,
        "max_feedbacks": max(feedbacks) if feedbacks else None,
    }

    return emit_json({
        "status": "ok",
        "data": {**d, "stats": stats},
    })


def cmd_headless(keyword: str) -> int:
    """STUB: Playwright/headless mode."""
    return emit_json({
        "error": "headless_not_implemented",
        "keyword": keyword,
        "hint": (
            "Ozon защищён JS-челленджем fab_chlg. Нужен Playwright "
            "(+chromium ~200 МБ). Сейчас используй --fetch (manual mode)."
        ),
    }, code=6)


def main() -> int:
    p = argparse.ArgumentParser(description="Ozon public data source.")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--template", metavar="KEYWORD",
                   help="Создать YAML-шаблон для ручного заполнения.")
    g.add_argument("--fetch", metavar="KEYWORD",
                   help="Прочитать YAML и эмитить JSON.")
    g.add_argument("--headless", metavar="KEYWORD",
                   help="Headless mode (TODO, заглушка).")
    g.add_argument("--list", action="store_true",
                   help="Показать всё собранное.")
    p.add_argument("--force", action="store_true",
                   help="Перезаписать существующий шаблон.")
    args = p.parse_args()

    if args.list:
        return cmd_list()
    if args.template:
        return cmd_template(args.template, args.force)
    if args.fetch:
        return cmd_fetch(args.fetch)
    if args.headless:
        return cmd_headless(args.headless)
    return 1


if __name__ == "__main__":
    sys.exit(main())
