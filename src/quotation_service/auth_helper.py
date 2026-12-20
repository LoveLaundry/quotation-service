"""JWT auth helpers for Quotation Service.

The shared token core (secret loading, ``create_access_token``,
``verify_token``, bearer scheme) lives in ``ll_common.auth``; this module
keeps the quotation-service-specific dependencies.
"""
from fastapi import HTTPException, Request, Security, status

from .ll_common import auth as _impl

JWT_SECRET = _impl.JWT_SECRET
JWT_ALGORITHM = _impl.JWT_ALGORITHM
security = _impl.security
verify_token = _impl.verify_token


def __getattr__(name: str):
    return getattr(_impl, name)


def create_access_token(data: dict, expires_in_hours: int = 24) -> str:
    """Create a signed JWT token containing user info."""
    return _impl.create_access_token(data, expires_in_hours)


def get_current_user(credentials=Security(security)) -> dict:
    """FastAPI dependency to validate JWT authorization header."""
    token = credentials.credentials
    payload = verify_token(token)
    # Client portal tokens are scoped to client endpoints only. They must never
    # be accepted on staff/resource endpoints.
    if payload.get("token_kind") == "client" or isinstance(payload.get("client_scope"), dict):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client session tokens are not valid for staff endpoints",
        )
    return payload


def get_current_client(request: Request) -> dict:
    """Resolve a live hotel/shop client session for client-facing routes.

    Accepts the same httpOnly session cookie (or bearer token) as the other
    services, but never grants staff access: the token must be a client token
    with a ``client_scope`` and no laundry membership claims.
    """
    token = _impl.token_from_source(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    payload = verify_token(token)
    scope = payload.get("client_scope")
    if (
        payload.get("token_kind") != "client"
        or not isinstance(scope, dict)
        or "laundry_id" in payload
        or "laundries" in payload
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint requires a client account",
        )
    if not str(scope.get("laundry_id") or "").strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client session is not associated with a laundry",
        )
    return payload


def require_role(allowed_roles: list):
    """FastAPI dependency factory class to validate appropriate roles."""

    def dependency(current_user: dict = Security(get_current_user)):
        role = str(current_user.get("role") or "").upper()
        allowed_upper = [r.upper() for r in allowed_roles]
        # PLATFORM_ADMIN is a strict superset of ADMIN so audited support
        # sessions can operate; narrower roles are unchanged.
        if role == "PLATFORM_ADMIN" and "ADMIN" in allowed_upper:
            return current_user
        if role not in allowed_upper:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role}' is not authorized to access this resource",
            )
        return current_user

    return dependency
