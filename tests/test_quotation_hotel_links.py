"""Platform-admin hotel links must not rewrite historical quotations."""
import mongomock
import pytest
from bson import ObjectId
from fastapi import HTTPException
from fastapi.testclient import TestClient

from quotation_service import mongodb_repository, repository_factory
from quotation_service import tenant_scope
from quotation_service import quotation_hotel_links as hotel_links
from quotation_service.auth_helper import create_access_token
from quotation_service.main import app
from quotation_service.tenant_scope import TenantScopedCollection

LAUNDRY = "laundry-a"
OTHER = "laundry-b"
# The production spa hotel in the reported failure belongs to this tenant.
PRODUCTION_LAUNDRY = "lovelaundry"


def _token(laundry_id=LAUNDRY):
    return create_access_token(
        {
            "sub": "platform-user",
            "role": "PLATFORM_ADMIN",
            "platform_admin": True,
            "laundry_id": laundry_id,
            "laundries": [{"id": laundry_id, "status": "ACTIVE"}],
        }
    )


def _platform_token():
    """A platform admin who has NOT entered/logged into a tenant."""
    return create_access_token(
        {
            "sub": "platform-user",
            "role": "PLATFORM_ADMIN",
            "platform_admin": True,
            "laundries": [],
        }
    )


@pytest.fixture
def api(monkeypatch):
    raw = mongomock.MongoClient().get_database("test")["quotations"]
    repo = mongodb_repository.MongoDBQuotationRepository.__new__(
        mongodb_repository.MongoDBQuotationRepository
    )
    repo.collection = TenantScopedCollection(raw, "quotations")
    monkeypatch.setattr(repository_factory, "_mongodb_repo", repo)
    monkeypatch.setattr(mongodb_repository, "bump_version", lambda *_a: 1)
    monkeypatch.setattr(mongodb_repository, "enqueue_sync", lambda *_a: None)
    monkeypatch.setattr(mongodb_repository, "enqueue_delete", lambda *_a: None)
    monkeypatch.setattr(
        mongodb_repository, "attach_verification_to", lambda _e, _i, result: result
    )
    monkeypatch.setattr(
        mongodb_repository, "attach_verifications_bulk", lambda _e, results: results
    )

    links = mongomock.MongoClient().get_database("test")["quotation_hotel_links"]
    monkeypatch.setattr(hotel_links, "_links", links)

    import quotation_service.database.main_db as main_db

    hotels = mongomock.MongoClient().get_database("test")["hotels"]
    shops = mongomock.MongoClient().get_database("test")["shops"]
    monkeypatch.setattr(main_db, "hotels_collection", hotels)
    monkeypatch.setattr(main_db, "shops_collection", shops)
    hotels.insert_one(
        {
            "hotel_id": "grand-hotel",
            "hotel_code": "GH-01",
            "name": "Grand Hotel",
            "associated_laundry_id": LAUNDRY,
            "status": "ACTIVE",
        }
    )
    hotels.insert_one(
        {
            "hotel_id": "rival-hotel",
            "hotel_code": "RH-01",
            "name": "Rival Hotel",
            "associated_laundry_id": OTHER,
            "status": "ACTIVE",
        }
    )
    # Mirror the reported production registry row from user-service.
    hotels.insert_one(
        {
            "hotel_id": "thisara-spa",
            "hotel_code": "TS-SPA",
            "name": "Thisara Spa",
            "associated_laundry_id": PRODUCTION_LAUNDRY,
            "status": "ACTIVE",
        }
    )

    return TestClient(app), raw, links


