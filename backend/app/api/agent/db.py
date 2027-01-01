"""Database helpers shared by the agent modules."""
import logging
import os
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

import psycopg2
import psycopg2.extras

log = logging.getLogger("agent.db")


def connect():
    # psycopg2.connect is looked up at call time so tests can patch it.
    return psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")


def dict_cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


@contextmanager
def transaction():
    """Dict cursor in a transaction: committed on success, rolled back on any error."""
    conn = connect()
    try:
        cur = dict_cursor(conn)
        yield cur
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def savepoint(cur, name="sp", swallow=False):
    """Run a block in a savepoint. With swallow=True database errors are rolled back and
    ignored (for optional reads/writes, e.g. modules whose tables may not exist)."""
    cur.execute(f"SAVEPOINT {name}")
    try:
        yield
        cur.execute(f"RELEASE SAVEPOINT {name}")
    except psycopg2.Error as e:
        cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
        if not swallow:
            raise
        log.debug("savepoint %s rolled back: %s", name, e)
    except BaseException:
        cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
        raise


@contextmanager
def advisory_lock(key):
    """Hold a session-level Postgres advisory lock on a dedicated connection.
    Yields True if acquired, False if another process holds it. Released when the
    block ends or, if the process dies, when its connection closes."""
    conn = connect()
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
        got = cur.fetchone()[0]
        try:
            yield got
        finally:
            if got:
                cur.execute("SELECT pg_advisory_unlock(%s)", (key,))
    finally:
        conn.close()


def fetch_all(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchall()


def fetch_one(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchone()


def jsonable(v):
    """json.dumps default= for dates and decimals."""
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return str(v)
