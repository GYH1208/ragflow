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
from __future__ import annotations

from collections.abc import Collection
from importlib import import_module
from types import SimpleNamespace

import opendal
import pytest
from peewee import SqliteDatabase
from quart import g
from werkzeug.exceptions import ServiceUnavailable, TooManyRequests

from api.apps.api_key_auth import APIKeyContext
from api.apps.restful_apis import chunk_api, dataset_api, document_api
from api.apps.services import dataset_api_service
from api.db import APIKeyType, TenantPermission
from api.db.db_models import DB, Knowledgebase, Team, User
from api.db.services.knowledgebase_service import KnowledgebaseService
from common.constants import RetCode, StatusEnum

DATASET_A = "00000000000010008000000000000001"
DATASET_B = "00000000000010008000000000000002"
DATASET_C = "00000000000010008000000000000003"
DOCUMENT_A = "00000000000010008000000000000011"


@pytest.fixture()
def dataset_database():
    database = SqliteDatabase(":memory:")
    models = [Knowledgebase, Team]
    with database.bind_ctx(models), database.connection_context():
        database.create_tables(models)
        yield


def _persist_dataset(dataset_id: str, *, owner_id: str = "tenant-1", name: str | None = None):
    return Knowledgebase.create(
        id=dataset_id,
        tenant_id=owner_id,
        name=name or dataset_id,
        embd_id="embedding-1",
        created_by=owner_id,
        permission=TenantPermission.ME.value,
        status=StatusEnum.VALID.value,
    )


def _get_list(
    *,
    page: int = 1,
    page_size: int = 30,
    dataset_id: str | None = None,
    name: str | None = None,
    allowed_dataset_ids: Collection[str] | None = None,
):
    return KnowledgebaseService.get_list(
        [],
        "tenant-1",
        page,
        page_size,
        "name",
        False,
        dataset_id,
        name,
        "",
        allowed_dataset_ids=allowed_dataset_ids,
    )


def test_get_list_filters_allowlist_before_count_and_pagination(dataset_database):
    """Moving the allowlist after paginate would leak totals and drop authorized page rows."""
    for index in range(1, 7):
        _persist_dataset(f"kb-{index}")

    datasets, total = _get_list(
        page=2,
        page_size=2,
        allowed_dataset_ids=["kb-2", "kb-4", "kb-6"],
    )

    assert [dataset["id"] for dataset in datasets] == ["kb-6"]
    assert total == 3


def test_get_list_empty_allowlist_returns_no_rows_or_total(dataset_database):
    """Treating an empty allowlist like None would expose every visible dataset."""
    _persist_dataset("kb-1")
    _persist_dataset("kb-2")

    datasets, total = _get_list(allowed_dataset_ids=[])

    assert datasets == []
    assert total == 0


def test_get_list_allowlist_combines_with_visibility_id_name_and_duplicates(dataset_database):
    """Replacing existing predicates or counting duplicate IDs would broaden discovery."""
    _persist_dataset("kb-1", name="Alpha")
    _persist_dataset("kb-2", name="Beta")
    _persist_dataset("kb-other-owner", owner_id="tenant-2", name="Other")
    allowlist = ["kb-1", "kb-1", "kb-2", "kb-other-owner"]

    all_allowed, all_total = _get_list(allowed_dataset_ids=allowlist)
    by_id, id_total = _get_list(dataset_id="kb-1", allowed_dataset_ids=allowlist)
    by_name, name_total = _get_list(name="Beta", allowed_dataset_ids=allowlist)
    unauthorized_name, unauthorized_total = _get_list(name="Other", allowed_dataset_ids=allowlist)
    legacy_rows, legacy_total = _get_list(allowed_dataset_ids=None)

    assert [dataset["id"] for dataset in all_allowed] == ["kb-1", "kb-2"]
    assert all_total == 2
    assert [dataset["id"] for dataset in by_id] == ["kb-1"]
    assert id_total == 1
    assert [dataset["id"] for dataset in by_name] == ["kb-2"]
    assert name_total == 1
    assert unauthorized_name == []
    assert unauthorized_total == 0
    assert [dataset["id"] for dataset in legacy_rows] == ["kb-1", "kb-2"]
    assert legacy_total == 2


def test_list_datasets_releases_owner_lookup_connection(tmp_path, monkeypatch):
    database = SqliteDatabase(str(tmp_path / "owners.db"))
    # The service decorators capture the global database before the test binds the model.
    for method in ("is_closed", "connect", "close"):
        monkeypatch.setattr(DB, method, getattr(database, method))
    monkeypatch.setattr(dataset_api_service.TeamMemberService, "active_team_ids", lambda _user: [])
    monkeypatch.setattr(KnowledgebaseService, "get_list", lambda *_args, **_kwargs: ([{"id": DATASET_A, "tenant_id": "owner"}], 1))

    with database.bind_ctx([User]):
        with database.connection_context():
            database.create_tables([User])
            User.create(id="owner", nickname="Owner", email="owner@example.invalid")

        try:
            ok, result = dataset_api_service.list_datasets("owner", {})
            assert ok and result["data"][0]["nickname"] == "Owner"
            assert database.is_closed()
        finally:
            database.close()


