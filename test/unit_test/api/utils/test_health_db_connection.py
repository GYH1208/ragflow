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
import pytest
from peewee import OperationalError, SqliteDatabase

from api.utils import health_utils


@pytest.fixture
def health_db(monkeypatch):
    database = SqliteDatabase(":memory:")
    monkeypatch.setattr(health_utils, "DB", database)
    try:
        yield database
    finally:
        database.close()


def test_db_probe_returns_connection(health_db):
    ok, meta = health_utils.check_db()

    assert ok and "elapsed" in meta
    assert health_db.is_closed()


def test_db_probe_releases_connection_on_failure(health_db, monkeypatch):
    def fail(*args, **kwargs):
        health_db.connect(reuse_if_open=True)
        raise OperationalError("probe unavailable")

    monkeypatch.setattr(health_db, "execute_sql", fail)
    ok, meta = health_utils.check_db()

    assert not ok and meta["error"] == "probe unavailable"
    assert health_db.is_closed()


def test_db_probe_preserves_existing_transaction(health_db):
    with health_db.connection_context(), health_db.atomic():
        connection = health_db.connection()
        assert health_utils.check_db()[0]
        assert health_db.in_transaction()
        assert health_db.connection() is connection
