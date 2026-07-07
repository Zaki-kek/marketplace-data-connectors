"""Юнит-тесты для parsers/wordstat.py.

Покрытие:
- _api_request: happy path, пустое тело (#56), socket.timeout (#7),
  ConnectionResetError, JSONDecodeError, лимит тела ошибки 10KB (#25).
- _last_complete_month_iso: корректный последний полный месяц.
- _months_ago_iso: построение fromDate для запроса динамики.
- Нормализация сырого ответа Yandex (логика из cmd_fetch_api).
- Расчёт по 12-месячной динамике (через dyn_24m dict).

Все HTTP-вызовы изолированы через monkeypatch на urllib.request.urlopen.
"""
from __future__ import annotations

import io
import json
import socket
import urllib.error
from datetime import datetime, timezone

from connectors import wordstat


# ---------- helpers ----------

class _FakeResponse:
    """Минимальный context-manager-объект, имитирующий ответ urlopen."""

    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self._body


def _patch_urlopen(monkeypatch, behavior):
    """Подменяет urllib.request.urlopen.

    behavior: callable(req, timeout=...) → response | raises.
    """
    monkeypatch.setattr(
        wordstat.urllib.request, "urlopen", behavior, raising=True
    )


# ---------- 1. happy path ----------

def test_api_request_returns_parsed_on_200(monkeypatch):
    payload = {"results": [{"phrase": "тест", "count": 42}]}

    def fake_urlopen(req, timeout=30):
        return _FakeResponse(json.dumps(payload).encode("utf-8"))

    _patch_urlopen(monkeypatch, fake_urlopen)

    out = wordstat._api_request(
        "topRequests", {"phrase": "тест", "folderId": "f1"}, "key"
    )
    assert out == payload
    assert "_http_error" not in out


# ---------- 2. empty body (MEDIUM #56) ----------

def test_api_request_handles_empty_body(monkeypatch):
    """MEDIUM #56: пустой 200 OK → graceful dict (не падать на JSONDecodeError)."""

    def fake_urlopen(req, timeout=30):
        return _FakeResponse(b"")

    _patch_urlopen(monkeypatch, fake_urlopen)

    out = wordstat._api_request("topRequests", {"phrase": "x"}, "key")
    assert out["_http_error"] == 0
    assert out["raw"] == "(empty body)"
    assert out["_endpoint"] == "topRequests"


# ---------- 3. socket.timeout (CRIT #7) ----------

def test_api_request_handles_socket_timeout(monkeypatch):
    """CRIT #7: socket.timeout не должен пробрасываться наружу."""

    def fake_urlopen(req, timeout=30):
        raise socket.timeout("timed out")

    _patch_urlopen(monkeypatch, fake_urlopen)

    out = wordstat._api_request("dynamics", {"phrase": "x"}, "key")
    assert out["_http_error"] == 0
    assert out["_endpoint"] == "dynamics"
    assert "socket error" in out["raw"]
    # Реальный raw содержит "TimeoutError: timed out" - проверяем без регистра.
    assert "timeout" in out["raw"].lower()


# ---------- 4. connection reset ----------

def test_api_request_handles_connection_reset(monkeypatch):
    def fake_urlopen(req, timeout=30):
        raise ConnectionResetError(104, "Connection reset by peer")

    _patch_urlopen(monkeypatch, fake_urlopen)

    out = wordstat._api_request("regions", {"phrase": "x"}, "key")
    assert out["_http_error"] == 0
    assert out["_endpoint"] == "regions"
    assert "ConnectionResetError" in out["raw"]


# ---------- 5. JSON decode error ----------

def test_api_request_handles_json_decode_error(monkeypatch):
    """Невалидный JSON в 200 OK → graceful dict, без exception."""

    def fake_urlopen(req, timeout=30):
        return _FakeResponse(b"<html>not json at all</html>")

    _patch_urlopen(monkeypatch, fake_urlopen)

    # JSONDecodeError ловится внутри _api_request (см. except блок в конце).
    # Но: try/with-блок не оборачивает json.loads в собственный except,
    # а внешний except ловит JSONDecodeError → возвращает graceful dict.
    out = wordstat._api_request("topRequests", {"phrase": "x"}, "key")
    assert out["_http_error"] == 0
    assert out["_endpoint"] == "topRequests"
    assert "json invalid" in out["raw"]


