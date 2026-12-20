"""Platform-admin shop links for historical quotations.

A quotation is the signed price agreement for one client. Linking it to a shop
must not rewrite the agreement: ``client_name``, ``tag``, ``hotel_id``,
``line_items`` and ``status_history`` all stay exactly as they were stored.
This module owns a small side-car collection of active/inactive links instead.

Reads join this collection onto quotations at the API boundary. Legacy
``shop_id`` values remain visible as a fallback until a quotation is
explicitly unlinked, at which point the side-car link becomes authoritative
and hides the legacy field without deleting it from storage.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import uuid4

from .app_time import UTC
from .database.main_db import raw_quotation_shop_links_collection as _links

ACTIVE = "ACTIVE"
INACTIVE = "INACTIVE"


def _text(value: Any) -> str:
    return str(value or "").strip().lower()


def _shop_candidates(value: Any) -> list[str]:
    """Canonical id plus its lower-case spelling for historical links."""
    raw = str(value or "").strip()
    if not raw:
        return []
    return [raw] if raw.lower() == raw else [raw, raw.lower()]


def _actor(current_user: Optional[dict]) -> Optional[str]:
    user = current_user or {}
    for key in ("auth_id", "user_name", "username", "sub", "user_id"):
        value = user.get(key)
        if value:
            return str(value)
    return None


def active_shop_id(quotation_id: Any, laundry_id: str) -> Optional[str]:
    """Return the active shop link for one quotation, if any."""
    doc = _links.find_one(
        {
            "quotation_id": _text(quotation_id),
            "laundry_id": _text(laundry_id),
            "status": ACTIVE,
        }
    )
    return str(doc.get("shop_id")) if doc and doc.get("shop_id") else None


def link_states_by_laundry(laundry_id: str) -> dict[str, Optional[str]]:
    """Map every known link state: quotation id -> shop id.

    With a laundry id, only that tenant is read. Without one (platform-wide
    hierarchy read), every tenant is read; quotation ids are globally unique.

    Inactive links are included with a ``None`` value so an explicit unlink can
    hide a legacy ``shop_id`` in API responses without removing it from the
    stored quotation.
    """
    states: dict[str, Optional[str]] = {}
    query = {"laundry_id": _text(laundry_id)} if _text(laundry_id) else {}
    for doc in _links.find(query):
        qid = str(doc.get("quotation_id") or "")
        if not qid:
            continue
        if str(doc.get("status") or ACTIVE).upper() == ACTIVE and doc.get("shop_id"):
            states[qid] = str(doc.get("shop_id"))
        else:
            states.setdefault(qid, None)
    return states


def quotation_ids_by_shop(shop_id: str, laundry_id: str) -> list[str]:
    """Quotation ids whose active link points at this shop."""
    if not _text(shop_id) or not _text(laundry_id):
        return []
    candidates = _shop_candidates(shop_id)
    if not candidates:
        return []
    return [
        str(doc.get("quotation_id"))
        for doc in _links.find(
            {
                "shop_id": {"$in": candidates},
                "laundry_id": _text(laundry_id),
                "status": ACTIVE,
            }
        )
        if doc.get("quotation_id")
    ]


def set_active_link(
    quotation_id: Any,
    laundry_id: str,
    shop_id: str,
    current_user: Optional[dict] = None,
) -> str:
    """Make ``shop_id`` the single active link for a quotation.

    Existing links are retired, not deleted, so the history of who changed the
    contract association is retained. Only this collection is written.
    """
    qid = _text(quotation_id)
    lid = _text(laundry_id)
    sid = str(shop_id or "").strip()
    if not qid or not lid or not sid:
        raise ValueError("quotation_id, laundry_id and shop_id are required")

    now = datetime.now(UTC)
    actor = _actor(current_user)
    base = {"quotation_id": qid, "laundry_id": lid}

    _links.update_many(
        base,
        {"$set": {"status": INACTIVE, "updated_at": now, "updated_by": actor}},
    )

    candidates = _shop_candidates(sid)
    existing = _links.find_one(
        {**base, "shop_id": {"$in": candidates}}
    )
    if existing:
        _links.update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "shop_id": sid,
                    "status": ACTIVE,
                    "updated_at": now,
                    "updated_by": actor,
                }
            },
        )
        return sid

    _links.insert_one(
        {
            "link_id": uuid4().hex,
            **base,
            "shop_id": sid,
            "status": ACTIVE,
            "source": "PLATFORM_HIERARCHY",
            "created_at": now,
            "updated_at": now,
            "created_by": actor,
            "updated_by": actor,
        }
    )
    return sid


def clear_active_links(
    quotation_id: Any,
    laundry_id: str,
    current_user: Optional[dict] = None,
) -> None:
    """Retire every link for a quotation without touching the quotation."""
    now = datetime.now(UTC)
    _links.update_many(
        {"quotation_id": _text(quotation_id), "laundry_id": _text(laundry_id)},
        {"$set": {"status": INACTIVE, "updated_at": now, "updated_by": _actor(current_user)}},
    )
