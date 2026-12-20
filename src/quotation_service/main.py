from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from typing import Union
from contextlib import asynccontextmanager
from sqlalchemy import text

from .app_time import utc_iso_z
from .config import DB_TYPE, DatabaseType
from .repository import QuotationRepository
from .repository_factory import get_repository, close_connections
from .schemas import (
    QuotationCreate,
    QuotationUpdate,
    LinkHotelPayload,
    LinkLaundryPayload,
    LinkShopPayload,
    QuotationResponse,
    QuotationAdvanceStatus,
    TagCreate,
    TagOut,
    TagsResponse,
    ORDER_STATUSES,
    ORDER_STATUS_TRANSITIONS,
)
from .auth_helper import get_current_client, get_current_user, require_role
from .security import apply_security
from .tenant_scope import (
    TenantClaimsMiddleware,
    insecure_flags,
    reset_client_tenant,
    reset_platform_tenant,
    use_client_tenant,
    use_platform_tenant,
)
from .tenancy import (
    LOVE_LAUNDRY_ID,
    assert_same_laundry,
    is_platform_context,
    normalize_entity_id,
    resolve_laundry_id,
    validate_entity_association,
)
from .entity_display import hydrate_quotation, hydrate_quotations, registry_display
from . import quotation_hotel_links as hotel_links
from . import quotation_shop_links as shop_links
from .database.main_db import ensure_indexes
from .database.connection_manager import close_all
from .routers.admin_database import router as admin_database_router
from .routers.chat import router as chat_router
from .routers.cron import router as cron_router
from .services import synchronization_service


import asyncio
import logging
import os
import sentry_sdk

# Configure logging first
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# CORS allowlist is resolved inside security.apply_security():
# ALLOWED_ORIGINS/CORS_ORIGINS env override > prod defaults (localhost only
# outside production). Never falls back to "*".

ON_VERCEL = os.getenv("VERCEL") == "1"

# Public storefront used to build scannable tag/tracking URLs.
PUBLIC_BASE = (os.getenv("PUBLIC_BASE", "https://public.lovelaundry.lk")).rstrip("/")


def _norm_qid(quotation_id: Union[int, str]) -> Union[int, str]:
    """Coerce a path id to the type expected by the active repository.

    A non-numeric id in a SQL backend must surface as a clean 404, not an
    uncaught ``ValueError`` that collapses into a 500.
    """
    if DB_TYPE == DatabaseType.MONGODB:
        return str(quotation_id)
    try:
        return int(quotation_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=404, detail="Quotation not found")


def _tracking_url(code: str) -> str:
    return f"{PUBLIC_BASE}/track?tag={code}"

