"""Unit tests for parsers/ozon_public.py.

Покрывает баги:
- HIGH #30: ручная медиана `sorted()[n//2]` некорректна на чётной длине,
  должна использоваться `statistics.median()`.
- normalize: устойчивость к продуктам без price_rub.
- cmd_template: выводит CSV/YAML-шаблон с известными колонками.
"""
from __future__ import annotations

import io
import json
import statistics
import sys
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

import pytest
import yaml

# Гарантируем доступ к корню проекта
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from connectors import ozon_public  # noqa: E402


# ---------- Хелпер: запустить cmd_fetch и распарсить JSON-вывод ----------

def _run_cmd_fetch(tmp_path, monkeypatch, top_products):
    """Создаёт YAML с заданными top_products, вызывает cmd_fetch,
    возвращает разобранный JSON dict."""
    monkeypatch.setattr(ozon_public, "DATA_DIR", tmp_path, raising=True)
    keyword = "тест запрос"
    fpath = tmp_path / f"{ozon_public.slug(keyword)}.yaml"
    payload = {
        "keyword": keyword,
        "collected_at": "2026-04-25",
        "source": "manual",
        "top_products": top_products,
    }
    fpath.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(io.StringIO()):
        rc = ozon_public.cmd_fetch(keyword)
    assert rc == 0, f"cmd_fetch returned non-zero: {rc}, stdout={buf.getvalue()}"
    return json.loads(buf.getvalue())


# ============== Tests ==============

def test_ozon_median_correct_for_even_list(tmp_path, monkeypatch):
    """HIGH #30 - медиана чётного списка [100,200,300,400] = 250.

    Если код использует sorted(prices)[n//2], то получит 300 (неверно).
    Если использует statistics.median(), то получит 250.
    """
    products = [
        {"sku": 1, "name": "A", "brand": "B1", "seller": "S1",
         "price_rub": 100, "feedbacks": 10},
        {"sku": 2, "name": "B", "brand": "B2", "seller": "S2",
         "price_rub": 200, "feedbacks": 20},
        {"sku": 3, "name": "C", "brand": "B3", "seller": "S3",
         "price_rub": 300, "feedbacks": 30},
        {"sku": 4, "name": "D", "brand": "B4", "seller": "S4",
         "price_rub": 400, "feedbacks": 40},
    ]
    out = _run_cmd_fetch(tmp_path, monkeypatch, products)
    stats = out["data"]["stats"]
    # Sanity: документация/контракт вычислений
    assert statistics.median([100, 200, 300, 400]) == 250
    assert stats["median_price_rub"] == 250, (
        f"Median for even list [100,200,300,400] must be 250, "
        f"got {stats['median_price_rub']}. "
        f"Probably `sorted(prices)[n//2]` is used (HIGH #30)."
    )


def test_ozon_median_correct_for_odd_list(tmp_path, monkeypatch):
    """[100,200,300] → median=200."""
    products = [
        {"sku": 1, "name": "A", "brand": "B1", "seller": "S1",
         "price_rub": 100, "feedbacks": 1},
        {"sku": 2, "name": "B", "brand": "B2", "seller": "S2",
         "price_rub": 200, "feedbacks": 2},
        {"sku": 3, "name": "C", "brand": "B3", "seller": "S3",
         "price_rub": 300, "feedbacks": 3},
    ]
    out = _run_cmd_fetch(tmp_path, monkeypatch, products)
    stats = out["data"]["stats"]
    assert stats["median_price_rub"] == 200


def test_ozon_median_returns_none_for_empty(tmp_path, monkeypatch):
    """Пустой prices список (все товары без цены) → median=None,
    statistics.median([]) не должен падать."""
    products = [
        # sku есть (filled), но цена отсутствует - prices будет пустым
        {"sku": 1, "name": "A", "brand": "B1", "seller": "S1",
         "price_rub": None, "feedbacks": 5},
        {"sku": 2, "name": "B", "brand": "B2", "seller": "S2",
         "price_rub": None, "feedbacks": 6},
    ]
    out = _run_cmd_fetch(tmp_path, monkeypatch, products)
    stats = out["data"]["stats"]
    assert stats["median_price_rub"] is None
    assert stats["min_price_rub"] is None
    assert stats["max_price_rub"] is None
    # n_collected всё равно считаем - товары filled (sku не None)
    assert stats["n_collected"] == 2


def test_normalize_handles_missing_price(tmp_path, monkeypatch):
    """Продукт без price_rub пропускается из расчёта prices,
    но остаётся в filled (sku не None) и считается в n_collected.
    Не должно быть KeyError / TypeError."""
    products = [
        {"sku": 1, "name": "A", "brand": "B1", "seller": "S1",
         "price_rub": 500, "feedbacks": 10},
        # без price_rub
        {"sku": 2, "name": "B", "brand": "B2", "seller": "S2",
         "price_rub": None, "feedbacks": 20},
        {"sku": 3, "name": "C", "brand": "B3", "seller": "S3",
         "price_rub": 700, "feedbacks": 30},
    ]
    out = _run_cmd_fetch(tmp_path, monkeypatch, products)
    stats = out["data"]["stats"]
    # Только 500 и 700 попали в prices → median=600
    assert stats["median_price_rub"] == 600
    assert stats["min_price_rub"] == 500
    assert stats["max_price_rub"] == 700
    assert stats["n_collected"] == 3  # все три заполнены (sku не None)


def test_cmd_template_outputs_csv_template(tmp_path, monkeypatch):
    """cmd_template создаёт YAML-шаблон с известными колонками.

    В Ozon-парсере шаблон в YAML-формате (а не CSV), но проверяем
    что в нём есть все ключевые поля карточки и метаданные.
    """
    monkeypatch.setattr(ozon_public, "DATA_DIR", tmp_path, raising=True)
    keyword = "антистресс кнопка"
    err_buf = io.StringIO()
    with redirect_stdout(io.StringIO()), redirect_stderr(err_buf):
        rc = ozon_public.cmd_template(keyword, force=False)
    assert rc == 0

    fpath = tmp_path / f"{ozon_public.slug(keyword)}.yaml"
    assert fpath.exists(), f"Template file not created at {fpath}"

    text = fpath.read_text(encoding="utf-8")
    # Известные «колонки» (поля карточки) - то, что аналитик будет
    # заполнять руками. Проверяем их наличие в шаблоне.
    expected_columns = [
        "keyword:",
        "collected_at:",
        "source:",
        "total_in_niche:",
        "top_products:",
        "sku:",
        "name:",
        "brand:",
        "seller:",
        "price_rub:",
        "price_basic_rub:",
        "rating:",
        "feedbacks:",
        "is_new:",
        "china_pop_share_top30_pct_estimate:",
        "notes:",
    ]
    for col in expected_columns:
        assert col in text, f"Expected column {col!r} missing from template"

    # YAML должен парситься
    parsed = yaml.safe_load(text)
    assert parsed["keyword"] == keyword
    assert parsed["source"] == "manual"
    assert "top_products" in parsed
