"""Wait for a dependency under the entrypoint's per-service timeout."""

import sys
import time

import psycopg
import redis
from psycopg import pq
from psycopg.conninfo import make_conninfo
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.core.config.settings import config


def wait_for_postgres() -> None:
    pg = config.pg_settings
    conninfo = make_conninfo(
        host=pg.host,
        port=pg.port,
        dbname=pg.db_name,
        user=pg.user.get_secret_value(),
        password=pg.password.get_secret_value(),
        connect_timeout=2,
    )
    # libpq can report a ready server even when it rejects our credentials.
    while pq.PGconn.ping(conninfo.encode()) in (pq.Ping.NO_RESPONSE, pq.Ping.REJECT):
        time.sleep(1)

    try:
        with psycopg.connect(conninfo) as connection:
            connection.execute("SELECT 1")
    except psycopg.OperationalError:
        sys.exit("PostgreSQL connection failed: check database, user and password")


def wait_for_redis() -> None:
    settings = config.redis_settings
    client = redis.Redis(
        host=settings.host,
        port=settings.port,
        username=settings.username,
        password=settings.password.get_secret_value(),
        db=settings.db,
        socket_connect_timeout=1,
        socket_timeout=1,
        retry=Retry(NoBackoff(), 0),
    )
    while True:
        try:
            client.ping()
            return
        except redis.AuthenticationError:
            sys.exit("Redis authentication failed")
        except (redis.ConnectionError, redis.TimeoutError):
            time.sleep(1)


if __name__ == "__main__":
    if sys.argv[1] == "PostgreSQL":
        wait_for_postgres()
    else:
        wait_for_redis()