def test_list_datasets_passes_allowlist_to_real_pre_paginated_query(dataset_database, monkeypatch):
    """Dropping the route-service allowlist argument would expose unauthorized list rows."""
    _persist_dataset("kb-1")
    _persist_dataset("kb-2")
    monkeypatch.setattr(dataset_api_service.TeamMemberService, "active_team_ids", lambda _tenant_id: [])
    monkeypatch.setattr(dataset_api_service.UserService, "query", lambda **_kwargs: [])

    success, result = dataset_api_service.list_datasets(
        "tenant-1",
        {"page": 1, "page_size": 30, "orderby": "name", "desc": False},
        allowed_dataset_ids=["kb-2"],
    )

    assert success is True
    assert [dataset["id"] for dataset in result["data"]] == ["kb-2"]
    assert result["total"] == 1


@pytest.mark.parametrize(
    ("filter_name", "existing_value", "missing_value"),
    [("id", "kb-hidden", "kb-missing"), ("name", "Hidden", "Missing")],
)
def test_scoped_list_filter_cannot_distinguish_unallowlisted_existing_from_missing_dataset(
    dataset_database,
    monkeypatch,
    filter_name,
    existing_value,
    missing_value,
):
    """Tenant-wide ID/name preflights would expose whether an unallowlisted filter exists."""
    _persist_dataset("kb-allowed", name="Allowed")
    _persist_dataset("kb-hidden", name="Hidden")
    monkeypatch.setattr(dataset_api_service.TeamMemberService, "active_team_ids", lambda _tenant_id: [])
    monkeypatch.setattr(dataset_api_service.UserService, "query", lambda **_kwargs: [])
    base_args = {"page": 1, "page_size": 30, "orderby": "name", "desc": False}

    existing_success, existing_result = dataset_api_service.list_datasets(
        "tenant-1",
        {**base_args, filter_name: existing_value},
        allowed_dataset_ids=["kb-allowed"],
    )
    missing_success, missing_result = dataset_api_service.list_datasets(
        "tenant-1",
        {**base_args, filter_name: missing_value},
        allowed_dataset_ids=["kb-allowed"],
    )

    assert (existing_success, existing_result) == (True, {"data": [], "total": 0})
    assert (missing_success, missing_result) == (True, {"data": [], "total": 0})


@pytest.mark.parametrize(("filter_name", "filter_value"), [("id", "kb-allowed"), ("name", "Allowed")])
def test_scoped_list_allowed_id_and_name_filters_still_return_authorized_dataset(
    dataset_database,
    monkeypatch,
    filter_name,
    filter_value,
):
    """Removing scoped preflights must not suppress an allowlisted ID or name match."""
    _persist_dataset("kb-allowed", name="Allowed")
    _persist_dataset("kb-hidden", name="Hidden")
    monkeypatch.setattr(dataset_api_service.TeamMemberService, "active_team_ids", lambda _tenant_id: [])
    monkeypatch.setattr(dataset_api_service.UserService, "query", lambda **_kwargs: [])

    success, result = dataset_api_service.list_datasets(
        "tenant-1",
        {"page": 1, "page_size": 1, "orderby": "name", "desc": False, filter_name: filter_value},
        allowed_dataset_ids=["kb-allowed"],
    )

    assert success is True
    assert [dataset["id"] for dataset in result["data"]] == ["kb-allowed"]
    assert result["total"] == 1


@pytest.mark.parametrize(("filter_name", "filter_value"), [("id", "kb-missing"), ("name", "Missing")])
def test_unscoped_list_missing_id_and_name_keep_legacy_data_error(
    dataset_database,
    monkeypatch,
    filter_name,
    filter_value,
):
    """Removing preflights for every caller would change the legacy JWT/full-access contract."""
    _persist_dataset("kb-allowed", name="Allowed")
    monkeypatch.setattr(dataset_api_service.TeamMemberService, "active_team_ids", lambda _tenant_id: [])
    monkeypatch.setattr(dataset_api_service.UserService, "query", lambda **_kwargs: [])

    success, result = dataset_api_service.list_datasets(
        "tenant-1",
        {"page": 1, "page_size": 30, "orderby": "name", "desc": False, filter_name: filter_value},
        allowed_dataset_ids=None,
    )

    assert success is False
    assert result == f"User 'tenant-1' lacks permission for dataset '{filter_value}'"


def _api_key_context(
    key_type: APIKeyType = APIKeyType.RETRIEVAL,
    allowed_dataset_ids: Collection[str] | None = (DATASET_A,),
) -> APIKeyContext:
    return APIKeyContext(
        key_type=key_type,
        tenant_id="tenant-1",
        token="ragflow-rk-route-test" if key_type is APIKeyType.RETRIEVAL else "ragflow-full-route-test",
        record=SimpleNamespace(id="key-1"),
        allowed_dataset_ids=None if allowed_dataset_ids is None else frozenset(allowed_dataset_ids),
    )


