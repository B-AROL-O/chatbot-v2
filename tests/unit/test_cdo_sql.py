"""Unit tests for ``sme_chatbot.tools.cdo_sql``: the read-only guard and the query limits.

The model writes the SQL, so every query here stands for one a user's question could lead to.
"""

from __future__ import annotations

import sqlite3
import time

import pytest

from sme_chatbot.tools import cdo_sql as mod

ENDLESS = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    path = tmp_path / "cdo.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE machine (matricola TEXT PRIMARY KEY, tipo_code TEXT)")
    con.executemany("INSERT INTO machine VALUES (?, ?)", [(f"{i:05d}", "AL") for i in range(500)])
    con.execute('CREATE TABLE "order" (cdo_esportata TEXT PRIMARY KEY, matricola TEXT)')
    con.execute("INSERT INTO \"order\" VALUES ('C1', '00001')")
    con.commit()
    con.close()
    monkeypatch.setattr(mod, "DB_PATH", path)
    return path


def test_a_query_returns_columns_and_rows():
    out = mod.query_cdo_db('SELECT o.cdo_esportata, m.tipo_code FROM "order" o JOIN machine m USING (matricola)')
    assert out == {"columns": ["cdo_esportata", "tipo_code"], "rows": [{"cdo_esportata": "C1", "tipo_code": "AL"}]}


def test_a_query_with_no_match_keeps_its_columns():
    assert mod.query_cdo_db("SELECT matricola FROM machine WHERE 0") == {"columns": ["matricola"], "rows": []}


def test_rows_are_capped_with_a_note():
    out = mod.query_cdo_db("SELECT matricola FROM machine")
    assert len(out["rows"]) == mod.MAX_ROWS
    assert out["note"] == f"Result truncated to {mod.MAX_ROWS} rows."


def test_exactly_the_row_cap_is_not_a_truncation():
    assert "note" not in mod.query_cdo_db(f"SELECT matricola FROM machine LIMIT {mod.MAX_ROWS}")


@pytest.mark.parametrize("sql", ["DELETE FROM machine", "SELECT 1; SELECT 2", "PRAGMA table_info(machine)", "ATTACH 'x' AS y"])
def test_anything_but_one_select_is_refused(sql):
    assert "Only a single read-only" in mod.query_cdo_db(sql)["error"]


def test_the_connection_is_read_only_even_without_the_first_guard(monkeypatch, db):
    monkeypatch.setattr(mod, "_is_safe", lambda sql: True)
    assert "readonly" in mod.query_cdo_db("DELETE FROM machine")["error"]
    assert sqlite3.connect(db).execute("SELECT count(*) FROM machine").fetchone() == (500,)


# ---------------------------------------------------------------------------
# Limits: time, value size, result size
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "sql",
    [
        ENDLESS + "SELECT count(*) FROM c",
        # Endless while rows are being fetched, not in the first step.
        ENDLESS + "SELECT x FROM c WHERE x < 3",
        # Each step is itself slow: the deadline is only checked between them.
        "WITH RECURSIVE v(h) AS (SELECT hex(zeroblob(9000))), c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
        "SELECT count(*) FROM c, v WHERE h||x LIKE '%'||substr(h,1,990)||'z%'",
    ],
)
def test_a_query_past_the_deadline_is_stopped(sql, monkeypatch):
    monkeypatch.setattr(mod, "MAX_QUERY_SECONDS", 0.3)
    started = time.monotonic()
    out = mod.query_cdo_db(sql)
    assert time.monotonic() - started < 3
    assert "ran longer than 0.3 s" in out["error"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT hex(zeroblob(200000000))",
        "SELECT length(hex(zeroblob(200000000)))",  # never returned, but built in memory
        "SELECT group_concat(a.matricola) FROM machine a, machine b",
    ],
)
def test_an_oversized_value_is_refused(sql):
    out = mod.query_cdo_db(sql)
    assert "Query stopped" in out["error"]
    assert f"{mod.MAX_VALUE_BYTES} bytes" in out["error"]


def test_an_oversized_statement_is_refused():
    assert "too large" in mod.query_cdo_db("SELECT '" + "x" * mod.MAX_SQL_BYTES + "'")["error"]


def test_the_whole_result_is_capped_with_a_note():
    """200 rows of values that each fit still add up."""
    out = mod.query_cdo_db("SELECT matricola, hex(zeroblob(2500)) AS pad FROM machine")
    assert 0 < len(out["rows"]) < mod.MAX_ROWS
    assert sum(len(v) for row in out["rows"] for v in row.values()) <= mod.MAX_RESULT_CHARS
    assert out["note"].startswith(f"Result truncated to {len(out['rows'])} rows")


def test_an_ordinary_sql_error_still_reaches_the_model():
    assert "no such column: nope" in mod.query_cdo_db("SELECT nope FROM machine")["error"]
