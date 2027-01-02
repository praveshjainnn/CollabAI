"""Validation, access control and failure-case tests for the document API.

Uses the in-memory SQLite database from ``conftest.py``.
"""
import pytest

from app.core.security import create_access_token
from app.models.models import Document, DocumentAccess, DocumentShareLink, User

BASE = "/api/documents"
DOC = f"{BASE}/doc-1"


def auth(user_id):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


@pytest.fixture
async def api(client, db_engine, db_session):
    """Client signed in as the owner of doc-1, with an editor, viewer and outsider."""
    async with db_engine.begin() as conn:
        for model in (Document, DocumentAccess, DocumentShareLink):
            await conn.run_sync(model.__table__.create)

    users = ("owner", "editor", "viewer", "outsider")
    db_session.add_all(
        [User(id=u, email=f"{u}@example.com", name=u.title(), password="unused") for u in users]
    )
    db_session.add(Document(id="doc-1", title="Plan"))
    await db_session.flush()
    db_session.add_all(
        [
            DocumentAccess(id=f"access-{u}", user_id=u, document_id="doc-1", role=u)
            for u in ("owner", "editor", "viewer")
        ]
    )
    await db_session.commit()

    client.headers.update(auth("owner"))
    return client


@pytest.mark.parametrize(
    ("payload", "title"),
    [({}, "Untitled Document"), ({"title": "  Notes  "}, "Notes"), ({"title": None}, "Untitled Document")],
)
async def test_create_document(api, payload, title):
    res = await api.post(f"{BASE}/", json=payload)
    assert res.status_code == 201
    document = res.json()["document"]
    assert document["title"] == title
    assert document["role"] == "owner"


@pytest.mark.parametrize(
    ("method", "url", "kwargs"),
    [
        ("POST", f"{BASE}/", {}),
        ("POST", f"{BASE}/", {"json": {"title": 123}}),
        ("POST", f"{BASE}/", {"content": "{bad", "headers": {"Content-Type": "application/json"}}),
        ("PATCH", DOC, {"json": {}}),
        ("PATCH", DOC, {"json": {"title": None}}),
        ("POST", f"{DOC}/share", {"json": []}),
        ("GET", f"{BASE}/?page=0", {}),
        ("GET", f"{BASE}/?pageSize=61", {}),
        ("GET", f"{BASE}/?page=abc", {}),
    ],
)
async def test_invalid_requests_are_rejected(api, method, url, kwargs):
    res = await api.request(method, url, **kwargs)
    assert res.status_code == 400
    assert res.json()["error"] == "Validation failed"


@pytest.mark.parametrize(
    ("method", "url"),
    [("GET", f"{BASE}/"), ("POST", f"{BASE}/"), ("GET", DOC), ("PATCH", DOC), ("DELETE", DOC)],
)
async def test_authentication_is_required(api, method, url):
    del api.headers["Authorization"]
    res = await api.request(method, url, json={"title": "x"})
    assert res.status_code == 401


async def test_list_get_rename_delete(api):
    listed = await api.get(f"{BASE}/", params={"q": "pla"})
    assert listed.status_code == 200
    assert [d["id"] for d in listed.json()["documents"]] == ["doc-1"]

    fetched = await api.get(DOC)
    assert fetched.status_code == 200
    assert fetched.json()["document"]["title"] == "Plan"

    renamed = await api.patch(DOC, json={"title": "  New  "})
    assert renamed.status_code == 200
    assert renamed.json()["document"]["title"] == "New"

    assert (await api.delete(DOC)).status_code == 200
    assert (await api.get(DOC)).status_code == 404


@pytest.mark.parametrize("document_id", ["missing", "00000000-0000-0000-0000-000000000000", "%20", "'%20OR%201=1--"])
async def test_missing_or_invalid_document_id(api, document_id):
    url = f"{BASE}/{document_id}"
    assert (await api.get(url)).status_code == 404
    assert (await api.patch(url, json={"title": "x"})).status_code == 404
    assert (await api.get(f"{url}/download")).status_code == 404
    # Owner-only routes answer 403, so they do not reveal whether an id exists
    assert (await api.delete(url)).status_code == 403


async def test_outsider_has_no_access(api):
    api.headers.update(auth("outsider"))
    assert (await api.get(DOC)).status_code == 404
    assert (await api.patch(DOC, json={"title": "x"})).status_code == 404
    assert (await api.delete(DOC)).status_code == 403
    assert (await api.get(f"{BASE}/")).json()["documents"] == []


@pytest.mark.parametrize(("user", "rename_status"), [("editor", 200), ("viewer", 403)])
async def test_role_permissions(api, user, rename_status):
    api.headers.update(auth(user))
    assert (await api.get(DOC)).status_code == 200
    assert (await api.patch(DOC, json={"title": "x"})).status_code == rename_status
    assert (await api.delete(DOC)).status_code == 403
    assert (await api.post(f"{DOC}/share", json={"email": "outsider@example.com"})).status_code == 403
    assert (await api.post(f"{DOC}/share-links", json={})).status_code == 403


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"email": "outsider@example.com", "role": "viewer"}, 200),
        ({}, 400),
        ({"email": "   "}, 400),
        ({"email": "nobody@example.com"}, 404),
    ],
)
async def test_share(api, payload, status):
    res = await api.post(f"{DOC}/share", json=payload)
    assert res.status_code == status


async def test_owner_cannot_be_changed_or_removed(api):
    url = f"{DOC}/collaborators/owner"
    assert (await api.patch(url, json={"role": "viewer"})).status_code == 404
    assert (await api.delete(url)).status_code == 404


async def test_share_link_lifecycle(api):
    created = await api.post(f"{DOC}/share-links", json={"role": "viewer"})
    assert created.status_code == 201
    link = created.json()["link"]
    accept = f"{BASE}/share-links/{link['token']}/accept"

    api.headers.update(auth("outsider"))
    accepted = await api.post(accept)
    assert accepted.status_code == 200
    assert accepted.json()["role"] == "viewer"

    api.headers.update(auth("owner"))
    assert (await api.delete(f"{DOC}/share-links/{link['id']}")).status_code == 200
    assert (await api.post(accept)).status_code == 410
    assert (await api.delete(f"{DOC}/share-links/missing")).status_code == 404
    assert (await api.post(f"{BASE}/share-links/missing/accept")).status_code == 404


# Known bugs: these routes take a raw ``dict`` body, so wrong types crash the handler.
@pytest.mark.xfail(strict=True, raises=(AttributeError, ValueError), reason="Body is not schema-validated")
@pytest.mark.parametrize(
    ("url", "payload"),
    [
        (f"{DOC}/share", {"email": 123}),
        (f"{DOC}/share-links", {"expiresInDays": "abc"}),
    ],
)
async def test_wrong_types_in_raw_body(api, url, payload):
    res = await api.post(url, json=payload)
    assert res.status_code == 400