@pytest.fixture()
def api_client(monkeypatch):
    apps_module = import_module("api.apps")
    state = {"context": _api_key_context(), "usage": []}
    user = SimpleNamespace(id="tenant-1", access_token="unit-access-token", is_active=True)

    def load_user(_auth_types=None):
        g.user = user
        g.api_key_context = state["context"]
        g.auth_type = apps_module.AUTH_API if state["context"] is not None else apps_module.AUTH_JWT
        return user

    monkeypatch.setattr(apps_module, "_load_user", load_user)
    monkeypatch.setattr(
        apps_module.APIKeyUsageService,
        "record",
        lambda **kwargs: state["usage"].append(kwargs),
    )
    return apps_module.app.test_client(), state


def _kb(dataset_id: str, *, embedding: str = "embedding-1", status: str = StatusEnum.VALID.value):
    return SimpleNamespace(
        id=dataset_id,
        tenant_id="tenant-1",
        embd_id=embedding,
        status=status,
    )


def _configure_successful_retrieval(monkeypatch, events: list[str], *, accessible_ids=None):
    accessible = set([DATASET_A, DATASET_B] if accessible_ids is None else accessible_ids)
    monkeypatch.setattr(
        chunk_api.KnowledgebaseService,
        "accessible",
        lambda kb_id, user_id: kb_id in accessible and user_id == "tenant-1",
    )
    monkeypatch.setattr(
        chunk_api.KnowledgebaseService,
        "get_by_ids",
        lambda dataset_ids: [_kb(dataset_id) for dataset_id in dataset_ids if dataset_id in accessible],
    )
    monkeypatch.setattr(
        chunk_api.KnowledgebaseService,
        "get_by_id",
        lambda dataset_id: (dataset_id in accessible, _kb(dataset_id) if dataset_id in accessible else None),
    )
    monkeypatch.setattr(chunk_api, "split_model_name", lambda model_name: (model_name, ""))
    monkeypatch.setattr(
        chunk_api,
        "get_model_config_from_provider_instance",
        lambda *_args, **_kwargs: {"model": "embedding-1"},
    )
    monkeypatch.setattr(chunk_api, "LLMBundle", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(chunk_api, "label_question", lambda *_args, **_kwargs: {})

    async def retrieve(_question, _model, _tenant_ids, dataset_ids, *_args, **_kwargs):
        events.append("retrieval:" + ",".join(dataset_ids))
        return {"total": 0, "chunks": [], "doc_aggs": []}

    monkeypatch.setattr(
        chunk_api.settings,
        "retriever",
        SimpleNamespace(
            retrieval=retrieve,
            retrieval_by_children=lambda chunks, _tenant_ids: chunks,
        ),
    )
    monkeypatch.setattr(
        chunk_api,
        "consume_retrieval_quota",
        lambda _context: events.append("quota"),
        raising=False,
    )
    monkeypatch.setattr(
        chunk_api,
        "mark_retrieval_started",
        lambda: events.append("mark"),
        raising=False,
    )


@pytest.mark.asyncio
async def test_scoped_metadata_routes_filter_resources_report_totals_and_never_consume_quota(
    api_client,
    monkeypatch,
):
    """Missing route scopes or allowlist plumbing would deny or disclose metadata rows."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    quota_calls = []
    monkeypatch.setattr(
        import_module("api.apps.api_key_auth").REDIS_CONN,
        "lua_token_bucket",
        lambda **kwargs: quota_calls.append(kwargs) or [1, 59],
    )

    def list_datasets(_tenant_id, _args, allowed_dataset_ids=None):
        rows = [{"id": dataset_id} for dataset_id in sorted(allowed_dataset_ids or [])]
        return True, {"data": rows, "total": len(rows)}

    monkeypatch.setattr(dataset_api.dataset_api_service, "list_datasets", list_datasets)
    monkeypatch.setattr(
        dataset_api.dataset_api_service,
        "get_dataset",
        lambda dataset_id, _tenant_id: (True, {"id": dataset_id}),
    )
    monkeypatch.setattr(
        dataset_api.dataset_api_service.KnowledgebaseService,
        "get_by_id",
        lambda dataset_id: (True, _kb(dataset_id)),
    )
    monkeypatch.setattr(document_api.KnowledgebaseService, "get_by_id", lambda dataset_id: (True, _kb(dataset_id)))
    monkeypatch.setattr(document_api.KnowledgebaseService, "accessible", lambda **_kwargs: True)
    monkeypatch.setattr(
        document_api,
        "_get_docs_with_request",
        lambda _request, _dataset_id: (RetCode.SUCCESS, "", [], 7),
    )

    list_response = await client.get("/api/v1/datasets")
    detail_response = await client.get(f"/api/v1/datasets/{DATASET_A}")
    docs_response = await client.get(f"/api/v1/datasets/{DATASET_A}/documents")

    assert list_response.status_code == 200
    assert (await list_response.get_json())["data"] == [{"id": DATASET_A}]
    assert (await list_response.get_json())["total_datasets"] == 1
    assert detail_response.status_code == 200
    assert (await detail_response.get_json())["data"]["id"] == DATASET_A
    assert docs_response.status_code == 200
    assert (await docs_response.get_json())["data"] == {"docs": [], "total": 7}
    assert quota_calls == []
    assert len(state["usage"]) == 3
    assert all(event["retrieval_started"] is False for event in state["usage"])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [f"/api/v1/datasets/{DATASET_C}", f"/api/v1/datasets/{DATASET_C}/documents"])
async def test_scoped_resource_routes_reject_out_of_allowlist_before_resource_work(api_client, monkeypatch, path):
    """Checking tenant access before key scope would allow probing an unauthorized dataset."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    monkeypatch.setattr(
        dataset_api.dataset_api_service,
        "get_dataset",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("detail work must not start")),
    )
    monkeypatch.setattr(
        document_api.KnowledgebaseService,
        "accessible",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("document work must not start")),
    )

    response = await client.get(path)

    assert response.status_code == RetCode.FORBIDDEN
    assert (await response.get_json())["code"] == RetCode.FORBIDDEN


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [f"/api/v1/datasets/{DATASET_A}", f"/api/v1/datasets/{DATASET_A}/documents"])
async def test_scoped_resource_routes_return_404_for_allowlisted_deleted_dataset(api_client, monkeypatch, path):
    """Treating an allowlisted deleted ID as a permission error hides the resource lifecycle contract."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    monkeypatch.setattr(
        dataset_api.dataset_api_service.KnowledgebaseService,
        "get_by_id",
        lambda _dataset_id: (False, None),
    )
    monkeypatch.setattr(document_api.KnowledgebaseService, "get_by_id", lambda _dataset_id: (False, None))

    response = await client.get(path)

    assert response.status_code == RetCode.NOT_FOUND
    assert (await response.get_json())["code"] == RetCode.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [f"/api/v1/datasets/{DATASET_A}", f"/api/v1/datasets/{DATASET_A}/documents"])
async def test_scoped_resource_routes_return_404_for_allowlisted_soft_deleted_dataset(api_client, monkeypatch, path):
    """Checking only row existence would expose a soft-deleted dataset as a permission failure."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    deleted = _kb(DATASET_A, status=StatusEnum.INVALID.value)
    monkeypatch.setattr(
        dataset_api.dataset_api_service.KnowledgebaseService,
        "get_by_id",
        lambda _dataset_id: (True, deleted),
    )
    monkeypatch.setattr(document_api.KnowledgebaseService, "get_by_id", lambda _dataset_id: (True, deleted))
    monkeypatch.setattr(document_api.KnowledgebaseService, "accessible", lambda *_args, **_kwargs: False)

    response = await client.get(path)

    assert response.status_code == RetCode.NOT_FOUND
    assert (await response.get_json())["code"] == RetCode.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/api/v1/datasets"),
        ("put", f"/api/v1/datasets/{DATASET_A}"),
        ("delete", "/api/v1/datasets"),
        ("post", f"/api/v1/datasets/{DATASET_A}/documents"),
        ("patch", f"/api/v1/datasets/{DATASET_A}/documents/{DOCUMENT_A}"),
        ("delete", f"/api/v1/datasets/{DATASET_A}/documents"),
        ("post", f"/api/v1/datasets/{DATASET_A}/chunks"),
        ("delete", f"/api/v1/datasets/{DATASET_A}/chunks"),
    ],
)
async def test_retrieval_key_cannot_reach_non_whitelisted_dataset_document_or_chunk_routes(
    api_client,
    method,
    path,
):
    """Adding the retrieval scope to any write or extra read route would expand key authority."""
    client, _state = api_client

    response = await getattr(client, method)(path, json={})

    assert response.status_code == RetCode.FORBIDDEN
    assert (await response.get_json())["code"] == RetCode.FORBIDDEN


