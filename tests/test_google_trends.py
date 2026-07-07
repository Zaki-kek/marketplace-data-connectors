"""Unit tests for parsers/google_trends.py.

Покрывает баги:
- MEDIUM #52: `df.get(keyword)` теряет колонку с trailing space.
- MEDIUM #53: `df.iterrows()` на None DataFrame падает.
- HIGH #27: cache write должен быть атомарным (через os.replace),
  без оставшихся .tmp-файлов.
- Resilience: fetch_gtrends собирает partial_errors и продолжает,
  если одна из стадий упала.
"""
from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

import pytest

# Гарантируем доступ к корню проекта
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from connectors import google_trends  # noqa: E402


# ---------- FakeDF ----------

class FakeDF:
    """Минимальная подделка pandas.DataFrame для тестов.

    Хранит:
    - columns: список имён колонок
    - empty: bool
    - rows: список (idx, row_dict) для iterrows()
    """

    def __init__(self, columns=None, rows=None, empty=False):
        self.columns = list(columns or [])
        self.empty = empty
        self._rows = list(rows or [])

    def iterrows(self):
        return iter(self._rows)


class FakeRow:
    """Подделка row объекта pandas (с .get и __getitem__)."""

    def __init__(self, data):
        self._data = data

    def get(self, key, default=None):
        return self._data.get(key, default)

    def __getitem__(self, key):
        return self._data[key]


# ---------- _df_to_dict_indexed ----------

def test_df_to_dict_indexed_with_exact_column_match():
    """DataFrame с колонкой = keyword → возвращает dict {date: int}."""
    keyword = "кофе"
    rows = [
        (_dt.datetime(2026, 1, 1), FakeRow({keyword: 50, "isPartial": False})),
        (_dt.datetime(2026, 1, 2), FakeRow({keyword: 75, "isPartial": False})),
    ]
    df = FakeDF(columns=[keyword, "isPartial"], rows=rows, empty=False)
    out = google_trends._df_to_dict_indexed(df, keyword)
    assert out == {"2026-01-01": 50, "2026-01-02": 75}


def test_df_to_dict_indexed_with_whitespace_column():
    """MEDIUM #52 - колонка имеет trailing space, не точное совпадение
    с keyword. Код должен fallback'нуться (или нормализовать пробелы)
    и всё равно достать значения."""
    keyword = "кофе"
    actual_col = "кофе "  # с trailing space - pytrends иногда так возвращает
    rows = [
        (_dt.datetime(2026, 1, 1), FakeRow({actual_col: 33, "isPartial": False})),
        (_dt.datetime(2026, 1, 2), FakeRow({actual_col: 44, "isPartial": False})),
    ]
    df = FakeDF(columns=[actual_col, "isPartial"], rows=rows, empty=False)
    out = google_trends._df_to_dict_indexed(df, keyword)
    # Если код игнорирует whitespace-колонку - out будет пустым
    # или с нулями. Должен вернуть данные.
    assert out == {"2026-01-01": 33, "2026-01-02": 44}, (
        f"Whitespace column not matched (MEDIUM #52). Got {out!r}"
    )


def test_df_to_dict_indexed_fallback_to_first_numeric_column():
    """Нет точного match по keyword, есть [other, isPartial].
    Должен выбрать первую колонку кроме isPartial."""
    keyword = "несуществующий"
    actual_col = "another_keyword"
    rows = [
        (_dt.datetime(2026, 3, 1), FakeRow({actual_col: 10, "isPartial": False})),
        (_dt.datetime(2026, 3, 2), FakeRow({actual_col: 20, "isPartial": False})),
    ]
    df = FakeDF(columns=[actual_col, "isPartial"], rows=rows, empty=False)
    out = google_trends._df_to_dict_indexed(df, keyword)
    assert out == {"2026-03-01": 10, "2026-03-02": 20}


def test_df_to_dict_indexed_handles_none_df():
    """df=None → {} (не падает)."""
    out = google_trends._df_to_dict_indexed(None, "anything")
    assert out == {}


def test_df_to_dict_indexed_handles_empty_df():
    """df.empty=True → {}."""
    df = FakeDF(columns=["кофе"], rows=[], empty=True)
    out = google_trends._df_to_dict_indexed(df, "кофе")
    assert out == {}


# ---------- _related_to_lists ----------

def test_related_to_lists_handles_none_df():
    """MEDIUM #53 - section.get('top') == None → не падает."""
    keyword = "кофе"
    related = {keyword: {"top": None, "rising": None}}
    out = google_trends._related_to_lists(related, keyword)
    assert out == {"top": [], "rising": []}


def test_related_to_lists_handles_empty_df():
    """df.empty=True → пустой список (без iterrows())."""
    keyword = "кофе"
    empty_df = FakeDF(columns=["query", "value"], rows=[], empty=True)
    related = {keyword: {"top": empty_df, "rising": empty_df}}
    out = google_trends._related_to_lists(related, keyword)
    assert out == {"top": [], "rising": []}


