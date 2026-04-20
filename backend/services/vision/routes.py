"""Vision media REST API routes."""
from __future__ import annotations

import json
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from backend.shared.database.postgres import get_postgres_session
from backend.shared.schemas.auth import Role
from backend.shared.schemas.vision import (
    VisionAnalyzeRequest,
    VisionAnalyzeResponse,
    VisionAnalysisStatus,
    VisionCaptureReason,
    VisionInspectResponse,
    VisionLiveDetectionsResponse,
    VisionMediaCreate,
    VisionMediaListResponse,
    VisionMediaResponse,
    VisionMediaSubject,
    VisionMediaType,
    VisionMediaUpdate,
)
from backend.services.auth.dependencies import CurrentUser, OrgId, RequireRole

from .service import (
    analyze_media_item,
    analyze_media_batch,
    delete_media,
    get_live_vehicle_detections,
    get_media,
    get_media_file,
    inspect_media_capture,
    list_media,
    store_uploaded_media,
    update_media,
)

router = APIRouter()


def _parse_list(raw: str | None) -> list[str]:
    if raw is None:
        return []
    value = raw.strip()
    if not value:
        return []
    try:
        parsed = json.loads(value)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except Exception:
        pass
    return [part.strip() for part in value.split(",") if part.strip()]


def _parse_dict(raw: str | None) -> dict | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


@router.get("/media", response_model=VisionMediaListResponse)
async def api_list_media(
    org_id: OrgId,
    category: str | None = None,
    subject_type: VisionMediaSubject | None = None,
    analysis_status: VisionAnalysisStatus | None = None,
    mission_id: UUID | None = None,
    include_deleted: bool = False,
    limit: int = Query(100, ge=1, le=500),
):
    return await list_media(
        org_id,
        category=category,
        subject_type=subject_type,
        analysis_status=analysis_status,
        mission_id=mission_id,
        include_deleted=include_deleted,
        limit=limit,
    )


@router.get("/media/{media_id}", response_model=VisionMediaResponse)
async def api_get_media(media_id: UUID, org_id: OrgId):
    return await get_media(org_id, media_id)


@router.get("/media/{media_id}/file")
async def api_get_media_file(media_id: UUID, org_id: OrgId):
    return await get_media_file(org_id, media_id)


@router.post("/uploads", response_model=VisionMediaResponse, status_code=201)
async def api_upload_media(
    request: Request,
    file: UploadFile = File(...),
    vehicle_id: UUID | None = Form(default=None),
    mission_id: UUID | None = Form(default=None),
    mission_type: str | None = Form(default=None),
    subject_type: VisionMediaSubject = Form(default=VisionMediaSubject.UNKNOWN),
    capture_reason: VisionCaptureReason = Form(default=VisionCaptureReason.UNKNOWN),
    media_type: VisionMediaType = Form(default=VisionMediaType.IMAGE),
    category: str | None = Form(default=None),
    labels: str | None = Form(default=None),
    tags: str | None = Form(default=None),
    notes: str | None = Form(default=None),
    metadata_json: str | None = Form(default=None),
    db: AsyncSession = Depends(get_postgres_session),
):
    org_id_raw = getattr(request.state, "org_id", None)
    if org_id_raw:
        try:
            org_id = UUID(str(org_id_raw))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid organization context") from exc
    else:
        org_id_form = request.query_params.get("org_id") or request.headers.get("X-Org-Id")
        if not org_id_form:
            raise HTTPException(status_code=401, detail="Organization context is required")
        try:
            org_id = UUID(org_id_form)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid organization context") from exc

    media = VisionMediaCreate(
        vehicle_id=vehicle_id,
        mission_id=mission_id,
        mission_type=mission_type,
        subject_type=subject_type,
        capture_reason=capture_reason,
        media_type=media_type,
        category=category,
        labels=_parse_list(labels),
        tags=_parse_list(tags),
        notes=notes,
        metadata=_parse_dict(metadata_json),
    )
    captured_by = getattr(request.state, "user_id", None)
    stored = await store_uploaded_media(org_id=org_id, file=file, media=media, captured_by=captured_by)

    # Prompt requirement: security/geofence detections should surface immediately.
    # Auto-analyze uploads for animal/person captures (and their capture reasons) so
    # alerts can be emitted without a manual analyze step.
    if stored.subject_type in {VisionMediaSubject.ANIMAL, VisionMediaSubject.PERSON, VisionMediaSubject.FIRE} or stored.capture_reason in {
        VisionCaptureReason.ANIMAL_GEOFENCE,
        VisionCaptureReason.PERSON_RESTRICTED_ZONE,
        VisionCaptureReason.FIRE_ALERT,
    }:
        try:
            return await analyze_media_item(db, org_id, stored.id)
        except Exception:
            # If analysis fails, keep the uploaded record available for manual retry.
            return stored

    return stored


@router.post("/inspect", response_model=VisionInspectResponse)
async def api_inspect_media_capture(
    request: Request,
    file: UploadFile = File(...),
    subject_type: VisionMediaSubject = Form(default=VisionMediaSubject.PLANT),
    capture_reason: VisionCaptureReason = Form(default=VisionCaptureReason.PLANT_TRIGGER),
    category: str | None = Form(default=None),
):
    org_id_raw = getattr(request.state, "org_id", None)
    if org_id_raw:
        try:
            UUID(str(org_id_raw))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid organization context") from exc

    return await inspect_media_capture(
        file=file,
        subject_type=subject_type,
        capture_reason=capture_reason,
        category=category,
    )


@router.get(
    "/live/{vehicle_id}",
    response_model=VisionLiveDetectionsResponse,
    dependencies=[Depends(RequireRole(Role.OPERATOR))],
)
async def api_live_vehicle_detections(
    vehicle_id: UUID,
    org_id: OrgId,
    user: CurrentUser,
    subject_type: VisionMediaSubject = Query(default=VisionMediaSubject.ANIMAL),
    category: str | None = None,
    db: AsyncSession = Depends(get_postgres_session),
):
    return await get_live_vehicle_detections(
        db,
        org_id,
        vehicle_id,
        user=user,
        subject_type=subject_type,
        category=category,
    )


@router.patch(
    "/media/{media_id}",
    response_model=VisionMediaResponse,
    dependencies=[Depends(RequireRole(Role.OPERATOR))],
)
async def api_update_media(
    media_id: UUID,
    data: VisionMediaUpdate,
    org_id: OrgId,
    user: CurrentUser,
):
    return await update_media(org_id, media_id, data, reviewed_by=user.get("user_id"))


@router.delete(
    "/media/{media_id}",
    response_model=VisionMediaResponse,
    dependencies=[Depends(RequireRole(Role.OPERATOR))],
)
async def api_delete_media(media_id: UUID, org_id: OrgId, user: CurrentUser):
    return await delete_media(org_id, media_id, deleted_by=user.get("user_id"))


@router.post(
    "/media/analyze",
    response_model=VisionAnalyzeResponse,
    dependencies=[Depends(RequireRole(Role.OPERATOR))],
)
async def api_analyze_media(
    data: VisionAnalyzeRequest,
    org_id: OrgId,
    user: CurrentUser,
    db: AsyncSession = Depends(get_postgres_session),
):
    return await analyze_media_batch(db, org_id, data)
