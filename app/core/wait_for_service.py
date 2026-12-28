"""Wait for a dependency under the entrypoint's per-service timeout."""

import sys
from time import sleep

import psycopg
import redis
from psycopg.conninfo import make_conninfo
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.core.config.settings import config


def is_postgres_config_error(error: psycopg.OperationalError) -> bool:
    if error.sqlstate:
        return error.sqlstate.startswith("28") or error.sqlstate == "3D000"

    # libpq can omit SQLSTATE during connection setup. Only fail fast on
    # recognizable diagnostics. Unknown failures get the bounded retry.
    message = str(error)
    return (
        "password authentication failed for user" in message
        or "no password supplied" in message
        or "no pg_hba.conf entry" in message
        or ('database "' in message and '" does not exist' in message)
        or ('role "' in message and '" does not exist' in message)
    )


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
    while True:
        try:
            with psycopg.connect(conninfo) as connection:
                connection.execute("SELECT 1")
            return
        except psycopg.OperationalError as error:
            if is_postgres_config_error(error):
                sys.exit(
                    "PostgreSQL connection failed: check database, user and password"
                )
            sleep(1)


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
            sleep(1)


if __name__ == "__main__":
    if sys.argv[1] == "PostgreSQL":
        wait_for_postgres()
    else:
        wait_for_redis()