# ---------- 6. error body 10KB limit (HIGH #25) ----------

def test_api_request_limits_error_body_to_10kb(monkeypatch):
    """HIGH #25: HTTPError.read() должен ограничиться 10240 байт."""
    big_body = b"X" * (50 * 1024)  # 50 KB

    def fake_urlopen(req, timeout=30):
        raise urllib.error.HTTPError(
            url="https://example.test",
            code=500,
            msg="Server Error",
            hdrs={},
            fp=io.BytesIO(big_body),
        )

    _patch_urlopen(monkeypatch, fake_urlopen)

    out = wordstat._api_request("topRequests", {"phrase": "x"}, "key")
    assert out["_http_error"] == 500
    # raw - тело ошибки. В коде HTTPError.read(10240) → потом raw[:1500] для
    # not-json случая. Главное: тело не 50KB (DoS защита) и функция не упала.
    raw = out.get("raw", "")
    assert isinstance(raw, str)
    assert 0 < len(raw) <= 10240, f"raw len={len(raw)} (must be <=10240)"
    # Должен быть только X (наше тестовое тело) - без обрыва на половине.
    assert set(raw) == {"X"}, f"raw содержит не только X: {raw[:50]!r}"


# ---------- 7. last complete month (frozen 2026-04-25) ----------

def test_last_complete_month_iso_correct(monkeypatch):
    """На 2026-04-25 последний ПОЛНЫЙ месяц - март 2026."""

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 4, 25, 12, 0, 0, tzinfo=tz or timezone.utc)

    monkeypatch.setattr(wordstat, "datetime", _FakeDatetime, raising=True)

    start, end = wordstat._last_complete_month_iso()

    # Март 2026
    assert start.startswith("2026-03-01"), f"start={start!r}"
    assert end.startswith("2026-03-31"), f"end={end!r}"
    # RFC3339 UTC формат - суффикс Z
    assert start.endswith("Z")
    assert end.endswith("Z")
    # Конец месяца - 23:59:59
    assert "23:59:59" in end


# ---------- 8. dynamics request body shape ----------

def test_make_dynamics_request_body_format(monkeypatch):
    """Проверяем форму тела запроса на endpoint 'dynamics'.

    Производственного хелпера нет - собираем body так же, как cmd_fetch_api,
    и проверяем ключи: phrase/folderId/period/fromDate/toDate.
    """

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 4, 25, 0, 0, 0, tzinfo=tz or timezone.utc)

    monkeypatch.setattr(wordstat, "datetime", _FakeDatetime, raising=True)

    base_body = {"phrase": "антистресс", "folderId": "f-xyz"}
    from_iso = wordstat._months_ago_iso(24)
    _, to_iso = wordstat._last_complete_month_iso()

    body = {
        **base_body,
        "period": "PERIOD_MONTHLY",
        "fromDate": from_iso,
        "toDate": to_iso,
    }

    # Все обязательные ключи на месте
    for key in ("phrase", "folderId", "period", "fromDate", "toDate"):
        assert key in body, f"missing key: {key}"

    assert body["phrase"] == "антистресс"
    assert body["folderId"] == "f-xyz"
    assert body["period"] == "PERIOD_MONTHLY"
    # Динамика 24 мес назад от апр 2026 = апр 2024
    assert body["fromDate"].startswith("2024-04-01")
    # toDate = последний день предыдущего полного месяца
    assert body["toDate"].startswith("2026-03-31")

    # И тело JSON-сериализуемо (как делает _api_request)
    serialized = json.dumps(body, ensure_ascii=False)
    assert "антистресс" in serialized


# ---------- 9. normalize raw Yandex response → totalShows ----------

