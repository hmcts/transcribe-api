"""A guard that no unit test reaches a database it did not set up itself (installed by tests/unit/conftest.py).

Its own module, not part of conftest.py, so that it is imported once whatever name pytest gives conftest.py
and the tests of the guard (test_database_guard.py) see the same list of refusals the fixture does.
"""

from __future__ import annotations

import os

# TEST_ENV pins DATABASE_CONNECTION_STRING to localhost:5432, which is where a developer's own
# Postgres (or its Docker network) listens. A test that forgot to stub a database call used to
# fall through to it: it hung on a developer machine, or talked to the real dev database. Every
# connection to a database goes through the DBAPI connect of some SQLAlchemy engine (sync, or the
# sync engine under an async one, whichever way it was created), so this is the one place to stop
# it. SQLite (in memory or a file) is always fine. Anything else is refused unless it is the
# throwaway Postgres this run was given (TEST_POSTGRES_URL), and port 5432 is refused even then.
# A refusal is also recorded and fails the test in teardown, so code that swallows exceptions
# (an audit writer, a health check) cannot hide it.
DEV_POSTGRES_PORT = 5432


class DatabaseNotSetUpByTest(BaseException):
    """A BaseException on purpose: ``except Exception`` in the code under test does not hide it."""


database_refusals: list[str] = []


def throwaway_postgres_target() -> tuple[str, int, str] | None:
    from sqlalchemy.engine import make_url

    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        return None
    parsed = make_url(url)
    port = parsed.port or DEV_POSTGRES_PORT
    # libpq's own default for a URL that names no database is the user's name.
    database = parsed.database or parsed.username or ""
    return (parsed.host or "localhost", port, database) if port != DEV_POSTGRES_PORT else None


def refuse_unplanned_database_connection(dialect, _conn_rec, cargs, cparams):
    if dialect.name == "sqlite":
        return
    host = cparams.get("host") or (cargs[0] if cargs and isinstance(cargs[0], str) else "?")
    port = int(cparams.get("port") or DEV_POSTGRES_PORT)
    # psycopg2 is given ``dbname``, asyncpg ``database``.
    database = cparams.get("dbname") or cparams.get("database") or cparams.get("user") or ""
    if (str(host), port, str(database)) == throwaway_postgres_target():
        return
    why = (
        f"port {DEV_POSTGRES_PORT} is the developer's own Postgres"
        if port == DEV_POSTGRES_PORT
        else "only SQLite and the throwaway TEST_POSTGRES_URL, the database it names, are allowed"
    )
    message = (
        f"a test connected to a {dialect.name} database at {host}:{port}/{database} ({why}). "
        "Stub the database call, use an in-memory SQLite engine, or the fresh_postgres fixture."
    )
    database_refusals.append(message)
    raise DatabaseNotSetUpByTest(message)


def install_database_guard() -> None:
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    if not event.contains(Engine, "do_connect", refuse_unplanned_database_connection):
        event.listen(Engine, "do_connect", refuse_unplanned_database_connection)
