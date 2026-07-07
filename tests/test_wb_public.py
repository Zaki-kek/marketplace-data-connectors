"""Юнит-тесты для parsers/wb_public.py.

Покрывает 16 тестов согласно ТЗ Phase 1:
- HTTP layer (8): retry на 429/5xx, socket.timeout, ConnectionResetError,
  пустой 200 OK, лимит body для HTTPError, exhaustion retries.
- normalize_product (4): защита от пустых sizes, sizes=[{}], price=None,
  + happy-path на реальной фикстуре.
- cache_write/cache_fresh (3): atomic replace, очистка tmp при ошибке,
  TTL-проверка.
- analyze_products sanity (1): не падает на feedbacks=[0,...].

HTTP-моки: monkeypatch на urllib.request.urlopen.
time.sleep также монкипатчится - иначе retry'ы будут реально ждать.
"""
from __future__ import annotations

import io
import json
import socket
from pathlib import Path

import pytest
import yaml

from connectors import wb_public


# ===================== Helpers =====================

class _FakeResp:
    """Контекст-менеджер, имитирующий `urllib.request.urlopen()`."""

    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self._body


def _make_http_error(code: int, body: bytes = b""):
    """Строит urllib.error.HTTPError с заданным телом ответа."""
    import urllib.error
    fp = io.BytesIO(body)
    err = urllib.error.HTTPError(
        url="http://test", code=code, msg="err", hdrs={}, fp=fp,
    )
    return err


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Глобально подменяем time.sleep - ни один тест не должен реально ждать."""
    monkeypatch.setattr(wb_public.time, "sleep", lambda *a, **kw: None)


@pytest.fixture
def patch_urlopen(monkeypatch):
    """Factory: подменяет urllib.request.urlopen списком ответов/исключений.

    Каждый элемент списка - либо callable (вызовется), либо bytes
    (вернётся завернутым в _FakeResp), либо Exception (будет raise).
    """
    def _apply(side_effects):
        calls = {"n": 0}
        seq = list(side_effects)

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if not seq:
                raise AssertionError("urlopen called more times than expected")
            item = seq.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                return item()
            if isinstance(item, (bytes, bytearray)):
                return _FakeResp(bytes(item))
            raise AssertionError(f"unsupported side-effect: {item!r}")

        monkeypatch.setattr(
            wb_public.urllib.request, "urlopen", fake_urlopen
        )
        return calls

    return _apply


# ===================== HTTP (8 tests) =====================

def test_http_get_json_returns_parsed_on_200(patch_urlopen):
    """1. urlopen вернул валидный JSON → http_get_json вернул dict."""
    body = json.dumps({"hello": "world", "n": 42}).encode("utf-8")
    patch_urlopen([body])

    result = wb_public.http_get_json("http://test/x")

    assert result == {"hello": "world", "n": 42}


def test_http_get_json_retries_on_429_then_succeeds(patch_urlopen):
    """2. CRIT #6 - retry на 429: HTTPError(429) затем валидный JSON."""
    body = json.dumps({"ok": True}).encode("utf-8")
    calls = patch_urlopen([_make_http_error(429), body])

    result = wb_public.http_get_json("http://test/x", retries=4)

    assert result == {"ok": True}
    assert calls["n"] == 2  # один retry - итого 2 вызова


def test_http_get_json_retries_on_5xx(patch_urlopen):
    """3. retry на 5xx: HTTPError(500) затем 200 OK."""
    body = json.dumps({"recovered": 1}).encode("utf-8")
    calls = patch_urlopen([_make_http_error(500), body])

    result = wb_public.http_get_json("http://test/x", retries=4)

    assert result == {"recovered": 1}
    assert calls["n"] == 2


def test_http_get_json_handles_socket_timeout(patch_urlopen):
    """4. CRIT #7 - socket.timeout не падает, возвращает error dict."""
    # Все попытки падают с socket.timeout.
    patch_urlopen([socket.timeout("read timeout")] * 5)

    result = wb_public.http_get_json("http://test/x", retries=4)

    assert isinstance(result, dict)
    assert result["error"] == "socket"
    assert "timeout" in result["reason"].lower()
    assert result["url"] == "http://test/x"


