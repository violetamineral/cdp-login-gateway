"""Query backends used by the gateway.

- ImpalaBackend: real Impala / CDW, LDAP auth with the *end user's* credentials.
- MockBackend:   local demo without a cluster (sqlite, 2 fake users with different grants).
"""

import re
import sqlite3
from typing import Any, Protocol

from .settings import getenv


def _env_bool(name: str, default: str) -> bool:
    return getenv(name, default).strip().lower() in {"1", "true", "yes", "y"}


class AuthError(Exception):
    """Wrong username/password."""


class Backend(Protocol):
    def verify(self, username: str, password: str) -> None: ...
    def run(self, username: str, password: str, sql: str, max_rows: int) -> dict[str, Any]: ...
    def run_as(self, username: str, sql: str, max_rows: int) -> dict[str, Any]: ...


def _result(columns: list[str], rows: list[tuple], max_rows: int, more: bool) -> dict[str, Any]:
    return {
        "columns": columns,
        "rows": [[v if isinstance(v, (int, float, str, bool)) or v is None else str(v) for v in r] for r in rows],
        "row_count": len(rows),
        "truncated": more,
        "max_rows": max_rows,
    }


class ImpalaBackend:
    def __init__(self) -> None:
        self.host = getenv("IMPALA_HOST", "")
        self.port = int(getenv("IMPALA_PORT", "443"))
        self.database = getenv("IMPALA_DATABASE", "default")
        self.auth_mechanism = getenv("IMPALA_AUTH_MECHANISM", "LDAP")
        self.use_http_transport = _env_bool("IMPALA_USE_HTTP_TRANSPORT", "true")
        self.http_path = getenv("IMPALA_HTTP_PATH", "cliservice")
        self.use_ssl = _env_bool("IMPALA_USE_SSL", "true")
        self.ca_cert = getenv("IMPALA_CA_CERT") or None
        self.timeout = int(getenv("IMPALA_TIMEOUT_SECONDS", "120"))
        self.service = getenv("IMPALA_SERVICE_USER"), getenv("IMPALA_SERVICE_PASSWORD")
        if not self.host:
            raise RuntimeError("IMPALA_HOST is not set")

    def _connect(self, username: str, password: str):
        from impala.dbapi import connect  # lazy: only needed in the gateway

        return connect(
            host=self.host,
            port=self.port,
            user=username,
            password=password,
            database=self.database,
            auth_mechanism=self.auth_mechanism,
            use_http_transport=self.use_http_transport,
            http_path=self.http_path,
            use_ssl=self.use_ssl,
            ca_cert=self.ca_cert,
            timeout=self.timeout,
        )

    def verify(self, username: str, password: str) -> None:
        try:
            conn = self._connect(username, password)
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchall()
            conn.close()
        except Exception as e:  # impyla raises different types for HTTP 401 / SASL failures
            msg = str(e)
            if re.search(r"401|unauthori[sz]ed|authentication|invalid credentials|bad credentials", msg, re.I):
                raise AuthError("Invalid username or password") from e
            raise

    def run(self, username: str, password: str, sql: str, max_rows: int) -> dict[str, Any]:
        return self._query(self._connect(username, password), None, sql, max_rows)

    def run_as(self, username: str, sql: str, max_rows: int) -> dict[str, Any]:
        """Connect as the service account and delegate to `username` (needs authorized_proxy_user_config)."""
        svc, pw = self.service
        if not svc or not pw:
            raise RuntimeError("IMPALA_SERVICE_USER / IMPALA_SERVICE_PASSWORD are not set on the gateway")
        return self._query(self._connect(svc, pw), username, sql, max_rows)

    @staticmethod
    def _query(conn, doas: str | None, sql: str, max_rows: int) -> dict[str, Any]:
        try:
            cur = conn.cursor(configuration={"impala.doas.user": doas}) if doas else conn.cursor()
            if doas:  # fail closed: never return data that was read as the service account
                cur.execute("SELECT effective_user()")
                actual = str(cur.fetchall()[0][0])
                if actual.split("@")[0].lower() != doas.lower():
                    raise RuntimeError(f"Impala delegation is not active (expected {doas}, got {actual})")
            cur.execute(sql)
            if not cur.description:
                return _result([], [], max_rows, False)
            columns = [d[0] for d in cur.description]
            rows = cur.fetchmany(max_rows + 1)
            return _result(columns, rows[:max_rows], max_rows, len(rows) > max_rows)
        finally:
            conn.close()


