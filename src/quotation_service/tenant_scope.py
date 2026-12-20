"""Fail-closed tenant enforcement at the collection boundary.

Why a proxy instead of editing every query
------------------------------------------
This service reaches MongoDB exclusively through the ``*_collection()`` helpers
in ``database/main_db.py``. Wrapping those helpers means a tenant predicate is
applied to every read and write in one place, instead of relying on ~100 call
sites each remembering to add ``laundry_id``. A missed call site is a silent
data leak, so the default has to be safe rather than opt-in.

Contract (matches ``bill_service`` / ``worker-service``):

* The tenant comes only from signed JWT claims, via
  :func:`tenancy.resolve_laundry_id` — never from a body, query string or
  header.
* No resolvable tenant => the operation raises. There is no unscoped fallback.
* Inserts always carry the tenant; writing a document that names a different
  tenant is a programming error and raises rather than silently crossing over.
* Aggregations get a leading ``$match`` so pipelines cannot widen the scope.

``laundry_match`` keeps the transitional rule for documents that predate
multi-tenancy (they can only belong to LoveLaundry), so this can be deployed
before the backfill runs without hiding production data.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Optional

from fastapi import HTTPException

from .tenancy import laundry_match, resolve_laundry_id, scoped_query

_claims: ContextVar[Optional[dict]] = ContextVar("claims", default=None)
_tenant: ContextVar[str] = ContextVar("tenant", default="")
# Set only by audited platform-admin operations that name a target tenant.
# A platform administrator has no laundry login by design, so the ordinary
# claim-based resolver cannot scope their cross-tenant work.
_platform_tenant: ContextVar[str] = ContextVar("platform_tenant", default="")


def set_request_claims(claims: Optional[dict]):
    """Bind the verified token claims to the current request."""
    _tenant.set("")
    _platform_tenant.set("")
    return _claims.set(claims)


def reset_request_claims(token) -> None:
    _claims.reset(token)
    _tenant.set("")
    _platform_tenant.set("")


def use_platform_tenant(laundry_id: str):
    """Temporarily scope this request to an explicitly named tenant.

    Callers must have already verified a platform-admin identity and validated
    the tenant name. The token is reset in a ``finally`` block so one request
    can never leak the override into another.
    """
    return _platform_tenant.set(str(laundry_id or "").strip().lower())


def reset_platform_tenant(token) -> None:
    _platform_tenant.reset(token)


def use_client_tenant(laundry_id: str):
    """Temporarily scope this request to a verified client's laundry.

    Only for routes guarded by a client-session dependency: the value came from
    the signed ``client_scope`` claim, never from the body or query string. The
    token is reset in a ``finally`` block.
    """
    return _tenant.set(str(laundry_id or "").strip().lower())


def reset_client_tenant(token) -> None:
    _tenant.reset(token)


def current_laundry_id() -> str:
    """Resolve (and memoise) the tenant for this request, or raise.

    Raises 400 when the session has not selected a laundry and 403 when the
    membership is not active — both fail closed before any query runs. A
    platform-admin override takes precedence only inside the audited call that
    set it.
    """
    tenant = _platform_tenant.get() or _tenant.get()
    if tenant:
        return tenant
    tenant = resolve_laundry_id(_claims.get())
    _tenant.set(tenant)
    return tenant


class TenantScopedCollection:
    """Synchronous PyMongo collection wrapper that injects tenant predicates.

    Only the operations this service actually uses are intercepted; anything
    else falls through to the raw collection so unrelated behaviour (index
    creation, etc.) keeps working.
    """

    __slots__ = ("_collection", "_name")

    def __init__(self, collection, name: str):
        self._collection = collection
        self._name = name

    @property
    def raw(self):
        """Unscoped handle for the capability-based public endpoints.

        Guest storefront / tracking / tag lookup run without a session, so no
        tenant can be derived; the unguessable id or tag code is the credential
        (exactly as these endpoints worked before multi-tenancy). There is NO
        tenant predicate here — authenticated business reads must keep using
        the scoped collection methods above.

        It is also the only way for **system-level** code (the background sync
        worker, the version bump) to reach MAIN: those paths have no request
        claims, so resolving a tenant there would fail closed.
        """
        return self._collection

    # ── helpers ────────────────────────────────────────────────────────────
    def _scope(self, filt: Optional[dict]) -> dict:
        return scoped_query(filt or {}, current_laundry_id())

    def _stamp(self, document: Any) -> Any:
        tenant = current_laundry_id()
        if not isinstance(document, dict):
            return document
        declared = document.get("laundry_id")
        if declared is not None and str(declared).strip().lower() != tenant:
            raise HTTPException(
                status_code=400,
                detail=f"Refusing to write a {self._name} record for another laundry",
            )
        stamped = dict(document)
        stamped["laundry_id"] = tenant
        return stamped

    # ── reads ──────────────────────────────────────────────────────────────
    def find(self, filter_=None, *args, **kwargs):
        return self._collection.find(self._scope(filter_), *args, **kwargs)

    def find_one(self, filter_=None, *args, **kwargs):
        return self._collection.find_one(self._scope(filter_), *args, **kwargs)

    def count_documents(self, filter_=None, *args, **kwargs):
        return self._collection.count_documents(self._scope(filter_), *args, **kwargs)

    def aggregate(self, pipeline, *args, **kwargs):
        tenant = current_laundry_id()
        stages = list(pipeline or [])
        # A leading $match cannot be widened by later stages, so scope is fixed
        # before the caller's pipeline runs.
        scoped = [{"$match": laundry_match(tenant)}, *stages]
        return self._collection.aggregate(scoped, *args, **kwargs)

    # ── writes ─────────────────────────────────────────────────────────────
    def insert_one(self, document, *args, **kwargs):
        return self._collection.insert_one(self._stamp(document), *args, **kwargs)

    def insert_many(self, documents, *args, **kwargs):
        return self._collection.insert_many(
            [self._stamp(d) for d in documents], *args, **kwargs
        )

    def update_one(self, filter_, update, *args, **kwargs):
        return self._collection.update_one(self._scope(filter_), update, *args, **kwargs)

    def update_many(self, filter_, update, *args, **kwargs):
        return self._collection.update_many(self._scope(filter_), update, *args, **kwargs)

    def replace_one(self, filter_, replacement, *args, **kwargs):
        return self._collection.replace_one(
            self._scope(filter_), self._stamp(replacement), *args, **kwargs
        )

    def delete_one(self, filter_, *args, **kwargs):
        return self._collection.delete_one(self._scope(filter_), *args, **kwargs)

    def delete_many(self, filter_, *args, **kwargs):
        return self._collection.delete_many(self._scope(filter_), *args, **kwargs)

    def find_one_and_update(self, filter_, update, *args, **kwargs):
        return self._collection.find_one_and_update(
            self._scope(filter_), update, *args, **kwargs
        )

    def find_one_and_delete(self, filter_, *args, **kwargs):
        return self._collection.find_one_and_delete(self._scope(filter_), *args, **kwargs)

    def distinct(self, key, filter_=None, *args, **kwargs):
        return self._collection.distinct(key, self._scope(filter_), *args, **kwargs)

    def __getattr__(self, item):
        return getattr(self._collection, item)


def decode_token(token: str) -> Optional[dict]:
    """Verify a bearer token, returning claims or None. Never raises."""
    import os

    import jwt

    secret = os.getenv("JWT_SECRET")
    if not secret:
        return None
    try:
        return jwt.decode(token, secret, algorithms=["HS256"])
    except Exception:
        return None


class TenantClaimsMiddleware:
    """Bind verified JWT claims to the request so the collection guard can scope.

    Deliberately does not reject unauthenticated requests here: the auth
    dependency already does that per route, and raising from middleware would
    bypass the app's exception handlers. Data access is what fails closed.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"authorization", b"").decode("latin-1")
        claims = None
        if raw.lower().startswith("bearer "):
            claims = decode_token(raw.split(" ", 1)[1].strip())

        token = set_request_claims(claims)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_request_claims(token)


# Secrets the Docker entrypoint refuses to start with. They are still checked
# here so the health endpoint reports a placeholder that was injected by other
# means (a plain `docker run -e JWT_SECRET=CHANGE-ME-...`).
PLACEHOLDER_SECRETS = {
    "change-me-in-production-love-laundry-2026",
    "change-me-in-production",
}


def insecure_flags() -> dict:
    """Report whether a fallback / placeholder secret is in play.

    A missing secret cannot happen in a running process (auth_helper and
    crypto_helper refuse to start without one), but a placeholder that was
    injected by other means can — and it must not look healthy.
    """
    import os as _os

    def _is_insecure(name: str) -> bool:
        value = (_os.getenv(name) or "").strip()
        return (not value) or value.lower() in PLACEHOLDER_SECRETS

    return {
        "jwt_secret_uses_fallback": _is_insecure("JWT_SECRET"),
        "master_key_uses_fallback": _is_insecure("MASTER_KEY"),
    }