def test_http_get_json_handles_connection_reset(patch_urlopen):
    """5. ConnectionResetError → graceful error dict, без raise."""
    patch_urlopen([ConnectionResetError("peer reset")] * 5)

    result = wb_public.http_get_json("http://test/x", retries=4)

    assert isinstance(result, dict)
    assert result["error"] == "socket"
    assert "ConnectionResetError" in result["reason"]


def test_http_get_json_handles_empty_200_body_retries(patch_urlopen):
    """6. HIGH #26 - пустой 200 OK body → retry; вторая попытка валидна."""
    body = json.dumps({"after_retry": True}).encode("utf-8")
    calls = patch_urlopen([b"", body])

    result = wb_public.http_get_json("http://test/x", retries=4)

    assert result == {"after_retry": True}
    assert calls["n"] == 2


def test_http_get_json_limits_error_body_to_10kb(patch_urlopen):
    """7. HIGH #25 - HTTPError с body 50KB, в результате body <= 10KB."""
    big_body = b"X" * (50 * 1024)  # 50 KB
    err = _make_http_error(404, body=big_body)
    # 404 не ретраим - сразу читаем body и возвращаем.
    patch_urlopen([err])

    result = wb_public.http_get_json("http://test/x", retries=4)

    assert isinstance(result, dict)
    assert result["error"] == "http"
    assert result["http_code"] == 404
    # http_get_json делает e.read(10240) → получит максимум 10 KB,
    # потом обрезает до 500 символов для логов. Главное - не 50 KB.
    assert len(result["body"]) <= 10240


def test_http_get_json_returns_error_dict_after_max_retries(patch_urlopen):
    """8. Все попытки упали → возвращаем error dict, не raise."""
    # 5 попыток (retries=4 → 5 итераций), все падают с 500.
    patch_urlopen([_make_http_error(500) for _ in range(5)])

    result = wb_public.http_get_json("http://test/x", retries=4)

    assert isinstance(result, dict)
    assert result["error"] == "http"
    assert result["http_code"] == 500


# ===================== normalize_product (4 tests) =====================

def test_normalize_product_with_empty_sizes():
    """9. CRIT #8 - sizes=[] не должен падать с IndexError."""
    p = {"id": 123, "name": "no-sizes", "sizes": []}

    out = wb_public.normalize_product(p)

    assert out["nm_id"] == 123
    assert out["price_basic_rub"] is None
    assert out["price_product_rub"] is None
    assert out["discount_pct"] is None


def test_normalize_product_with_size_dict_no_price():
    """10. CRIT #8 - sizes=[{}] (dict без поля price) не падает."""
    p = {"id": 456, "name": "empty-size-dict", "sizes": [{}]}

    out = wb_public.normalize_product(p)

    assert out["nm_id"] == 456
    assert out["price_basic_rub"] is None
    assert out["price_product_rub"] is None
    assert out["discount_pct"] is None


def test_normalize_product_with_price_field_none():
    """11. CRIT #8 - sizes=[{"price": None}] не падает (price не dict)."""
    p = {"id": 789, "name": "price-none", "sizes": [{"price": None}]}

    out = wb_public.normalize_product(p)

    assert out["nm_id"] == 789
    assert out["price_basic_rub"] is None
    assert out["price_product_rub"] is None


def test_normalize_product_full_valid_response():
    """12. Happy-path: первый продукт из search_v4_normal.json."""
    fixture_path = (
        Path(__file__).resolve().parents[0]
        / "fixtures" / "wb_api_responses" / "search_v4_normal.json"
    )
    raw = json.loads(fixture_path.read_text(encoding="utf-8"))
    first = raw["data"]["products"][0]

    out = wb_public.normalize_product(first)

    assert out["nm_id"] == 100000001
    assert out["name"] == "Кофе зерновой Premium 1кг арабика"
    assert out["brand"] == "BrewMaster"
    assert out["supplier"] == "ООО Кофейня Премиум"
    assert out["feedbacks"] == 1532
    # price.basic=89000 копеек → 890 руб; price.product=59000 → 590 руб.
    assert out["price_basic_rub"] == 890
    assert out["price_product_rub"] == 590
    # discount = (1 - 59000/89000) * 100 ≈ 33.7%
    assert out["discount_pct"] == pytest.approx(33.7, abs=0.5)


# ===================== Cache (3 tests) =====================