class MockBackend:
    """sqlite emulation of 'Impala + Ranger' for local demos.

    alice -> sales only, bob -> sales + hr. Passwords from MOCK_USERS (user:pw,...).
    """

    GRANTS = {"alice": {"sales"}, "bob": {"sales", "hr"}}
    TABLES = {
        "sales": {
            "orders": (
                "order_id INTEGER, region TEXT, amount REAL",
                [(1, "Seoul", 1200.0), (2, "Busan", 800.0), (3, "Seoul", 450.5)],
            )
        },
        "hr": {
            "salaries": (
                "emp_id INTEGER, name TEXT, salary INTEGER",
                [(10, "Kim", 9000), (11, "Lee", 8500)],
            )
        },
    }

    def __init__(self) -> None:
        raw = getenv("MOCK_USERS", "alice:alice123,bob:bob123")
        self.users = dict(item.split(":", 1) for item in raw.split(",") if ":" in item)

    def verify(self, username: str, password: str) -> None:
        if self.users.get(username) != password:
            raise AuthError("Invalid username or password")

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        for db, tables in self.TABLES.items():
            conn.execute(f"ATTACH ':memory:' AS {db}")
            for t, (ddl, rows) in tables.items():
                conn.execute(f"CREATE TABLE {db}.{t} ({ddl})")
                ph = ",".join("?" * len(rows[0]))
                conn.executemany(f"INSERT INTO {db}.{t} VALUES ({ph})", rows)
        return conn

    def _authorize(self, username: str, dbs: set[str]) -> None:
        denied = sorted(d for d in dbs if d not in self.GRANTS.get(username, set()))
        if denied:
            raise PermissionError(
                f"AuthorizationException: User '{username}' does not have privileges to access: {', '.join(denied)}"
            )

    def run(self, username: str, password: str, sql: str, max_rows: int) -> dict[str, Any]:
        self.verify(username, password)
        return self.run_as(username, sql, max_rows)

    def run_as(self, username: str, sql: str, max_rows: int) -> dict[str, Any]:
        s = sql.strip()
        low = s.lower()
        if low == "show databases":
            dbs = sorted(self.GRANTS.get(username, set()))
            return _result(["name"], [(d,) for d in dbs], max_rows, False)
        m = re.match(r"show tables(?: in (\w+))?$", low)
        if m:
            db = m.group(1) or "sales"
            self._authorize(username, {db})
            return _result(["name"], [(t,) for t in self.TABLES.get(db, {})], max_rows, False)
        m = re.match(r"(?:describe|desc) (\w+)\.(\w+)$", low)
        if m:
            self._authorize(username, {m.group(1)})
            cols = self.TABLES[m.group(1)][m.group(2)][0].split(", ")
            return _result(["name", "type"], [tuple(c.split(" ")) for c in cols], max_rows, False)
        referenced = {db for db in re.findall(r"\b(\w+)\.\w+", low) if db in self.TABLES}
        self._authorize(username, referenced)
        conn = self._conn()
        try:
            cur = conn.execute(s)
            columns = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(max_rows + 1)
            return _result(columns, rows[:max_rows], max_rows, len(rows) > max_rows)
        finally:
            conn.close()


def get_backend() -> Backend:
    kind = getenv("IMPALA_BACKEND", "impala").lower()
    return MockBackend() if kind == "mock" else ImpalaBackend()