@pytest.mark.asyncio
async def test_retrieval_key_can_list_chunks_for_allowlisted_dataset(api_client, monkeypatch):
    """The MCP document reader must work with a scoped retrieval key inside its allowlist."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])

    class _Document:
        def to_dict(self):
            return {"id": DOCUMENT_A, "name": "handbook.pdf", "run": "3", "chunk_count": 0}

    monkeypatch.setattr(chunk_api, "_get_authorized_kb", lambda dataset_id, user_id: _kb(dataset_id))
    monkeypatch.setattr(chunk_api.DocumentService, "query", lambda **_kwargs: [_Document()])
    monkeypatch.setattr(chunk_api.settings.docStoreConn, "index_exist", lambda *_args: False)

    response = await client.get(f"/api/v1/datasets/{DATASET_A}/documents/{DOCUMENT_A}/chunks")

    assert response.status_code == 200
    payload = await response.get_json()
    assert payload["code"] == RetCode.SUCCESS
    assert payload["data"]["total"] == 0
    assert payload["data"]["doc"]["id"] == DOCUMENT_A


@pytest.mark.asyncio
async def test_retrieval_key_cannot_list_chunks_outside_dataset_allowlist(api_client, monkeypatch):
    """Allowing the route scope without the dataset allowlist check would broaden key authority."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    monkeypatch.setattr(
        chunk_api,
        "_get_authorized_kb",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("resource work must not start")),
    )

    response = await client.get(f"/api/v1/datasets/{DATASET_C}/documents/{DOCUMENT_A}/chunks")

    assert response.status_code == RetCode.FORBIDDEN
    assert (await response.get_json())["code"] == RetCode.FORBIDDEN


