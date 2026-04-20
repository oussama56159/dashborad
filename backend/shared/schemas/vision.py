"""Vision, media upload, and AI analysis schemas."""
from __future__ import annotations

import enum
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

__all__ = [
    "VisionMediaType",
    "VisionMediaSubject",
    "VisionCaptureReason",
    "VisionAnalysisStatus",
    "VisionReviewStatus",
    "BoundingBox",
    "VisionDetection",
    "PlantAnalysisResult",
    "VisionMediaCreate",
    "VisionMediaUpdate",
    "VisionMediaResponse",
    "VisionMediaListResponse",
    "VisionAnalyzeRequest",
    "VisionAnalyzeResponse",
    "VisionInspectResponse",
    "VisionLiveDetectionsResponse",
]


class VisionMediaType(str, enum.Enum):
    IMAGE = "image"
    VIDEO = "video"


class VisionMediaSubject(str, enum.Enum):
    ALL = "all"
    PLANT = "plant"
    ANIMAL = "animal"
    PERSON = "person"
    FIRE = "fire"
    LANDING = "landing"
    UNKNOWN = "unknown"


class VisionCaptureReason(str, enum.Enum):
    PLANT_TRIGGER = "plant_trigger"
    ANIMAL_GEOFENCE = "animal_geofence"
    PERSON_RESTRICTED_ZONE = "person_restricted_zone"
    FIRE_ALERT = "fire_alert"
    MISSION_SCAN = "mission_scan"
    MANUAL = "manual"
    LANDING = "landing"
    UNKNOWN = "unknown"


class VisionAnalysisStatus(str, enum.Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    REVIEW_REQUIRED = "review_required"


class VisionReviewStatus(str, enum.Enum):
    UNREVIEWED = "unreviewed"
    APPROVED = "approved"
    NEEDS_CORRECTION = "needs_correction"
    DELETED = "deleted"


class BoundingBox(BaseModel):
    x: float = Field(ge=0)
    y: float = Field(ge=0)
    width: float = Field(gt=0)
    height: float = Field(gt=0)
    coordinate_space: str = Field(default="pixel", pattern="^(pixel|normalized)$")


class VisionDetection(BaseModel):
    label: str
    confidence: float = Field(ge=0, le=1)
    bbox: BoundingBox | None = None
    track_id: str | None = None
    zone_state: str | None = None
    metadata: dict | None = None


class PlantAnalysisResult(BaseModel):
    disease: str | None = None
    health_status: str | None = None
    suggestions: list[str] = Field(default_factory=list)
    severity: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)


class VisionMediaCreate(BaseModel):
    vehicle_id: UUID | None = None
    mission_id: UUID | None = None
    mission_type: str | None = None
    subject_type: VisionMediaSubject = VisionMediaSubject.UNKNOWN
    capture_reason: VisionCaptureReason = VisionCaptureReason.UNKNOWN
    media_type: VisionMediaType = VisionMediaType.IMAGE
    category: str | None = None
    labels: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    notes: str | None = None
    metadata: dict | None = None


class VisionMediaUpdate(BaseModel):
    category: str | None = None
    labels: list[str] | None = None
    tags: list[str] | None = None
    notes: str | None = None
    subject_type: VisionMediaSubject | None = None
    capture_reason: VisionCaptureReason | None = None
    analysis_status: VisionAnalysisStatus | None = None
    review_status: VisionReviewStatus | None = None
    metadata: dict | None = None


class VisionMediaResponse(BaseModel):
    id: UUID
    organization_id: UUID
    vehicle_id: UUID | None = None
    mission_id: UUID | None = None
    mission_type: str | None = None
    subject_type: VisionMediaSubject
    capture_reason: VisionCaptureReason
    media_type: VisionMediaType
    category: str | None = None
    labels: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    notes: str | None = None
    metadata: dict | None = None
    original_filename: str
    content_type: str
    size_bytes: int
    storage_path: str
    analysis_status: VisionAnalysisStatus = VisionAnalysisStatus.PENDING
    review_status: VisionReviewStatus = VisionReviewStatus.UNREVIEWED
    detections: list[VisionDetection] = Field(default_factory=list)
    plant_result: PlantAnalysisResult | None = None
    reviewed_by: UUID | None = None
    reviewed_at: datetime | None = None
    analyzed_at: datetime | None = None
    deleted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class VisionMediaListResponse(BaseModel):
    items: list[VisionMediaResponse] = Field(default_factory=list)
    total: int = 0


class VisionAnalyzeRequest(BaseModel):
    media_ids: list[UUID] = Field(default_factory=list)
    force: bool = False


class VisionAnalyzeResponse(BaseModel):
    items: list[VisionMediaResponse] = Field(default_factory=list)
    total: int = 0


class VisionInspectResponse(BaseModel):
    capture_recommended: bool = False
    subject_type: VisionMediaSubject = VisionMediaSubject.UNKNOWN
    capture_reason: VisionCaptureReason = VisionCaptureReason.UNKNOWN
    analysis_status: VisionAnalysisStatus = VisionAnalysisStatus.PENDING
    labels: list[str] = Field(default_factory=list)
    detections: list[VisionDetection] = Field(default_factory=list)
    plant_result: PlantAnalysisResult | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    model: str | None = None
    reason: str | None = None


class VisionLiveDetectionsResponse(BaseModel):
    vehicle_id: UUID
    subject_type: VisionMediaSubject = VisionMediaSubject.UNKNOWN
    captured_at: datetime
    image_width: int | None = Field(default=None, gt=0)
    image_height: int | None = Field(default=None, gt=0)
    labels: list[str] = Field(default_factory=list)
    detections: list[VisionDetection] = Field(default_factory=list)
    model: str | None = None
    reason: str | None = None
