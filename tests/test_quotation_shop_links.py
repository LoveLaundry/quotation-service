"""Platform-admin shop links must not rewrite historical quotations."""
import mongomock
import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from quotation_service import mongodb_repository, repository_factory
from quotation_service import quotation_shop_links as shop_links
from quotation_service.auth_helper import create_access_token
from quotation_service.main import app
from quotation_service.tenant_scope import TenantScopedCollection

LAUNDRY = "laundry-a"
OTHER = "laundry-b"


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


def _tenant_token(laundry_id=LAUNDRY):
    """An ordinary tenant staff user (never a platform admin)."""
    return create_access_token(
        {
            "sub": "staff-user",
            "role": "ADMIN",
            "laundry_id": laundry_id,
            "laundries": [{"id": laundry_id, "status": "ACTIVE"}],
        }
    )


def _shop_token(shop_id="grand-shop", laundry_id=LAUNDRY, client_type="SHOP"):
    """A client-portal session: signed client_scope, no staff claims."""
    return create_access_token(
        {
            "sub": "shop-admin",
            "auth_id": "shop-admin",
            "token_kind": "client",
            "client_scope": {
                "laundry_id": laundry_id,
                "client_name": "Grand Shop",
                "client_type": client_type,
                "shop_id": shop_id,
            },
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

    links = mongomock.MongoClient().get_database("test")["quotation_shop_links"]
    monkeypatch.setattr(shop_links, "_links", links)

    import quotation_service.database.main_db as main_db

    shops = mongomock.MongoClient().get_database("test")["shops"]
    monkeypatch.setattr(main_db, "shops_collection", shops)
    shops.insert_one(
        {
            "shop_id": "grand-shop",
            "shop_code": "GS-01",
            "name": "Grand Shop",
            "associated_laundry_id": LAUNDRY,
            "status": "ACTIVE",
        }
    )
    shops.insert_one(
        {
            "shop_id": "rival-shop",
            "shop_code": "RS-01",
            "name": "Rival Shop",
            "associated_laundry_id": OTHER,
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
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "grand-shop", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["shop_id"] == "grand-shop"
    assert linked.json()["shop_code"] == "GS-01"

    after = raw.find_one({"_id": ObjectId(qid)})
    assert after == before, "linking must not mutate the stored quotation"
    assert links.count_documents(
        {
            "quotation_id": qid,
            "laundry_id": LAUNDRY,
            "shop_id": "grand-shop",
            "status": "ACTIVE",
        }
    ) == 1

    shop_quotes = client.get(
        "/quotations",
        params={"shop_id": "grand-shop", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert shop_quotes.status_code == 200, shop_quotes.text
    assert [q["id"] for q in shop_quotes.json()] == [qid]

    unlinked = client.patch(
        f"/quotations/{qid}/link-shop",
        json={"shop_id": None, "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert unlinked.status_code == 200, unlinked.text
    assert unlinked.json()["shop_id"] is None
    assert raw.find_one({"_id": ObjectId(qid)}) == before

    shop_quotes = client.get(
        "/quotations",
        params={"shop_id": "grand-shop", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert shop_quotes.json() == []


def test_relink_moves_the_active_link_without_touching_the_quotation(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    import quotation_service.database.main_db as main_db

    main_db.shops_collection.insert_one(
        {
            "shop_id": "second-shop",
            "shop_code": "SS-02",
            "name": "Second Shop",
            "associated_laundry_id": LAUNDRY,
            "status": "ACTIVE",
        }
    )

    for shop_id in ("grand-shop", "second-shop"):
        response = client.patch(
            f"/quotations/{qid}/link-shop",
            json={"shop_id": shop_id, "laundry_id": LAUNDRY},
            headers={"Authorization": f"Bearer {_token()}"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["shop_id"] == shop_id

    assert raw.find_one({"_id": ObjectId(qid)}) == before
    active = list(links.find({"quotation_id": qid, "status": "ACTIVE"}))
    assert len(active) == 1
    assert active[0]["shop_id"] == "second-shop"


def test_cross_laundry_shop_is_rejected(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    response = client.patch(
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "rival-shop", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert response.status_code == 404
    assert raw.find_one({"_id": ObjectId(qid)}) == before
    assert links.count_documents({}) == 0


def test_link_accepts_a_legacy_registry_id_that_is_not_a_slug(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]

    import quotation_service.database.main_db as main_db

    main_db.shops_collection.insert_one(
        {
            "shop_id": "Legacy Shop!",
            "shop_code": "LS-01",
            "name": "Legacy Shop",
            "associated_laundry_id": LAUNDRY,
            "status": "ACTIVE",
        }
    )

    linked = client.patch(
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "Legacy Shop!", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["shop_id"] == "Legacy Shop!"
    assert linked.json()["shop_code"] == "LS-01"
    assert links.find_one({"quotation_id": qid})["shop_id"] == "Legacy Shop!"


def test_link_still_rejects_an_unknown_malformed_shop_id(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]
    before = raw.find_one({"_id": ObjectId(qid)})

    response = client.patch(
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "Not A Slug!", "laundry_id": LAUNDRY},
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
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "grand-shop", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["shop_id"] == "grand-shop"
    assert raw.find_one({"_id": ObjectId(qid)}) == before
    assert links.find_one({"quotation_id": qid})["created_by"] == "platform-user"


def test_platform_link_requires_an_explicit_laundry(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]

    response = client.patch(
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "grand-shop"},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert response.status_code == 400
    assert "laundry_id" in response.json()["detail"]
    assert links.count_documents({}) == 0


def test_platform_admin_list_with_tenant_overlays_the_shop_link(api):
    """A platform admin names the tenant explicitly; links must still show."""
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]

    linked = client.patch(
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "grand-shop", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert linked.status_code == 200, linked.text

    listed = client.get(
        "/quotations",
        params={"laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert listed.status_code == 200, listed.text
    row = next(q for q in listed.json() if q["id"] == qid)
    assert row["shop_id"] == "grand-shop"
    assert row["shop_code"] == "GS-01"


def test_platform_admin_opens_a_quotation_with_its_tenant(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]

    opened = client.get(
        f"/quotations/{qid}",
        params={"laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert opened.status_code == 200, opened.text
    assert opened.json()["id"] == qid

    tags = client.get(
        f"/quotations/{qid}/tags",
        params={"laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert tags.status_code == 200, tags.text

    # Without a tenant the platform admin gets an explicit error, not a leak.
    missing = client.get(
        f"/quotations/{qid}",
        headers={"Authorization": f"Bearer {_platform_token()}"},
    )
    assert missing.status_code == 400
    assert "laundry_id" in missing.json()["detail"]


def test_tenant_user_cannot_use_laundry_id_to_cross_tenants(api):
    client, raw, links = api
    created = _create_shop_quotation(client, OTHER)

    crossed = client.get(
        f"/quotations/{created['id']}",
        params={"laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_tenant_token(LAUNDRY)}"},
    )
    assert crossed.status_code == 404


def test_shop_client_catalog_includes_side_car_links(api):
    client, raw, links = api
    created = _create_shop_quotation(client)
    qid = created["id"]

    linked = client.patch(
        f"/quotations/{qid}/link-shop",
        json={"shop_id": "grand-shop", "laundry_id": LAUNDRY},
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert linked.status_code == 200, linked.text

    mine = client.get(
        "/quotations/shop/catalog",
        headers={"Authorization": f"Bearer {_shop_token()}"},
    )
    assert mine.status_code == 200, mine.text
    assert [item["id"] for item in mine.json()["items"]] == [qid]

    other = client.get(
        "/quotations/shop/catalog",
        headers={"Authorization": f"Bearer {_shop_token(shop_id='other-shop')}"},
    )
    assert other.status_code == 200, other.text
    assert other.json()["items"] == []


def test_shop_client_catalog_rejects_staff_and_hotel_sessions(api):
    client, raw, links = api

    staff = client.get(
        "/quotations/shop/catalog",
        headers={"Authorization": f"Bearer {_tenant_token()}"},
    )
    assert staff.status_code == 403

    hotel = client.get(
        "/quotations/shop/catalog",
        headers={"Authorization": f"Bearer {_shop_token(client_type='HOTEL')}"},
    )
    assert hotel.status_code == 403

    anonymous = client.get("/quotations/shop/catalog")
    assert anonymous.status_code == 401
