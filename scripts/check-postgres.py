"""Occupy both real PostgreSQL slots, releasing one at the first retry."""

from time import sleep
from unittest.mock import patch

import psycopg

from app.core.config.settings import config
from app.core.wait_for_service import wait_for_postgres


def release_slot(delay: float) -> None:
    last_slot.close()
    sleep(delay)


dsn = config.pg_settings.get_dsn().translate_connect_args(
    username="user", database="dbname"
)
with psycopg.connect(**dsn), psycopg.connect(**dsn) as last_slot:
    with patch("app.core.wait_for_service.sleep", side_effect=release_slot) as retry:
        wait_for_postgres()
        retry.assert_called_once()

print("PostgreSQL recovered")