@pytest.fixture()
def chunk_image_backend(monkeypatch):
    state = {
        "kb": _kb(DATASET_A),
        "document_exists": True,
        "chunk": {"doc_id": DOCUMENT_A, "kb_id": DATASET_A, "img_id": f"{DATASET_A}-image-key"},
        "blob": b"\x89PNG\r\n\x1a\nimage-content",
        "storage_reads": [],
        "chunk_reads": [],
    }
    monkeypatch.setattr(chunk_api, "_get_authorized_kb", lambda *_args: state["kb"])

    def documents(**filters):
        assert filters == {"id": DOCUMENT_A, "kb_id": DATASET_A}
        return [SimpleNamespace(id=DOCUMENT_A)] if state["document_exists"] else []

    def get_chunk(chunk_id, index, dataset_ids):
        state["chunk_reads"].append((chunk_id, index, dataset_ids))
        return state["chunk"]

    def get_image(bucket, object_key):
        state["storage_reads"].append((bucket, object_key))
        if isinstance(state["blob"], Exception):
            raise state["blob"]
        return state["blob"]

    monkeypatch.setattr(chunk_api.DocumentService, "query", documents)
    monkeypatch.setattr(chunk_api.settings, "docStoreConn", SimpleNamespace(get=get_chunk))
    monkeypatch.setattr(chunk_api.settings, "STORAGE_IMPL", SimpleNamespace(get=get_image))
    return state


def _chunk_image_url(dataset_id=DATASET_A):
    return f"/api/v1/datasets/{dataset_id}/documents/{DOCUMENT_A}/chunks/chunk-1/image"


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_type", ["retrieval", "full", "jwt"])
@pytest.mark.parametrize("bucket", [DATASET_A, "imagetemps"])
async def test_chunk_image_reads_bound_image_with_authorized_key(api_client, chunk_image_backend, auth_type, bucket):
    client, auth_state = api_client
    if auth_type == "full":
        auth_state["context"] = _api_key_context(APIKeyType.FULL_ACCESS, None)
    elif auth_type == "jwt":
        auth_state["context"] = None
    chunk_image_backend["chunk"]["img_id"] = f"{bucket}-page-1.png"

    response = await client.get(_chunk_image_url(), query_string={"image_id": f"{DATASET_C}-unrelated-image"})

    assert response.status_code == 200
    assert await response.get_data() == chunk_image_backend["blob"]
    assert response.headers["Content-Type"] == "image/png"
    assert response.headers["Content-Disposition"] == "inline"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert chunk_image_backend["storage_reads"] == [(bucket, "page-1.png")]
    assert chunk_image_backend["chunk_reads"] == [("chunk-1", "ragflow_tenant-1", [DATASET_A])]


@pytest.mark.asyncio
async def test_chunk_image_denies_dataset_outside_key_allowlist_before_reads(api_client, chunk_image_backend):
    client, _ = api_client
    response = await client.get(_chunk_image_url(DATASET_C))
    assert response.status_code == 403
    assert chunk_image_backend["chunk_reads"] == []
    assert chunk_image_backend["storage_reads"] == []


@pytest.mark.asyncio
async def test_chunk_image_requires_authentication(api_client, chunk_image_backend, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(import_module("api.apps"), "_load_user", lambda *_args: None)
    response = await client.get(_chunk_image_url())
    assert response.status_code == 401
    assert chunk_image_backend["storage_reads"] == []


@pytest.mark.asyncio
async def test_chunk_image_rejects_filter_expression_in_chunk_id_before_reads(api_client, chunk_image_backend):
    client, _ = api_client
    response = await client.get(_chunk_image_url().replace("chunk-1", "chunk%27%20OR%201%3D1"))
    assert response.status_code == 400
    assert chunk_image_backend["chunk_reads"] == []
    assert chunk_image_backend["storage_reads"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["kb", "document", "chunk", "image_id", "blob"])
async def test_chunk_image_missing_resources_do_not_expose_image(api_client, chunk_image_backend, missing):
    client, _ = api_client
    if missing == "document":
        chunk_image_backend["document_exists"] = False
    elif missing == "image_id":
        chunk_image_backend["chunk"]["img_id"] = ""
    else:
        chunk_image_backend[missing] = None
    response = await client.get(_chunk_image_url())
    assert response.status_code == 404
    assert (await response.get_json())["message"] == "Chunk image not found."
    if missing != "blob":
        assert chunk_image_backend["storage_reads"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("doc_id", "other-document"), ("kb_id", DATASET_C), ("kb_id", None), ("kb_id", [])])
