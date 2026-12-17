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

from api.db.db_models import Connector, Connector2Kb
from api.db.services.connector_service import Connector2KbService


@pytest.fixture
def connector_db(tmp_path):
    db = SqliteDatabase(str(tmp_path / "connectors.db"))
    models = [Connector, Connector2Kb]
    with db.bind_ctx(models):
        with db.connection_context():
            db.create_tables(models)
            Connector.create(id="source", tenant_id="tenant", name="Example", source="file", input_type="poll")
            Connector2Kb.create(id="link", connector_id="source", kb_id="kb")
        try:
            yield db
        finally:
            if not db.is_closed():
                db.close()


@pytest.mark.parametrize("kb_id, expected", [("kb", ["source"]), ("other", [])])
def test_list_connectors_returns_its_connection(connector_db, kb_id, expected):
    rows = Connector2KbService.list_connectors(kb_id)

    assert connector_db.is_closed()
    assert [row["id"] for row in rows] == expected


def test_list_connectors_releases_connection_on_error(connector_db):
    with connector_db.connection_context():
        connector_db.drop_tables([Connector])

    with pytest.raises(OperationalError, match="no such table"):
        Connector2KbService.list_connectors("kb")

    assert connector_db.is_closed()


def test_list_connectors_preserves_callers_transaction(connector_db):
    with connector_db.connection_context(), connector_db.atomic():
        connection = connector_db.connection()
        assert Connector2KbService.list_connectors("kb")[0]["name"] == "Example"
        assert connector_db.in_transaction()
        assert connector_db.connection() is connection