def test_cache_write_atomic_via_replace(tmp_path, monkeypatch):
    """13. HIGH #27 - после cache_write нет .tmp файлов в DATA_DIR."""
    monkeypatch.setattr(wb_public, "DATA_DIR", tmp_path)

    payload = {"query": "тест", "stats": {"x": 1}}
    out_path = wb_public.cache_write("тест запрос", payload)

    assert out_path.exists()
    # tmp создаётся через tempfile.mkstemp с prefix=".{name}." и suffix=".tmp".
    leftover_tmp = list(tmp_path.glob(".*.tmp")) + list(tmp_path.glob("*.tmp"))
    assert leftover_tmp == [], f"найдены недочищенные tmp-файлы: {leftover_tmp}"
    # Проверим, что записанный YAML парсится обратно.
    loaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert loaded["query"] == "тест"


def test_cache_write_cleans_tmp_on_failure(tmp_path, monkeypatch):
    """14. yaml.safe_dump падает → tmp удалён, исключение пробрасывается."""
    monkeypatch.setattr(wb_public, "DATA_DIR", tmp_path)

    def boom(*a, **kw):
        raise RuntimeError("yaml dump failed")

    monkeypatch.setattr(wb_public.yaml, "safe_dump", boom)

    with pytest.raises(RuntimeError, match="yaml dump failed"):
        wb_public.cache_write("crash test", {"x": 1})

    # Главное - никаких .tmp не осталось (фактически, если safe_dump падает
    # ДО создания tmp - список и так пуст; но проверяем общий инвариант).
    leftover = list(tmp_path.glob(".*.tmp")) + list(tmp_path.glob("*.tmp"))
    assert leftover == [], f"tmp-файлы не подчищены: {leftover}"


def test_cache_fresh_within_ttl_returns_true_outside_returns_false():
    """15. cache_fresh: в пределах TTL → True, вне → False."""
    from datetime import datetime, timedelta, timezone

    # Свежий - collected_at 10 минут назад, TTL 6h.
    fresh_iso = (
        datetime.now(timezone.utc) - timedelta(minutes=10)
    ).isoformat().replace("+00:00", "Z")
    assert wb_public.cache_fresh({"collected_at": fresh_iso}, ttl_h=6) is True

    # Просрочен - 10 часов назад, TTL 6h.
    stale_iso = (
        datetime.now(timezone.utc) - timedelta(hours=10)
    ).isoformat().replace("+00:00", "Z")
    assert wb_public.cache_fresh({"collected_at": stale_iso}, ttl_h=6) is False

    # None / без collected_at - всегда False.
    assert wb_public.cache_fresh(None) is False
    assert wb_public.cache_fresh({}) is False


# ===================== Sanity (1 test) =====================

def test_analyze_top100_with_empty_feedbacks_no_crash():
    """16. HIGH #29 - products где feedbacks=[0,0,...] не должен падать
    на statistics.median (median([]) бы упал, но 0-list - нет; проверяем
    дополнительно, что нулевые prices также корректно обрабатываются)."""
    products = [
        {
            "id": i,
            "name": f"товар {i}",
            "brand": f"brand{i}",
            "brandId": i + 1000,
            "supplier": f"sup{i}",
            "supplierId": i + 5000,
            "feedbacks": 0,
            "rating": 0,
            "isNew": False,
            "sizes": [],  # нет цен → prices=[] для median
        }
        for i in range(10)
    ]

    # Должно отработать без StatisticsError, без ZeroDivisionError, без
    # IndexError на пустом prices/feedbacks.
    out = wb_public.analyze_products(
        query="тест", products=products, total=10, pages_fetched=1,
    )

    assert out["n_collected"] == 10
    assert out["stats"] is not None
    # prices пуст → median_price_rub None.
    assert out["stats"]["median_price_rub"] is None
    assert out["stats"]["avg_price_rub"] is None
    # feedbacks=[0]*10 → median=0, avg=0, max=0.
    assert out["stats"]["median_feedbacks"] == 0
    assert out["stats"]["avg_feedbacks"] == 0
    assert out["stats"]["max_feedbacks"] == 0
    # cr30 - sum_feedbacks=0 заменяется на 1, так что 0/1=0%.
    assert out["stats"]["cr30_proxy_pct"] == 0.0