async def test_chunk_image_rejects_mismatched_chunk_ownership(api_client, chunk_image_backend, field, value):
    client, _ = api_client
    chunk_image_backend["chunk"][field] = value
    response = await client.get(_chunk_image_url())
    assert response.status_code == 404
    assert chunk_image_backend["storage_reads"] == []


@pytest.mark.asyncio
async def test_chunk_image_supports_dataset_list_and_api_field_aliases(api_client, chunk_image_backend):
    client, _ = api_client
    chunk_image_backend["chunk"] = {"document_id": DOCUMENT_A, "dataset_id": [DATASET_A], "image_id": "imagetemps-object-key"}
    response = await client.get(_chunk_image_url())
    assert response.status_code == 200
    assert chunk_image_backend["storage_reads"] == [("imagetemps", "object-key")]


@pytest.mark.asyncio
@pytest.mark.parametrize("image_id", ["invalid", f"{DATASET_C}-image-key", "unrelated-bucket-image", "imagetemps-", None])
async def test_chunk_image_rejects_invalid_or_unrelated_storage_binding(api_client, chunk_image_backend, image_id):
    client, _ = api_client
    chunk_image_backend["chunk"]["img_id"] = image_id
    response = await client.get(_chunk_image_url())
    assert response.status_code == 404
    assert chunk_image_backend["storage_reads"] == []


@pytest.mark.asyncio
async def test_chunk_image_uses_owner_index_for_shared_dataset(api_client, chunk_image_backend):
    client, state = api_client
    state["context"] = None
    chunk_image_backend["kb"].tenant_id = "owner-2"
    response = await client.get(_chunk_image_url())
    assert response.status_code == 200
    assert chunk_image_backend["chunk_reads"][0][1] == "ragflow_owner-2"