def test_related_to_lists_extracts_top_and_rising():
    """Оба списка с {query, value} - конвертируются корректно."""
    keyword = "кофе"
    top_rows = [
        (0, FakeRow({"query": "кофе зерновой", "value": 100})),
        (1, FakeRow({"query": "кофе молотый", "value": 80})),
    ]
    rising_rows = [
        (0, FakeRow({"query": "кофе арабика", "value": 250})),
    ]
    top_df = FakeDF(columns=["query", "value"], rows=top_rows, empty=False)
    rising_df = FakeDF(columns=["query", "value"], rows=rising_rows, empty=False)
    related = {keyword: {"top": top_df, "rising": rising_df}}

    out = google_trends._related_to_lists(related, keyword)
    assert out["top"] == [
        {"query": "кофе зерновой", "value": 100},
        {"query": "кофе молотый", "value": 80},
    ]
    assert out["rising"] == [
        {"query": "кофе арабика", "value": 250},
    ]


# ---------- Cache atomic write ----------

def test_cache_write_atomic_via_replace(tmp_path, monkeypatch):
    """HIGH #27 - после успешного cache_write не должно остаться
    .tmp-файлов в DATA_DIR (atomic rename через os.replace)."""
    monkeypatch.setattr(google_trends, "DATA_DIR", tmp_path, raising=True)

    data = {
        "keyword": "кофе",
        "geo": "RU",
        "collected_at": "2026-04-25T10:00:00Z",
        "dynamics_12m": {"2026-01-01": 50},
    }
    p = google_trends.cache_write("кофе", "RU", data)
    assert p.exists(), "Cache file not created"

    # Никаких .tmp-файлов не должно остаться
    leftover = list(tmp_path.glob("*.tmp")) + list(tmp_path.glob(".*.tmp"))
    assert leftover == [], (
        f"Atomic write left temp files: {leftover} (HIGH #27)"
    )

    # Содержимое - валидный YAML с нашими данными
    import yaml as _yaml
    parsed = _yaml.safe_load(p.read_text(encoding="utf-8"))
    assert parsed["keyword"] == "кофе"
    assert parsed["geo"] == "RU"


# ---------- Resilience ----------

def test_fetch_gtrends_collects_partial_errors_continues(monkeypatch):
    """Resilience: build_payload бросает на dynamics_5y, но остальные
    стадии (dynamics_12m, related, regions) проходят. Result должен
    вернуться с partial_errors, не None / не raise."""

    keyword = "кофе"
    # Подменяем sleep - чтобы тест не висел
    monkeypatch.setattr(google_trends.time, "sleep", lambda *a, **kw: None)

    # FakeDF для dynamics_12m
    rows_12m = [
        (_dt.datetime(2026, 1, 1), FakeRow({keyword: 50, "isPartial": False})),
        (_dt.datetime(2026, 2, 1), FakeRow({keyword: 60, "isPartial": False})),
    ]
    df_12m = FakeDF(columns=[keyword, "isPartial"], rows=rows_12m, empty=False)

    # FakeDF для related top/rising
    top_rows = [(0, FakeRow({"query": "кофе зерно", "value": 90}))]
    df_top = FakeDF(columns=["query", "value"], rows=top_rows, empty=False)

    # FakeDF для interest_by_region - sort_values + head + iterrows
    class FakeRegionDF:
        def __init__(self):
            self.empty = False
            self._rows = [
                ("Москва", FakeRow({keyword: 100})),
                ("СПб", FakeRow({keyword: 80})),
            ]

        def sort_values(self, by, ascending=False):
            return self  # уже отсортированы

        def head(self, n):
            return self

        def iterrows(self):
            return iter(self._rows)

    df_reg = FakeRegionDF()

    class FakeTrendReq:
        """Подделка pytrends.request.TrendReq.

        - build_payload: первый вызов (dynamics_5y) бросает, дальше OK.
        - interest_over_time: возвращает df_12m.
        - related_queries: возвращает {keyword: {top: df, rising: empty_df}}.
        - interest_by_region: возвращает df_reg.
        """

        def __init__(self, *args, **kwargs):
            self._build_count = 0
            self._last_kw = None

        def build_payload(self, kw_list, geo="RU", timeframe=""):
            self._build_count += 1
            self._last_kw = kw_list[0] if kw_list else None
            if timeframe == "today 5-y":
                raise RuntimeError("simulated 429 on 5y")
            # 12m - OK

        def interest_over_time(self):
            return df_12m

        def related_queries(self):
            empty_rising = FakeDF(
                columns=["query", "value"], rows=[], empty=True
            )
            return {keyword: {"top": df_top, "rising": empty_rising}}

        def interest_by_region(self, resolution="REGION",
                               inc_low_vol=False, inc_geo_code=False):
            return df_reg

    monkeypatch.setattr(google_trends, "TrendReq", FakeTrendReq, raising=True)

    result = google_trends.fetch_gtrends(keyword, geo="RU")

    # Не должен быть None / raise
    assert result is not None
    assert result["keyword"] == keyword
    assert result["geo"] == "RU"

    # partial_errors собран
    assert "partial_errors" in result, (
        f"Expected partial_errors with dynamics_5y failure, got keys: "
        f"{list(result.keys())}"
    )
    stages = [e["stage"] for e in result["partial_errors"]]
    assert "dynamics_5y" in stages

    # Остальные стадии прошли
    assert result.get("dynamics_12m") == {"2026-01-01": 50, "2026-02-01": 60}
    assert result["related_queries"]["top"] == [
        {"query": "кофе зерно", "value": 90}
    ]
    assert result["related_queries"]["rising"] == []
    # regions_top15 - оба значения > 0
    assert result["regions_top15"] == [
        {"region": "Москва", "score": 100},
        {"region": "СПб", "score": 80},
    ]
