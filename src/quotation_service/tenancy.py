"""Tenant isolation for the quotation domain.

Implementation lives in ``ll_common.tenancy``; this module re-exports it so
existing imports keep working, and adds the quotation-specific entity
association helpers below.
"""
import re
from typing import Any, Dict

from fastapi import HTTPException

from .ll_common import tenancy as _impl

__all__ = [
    "LOVE_LAUNDRY_ID",
    "ACTIVE",
    "TAG_ENTITIES",
    "is_platform_context",
    "resolve_laundry_id",
    "laundry_match",
    "scoped_query",
    "assert_same_laundry",
    "owned_filter",
    "stamp_missing_laundry_ids",
    "match_stage",
    "normalize_entity_id",
    "entity_lookup_candidates",
    "find_entity_document",
    "validate_entity_association",
]

LOVE_LAUNDRY_ID = _impl.LOVE_LAUNDRY_ID
ACTIVE = _impl.ACTIVE
is_platform_context = _impl.is_platform_context
resolve_laundry_id = _impl.resolve_laundry_id
laundry_match = _impl.laundry_match
scoped_query = _impl.scoped_query
assert_same_laundry = _impl.assert_same_laundry
owned_filter = _impl.owned_filter
stamp_missing_laundry_ids = _impl.stamp_missing_laundry_ids
match_stage = _impl.match_stage


def __getattr__(name: str):
    return getattr(_impl, name)


# Which entity type each quotation tag may be associated with. A "shop"
# quotation may name a shop and must never name a hotel, and vice versa.
TAG_ENTITIES = {"shop": "SHOP", "hotel": "HOTEL"}


def normalize_entity_id(value: Any) -> str:
    """Validate an entity id shape before it is used in a query."""
    slug = str(value or "").strip().lower()
    if not slug:
        return ""
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", slug):
        raise HTTPException(
            status_code=400,
            detail="Invalid entity id — use 1-32 lowercase letters, digits, '-' or '_'",
        )
    return slug


def entity_lookup_candidates(value: Any) -> list[str]:
    """Exact lookup keys for an entity id, including historical spellings.

    New ids are lower-case slugs, but old registry rows can contain mixed case
    or punctuation. Exact equality is safe; unlike ``normalize_entity_id`` this
    helper never rejects a value, so reads can hydrate legacy quotations.
    """
    raw = str(value or "").strip()
    if not raw:
        return []
    candidates = [raw]
    lowered = raw.lower()
    if lowered not in candidates:
        candidates.append(lowered)
    return candidates


def find_entity_document(collection, field: str, value: Any, laundry_id: str):
    """Find a registry row by exact id, tolerating legacy spellings."""
    for candidate in entity_lookup_candidates(value):
        doc = collection.find_one({field: candidate, "associated_laundry_id": laundry_id})
        if isinstance(doc, dict):
            return doc
    return None


def validate_entity_association(
    *,
    tag: Any,
    hotel_id: Any,
    shop_id: Any,
    laundry_id: str,
) -> Dict[str, Any]:
    """Return the single entity reference a quotation may carry.

    Enforces, in order:
    - an id supplied for the side that does not match ``tag`` is rejected, so a
      hotel quotation can never be filed against a shop;
    - the id must exist in the ``hotels``/``shops`` registry **in this laundry**
      — an id owned by another tenant reports 404, which keeps ids from being
      probed across tenants;
    - the entity must be ACTIVE: suspended customers do not accrue new work.

    A hotel quotation is never a walk-in: it must name a hotel from the
    registry. Only shop quotations may return ``{}`` for the legacy walk-in
    case, where ``client_name`` remains the sole identifier.
    """
    side = TAG_ENTITIES.get(str(tag or "shop").strip().lower(), "SHOP")
    wanted_raw = hotel_id if side == "HOTEL" else shop_id
    foreign_raw = shop_id if side == "HOTEL" else hotel_id

    if str(foreign_raw or "").strip():
        raise HTTPException(
            status_code=400,
            detail=f"A {side.lower()}-tagged quotation cannot reference a "
            f"{'shop' if side == 'HOTEL' else 'hotel'} entity",
        )

    wanted_raw = str(wanted_raw or "").strip()
    if not wanted_raw:
        if side == "HOTEL":
            raise HTTPException(
                status_code=422,
                detail="A hotel quotation must be coupled to a hotel from the hotels list",
            )
        return {}

    from .database.main_db import hotels_collection, shops_collection

    collection = hotels_collection if side == "HOTEL" else shops_collection
    field = "hotel_id" if side == "HOTEL" else "shop_id"
    doc = find_entity_document(collection, field, wanted_raw, laundry_id)
    if not doc:
        # Keep the strict 400 for genuinely malformed ids. A legacy id that
        # really exists in the registry is accepted by the exact lookup above.
        normalize_entity_id(wanted_raw)
        raise HTTPException(status_code=404, detail="No such entity in this laundry")
    if str(doc.get("status") or "").strip().upper() != ACTIVE:
        raise HTTPException(status_code=403, detail="That entity is not active")

    return {field: str(doc.get(field) or wanted_raw)}