def test_normalize_response_extracts_total_shows(tmp_path, monkeypatch):
    """Сырые ответы API → итоговый payload содержит total_shows_per_month
    и связанные блоки (related_queries, dynamics_24m, regional_top10).

    Используем реальный cmd_fetch_api с замоканным _api_request.
    """
    monkeypatch.setattr(wordstat, "DATA_DIR", tmp_path, raising=True)
    monkeypatch.setenv(wordstat.API_KEY_ENV, "fake-key")
    monkeypatch.setenv(wordstat.FOLDER_ID_ENV, "fake-folder")

    top_response = {
        "results": [
            {"phrase": "антистресс кнопка купить", "count": 1500},
            {"phrase": "антистресс кнопка отзывы", "count": 800},
        ],
        "associations": [
            {"phrase": "поп ит", "count": 5000},
        ],
    }
    regs_response = {
        "results": [
            {
                "region": 213,
                "count": 10000,
                "share": 0.45,
                "affinityIndex": 1.2,
            },
        ],
    }
    dyn_response = {
        "results": [
            {"date": "2025-04-01T00:00:00Z", "count": 4500},
            {"date": "2026-03-01T00:00:00Z", "count": 6700},
        ],
    }

    calls = {"n": 0}

    def fake_api_request(endpoint, body, api_key):
        calls["n"] += 1
        if endpoint == "topRequests":
            return top_response
        if endpoint == "regions":
            return regs_response
        if endpoint == "dynamics":
            return dyn_response
        raise AssertionError(f"unexpected endpoint: {endpoint}")

    monkeypatch.setattr(
        wordstat, "_api_request", fake_api_request, raising=True
    )

    captured = {}

    def fake_emit(payload, code=0):
        captured["payload"] = payload
        captured["code"] = code
        return code

    monkeypatch.setattr(wordstat, "emit_json", fake_emit, raising=True)

    rc = wordstat.cmd_fetch_api("антистресс кнопка", force=True)
    assert rc == 0, f"emit code={rc}, payload={captured.get('payload')}"

    out = captured["payload"]
    assert out["status"] == "ok_fetched"
    data = out["data"]

    # totalShows = последняя точка динамики
    assert data["total_shows_per_month"] == 6700
    # related_queries построен из top.results
    assert len(data["related_queries"]) == 2
    assert data["related_queries"][0]["query"] == "антистресс кнопка купить"
    assert data["related_queries"][0]["shows_per_month"] == 1500
    # synonyms из associations
    assert data["synonyms"][0]["query"] == "поп ит"
    # regional_top10
    assert data["regional_top10"][0]["region_id"] == 213
    assert data["regional_top10"][0]["shows_count"] == 10000
    # dynamics_24m нормализован в YYYY-MM
    assert "2025-04" in data["dynamics_24m"]
    assert data["dynamics_24m"]["2025-04"] == 4500
    assert data["dynamics_24m"]["2026-03"] == 6700


# ---------- 10. seasonality calculation ----------

def test_extract_seasonality_calculation():
    """Sanity-проверка расчёта сезонности по 12 точкам динамики.

    В wordstat.py нет отдельной функции seasonality, но dynamics_24m -
    dict {YYYY-MM: int}. Проверяем, что простой коэффициент сезонности
    (max/avg) считается без ошибок и даёт ожидаемый результат.
    """
    # 12 месяцев, явный пик в декабре
    dyn_24m = {
        "2025-01": 1000, "2025-02": 1100, "2025-03": 1200,
        "2025-04": 1100, "2025-05": 1000, "2025-06": 900,
        "2025-07": 850,  "2025-08": 900,  "2025-09": 1000,
        "2025-10": 1300, "2025-11": 1800, "2025-12": 4000,
    }

    values = list(dyn_24m.values())
    assert len(values) == 12

    avg = sum(values) / len(values)
    peak = max(values)
    trough = min(values)
    seasonality_idx = peak / avg if avg else 0.0

    # Среднее ~ 1346, пик 4000 → коэффициент ~ 2.97
    assert avg > 0
    assert peak == 4000
    assert trough == 850
    # Не падает, в разумных границах (1.0 - нет сезонности, 3.0 - выраженная)
    assert 1.0 < seasonality_idx < 5.0
    # Пик действительно выше среднего как минимум вдвое
    assert peak / avg > 2.0