@pytest.mark.asyncio
async def test_chunk_image_scoped_key_rejects_changed_dataset_owner(api_client, chunk_image_backend):
    client, _ = api_client
    chunk_image_backend["kb"].tenant_id = "owner-2"
    response = await client.get(_chunk_image_url())
    assert response.status_code == 404
    assert chunk_image_backend["storage_reads"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("blob,content_type", [(b"\xff\xd8\xffimage", "image/jpeg"), (b"GIF89aimage", "image/gif"), (b"RIFFxxxxWEBPimage", "image/webp"), (b"BMimage", "image/bmp")])
async def test_chunk_image_detects_actual_format(api_client, chunk_image_backend, blob, content_type):
    client, _ = api_client
    chunk_image_backend["blob"] = blob
    response = await client.get(_chunk_image_url())
    assert response.status_code == 200
    assert response.headers["Content-Type"] == content_type
    assert await response.get_data() == blob


@pytest.mark.asyncio
async def test_chunk_image_rejects_non_image_even_with_image_extension(api_client, chunk_image_backend):
    client, _ = api_client
    chunk_image_backend["chunk"]["img_id"] = f"{DATASET_A}-fake.png"
    chunk_image_backend["blob"] = b"<html>not an image</html>"
    response = await client.get(_chunk_image_url())
    assert response.status_code == 415


@pytest.mark.asyncio
async def test_chunk_image_bounds_response_size(api_client, chunk_image_backend, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(chunk_api, "CHUNK_IMAGE_MAX_BYTES", len(chunk_image_backend["blob"]), raising=False)
    response = await client.get(_chunk_image_url())
    assert response.status_code == 200
    chunk_image_backend["blob"] += b"x"
    response = await client.get(_chunk_image_url())
    assert response.status_code == 413
    assert (await response.get_json())["code"] == 413


@pytest.mark.asyncio
async def test_chunk_image_storage_failure_returns_safe_error(api_client, chunk_image_backend):
    client, _ = api_client
    chunk_image_backend["blob"] = RuntimeError("private-storage-credentials")
    response = await client.get(_chunk_image_url())
    assert response.status_code == 503
    assert "private-storage-credentials" not in await response.get_data(as_text=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("exists", [True, False])
async def test_chunk_image_handles_opendal_storage_reads(api_client, chunk_image_backend, monkeypatch, exists):
    client, _ = api_client
    operator = opendal.Operator("memory")
    if exists:
        operator.write(f"{DATASET_A}/image-key", chunk_image_backend["blob"])
    monkeypatch.setattr(chunk_api.settings, "STORAGE_IMPL", SimpleNamespace(get=lambda bucket, key: operator.read(f"{bucket}/{key}")))
    response = await client.get(_chunk_image_url())
    assert response.status_code == (200 if exists else 404)
    if exists:
        assert await response.get_data() == chunk_image_backend["blob"]
    else:
        assert (await response.get_json())["message"] == "Chunk image not found."


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_ids", [None, []])
async def test_retrieval_key_missing_or_empty_ids_uses_full_allowlist_in_deterministic_order(
    api_client,
    monkeypatch,
    requested_ids,
):
    """Keeping the JWT-required-ID branch for scoped keys would make their allowlist unusable."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_B, DATASET_A])
    events = []
    _configure_successful_retrieval(monkeypatch, events)
    payload = {"question": "where is it?"}
    if requested_ids is not None:
        payload["dataset_ids"] = requested_ids

    response = await client.post("/api/v1/retrieval", json=payload)

    assert response.status_code == 200
    assert (await response.get_json())["code"] == RetCode.SUCCESS
    assert events == ["quota", "mark", f"retrieval:{DATASET_A},{DATASET_B}"]


@pytest.mark.asyncio
async def test_retrieval_key_explicit_ids_deduplicate_in_caller_order(api_client, monkeypatch):
    """Set-based normalization would reorder caller-selected datasets before retrieval."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A, DATASET_B])
    events = []
    _configure_successful_retrieval(monkeypatch, events)

    response = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": [DATASET_B, DATASET_A, DATASET_B]},
    )

    assert response.status_code == 200
    assert (await response.get_json())["code"] == RetCode.SUCCESS
    assert events == ["quota", "mark", f"retrieval:{DATASET_B},{DATASET_A}"]


@pytest.mark.asyncio
async def test_retrieval_key_mixed_allowed_and_disallowed_ids_rejects_whole_request(api_client, monkeypatch):
    """Filtering disallowed IDs instead of rejecting would permit partial retrieval."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    events = []
    _configure_successful_retrieval(monkeypatch, events)

    response = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": [DATASET_A, DATASET_C]},
    )

    assert response.status_code == RetCode.FORBIDDEN
    assert events == []


@pytest.mark.asyncio
async def test_retrieval_rejects_malformed_allowlisted_id_before_quota(api_client, monkeypatch):
    """Trusting key-management input would let malformed IDs reach database/retrieval work."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=["not-a-uuid"])
    events = []
    _configure_successful_retrieval(monkeypatch, events, accessible_ids=["not-a-uuid"])

    response = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": ["not-a-uuid"]},
    )

    assert response.status_code == 200
    assert (await response.get_json())["code"] == RetCode.ARGUMENT_ERROR
    assert events == []


@pytest.mark.asyncio
async def test_retrieval_rejects_cross_tenant_dataset_before_quota(api_client, monkeypatch):
    """Checking only the key allowlist would bypass tenant ownership checks."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    events = []
    _configure_successful_retrieval(monkeypatch, events, accessible_ids=[])
    monkeypatch.setattr(chunk_api.KnowledgebaseService, "get_by_ids", lambda _dataset_ids: [_kb(DATASET_A)])

    response = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": [DATASET_A]},
    )

    assert response.status_code == 200
    assert (await response.get_json())["code"] == RetCode.DATA_ERROR
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining_rows", [[], [_kb(DATASET_A, status=StatusEnum.INVALID.value)]])
async def test_retrieval_key_returns_404_for_allowlisted_deleted_dataset(
    api_client,
    monkeypatch,
    remaining_rows,
):
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    events = []
    _configure_successful_retrieval(monkeypatch, events)
    monkeypatch.setattr(chunk_api.KnowledgebaseService, "get_by_ids", lambda _dataset_ids: remaining_rows)

    response = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": [DATASET_A]},
    )

    assert response.status_code == RetCode.NOT_FOUND
    assert (await response.get_json())["code"] == RetCode.NOT_FOUND
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("key_type", [None, APIKeyType.FULL_ACCESS])
async def test_jwt_and_full_access_requests_keep_required_dataset_ids_contract(api_client, key_type):
    """Applying scoped-key defaults to JWT/full callers would silently change the public contract."""
    client, state = api_client
    state["context"] = None if key_type is None else _api_key_context(key_type, allowed_dataset_ids=None)

    response = await client.post("/api/v1/retrieval", json={"question": "where is it?"})

    assert response.status_code == 200
    payload = await response.get_json()
    assert payload["code"] == RetCode.DATA_ERROR
    assert payload["message"] == "`dataset_ids` is required."


@pytest.mark.asyncio
async def test_retrieval_validates_documents_and_embedding_compatibility_before_quota(api_client, monkeypatch):
    """Charging before document/model validation would consume quota for unusable requests."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A, DATASET_B])
    events = []
    _configure_successful_retrieval(monkeypatch, events)
    monkeypatch.setattr(chunk_api.KnowledgebaseService, "list_documents_by_ids", lambda _dataset_ids: [])

    missing_doc = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": [DATASET_A], "document_ids": [DOCUMENT_A]},
    )
    assert (await missing_doc.get_json())["code"] == RetCode.DATA_ERROR
    assert events == []

    monkeypatch.setattr(
        chunk_api.KnowledgebaseService,
        "get_by_ids",
        lambda _dataset_ids: [_kb(DATASET_A, embedding="embedding-1"), _kb(DATASET_B, embedding="embedding-2")],
    )
    incompatible_models = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": [DATASET_A, DATASET_B]},
    )
    assert (await incompatible_models.get_json())["code"] == RetCode.DATA_ERROR
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quota_error", "expected_status"),
    [(TooManyRequests("limited"), 429), (ServiceUnavailable("unavailable"), 503)],
)
async def test_quota_failure_never_marks_or_starts_expensive_retrieval(
    api_client,
    monkeypatch,
    quota_error,
    expected_status,
):
    """Marking before quota success would record 429/503 requests as started retrievals."""
    client, state = api_client
    state["context"] = _api_key_context(allowed_dataset_ids=[DATASET_A])
    events = []
    _configure_successful_retrieval(monkeypatch, events)

    def reject_quota(_context):
        events.append("quota")
        raise quota_error

    monkeypatch.setattr(chunk_api, "consume_retrieval_quota", reject_quota, raising=False)

    response = await client.post(
        "/api/v1/retrieval",
        json={"question": "where is it?", "dataset_ids": [DATASET_A]},
    )

    assert response.status_code == expected_status
    assert events == ["quota"]
    assert state["usage"][-1]["retrieval_started"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("use_model", [False, True])
@pytest.mark.parametrize(
    "paginate,page,size,expected",
    [
        (True, 1, 10, list(range(99, 89, -1))),
        (True, 4, 10, [69, 68, 67, 66, 65]),
        (True, 2, 20, list(range(79, 64, -1))),
        (True, 5, 10, []),
        (False, 3, 2, list(range(99, 64, -1))),
    ],
)
async def test_retrieval_counts_all_filtered_candidates_before_paging(api_client, monkeypatch, use_model, paginate, page, size, expected):
    import numpy as np

    from rag.nlp.search import Dealer

    client, _ = api_client
    events = []
    _configure_successful_retrieval(monkeypatch, events)
    dealer = object.__new__(Dealer)

    async def search(req, *_args, **_kwargs):
        # The highest scoring hits are outside the first legacy rerank window.
        assert (req["page"], req["size"], req["topk"]) == (1, 100, 100)
        ids = [str(i) for i in range(100)]
        fields = {i: {"kb_id": DATASET_A, "content_ltks": i, "content_with_weight": i, "_score": int(i) / 100} for i in ids}
        return Dealer.SearchResult(total=150, ids=ids, field=fields, query_vector=[])

    monkeypatch.setattr(dealer, "search", search)
    monkeypatch.setattr(chunk_api.settings, "retriever", dealer)
    monkeypatch.setattr(chunk_api.settings, "DOC_ENGINE_INFINITY", True)
    request = {"question": "where?", "top_k": 100, "similarity_threshold": 0.65, "paginate": paginate, "page": page, "page_size": size}
    if use_model:
        def score(_query, docs):
            assert len(docs) == 100
            return np.asarray(docs, dtype=float) / 100, 0

        dealer.qryr = SimpleNamespace(question=lambda q: (None, []), token_similarity=lambda keywords, docs: np.zeros(len(docs)))
        monkeypatch.setattr(chunk_api, "LLMBundle", lambda *_args: SimpleNamespace(similarity=score))
        request.update(rerank_id="test-model", vector_similarity_weight=1.0)
    response = await client.post("/api/v1/retrieval", json=request)
    payload = await response.get_json()
    assert payload["code"] == RetCode.SUCCESS
    assert payload["data"]["total"] == 35
    assert [int(c["id"]) for c in payload["data"]["chunks"]] == expected
    assert events == ["quota", "mark"]


@pytest.mark.asyncio
async def test_retrieval_counts_merged_parents_before_paging(api_client, monkeypatch):
    client, _ = api_client
    _configure_successful_retrieval(monkeypatch, [])

    async def retrieve(*_args, **_kwargs):
        return {"total": 3, "chunks": [{"chunk_id": i} for i in ("child1", "child2", "next")], "doc_aggs": []}

    retriever = chunk_api.settings.retriever
    retriever.retrieval = retrieve
    retriever.retrieval_by_children = lambda chunks, tenants: [{"chunk_id": "parent"}, chunks[-1]]
    response = await client.post("/api/v1/retrieval", json={"question": "where?", "paginate": True, "page": 2, "page_size": 1})
    data = (await response.get_json())["data"]
    assert data["total"] == 2
    assert data["chunks"] == [{"id": "next"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{"paginate": "false"}, {"paginate": False, "top_k": 1025}, {"paginate": True, "page_size": 0}])
async def test_invalid_pagination_rejected_before_quota(api_client, monkeypatch, options):
    client, _ = api_client
    events = []
    _configure_successful_retrieval(monkeypatch, events)
    response = await client.post("/api/v1/retrieval", json={"question": "where?", **options})
    assert (await response.get_json())["code"] == RetCode.DATA_ERROR
    assert events == []
