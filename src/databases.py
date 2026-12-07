"""Read-only queries on a configured database, for agents gathering evidence.

Two layers keep it read-only: the role the maintainer configures (checked
at startup with `check`) and a read-only transaction per query. Only one
SELECT-like statement runs at a time, with a timeout and a row cap. The
connection URL holds a password, so it never appears in a result, error or
log; errors name the database only.
"""

import hashlib
import logging
import re
import time
import typing

import psycopg

logger = logging.getLogger(__name__)

_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_READS = {"select", "with", "explain", "show", "table", "values"}
# An unreachable host must not hang startup or an agent's tool call.
CONNECT_TIMEOUT_SECONDS = 10


class ReadOnlyDatabase:
    """One database an agent may query, read-only.

    Attributes:
        name: Its key in config.toml's [databases]; what errors and logs name.
        timeout_seconds: How long one statement may run.
        max_rows: The most rows one query returns.
    """

    def __init__(
        self,
        name: str,
        url: str,
        timeout_seconds: int = 30,
        max_rows: int = 200,
    ) -> None:
        self.name = name
        self._url = url
        self.timeout_seconds = timeout_seconds
        self.max_rows = max_rows

    def check(self) -> None:
        """Confirms the role itself is read-only.

        Raises:
            RuntimeError: It cannot connect, or the role can write.
        """
        try:
            conn = psycopg.connect(
                self._url, connect_timeout=CONNECT_TIMEOUT_SECONDS
            )
        except psycopg.Error:
            # from None: the driver's message names the host and user.
            raise RuntimeError(
                f"cannot connect to database {self.name}"
            ) from None
        try:
            setting = conn.execute("SHOW default_transaction_read_only")
            read_only = setting.fetchone()
        finally:
            conn.close()
        if not read_only or read_only[0] != "on":
            raise RuntimeError(
                f"database {self.name}'s role can write; give it a read-only"
                " role: ALTER ROLE <role> SET default_transaction_read_only ="
                " on"
            )

    def query(self, sql: str) -> str:
        """Runs one read-only statement.

        Returns:
            The rows as a Markdown table, or "query failed: ..." with the
            database's own message.

        Raises:
            ValueError: `sql` is not exactly one read statement.
        """
        statement = self._statement(sql)
        started = time.monotonic()
        try:
            conn = psycopg.connect(
                self._url, connect_timeout=CONNECT_TIMEOUT_SECONDS
            )
        except psycopg.Error:
            return f"query failed: could not connect to database {self.name}"
        try:
            conn.read_only = True
            conn.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (f"{self.timeout_seconds}s",),
            )
            # Dynamic on purpose: the guard and the read-only transaction,
            # not literal SQL, keep the agent's statement safe.
            cursor = conn.execute(typing.cast(typing.LiteralString, statement))
            columns = [column.name for column in cursor.description or []]
            rows = cursor.fetchmany(self.max_rows + 1)
        except psycopg.Error as error:
            primary = getattr(error.diag, "message_primary", None)
            return f"query failed: {primary or type(error).__name__}"
        finally:
            # Closing discards the read-only transaction; a rollback on a
            # broken connection would raise over the answer.
            conn.close()
        logger.info(
            "db_query",
            extra={
                "database": self.name,
                "sql_sha256": hashlib.sha256(statement.encode()).hexdigest(),
                "rows": min(len(rows), self.max_rows),
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return self._table(columns, rows)

    def _statement(self, sql: str) -> str:
        statement = sql.strip().removesuffix(";").strip()
        words = _COMMENTS.sub(" ", statement).split()
        if not words or ";" in statement or words[0].lower() not in _READS:
            raise ValueError(
                "send exactly one read-only statement (SELECT, WITH, EXPLAIN,"
                " SHOW, TABLE or VALUES)"
            )
        return statement

    def _table(self, columns: list[str], rows: list[tuple]) -> str:
        lines = [
            "| " + " | ".join(columns) + " |",
            "| " + " | ".join("---" for _ in columns) + " |",
        ]
        lines += [
            "| " + " | ".join(str(value) for value in row) + " |"
            for row in rows[: self.max_rows]
        ]
        if len(rows) > self.max_rows:
            lines.append(f"(first {self.max_rows} rows only)")
        return "\n".join(lines)
