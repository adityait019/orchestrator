import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from auth.auth_schemas import LoginRequest, LoginResponse
from session.session_manager import SessionManager

router = APIRouter(prefix="/auth", tags=["Auth"])

USER_DB_FILE = Path(__file__).resolve().parent.parent / "auth" / "user_data.json"


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt_bytes = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt_bytes, n=16384, r=8, p=1)
    return f"scrypt${salt_bytes.hex()}${digest.hex()}"


async def _read_tenants() -> list[dict]:
    def _load() -> list[dict]:
        return json.loads(USER_DB_FILE.read_text(encoding="utf-8"))

    return await asyncio.to_thread(_load)


async def _write_tenants(tenants: list[dict]) -> None:
    def _save() -> None:
        USER_DB_FILE.write_text(json.dumps(tenants, indent=4), encoding="utf-8")

    await asyncio.to_thread(_save)


def _verify_password(password: str, stored: str) -> bool:
    if stored.startswith("scrypt$"):
        _, salt_hex, _digest_hex = stored.split("$", 2)
        expected = _hash_password(password, bytes.fromhex(salt_hex))
        return hmac.compare_digest(expected, stored)
    return hmac.compare_digest(password, stored)


@router.post("/signup")
async def signup(request: Request, login_req: LoginRequest):
    session_manager: SessionManager = request.app.state.session_manager

    await session_manager.ensure_session(
        user_id=login_req.user_id,
        session_id=login_req.session_id,
    )

    if not (login_req.user_id and login_req.password):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Load tenants
    try:
        tenants = await _read_tenants()
    except FileNotFoundError:
        tenants = []

    # Find tenant by tenant_id
    tenant = next((t for t in tenants if t["tenant_id"] == login_req.tenant_id), None)

    if tenant is None:
        tenant = {"tenant_id": login_req.tenant_id, "users": []}
        tenants.append(tenant)

    # Check if user already exists
    if any(user["user_id"] == login_req.user_id for user in tenant["users"]):
        raise HTTPException(status_code=400, detail="User already exists")

    # Add new user
    tenant["users"].append({
        "user_id": login_req.user_id,
        "password": _hash_password(login_req.password),
        "role": login_req.role,
    })

    await _write_tenants(tenants)

    return LoginResponse(
        user_id=login_req.user_id,
        tenant_id=login_req.tenant_id,
        role=login_req.role,
    )



@router.get("/tenants")
async def list_tenants():
    try:
        tenants = await _read_tenants()
    except FileNotFoundError:
        tenants = []
    return tenants


@router.get("/tenants/{tenant_id}/users")
async def list_users_for_tenant(tenant_id: str):
    try:
        tenants = await _read_tenants()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="No tenants found")

    tenant = next((t for t in tenants if t["tenant_id"] == tenant_id), None)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    return tenant["users"]


@router.post("/login")
async def login(login_req: LoginRequest):
    # Load tenants
    try:
        tenants = await _read_tenants()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="No tenants found")

    # Search for user in all tenants
    for tenant in tenants:
        for user in tenant["users"]:
            if user["user_id"] == login_req.user_id and _verify_password(login_req.password, user["password"]):
                # ✅ Successful login
                return LoginResponse(
                    user_id=user["user_id"],
                    tenant_id=tenant["tenant_id"],
                    role=user["role"],
                )

    # ❌ Invalid credentials
    raise HTTPException(status_code=401, detail="Invalid credentials")
