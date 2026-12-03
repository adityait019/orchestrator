# auth/deps.py
import hmac
import logging
import os
from typing import Annotated

import httpx
from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

logger = logging.getLogger(__name__)

AUTH_ME_URL = os.getenv("AUTH_ME_URL", "http://localhost:8000/auth/me")
bearer = HTTPBearer(auto_error=False)


def _is_dev_auth_enabled() -> bool:
    return os.getenv("DEV_AUTH_ENABLED", "false").strip().lower() == "true"


# --------------------------------------------------
# ✅ DEV-ONLY bypass toggle
# --------------------------------------------------
DEV_AUTH_ENABLED = _is_dev_auth_enabled()

if DEV_AUTH_ENABLED:
    logger.warning(
        "⚠️ DEV_AUTH_ENABLED=true — auth/me and the BFF trust boundary "
        "are BYPASSED for any request carrying X-Dev-User-Id. "
        "This must NEVER be set in a deployed environment."
    )


# --------------------------------------------------
# ✅ Verify token via external auth service
# --------------------------------------------------
async def verify_token_via_auth_me(token: str) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.get(
                AUTH_ME_URL,
                headers={"Authorization": f"Bearer {token}"},
            )

        if res.status_code != 200:
            logger.warning(
                "Auth failed: status=%s body=%s",
                res.status_code,
                res.text,
            )
            return None

        try:
            data = res.json()
        except (ValueError, UnicodeDecodeError):
            logger.error("Auth service returned invalid JSON")
            return None

        return {
            "user_id": data.get("user_id") or data.get("id"),
            "tenant_id": data.get("tenant_id") or data.get("tenant"),
            "roles": data.get("roles", []),
            "raw": data,
        }

    except httpx.TimeoutException:
        logger.error("Auth service timeout")
        return None
    except httpx.RequestError as e:
        logger.error("Auth service request error: %s", str(e))
        return None


async def get_current_user_from_token(token: str) -> dict:
    """Return the canonical identity for a validated bearer token.

    Used by both HTTP and WebSocket authentication so clients cannot
    self-assert user_id or tenant_id when token auth is active.
    """
    if not token:
        raise HTTPException(status_code=401, detail="Missing access token")

    if os.getenv("AUTH_MODE", "external").strip().lower() == "mock":
        expected_token = os.getenv("MOCK_ACCESS_TOKEN", "dev-token")
        if not hmac.compare_digest(token, expected_token):
            raise HTTPException(status_code=401, detail="Invalid mock token")
        return {
            "user_id": os.getenv("MOCK_USER_ID", "aditya"),
            "tenant_id": os.getenv("MOCK_TENANT_ID", "tenant-1"),
            "roles": ["user"],
            "raw": {"source": "mock"},
        }

    user = await verify_token_via_auth_me(token)
    if not user or not user.get("user_id") or not user.get("tenant_id"):
        logger.error("Auth response missing required fields or invalid token")
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return user


# --------------------------------------------------
# ✅ Dependency for authenticated user
# --------------------------------------------------
async def get_current_user(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    x_middleware: str | None = Header(default=None),
    x_forwarded_user: str | None = Header(default=None),
    x_forwarded_tenant: str | None = Header(default=None),
    x_bff_secret: str | None = Header(default=None),
    x_dev_user_id: str | None = Header(default=None, alias="X-Dev-User-Id"),
    x_dev_tenant_id: str | None = Header(default=None, alias="X-Dev-Tenant-Id"),
    x_dev_roles: str | None = Header(default=None, alias="X-Dev-Roles"),
) -> dict:
    dev_enabled = _is_dev_auth_enabled()

    # ── DEV-ONLY: bypass everything when explicitly enabled ─────────────
    if dev_enabled and x_dev_user_id:
        return {
            "user_id": x_dev_user_id,
            "tenant_id": x_dev_tenant_id or "dev-tenant",
            "roles": [r.strip() for r in (x_dev_roles or "user").split(",") if r.strip()],
            "raw": {"source": "dev-header-bypass"},
        }

    # ── Trust the BFF middleware's forwarded identity (requires shared secret) ──
    bff_secret = os.getenv("BFF_SHARED_SECRET", "")
    if (
        bff_secret
        and hmac.compare_digest(x_bff_secret or "", bff_secret)
        and (x_middleware or "").lower() == "bff"
        and x_forwarded_user
        and x_forwarded_tenant
    ):
        return {
            "user_id": x_forwarded_user,
            "tenant_id": x_forwarded_tenant,
            "roles": [],
            "raw": {"source": "bff-forwarded"},
        }

    if not creds or not creds.credentials:
        raise HTTPException(status_code=401, detail="Missing Authorization header")

    return await get_current_user_from_token(creds.credentials)


# --------------------------------------------------
# ✅ Admin Token Verification
# --------------------------------------------------
async def verify_admin_token(
    x_admin_token: str = Header(...),
):
    master_token = os.getenv("SECRET_KEY", "super-secret")

    if not hmac.compare_digest(x_admin_token, master_token):
        raise HTTPException(status_code=403, detail="Unauthorized")
