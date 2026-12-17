#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from peewee import InterfaceError, MySQLDatabase

from api.db.db_models import RetryingPooledMySQLDatabase


@pytest.fixture
def pool(monkeypatch):
    def connect(_db):
        driver = Mock(open=True, server_version=(5, 7, 44))
        driver.close.side_effect = lambda: setattr(driver, "open", False)

        def cursor():
            if not driver.open:
                raise InterfaceError(0, "")
            return Mock()

        driver.cursor.side_effect = cursor
        return driver

    monkeypatch.setattr(MySQLDatabase, "_connect", connect)
    db = RetryingPooledMySQLDatabase("example", max_retries=0)
    try:
        yield db
    finally:
        db.close_all()


def test_query_replaces_socket_closed_by_another_threads_pool_cleanup(pool):
    old = pool.connection()
    with ThreadPoolExecutor(max_workers=1) as executor:
        assert executor.submit(pool.close_stale, age=-1).result() == 1
    assert not old.open and not pool.is_closed()

    cursor = pool.execute_sql("SELECT 1")

    old.cursor.assert_not_called()
    assert pool.connection() is not old
    cursor.execute.assert_called_once_with("SELECT 1", ())


def test_query_reuses_live_socket_without_extra_ping(pool):
    existing = pool.connection()
    pool.execute_sql("SELECT 1")

    assert pool.connection() is existing
    existing.ping.assert_not_called()


def test_query_does_not_replace_a_closed_socket_in_a_transaction(pool, monkeypatch):
    with pool.atomic(), monkeypatch.context() as patch:
        existing = pool.connection()
        patch.setattr(existing, "open", False)
        with pytest.raises(InterfaceError):
            pool.execute_sql("SELECT 1")
        assert pool.connection() is existing
        assert pool.in_transaction()