SENTRY_DSN = os.getenv("SENTRY_DSN")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        traces_sample_rate=0.1,
    )

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: create schema/indexes (+ SQL migration); shutdown: stop the
    sync worker and close connections."""
    try:
        if DB_TYPE in (DatabaseType.POSTGRESQL, DatabaseType.SQLITE):
            from .database import Base, engine

            if engine:
                await asyncio.to_thread(Base.metadata.create_all, bind=engine)
            await asyncio.to_thread(_migrate_quotation_schema)
        else:
            await asyncio.to_thread(ensure_indexes)
    except Exception:
        logger.exception("Failed to initialize database schema on startup")

    # The sync worker (MAIN -> SECONDARY replication) must run for every
    # database backend; background threads are unreliable in Vercel
    # serverless, so skip there.
    if not ON_VERCEL:
        try:
            synchronization_service.start_worker()
        except Exception:
            logger.exception("Failed to start sync worker")
    yield
    try:
        await asyncio.to_thread(synchronization_service.stop_worker)
    except Exception:
        logger.warning("non-fatal error suppressed", exc_info=True)
    try:
        await asyncio.to_thread(close_connections)
    except Exception:
        logger.warning("non-fatal error suppressed", exc_info=True)
    try:
        await asyncio.to_thread(close_all)
    except Exception:
        logger.warning("non-fatal error suppressed", exc_info=True)


app = FastAPI(lifespan=lifespan, title="Quotation Service", version="1.0.0")

apply_security(app, rate_limit=300)
app.add_middleware(TenantClaimsMiddleware)



@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled exception", exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


app.include_router(admin_database_router)
app.include_router(chat_router)
app.include_router(cron_router)


def _sqlite_column_exists(conn, table: str, column: str) -> bool:
    rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
    return any(r[1] == column for r in rows)


def _migrate_quotation_schema():
    """Add new columns to existing quotation tables (create_all won't alter).

    SQLAlchemy's create_all creates missing *tables* only, so a new column on
    an existing table needs an explicit ALTER. SQLite has no ``ADD COLUMN IF
    NOT EXISTS``, hence the PRAGMA probe. ``laundry_id`` is nullable so rows
    written before multi-tenancy read as LoveLaundry's (the sole historical
    tenant).
    """
    if DB_TYPE not in (DatabaseType.POSTGRESQL, DatabaseType.SQLITE):
        return
    try:
        from .database import engine

        if engine is None:
            return
        with engine.begin() as conn:
            if DB_TYPE == DatabaseType.POSTGRESQL:
                conn.execute(
                    text(
                        "ALTER TABLE quotations ADD COLUMN IF NOT EXISTS "
                        "status_history JSON NOT NULL DEFAULT '[]'::json"
                    )
                )
                conn.execute(
                    text("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS laundry_id VARCHAR")
                )
                conn.execute(
                    text("ALTER TABLE garment_tags ADD COLUMN IF NOT EXISTS laundry_id VARCHAR")
                )
            else:
                if not _sqlite_column_exists(conn, "quotations", "status_history"):
                    conn.execute(
                        text(
                            "ALTER TABLE quotations ADD COLUMN "
                            "status_history JSON NOT NULL DEFAULT '[]'"
                        )
                    )
                if not _sqlite_column_exists(conn, "quotations", "laundry_id"):
                    conn.execute(text("ALTER TABLE quotations ADD COLUMN laundry_id VARCHAR"))
                if not _sqlite_column_exists(conn, "garment_tags", "laundry_id"):
                    conn.execute(text("ALTER TABLE garment_tags ADD COLUMN laundry_id VARCHAR"))
        logger.info("Quotation schema migration check completed")
    except Exception:
        logger.exception("Quotation schema migration failed")


@app.get("/")
def root():
    return {
        "message": "Quotation Service API",
        "version": "1.0.0",
        "database": DB_TYPE.value,
    }


def _database_reachable() -> bool:
    """Best-effort connectivity check for the configured DB_TYPE."""
    try:
        if DB_TYPE == DatabaseType.MONGODB:
            from .database.connection_manager import ROLE_MAIN, ping

            return ping(ROLE_MAIN)
        from .database import engine

        if engine is None:
            return False
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        return True
    except Exception:
        logger.exception("Database health check failed")
        return False


@app.get("/live")
async def live():
    """Cheap liveness probe — no I/O."""
    return {"status": "ok"}


@app.get("/health")
async def health():
    db_ok = await asyncio.to_thread(_database_reachable)
    rate_limiting = any(
        getattr(m.cls, "__name__", "") == "RateLimitMiddleware"
        for m in app.user_middleware
    )
    payload = {
        "status": "ok" if db_ok else "degraded",
        "database": DB_TYPE.value,
        "security": {
            "headers": True,
            "rate_limiting": rate_limiting,
            "insecure_defaults": insecure_flags(),
        },
    }
    return JSONResponse(status_code=200 if db_ok else 503, content=payload)


def _with_link_state(quotations, laundry_id: str | None) -> list[dict]:
    """Hydrate quotations and overlay the authoritative side-car link state."""
    hydrated = hydrate_quotations(quotations, laundry_id or LOVE_LAUNDRY_ID)
    hotel_states = hotel_links.link_states_by_laundry(laundry_id or "")
    shop_states = shop_links.link_states_by_laundry(laundry_id or "")
    for quotation in hydrated:
        qid = str(quotation.get("id") or "")
        # Platform-wide reads have no single tenant: resolve each quotation's
        # registry display against its own laundry.
        quote_lid = str(quotation.get("laundry_id") or laundry_id or LOVE_LAUNDRY_ID)
        if qid in hotel_states:
            hid = hotel_states[qid]
            quotation["hotel_id"] = hid
            if hid:
                _, code = registry_display(
                    tag="hotel", hotel_id=hid, shop_id=None, laundry_id=quote_lid
                )
                if code:
                    quotation["hotel_code"] = code
            else:
                quotation.pop("hotel_code", None)
        if qid in shop_states:
            sid = shop_states[qid]
            quotation["shop_id"] = sid
            if sid:
                _, code = registry_display(
                    tag="shop", hotel_id=None, shop_id=sid, laundry_id=quote_lid
                )
                if code:
                    quotation["shop_code"] = code
            else:
                quotation.pop("shop_code", None)
    return hydrated


@app.get(
    "/quotations",
    response_model=list[QuotationResponse],
    dependencies=[Depends(require_role(["ADMIN", "MANAGER", "STAFF"]))],
)
def get_all_quotations(
    tag: str | None = None,
    hotel_id: str | None = None,
    shop_id: str | None = None,
    laundry_id: str | None = None,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    """Get quotations, optionally scoped by tag, hotel/shop link, or laundry."""
    is_plat_admin = bool(current_user.get("platform_admin")) or (
        str(current_user.get("role") or "").upper() == "PLATFORM_ADMIN"
    )
    if is_plat_admin:
        lid = (laundry_id or current_user.get("laundry_id") or "").strip().lower() or None
        if not lid:
            raise HTTPException(
                status_code=400,
                detail="laundry_id is required for a platform-admin read",
            )
    else:
        # Tenant users and audited support-entry sessions stay scoped to the
        # laundry in their token; an explicit laundry_id is never honoured.
        lid = resolve_laundry_id(current_user)

    scope_token = use_platform_tenant(lid) if is_plat_admin and lid else None
    try:
        if hotel_id:
            # Legacy hotel quotations plus quotations linked through the side-car
            # table. A platform admin may link any historical quotation, regardless
            # of its original tag.
            quotations = list(repo.get_by_hotel(hotel_id, laundry_id=lid))
            seen = {str(q.get("id")) for q in quotations}
            for qid in hotel_links.quotation_ids_by_hotel(hotel_id, lid or ""):
                if qid in seen:
                    continue
                linked = repo.get_by_id(qid, laundry_id=lid)
                if linked:
                    quotations.append(linked)
                    seen.add(qid)
        elif shop_id:
            # Stored shop associations plus platform-admin side-car links. Matching
            # is case-insensitive so legacy ids keep resolving.
            wanted = shop_id.strip().lower()
            quotations = [
                q
                for q in repo.get_all(laundry_id=lid)
                if str(q.get("shop_id") or "").strip().lower() == wanted
            ]
            seen = {str(q.get("id")) for q in quotations}
            for qid in shop_links.quotation_ids_by_shop(shop_id, lid or ""):
                if qid in seen:
                    continue
                linked = repo.get_by_id(qid, laundry_id=lid)
                if linked:
                    quotations.append(linked)
                    seen.add(qid)
        elif tag:
            quotations = repo.get_by_tag(tag, laundry_id=lid)
        else:
            quotations = repo.get_all(laundry_id=lid)
        return _with_link_state(quotations, lid)
    finally:
        if scope_token is not None:
            reset_platform_tenant(scope_token)


@app.get(
    "/quotations/guest/shop",
    response_model=list[QuotationResponse],
)
def get_shop_quotations_guest(repo: QuotationRepository = Depends(get_repository)):
    """Public endpoint for guest users to view shop quotations only"""
    return repo.get_public_shop_quotations()


def _resolve_read_laundry(
    current_user: dict, laundry_id: str | None
) -> tuple[str, object | None]:
    """Tenant to read and the platform scope token to reset afterwards.

    A platform administrator has no tenant login: the tenant is then an
    explicit, audited part of the request. Everyone else stays scoped to the
    laundry in their token; an explicit laundry_id is never honoured.
    """
    is_plat_admin = bool(current_user.get("platform_admin")) or (
        str(current_user.get("role") or "").upper() == "PLATFORM_ADMIN"
    )
    if not is_plat_admin:
        return resolve_laundry_id(current_user), None
    lid = (laundry_id or current_user.get("laundry_id") or "").strip().lower() or None
    if not lid:
        raise HTTPException(
            status_code=400,
            detail="laundry_id is required for a platform-admin read",
        )
    return lid, use_platform_tenant(lid)


@app.get("/quotations/shop/catalog")
def get_shop_quotation_catalog(
    session: dict = Depends(get_current_client),
    repo: QuotationRepository = Depends(get_repository),
):
    """The signed-in shop's own quotation catalog.

    The shop is resolved from the signed ``client_scope`` claim. Stored shop
    ids and platform-admin side-car links are both honoured; only this
    laundry's rows are readable, through an explicit client tenant scope that
    is reset after the request.
    """
    scope = session.get("client_scope") or {}
    if str(scope.get("client_type") or "").upper() != "SHOP":
        raise HTTPException(status_code=403, detail="This endpoint is for shop accounts")
    lid = str(scope.get("laundry_id") or "").strip().lower()
    sid = str(scope.get("shop_id") or "").strip()
    client_name = str(scope.get("client_name") or "").strip()

    scope_token = use_client_tenant(lid)
    try:
        wanted = sid.lower()
        selected = []
        for quotation in repo.get_all(laundry_id=lid):
            if str(quotation.get("tag") or "").strip().lower() == "hotel":
                continue
            stored = str(quotation.get("shop_id") or "").strip().lower()
            if wanted and stored == wanted:
                selected.append(quotation)
            elif (
                not wanted
                and client_name
                and not stored
                and str(quotation.get("client_name") or "").strip().lower()
                == client_name.lower()
            ):
                selected.append(quotation)

        seen = {str(quotation.get("id")) for quotation in selected}
        if wanted:
            for qid in shop_links.quotation_ids_by_shop(sid, lid):
                if qid in seen:
                    continue
                linked = repo.get_by_id(qid, laundry_id=lid)
                if linked and str(linked.get("tag") or "").strip().lower() != "hotel":
                    selected.append(linked)
                    seen.add(qid)

        hydrated = _with_link_state(selected, lid)
        return {
            "items": [
                {
                    "id": quotation.get("id"),
                    "client_name": quotation.get("client_name"),
                    "quotation_title": quotation.get("quotation_title"),
                    "status": quotation.get("status"),
                    "shop_id": quotation.get("shop_id"),
                    "line_items": quotation.get("line_items") or [],
                }
                for quotation in hydrated
                if str(quotation.get("status") or "").strip().lower() != "cancelled"
            ]
        }
    finally:
        reset_client_tenant(scope_token)


@app.get(
    "/quotations/{quotation_id}",
    response_model=QuotationResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER", "STAFF"]))],
)
def get_quotation(
    quotation_id: Union[int, str],
    laundry_id: str | None = None,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    # MongoDB uses string IDs, PostgreSQL uses integers.
    lid, scope_token = _resolve_read_laundry(current_user, laundry_id)
    try:
        quotation = repo.get_by_id(_norm_qid(quotation_id), laundry_id=lid)

        # Guard the oracle: a foreign/missing quotation is a 404, never a leak.
        assert_same_laundry(quotation, lid, "Quotation")
        if not quotation:
            raise HTTPException(status_code=404, detail="Quotation not found")
        return hydrate_quotation(quotation, lid or LOVE_LAUNDRY_ID)
    finally:
        if scope_token is not None:
            reset_platform_tenant(scope_token)


@app.post(
    "/quotations",
    response_model=QuotationResponse,
    status_code=201,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER"]))],
)
def create_quotation(
    payload: QuotationCreate,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    line_items_data = [item.model_dump() for item in payload.line_items]

    lid = resolve_laundry_id(current_user)
    username = current_user.get("username") or current_user.get("sub")
    if payload.status not in ORDER_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Status must be one of {ORDER_STATUSES}",
        )

    entity = validate_entity_association(
        tag=payload.tag,
        hotel_id=payload.hotel_id,
        shop_id=payload.shop_id,
        laundry_id=lid,
    )

    # The hotel name/code is owned by the hotels registry. Never trust a
    # free-text client name for an entity-backed quotation.
    registry_name, _code = registry_display(
        tag=payload.tag,
        hotel_id=payload.hotel_id,
        shop_id=payload.shop_id,
        laundry_id=lid,
    )
    client_name = registry_name or payload.client_name.strip()
    if not client_name:
        raise HTTPException(status_code=422, detail="Client / hotel name is required")

    quotation_data = {
        "client_name": client_name,
        "quotation_title": payload.quotation_title,
        "line_items": line_items_data,
        "status": payload.status,
        "status_history": [
            {
                "status": payload.status,
                "changed_at": utc_iso_z(),
                "changed_by": username,
                "note": "Created",
            }
        ],
        "tag": payload.tag,
        **entity,
    }

    new_quotation = repo.create(quotation_data, laundry_id=lid)

    # Perform simple audit log trigger if needed
    # We will implement audit logs in the bill-service / dashboard API directly
    return hydrate_quotation(new_quotation, lid)


@app.put(
    "/quotations/{quotation_id}",
    response_model=QuotationResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER"]))],
)
def update_quotation(
    quotation_id: Union[int, str],
    payload: QuotationUpdate,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    # Convert quotation_id based on database type
    quotation_id = _norm_qid(quotation_id)

    lid = resolve_laundry_id(current_user)
    current = repo.get_by_id(quotation_id, laundry_id=lid)
    assert_same_laundry(current, lid, "Quotation")
    if not current:
        raise HTTPException(status_code=404, detail="Quotation not found")

    update_data = payload.model_dump(exclude_unset=True)

    # Re-validate the entity association whenever the tag or an entity id is
    # being changed. Hotel quotations must always end up coupled to a registry
    # hotel; only shop quotations may fall back to the walk-in name.
    if {"tag", "hotel_id", "shop_id"} & set(update_data):
        old_tag = str(current.get("tag") or "shop").strip().lower()
        new_tag = str(update_data.get("tag") or old_tag).strip().lower()
        tag_changed = new_tag != old_tag

        # An id supplied in THIS request, as opposed to one inherited from the
        # stored record. `key in update_data` distinguishes "not sent" from
        # "sent as null", which is how a caller clears an association.
        final_hotel = (
            update_data.get("hotel_id")
            if "hotel_id" in update_data
            else current.get("hotel_id")
        )
        final_shop = (
            update_data.get("shop_id")
            if "shop_id" in update_data
            else current.get("shop_id")
        )

        if new_tag == "hotel" and not final_hotel:
            raise HTTPException(
                status_code=422,
                detail="A hotel quotation must be coupled to a hotel from the hotels list",
            )

        if tag_changed and new_tag == "hotel":
            # The stored shop id cannot survive a move to the hotel side. A
            # hotel id supplied in this request is kept; anything inherited
            # from the old shop record must be cleared before validation.
            final_shop = None

        if tag_changed and new_tag == "shop" and not (
            "shop_id" in update_data and update_data.get("shop_id")
        ):
            # The stored hotel id cannot survive a move to the shop side.
            final_hotel = None
            final_shop = None

        entity = validate_entity_association(
            tag=new_tag,
            hotel_id=final_hotel,
            shop_id=final_shop,
            laundry_id=lid,
        )
        # Write both fields so the abandoned side is cleared rather than left
        # stale beside the new association.
        update_data["hotel_id"] = entity.get("hotel_id")
        update_data["shop_id"] = entity.get("shop_id")
        update_data["tag"] = new_tag

    # Keep the display name tied to the registry record, even if the caller
    # posted an old or hand-typed name.
    final_tag = update_data.get("tag") or current.get("tag")
    final_hotel_id = update_data.get("hotel_id", current.get("hotel_id"))
    final_shop_id = update_data.get("shop_id", current.get("shop_id"))
    registry_name, _code = registry_display(
        tag=final_tag,
        hotel_id=final_hotel_id,
        shop_id=final_shop_id,
        laundry_id=lid,
    )
    if registry_name:
        update_data["client_name"] = registry_name

    if "line_items" in update_data and update_data["line_items"]:
        update_data["line_items"] = [
            item.model_dump() if hasattr(item, "model_dump") else item
            for item in update_data["line_items"]
        ]

    # Record a status transition in history when the status actually changes.
    if "status" in update_data and update_data["status"] is not None:
        if update_data["status"] not in ORDER_STATUSES:
            raise HTTPException(
                status_code=422,
                detail=f"Status must be one of {ORDER_STATUSES}",
            )
        if update_data["status"] != current.get("status"):
            hist = list(current.get("status_history") or [])
            hist.append(
                {
                    "status": update_data["status"],
                    "changed_at": utc_iso_z(),
                    "changed_by": current_user.get("username") or current_user.get("sub"),
                    "note": "Status updated",
                }
            )
            update_data["status_history"] = hist

    updated_quotation = repo.update(quotation_id, update_data, laundry_id=lid)

    if not updated_quotation:
        raise HTTPException(status_code=404, detail="Quotation not found")

    return hydrate_quotation(updated_quotation, lid)


@app.post(
    "/quotations/{quotation_id}/status",
    response_model=QuotationResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER", "STAFF"]))],
)
def advance_quotation_status(
    quotation_id: Union[int, str],
    payload: QuotationAdvanceStatus,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    """Advance an order through its lifecycle, recording the transition."""
    if payload.status not in ORDER_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Status must be one of {ORDER_STATUSES}",
        )

    qid = _norm_qid(quotation_id)

    lid = resolve_laundry_id(current_user)
    current = repo.get_by_id(qid, laundry_id=lid)
    assert_same_laundry(current, lid, "Quotation")
    if not current:
        raise HTTPException(status_code=404, detail="Quotation not found")

    current_status = current.get("status")
    allowed = ORDER_STATUS_TRANSITIONS.get(current_status, [])
    if payload.status != current_status and payload.status not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Cannot move from '{current_status}' to '{payload.status}'. "
            f"Allowed next: {allowed or ['none (terminal)']}",
        )

    hist = list(current.get("status_history") or [])
    hist.append(
        {
            "status": payload.status,
            "changed_at": utc_iso_z(),
            "changed_by": current_user.get("username") or current_user.get("sub"),
            "note": payload.note,
        }
    )

    updated = repo.update(qid, {"status": payload.status, "status_history": hist}, laundry_id=lid)
    if not updated:
        raise HTTPException(status_code=404, detail="Quotation not found")
    return hydrate_quotation(updated, lid)


@app.get(
    "/quotations/{quotation_id}/tracking",
)
def track_quotation(
    quotation_id: Union[int, str],
    repo: QuotationRepository = Depends(get_repository),
):
    """Customer/operator-facing order timeline (status + history, no PII)."""
    qid = _norm_qid(quotation_id)

    current = repo.get_public_by_id(qid)
    if not current:
        raise HTTPException(status_code=404, detail="Quotation not found")

    return {
        "id": current.get("id"),
        "quotation_title": current.get("quotation_title"),
        "tag": current.get("tag"),
        "status": current.get("status"),
        "status_history": current.get("status_history") or [],
        "created_at": current.get("created_at"),
        "updated_at": current.get("updated_at"),
    }


@app.delete(
    "/quotations/{quotation_id}",
    dependencies=[Depends(require_role(["ADMIN", "MANAGER"]))],
)
def delete_quotation(
    quotation_id: Union[int, str],
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    # Convert quotation_id based on database type
    quotation_id = _norm_qid(quotation_id)

    lid = resolve_laundry_id(current_user)
    current = repo.get_by_id(quotation_id, laundry_id=lid)
    assert_same_laundry(current, lid, "Quotation")

    success = repo.delete(quotation_id, laundry_id=lid)

    if not success:
        raise HTTPException(status_code=404, detail="Quotation not found")

    return {"message": "Quotation deleted successfully"}


@app.patch(
    "/quotations/{quotation_id}/link-hotel",
    response_model=QuotationResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER"]))],
)
def link_quotation_to_hotel(
    quotation_id: Union[int, str],
    payload: LinkHotelPayload,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    """Attach or detach a hotel contract link without rewriting the quotation.

    The stored quotation is the historical price agreement: its client name,
    tag, shop association, line items and status history must survive the link
    unchanged. The association lives in a side-car collection; only the *read
    model* exposes the active ``hotel_id`` to the platform tree and operations
    screens.
    """
    qid = _norm_qid(quotation_id)
    is_plat = is_platform_context(current_user)
    is_plat_admin = bool(current_user.get("platform_admin")) or (
        str(current_user.get("role") or "").upper() == "PLATFORM_ADMIN"
    )
    lid = (
        (payload.laundry_id or current_user.get("laundry_id") or "").strip().lower() or None
        if is_plat
        else resolve_laundry_id(current_user)
    )
    # A platform administrator has no tenant login by design. The target tenant
    # is therefore an explicit, audited part of the request — never an implicit
    # unscoped lookup.
    if is_plat_admin and not lid:
        raise HTTPException(
            status_code=400,
            detail="laundry_id is required for a platform-admin link",
        )

    # Only the platform-admin path gets a scoped override. It is reset in the
    # finally block below, so the global collection guard stays fail-closed for
    # every other route and for the rest of this request.
    scope_token = use_platform_tenant(lid) if is_plat_admin else None
    try:
        current = repo.get_by_id(qid, laundry_id=lid)
        if not current:
            raise HTTPException(status_code=404, detail="Quotation not found")

        quote_lid = current.get("laundry_id") or lid or LOVE_LAUNDRY_ID
        hotel_id_raw = (payload.hotel_id or "").strip()

        if hotel_id_raw:
            # Validate against the registry in the quotation's own laundry. The
            # registry wins for the code, but the stored client name is preserved.
            entity = validate_entity_association(
                tag="hotel",
                hotel_id=hotel_id_raw,
                shop_id=None,
                laundry_id=quote_lid,
            )
            hotel_links.set_active_link(qid, quote_lid, entity["hotel_id"], current_user)
        else:
            hotel_links.clear_active_links(qid, quote_lid, current_user)

        result = hydrate_quotation(current, quote_lid)
        active_hid = hotel_links.active_hotel_id(qid, quote_lid)
        result["hotel_id"] = active_hid
        if active_hid:
            _, code = registry_display(
                tag="hotel", hotel_id=active_hid, shop_id=None, laundry_id=quote_lid
            )
            if code:
                result["hotel_code"] = code
        else:
            result.pop("hotel_code", None)
        return result
    finally:
        if scope_token is not None:
            reset_platform_tenant(scope_token)


@app.patch(
    "/quotations/{quotation_id}/link-shop",
    response_model=QuotationResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER"]))],
)
def link_quotation_to_shop(
    quotation_id: Union[int, str],
    payload: LinkShopPayload,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    """Attach or detach a shop contract link without rewriting the quotation.

    Mirrors ``link-hotel``: the stored quotation (client name, tag, hotel
    association, line items, status history) survives the link unchanged. The
    association lives in the ``quotation_shop_links`` side-car collection; only
    the read model exposes the active ``shop_id`` to the platform tree and
    operations screens.
    """
    qid = _norm_qid(quotation_id)
    is_plat = is_platform_context(current_user)
    is_plat_admin = bool(current_user.get("platform_admin")) or (
        str(current_user.get("role") or "").upper() == "PLATFORM_ADMIN"
    )
    lid = (
        (payload.laundry_id or current_user.get("laundry_id") or "").strip().lower() or None
        if is_plat
        else resolve_laundry_id(current_user)
    )
    if is_plat_admin and not lid:
        raise HTTPException(
            status_code=400,
            detail="laundry_id is required for a platform-admin link",
        )

    scope_token = use_platform_tenant(lid) if is_plat_admin else None
    try:
        current = repo.get_by_id(qid, laundry_id=lid)
        if not current:
            raise HTTPException(status_code=404, detail="Quotation not found")

        quote_lid = current.get("laundry_id") or lid or LOVE_LAUNDRY_ID
        shop_id_raw = (payload.shop_id or "").strip()

        if shop_id_raw:
            entity = validate_entity_association(
                tag="shop",
                hotel_id=None,
                shop_id=shop_id_raw,
                laundry_id=quote_lid,
            )
            shop_links.set_active_link(qid, quote_lid, entity["shop_id"], current_user)
        else:
            shop_links.clear_active_links(qid, quote_lid, current_user)

        result = hydrate_quotation(current, quote_lid)
        active_sid = shop_links.active_shop_id(qid, quote_lid)
        result["shop_id"] = active_sid
        if active_sid:
            _, code = registry_display(
                tag="shop", hotel_id=None, shop_id=active_sid, laundry_id=quote_lid
            )
            if code:
                result["shop_code"] = code
        else:
            result.pop("shop_code", None)
        return result
    finally:
        if scope_token is not None:
            reset_platform_tenant(scope_token)


@app.patch(
    "/quotations/{quotation_id}/link-laundry",
    response_model=QuotationResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER"]))],
)
def link_quotation_to_laundry(
    quotation_id: Union[int, str],
    payload: LinkLaundryPayload,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    """Assign a quotation directly to a laundry tenant (platform-admin path).

    A platform administrator has no tenant login by design, so the target
    laundry is an explicit, validated part of the request. Ordinary tenant
    users cannot move quotations across laundries — their session laundry is
    the only lawful owner.
    """
    qid = _norm_qid(quotation_id)
    new_lid = normalize_entity_id(payload.laundry_id)
    if not new_lid:
        raise HTTPException(status_code=400, detail="laundry_id is required")

    is_plat = is_platform_context(current_user)
    is_plat_admin = bool(current_user.get("platform_admin")) or (
        str(current_user.get("role") or "").upper() == "PLATFORM_ADMIN"
    )
    if not is_plat:
        session_lid = resolve_laundry_id(current_user)
        if new_lid != session_lid:
            raise HTTPException(
                status_code=403,
                detail="Only a platform administrator can assign a quotation to another laundry",
            )
        raise HTTPException(
            status_code=400,
            detail="Quotation is already assigned to your laundry",
        )
    if is_plat and not is_plat_admin:
        # Audited support entry: allowed only within its scoped laundry.
        scoped_lid = resolve_laundry_id(current_user)
        if new_lid != scoped_lid:
            raise HTTPException(status_code=403, detail="Support entry is scoped to one laundry")

    updated = repo.reassign_laundry(qid, new_lid)
    if not updated:
        raise HTTPException(status_code=404, detail="Quotation not found")
    return hydrate_quotation(updated, new_lid)


# ─── Garment tags (QR) ──────────────────────────────────────────────────────────
@app.post(
    "/quotations/{quotation_id}/tags",
    response_model=TagsResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER"]))],
)
def create_quotation_tags(
    quotation_id: Union[int, str],
    payload: TagCreate,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    """Mint QR garment tags for an order (one per line item or N loose tags)."""
    qid = _norm_qid(quotation_id)
    lid = resolve_laundry_id(current_user)
    tags = repo.create_tags(qid, payload.count, payload.per_item, payload.label, laundry_id=lid)
    if tags is None:
        raise HTTPException(status_code=404, detail="Quotation not found")
    return TagsResponse(
        quotation_id=qid,
        tags=[
            TagOut(
                id=t["id"],
                code=t["code"],
                quotation_id=t["quotation_id"],
                line_item_id=t.get("line_item_id"),
                label=t.get("label"),
                created_at=t.get("created_at"),
                tracking_url=_tracking_url(t["code"]),
            )
            for t in tags
        ],
    )


@app.get(
    "/quotations/{quotation_id}/tags",
    response_model=TagsResponse,
    dependencies=[Depends(require_role(["ADMIN", "MANAGER", "STAFF"]))],
)
def list_quotation_tags(
    quotation_id: Union[int, str],
    laundry_id: str | None = None,
    repo: QuotationRepository = Depends(get_repository),
    current_user: dict = Depends(get_current_user),
):
    qid = _norm_qid(quotation_id)
    lid, scope_token = _resolve_read_laundry(current_user, laundry_id)
    try:
        tags = repo.list_tags(qid, laundry_id=lid)
        return TagsResponse(
            quotation_id=qid,
            tags=[
                TagOut(
                    id=t["id"],
                    code=t["code"],
                    quotation_id=t["quotation_id"],
                    line_item_id=t.get("line_item_id"),
                    label=t.get("label"),
                    created_at=t.get("created_at"),
                    tracking_url=_tracking_url(t["code"]),
                )
                for t in tags
            ],
        )
    finally:
        if scope_token is not None:
            reset_platform_tenant(scope_token)


@app.get("/tags/{code}")
def lookup_tag(code: str, repo: QuotationRepository = Depends(get_repository)):
    """Public: resolve a scanned tag to its order status (no PII beyond first name)."""
    # Public possession-based lookup — no session, deliberately unscoped.
    tag = repo.get_tag(code, laundry_id=None)
    if not tag:
        raise HTTPException(status_code=404, detail="Tag not found")
    qid = tag["quotation_id"]
    q = repo.get_public_by_id(qid)
    if not q:
        raise HTTPException(status_code=404, detail="Order not found")
    client = q.get("client_name") or ""
    first_name = client.split()[0] if client else ""
    return {
        "code": tag["code"],
        "quotation_id": qid,
        "label": tag.get("label"),
        "client_first_name": first_name,
        "quotation_title": q.get("quotation_title"),
        "status": q.get("status"),
        "status_history": q.get("status_history") or [],
        "tracking_url": _tracking_url(code),
    }


@app.get("/tags/{code}/tracking")
def tag_tracking(code: str, repo: QuotationRepository = Depends(get_repository)):
    """Public: order timeline for a scanned tag (same shape as /tracking)."""
    # Public possession-based lookup — no session, deliberately unscoped.
    tag = repo.get_tag(code, laundry_id=None)
    if not tag:
        raise HTTPException(status_code=404, detail="Tag not found")
    qid = tag["quotation_id"]
    q = repo.get_public_by_id(qid)
    if not q:
        raise HTTPException(status_code=404, detail="Order not found")
    return {
        "id": q.get("id"),
        "quotation_title": q.get("quotation_title"),
        "tag": q.get("tag"),
        "status": q.get("status"),
        "status_history": q.get("status_history") or [],
        "created_at": q.get("created_at"),
        "updated_at": q.get("updated_at"),
        "garment_label": tag.get("label"),
    }
