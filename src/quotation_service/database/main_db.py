"""
MAIN database — production source of truth.

All normal application reads and writes MUST go through these
collections. Never read or write the Secondary/Local databases
from business logic.
"""
from pymongo.collection import Collection

from .connection_manager import ROLE_MAIN, get_database, get_entity_database

_db = get_database(ROLE_MAIN)
_entity_db = get_entity_database()

# Raw (unscoped) handle on the quotations collection. Business code must use
# the tenant-scoped `quotations_collection` below; system-level code (the
# background sync worker, the version bump, the MAIN->LOCAL replica diff) has
# no request claims, so resolving a tenant there would fail closed.
raw_quotations_collection: Collection = _db.get_collection("quotations")

# Sync infrastructure collections live alongside business data in MAIN.
sync_status_collection: Collection = _db.get_collection("sync_status")
sync_queue_collection: Collection = _db.get_collection("sync_queue")
sync_logs_collection: Collection = _db.get_collection("sync_logs")
# Shared rate-limit counters (infra, not tenant data).
rate_limit_counters_collection: Collection = _db.get_collection("rate_limit_counters")

# Public chatbot conversations (guest <-> bot/admin).
chat_collection: Collection = _db.get_collection("chat_conversations")
chat_messages_collection: Collection = _db.get_collection("chat_messages")

# Hotel / shop entity registries are owned by user-service and live in its
# MAIN database (users_db), not beside quotations. Read-only here: a quotation
# may only name an entity that exists in its own laundry, which is checked
# before the record is written. This service never creates or mutates an entity.
hotels_collection: Collection = _entity_db.get_collection("hotels")
shops_collection: Collection = _entity_db.get_collection("shops")

# Side-car contract links. Quotations themselves are historical price
# agreements and are never rewritten by a platform-admin link action.
raw_quotation_hotel_links_collection: Collection = _db.get_collection(
    "quotation_hotel_links"
)
raw_quotation_shop_links_collection: Collection = _db.get_collection(
    "quotation_shop_links"
)


def ensure_indexes():
    """Create all required indexes on the MAIN database."""
    # Quotations indexes
    raw_quotations_collection.create_index("client_name_search")
    rate_limit_counters_collection.create_index("expire_at", expireAfterSeconds=0)
    raw_quotations_collection.create_index("created_at")
    raw_quotations_collection.create_index("tag")
    raw_quotations_collection.create_index("hotel_id")
    raw_quotations_collection.create_index("shop_id")

    # One active hotel per quotation; links are read by hotel for gate passes
    # and bills, and by laundry for the platform hierarchy tree.
    raw_quotation_hotel_links_collection.create_index(
        [("quotation_id", 1), ("laundry_id", 1), ("hotel_id", 1)], unique=True
    )
    raw_quotation_hotel_links_collection.create_index(
        [("hotel_id", 1), ("laundry_id", 1), ("status", 1)]
    )

    # The same contract-link contract for shops.
    raw_quotation_shop_links_collection.create_index(
        [("quotation_id", 1), ("laundry_id", 1), ("shop_id", 1)], unique=True
    )
    raw_quotation_shop_links_collection.create_index(
        [("shop_id", 1), ("laundry_id", 1), ("status", 1)]
    )

    # Sync infrastructure indexes
    sync_status_collection.create_index([("entity", 1), ("record_id", 1)], unique=True)
    sync_queue_collection.create_index([("status", 1), ("next_attempt_at", 1)])
    sync_queue_collection.create_index([("entity", 1), ("record_id", 1)], unique=True)
    sync_logs_collection.create_index([("operation", 1), ("started_at", -1)])

    # Chat conversations indexes
    chat_collection.create_index([("updated_at", -1)])
    chat_collection.create_index("guest_id")
    chat_messages_collection.create_index([("conversation_id", 1), ("timestamp", 1)])

# ── Tenant enforcement ────────────────────────────────────────────────────
# Every quotation read/write must carry the caller's laundry. Wrapping the
# collection here (rather than in the repository) means no future call site can
# forget: the guard is the only way to reach the data.
from ..tenant_scope import TenantScopedCollection as _TenantScopedCollection  # noqa: E402

quotations_collection = _TenantScopedCollection(raw_quotations_collection, "quotations")