def _create_shop_quotation(client, laundry_id=LAUNDRY):
    response = client.post(
        "/quotations",
        json={
            "client_name": "Original Walk In",
            "quotation_title": "Legacy rate card",
            "line_items": [{"item_name": "Shirt", "unit_price": 250}],
            "tag": "shop",
        },
        headers={"Authorization": f"Bearer {_token(laundry_id)}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_link_and_unlink_preserve_the_stored_quotation(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    linked = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "grand-hotel", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["hotel_id"] == "grand-hotel"
    assert linked.json()["hotel_code"] == "GH-01"

    after = raw.find_one({"_id": ObjectId(qid)})
    assert after == before, "linking must not mutate the stored quotation"
    assert links.count_documents(
        {
            "quotation_id": qid,
            "laundry_id": LAUNDRY,
            "hotel_id": "grand-hotel",
            "status": "ACTIVE",
        }
    ) == 1

    hotel_quotes = client.get(
        "/quotations",
        params={"hotel_id": "grand-hotel", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert hotel_quotes.status_code == 200, hotel_quotes.text
    assert [q["id"] for q in hotel_quotes.json()] == [qid]

    unlinked = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": None, "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert unlinked.status_code == 200, unlinked.text
    assert unlinked.json()["hotel_id"] is None
    assert raw.find_one({"_id": ObjectId(qid)}) == before

    hotel_quotes = client.get(
        "/quotations",
        params={"hotel_id": "grand-hotel", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert hotel_quotes.json() == []


def test_relink_moves_the_active_link_without_touching_the_quotation(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    import quotation_service.database.main_db as main_db

    main_db.hotels_collection.insert_one(
        {
            "hotel_id": "second-hotel",
            "hotel_code": "SH-02",
            "name": "Second Hotel",
            "associated_laundry_id": LAUNDRY,
            "status": "ACTIVE",
        }
    )

    for hotel_id in ("grand-hotel", "second-hotel"):
        response = client.patch(
            f"/quotations/{qid}/link-hotel",
            json={"hotel_id": hotel_id, "laundry_id": LAUNDRY},
            headers={"Authorization": f"Bearer {_token()}"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["hotel_id"] == hotel_id

    assert raw.find_one({"_id": ObjectId(qid)}) == before
    active = list(links.find({"quotation_id": qid, "status": "ACTIVE"}))
    assert len(active) == 1
    assert active[0]["hotel_id"] == "second-hotel"


def test_cross_laundry_hotel_is_rejected(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    response = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "rival-hotel", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert response.status_code == 404
    assert raw.find_one({"_id": ObjectId(qid)}) == before
    assert links.count_documents({}) == 0


def test_link_succeeds_when_the_stored_quotation_has_a_legacy_hotel_id(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    raw.update_one(
        {"_id": ObjectId(qid)},
        {"$set": {"tag": "hotel", "hotel_id": "Old Grand Hotel!"}},
    )
    before = raw.find_one({"_id": ObjectId(qid)})

    linked = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "grand-hotel", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["hotel_id"] == "grand-hotel"
    assert raw.find_one({"_id": ObjectId(qid)}) == before
    assert links.count_documents({"quotation_id": qid, "status": hotel_links.ACTIVE}) == 1


def test_link_accepts_a_legacy_registry_id_that_is_not_a_slug(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]

    import quotation_service.database.main_db as main_db

    main_db.hotels_collection.insert_one(
        {
            "hotel_id": "Legacy Grand!",
            "hotel_code": "LG-01",
            "name": "Legacy Grand",
            "associated_laundry_id": LAUNDRY,
            "status": "ACTIVE",
        }
    )

    linked = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "Legacy Grand!", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["hotel_id"] == "Legacy Grand!"
    assert linked.json()["hotel_code"] == "LG-01"
    assert links.find_one({"quotation_id": qid})["hotel_id"] == "Legacy Grand!"


def test_link_still_rejects_an_unknown_malformed_hotel_id(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    response = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "Not A Slug!", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert response.status_code == 400
    assert raw.find_one({"_id": ObjectId(qid)}) == before
    assert links.count_documents({}) == 0


def test_platform_admin_can_link_without_entering_a_laundry(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    linked = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "grand-hotel", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["hotel_id"] == "grand-hotel"
    assert raw.find_one({"_id": ObjectId(qid)}) == before
    assert links.find_one({"quotation_id": qid})["created_by"] == "platform-user"


def test_reported_thisara_spa_payload_links_successfully(api):
    """Regression for the exact platform payload that returned 404."""
    client, raw, links = api
    created = _create_shop_quotation(client, PRODUCTION_LAUNDRY)
    qid = created["id"]

    linked = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "thisara-spa", "laundry_id": PRODUCTION_LAUNDRY},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["hotel_id"] == "thisara-spa"
    assert linked.json()["hotel_code"] == "TS-SPA"
    assert links.find_one({"quotation_id": qid})["hotel_id"] == "thisara-spa"


def test_entity_registry_uses_the_user_service_database():
    """Entity validation must not look in the quotation store."""
    from quotation_service import config
    from quotation_service.database import connection_manager

    assert config.MONGODB_ENTITY_DB == "users_db"
    assert connection_manager.get_entity_database().name == "users_db"


def test_platform_link_requires_an_explicit_laundry(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]

    response = client.patch(
        f"/quotations/{qid}/link-hotel",
        json={"hotel_id": "grand-hotel"},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert response.status_code == 400
    assert "laundry_id" in response.json()["detail"]
    assert links.count_documents({}) == 0


def test_platform_tenant_override_is_request_scoped():
    token = tenant_scope.use_platform_tenant(LAUNDRY)
    try:
        assert tenant_scope.current_laundry_id() == LAUNDRY
    finally:
        tenant_scope.reset_platform_tenant(token)

    with pytest.raises(HTTPException) as exc:
        tenant_scope.current_laundry_id()
    assert exc.value.status_code == 401
