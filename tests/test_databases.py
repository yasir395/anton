import logging
from unittest import mock

import psycopg
import pytest

from src import databases

URL = "postgresql://u:s3cret@h/db"


class Column:
    def __init__(self, name):
        self.name = name


def connection(rows=(), columns=("a",), setting="on"):
    """A fake psycopg connection whose queries return `rows`."""
    conn = mock.Mock()
    cursor = mock.Mock(description=[Column(c) for c in columns])
    cursor.fetchmany.side_effect = lambda size: list(rows)[:size]
    cursor.fetchone.return_value = (setting,)
    conn.execute.return_value = cursor
    return conn


@pytest.fixture
def connect(monkeypatch):
    fake = mock.Mock(return_value=connection([(1,), (2,)]))
    monkeypatch.setattr(psycopg, "connect", fake)
    return fake


def database(max_rows=200):
    return databases.ReadOnlyDatabase("gold_dev", URL, max_rows=max_rows)


def test_query_runs_read_only_with_a_timeout_and_returns_a_table(connect):
    table = database().query("SELECT a FROM t;")

    conn = connect.return_value
    assert conn.read_only is True
    statements = [call.args[0] for call in conn.execute.call_args_list]
    assert "statement_timeout" in statements[0]
    assert statements[1] == "SELECT a FROM t"
    assert table == "| a |\n| --- |\n| 1 |\n| 2 |"
    conn.close.assert_called_once()


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM t",
        "SELECT 1; DROP TABLE t",
        "-- just a read\nUPDATE t SET a = 1",
        "",
    ],
)
def test_query_refuses_anything_but_one_read(connect, sql):
    with pytest.raises(ValueError, match="one read-only statement"):
        database().query(sql)

    connect.assert_not_called()


@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "explain select 1",
        "  /* why */ SELECT 1",
    ],
)
def test_query_accepts_reads(connect, sql):
    assert database().query(sql).startswith("| a |")


def test_query_cuts_rows_at_the_limit(monkeypatch):
    monkeypatch.setattr(
        psycopg,
        "connect",
        mock.Mock(return_value=connection([(1,), (2,), (3,)])),
    )

    table = database(max_rows=2).query("SELECT a FROM t")

    assert table.endswith("| 2 |\n(first 2 rows only)")
    assert "| 3 |" not in table


def test_a_failed_statement_returns_its_message_only(monkeypatch):
    conn = connection()
    error = psycopg.errors.UndefinedTable('relation "t" does not exist')
    conn.execute.side_effect = [mock.Mock(), error]
    monkeypatch.setattr(psycopg, "connect", mock.Mock(return_value=conn))

    assert database().query("SELECT a FROM t").startswith("query failed:")


def test_a_failure_never_shows_the_url(monkeypatch, caplog):
    error = psycopg.OperationalError(f"connection to {URL} failed")
    monkeypatch.setattr(psycopg, "connect", mock.Mock(side_effect=error))
    caplog.set_level(logging.DEBUG)

    text = database().query("SELECT 1")

    assert "gold_dev" in text
    for secret in ("s3cret", "@h", URL):
        assert secret not in text
        assert secret not in caplog.text


def test_each_query_is_logged_without_its_results(connect, caplog):
    caplog.set_level(logging.INFO)

    database().query("SELECT a FROM t")

    [record] = [r for r in caplog.records if r.getMessage() == "db_query"]
    assert record.database == "gold_dev"
    assert record.rows == 2
    assert len(record.sql_sha256) == 64


def test_check_accepts_a_read_only_role(monkeypatch):
    monkeypatch.setattr(
        psycopg, "connect", mock.Mock(return_value=connection())
    )

    database().check()


def test_check_rejects_a_role_that_can_write(monkeypatch):
    monkeypatch.setattr(
        psycopg, "connect", mock.Mock(return_value=connection(setting="off"))
    )

    with pytest.raises(RuntimeError, match="default_transaction_read_only"):
        database().check()


def test_check_that_cannot_connect_names_only_the_database(monkeypatch):
    error = psycopg.OperationalError(f"connection to {URL} failed")
    monkeypatch.setattr(psycopg, "connect", mock.Mock(side_effect=error))

    with pytest.raises(RuntimeError, match="gold_dev") as info:
        database().check()

    assert "s3cret" not in str(info.value)
    assert info.value.__cause__ is None


def test_a_broken_connection_still_answers_and_closes(monkeypatch):
    conn = connection()
    conn.execute.side_effect = psycopg.OperationalError("server closed")
    conn.rollback.side_effect = psycopg.OperationalError("server closed")
    monkeypatch.setattr(psycopg, "connect", mock.Mock(return_value=conn))

    assert database().query("SELECT 1").startswith("query failed:")
    conn.close.assert_called_once()


def test_connecting_gives_up_after_a_timeout(connect):
    database().query("SELECT 1")

    assert connect.call_args.kwargs["connect_timeout"] == 10
