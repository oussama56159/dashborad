"""Telemetry REST + WebSocket routes."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import UUID

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from jose import jwt
from jose.exceptions import ExpiredSignatureError, JWTError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.auth.dependencies import CurrentUser, OrgId
from backend.services.auth.models import Organization, User
from backend.services.fleet.models import Fleet, FleetUserAssignment, Vehicle
from backend.services.fleet.service import ensure_vehicle_access
from backend.shared.config import get_base_settings
from backend.shared.database.postgres import get_direct_postgres_session, get_postgres_session
from backend.shared.database.redis import RedisKeys, get_redis
from backend.shared.schemas.auth import Role
from backend.shared.schemas.telemetry import TelemetryHistoryResponse

from .service import get_latest_snapshot, get_telemetry_history
from .websocket_manager import ws_manager

router = APIRouter()


@router.get("/vehicles/{vehicle_id}/latest")
async def api_latest_telemetry(
    vehicle_id: UUID,
    org_id: OrgId,
    user: CurrentUser,
    db: AsyncSession = Depends(get_postgres_session),
):
    """Get the latest cached telemetry snapshot for a vehicle."""
    await ensure_vehicle_access(db, org_id, vehicle_id, user)
    data = await get_latest_snapshot(str(vehicle_id))
    if not data:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="No telemetry data available")
    return data


@router.get("/vehicles/{vehicle_id}/history", response_model=TelemetryHistoryResponse)
async def api_telemetry_history(
    vehicle_id: UUID,
    org_id: OrgId,
    user: CurrentUser,
    db: AsyncSession = Depends(get_postgres_session),
    start_time: datetime = Query(...),
    end_time: datetime = Query(...),
    resolution: str = Query("1s"),
):
    """Query historical telemetry data from MongoDB."""
    await ensure_vehicle_access(db, org_id, vehicle_id, user)
    points = await get_telemetry_history(str(vehicle_id), start_time, end_time, resolution)
    return TelemetryHistoryResponse(
        vehicle_id=str(vehicle_id),
        start_time=start_time,
        end_time=end_time,
        resolution=resolution,
        points=points,
        total_points=len(points),
    )


@router.websocket("/ws")
async def telemetry_websocket(ws: WebSocket):
    """WebSocket endpoint for real-time telemetry streaming.

    Auth:
      - Preferred: `?token=<JWT>` query param (browser-friendly)
      - Also supports `Authorization: Bearer <JWT>`

    Channels (comma-separated):
      - vehicle:{vehicle_id}
      - org:{org_id}
      - alerts:{org_id}
      - fleet:{fleet_id} (reserved)
    """

    settings = get_base_settings()

    async def _reject(code: int, reason: str) -> None:
        await ws.accept()
        await ws.close(code=code, reason=reason)

    def _extract_token() -> str | None:
        token = ws.query_params.get("token") or ws.query_params.get("access_token")
        if token:
            return token
        auth = ws.headers.get("authorization") or ws.headers.get("Authorization")
        if auth and auth.startswith("Bearer "):
            return auth[7:]
        return None

    token = _extract_token()
    if not token:
        await _reject(4401, "Missing authentication token")
        return

    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except ExpiredSignatureError:
        await _reject(4401, "Token expired")
        return
    except JWTError:
        await _reject(4401, "Invalid token")
        return

    jti = payload.get("jti")
    if jti:
        try:
            redis = get_redis()
            if await redis.exists(RedisKeys.token_blacklist(jti)):
                await _reject(4401, "Token revoked")
                return
        except RuntimeError:
            pass  # Redis unavailable – degrade gracefully

    user_id = payload.get("sub")
    role = payload.get("role")
    if not user_id or not role:
        await _reject(4401, "Invalid token")
        return

    # Validate user/org are active (same checks as HTTP middleware).
    try:
        db = await get_direct_postgres_session()
        async with db as session:
            result = await session.execute(select(User).where(User.id == UUID(str(user_id))))
            db_user = result.scalar_one_or_none()
            if not db_user:
                await _reject(4401, "User not found")
                return
            if not db_user.is_active:
                await _reject(4401, "User disabled")
                return
            if db_user.expires_at and db_user.expires_at <= datetime.now(timezone.utc):
                await _reject(4401, "User account expired")
                return

            if db_user.role != Role.SUPER_ADMIN and db_user.organization_id:
                org = (
                    await session.execute(select(Organization).where(Organization.id == db_user.organization_id))
                ).scalar_one_or_none()
                if org and (not org.is_active or (org.expires_at and org.expires_at <= datetime.now(timezone.utc))):
                    await _reject(4401, "Organization is inactive or expired")
                    return

            user_ctx = {
                "user_id": str(db_user.id),
                "role": db_user.role.value,
                "org_id": str(db_user.organization_id) if db_user.organization_id else None,
            }
    except WebSocketDisconnect:
        return
    except Exception:
        await _reject(4401, "Unable to validate session")
        return

    def _parse_channels(raw: str) -> list[str]:
        items = [c.strip() for c in (raw or "").split(",") if c.strip()]
        return list(dict.fromkeys(items))

    async def _validate_channels(chs: list[str]) -> list[str] | None:
        if not chs:
            return []

        allowed: list[str] = []
        db = await get_direct_postgres_session()
        async with db as session:
            for ch in chs:
                kind, sep, ident = ch.partition(":")
                if not sep or not kind or not ident:
                    return None

                kind = kind.strip().lower()
                ident = ident.strip()

                if kind in {"org", "alerts"}:
                    try:
                        org_id = UUID(ident)
                    except ValueError:
                        return None
                    if user_ctx.get("role") != Role.SUPER_ADMIN.value:
                        if not user_ctx.get("org_id") or UUID(user_ctx["org_id"]) != org_id:
                            return None
                    allowed.append(f"{kind}:{org_id}")
                    continue

                if kind == "vehicle":
                    try:
                        vehicle_id = UUID(ident)
                    except ValueError:
                        return None

                    if user_ctx.get("role") == Role.SUPER_ADMIN.value and not user_ctx.get("org_id"):
                        org_id = (
                            await session.execute(select(Vehicle.organization_id).where(Vehicle.id == vehicle_id))
                        ).scalar_one_or_none()
                        if not org_id:
                            return None
                        await ensure_vehicle_access(session, org_id, vehicle_id, user_ctx)
                        allowed.append(f"vehicle:{vehicle_id}")
                        continue

                    if not user_ctx.get("org_id"):
                        return None
                    await ensure_vehicle_access(session, UUID(user_ctx["org_id"]), vehicle_id, user_ctx)
                    allowed.append(f"vehicle:{vehicle_id}")
                    continue

                if kind == "fleet":
                    try:
                        fleet_id = UUID(ident)
                    except ValueError:
                        return None

                    if user_ctx.get("role") == Role.SUPER_ADMIN.value and not user_ctx.get("org_id"):
                        org_id = (
                            await session.execute(select(Fleet.organization_id).where(Fleet.id == fleet_id))
                        ).scalar_one_or_none()
                        if not org_id:
                            return None
                        allowed.append(f"fleet:{fleet_id}")
                        continue

                    if not user_ctx.get("org_id"):
                        return None
                    org_id = UUID(user_ctx["org_id"])
                    fleet_org_id = (
                        await session.execute(select(Fleet.organization_id).where(Fleet.id == fleet_id))
                    ).scalar_one_or_none()
                    if not fleet_org_id or fleet_org_id != org_id:
                        return None

                    if user_ctx.get("role") not in {Role.ADMIN.value, Role.SUPER_ADMIN.value}:
                        assigned = (
                            await session.execute(
                                select(FleetUserAssignment.id).where(
                                    FleetUserAssignment.fleet_id == fleet_id,
                                    FleetUserAssignment.user_id == UUID(user_ctx["user_id"]),
                                )
                            )
                        ).scalar_one_or_none()
                        if not assigned:
                            return None

                    allowed.append(f"fleet:{fleet_id}")
                    continue

                return None

        return allowed

    channels = _parse_channels(ws.query_params.get("channels", ""))
    if not channels:
        await _reject(4400, "No channels specified")
        return
    if len(channels) > 25:
        await _reject(4400, "Too many channels")
        return

    validated = await _validate_channels(channels)
    if validated is None:
        await _reject(4403, "Channel access denied")
        return

    await ws_manager.connect(ws, validated)

    try:
        while True:
            data = await ws.receive_text()
            try:
                msg = json.loads(data)
            except Exception:
                continue

            action = msg.get("action")
            if action == "subscribe":
                raw = msg.get("channels", [])
                if not isinstance(raw, list):
                    continue
                requested = [str(x).strip() for x in raw if str(x).strip()]
                requested = list(dict.fromkeys(requested))
                if not requested or len(requested) > 25:
                    continue
                validated = await _validate_channels(requested)
                if not validated:
                    continue
                await ws_manager.subscribe(ws, validated)
            elif action == "unsubscribe":
                raw = msg.get("channels", [])
                if not isinstance(raw, list):
                    continue
                requested = [str(x).strip() for x in raw if str(x).strip()]
                requested = list(dict.fromkeys(requested))
                if not requested:
                    continue
                await ws_manager.unsubscribe(ws, requested)
    except WebSocketDisconnect:
        await ws_manager.disconnect(ws)

