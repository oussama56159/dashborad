"""Server-side vision media storage and analysis helpers."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import math
import os
import queue
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid4

try:
    import cv2  # type: ignore
except Exception:  # pragma: no cover
    cv2 = None

from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.shared.config import get_base_settings
from backend.shared.database.mongo import get_mongo_db
from backend.shared.database.postgres import get_direct_postgres_session
from backend.shared.database.redis import get_redis
from backend.shared.schemas.alert import AlertCategory, AlertCreate, AlertSeverity
from backend.shared.schemas.mission import MissionStatus
from backend.shared.schemas.vision import (
    BoundingBox,
    PlantAnalysisResult,
    VisionAnalyzeRequest,
    VisionAnalyzeResponse,
    VisionAnalysisStatus,
    VisionCaptureReason,
    VisionDetection,
    VisionInspectResponse,
    VisionLiveDetectionsResponse,
    VisionMediaCreate,
    VisionMediaListResponse,
    VisionMediaResponse,
    VisionMediaSubject,
    VisionMediaType,
    VisionMediaUpdate,
    VisionReviewStatus,
)
from backend.services.alert.service import create_alert
from backend.services.mission.models import Mission, MissionAssignment
from backend.services.telemetry.websocket_manager import ws_manager

logger = logging.getLogger(__name__)

VISION_COLLECTION = "vision_media"
ANIMAL_LABELS = {
    "cattle",
    "cow",
    "cows",
    "sheep",
    "horse",
    "horses",
    "goat",
    "goats",
    "dog",
    "dogs",
    "cat",
    "cats",
}

FIRE_LABEL_HINTS = {
    "fire",
    "smoke",
    "flame",
}


# ── Mission-driven live vision monitoring (server-side) ──

_VISION_MISSION_MONITOR_TASKS: dict[str, asyncio.Task] = {}
_VISION_MISSION_MONITOR_LOCK = asyncio.Lock()

_VISION_MISSION_MONITOR_INTERVAL_S = 2.0
_VISION_MISSION_PLANT_INTERVAL_S = 15.0
_VISION_MISSION_ALERT_DEDUPE_S = 20

_VISION_DEFAULT_CAMERA_HFOV_DEG = 90.0
_VISION_DEFAULT_CAMERA_VFOV_DEG = 60.0


# ── Continuous live detections (in-process) ──

_VISION_LIVE_FRAME_QUEUE_MAX = 2
_VISION_LIVE_WAIT_FIRST_RESULT_S = 0.35
_VISION_LIVE_JPEG_QUALITY = 80

_VISION_LIVE_PROCESSORS: dict[str, "_LiveVisionProcessor"] = {}
_VISION_LIVE_PROCESSORS_LOCK = threading.Lock()


def _filter_detections_for_subject(
    detections: list[VisionDetection],
    subject_type: VisionMediaSubject,
) -> list[VisionDetection]:
    if subject_type == VisionMediaSubject.ALL:
        return list(detections)
    if subject_type == VisionMediaSubject.PERSON:
        return [d for d in detections if _is_person_detection(d)]
    if subject_type == VisionMediaSubject.ANIMAL:
        return [d for d in detections if _is_animal_detection(d)]
    return list(detections)


def _select_live_model_path() -> str | None:
    settings = get_base_settings()
    return settings.VISION_MODEL_PATH_COCO or settings.VISION_MODEL_PATH


def _assert_live_stream_url_allowed(stream_url: str) -> str:
    value = str(stream_url or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="Vehicle has no stream_url configured")

    if value.startswith("/"):
        raise HTTPException(status_code=400, detail="Live detections require an absolute stream_url")

    parsed = urlparse(value)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https", "rtsp", "rtsps"}:
        raise HTTPException(status_code=400, detail="Live detections require an http(s)/rtsp stream_url")

    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Invalid stream_url")

    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=400, detail="Invalid stream_url")

    # SSRF guard: only allow private/LAN targets (supports hostnames if they resolve to private IPs).
    ips = _resolve_host_ips(host)
    if not all(_is_allowed_private_ip(ip) for ip in ips):
        raise HTTPException(status_code=400, detail="stream_url host is not allowed")

    return value


class _LiveVisionSample:
    __slots__ = ("captured_at", "image_width", "image_height", "detections", "labels", "jpeg_bytes", "model", "reason")

    def __init__(
        self,
        *,
        captured_at: datetime | None,
        image_width: int | None,
        image_height: int | None,
        detections: list[VisionDetection],
        labels: list[str],
        jpeg_bytes: bytes | None,
        model: str | None,
        reason: str | None,
    ):
        self.captured_at = captured_at
        self.image_width = image_width
        self.image_height = image_height
        self.detections = detections
        self.labels = labels
        self.jpeg_bytes = jpeg_bytes
        self.model = model
        self.reason = reason


class _LiveVisionProcessor:
    def __init__(self, *, vehicle_id: UUID, stream_url: str):
        if cv2 is None:
            raise RuntimeError("OpenCV (cv2) is not available")

        self.vehicle_id = vehicle_id
        self.stream_url = stream_url

        self._stop = threading.Event()
        self._frame_queue: "queue.Queue[tuple[float, object]]" = queue.Queue(maxsize=_VISION_LIVE_FRAME_QUEUE_MAX)

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._latest: _LiveVisionSample = _LiveVisionSample(
            captured_at=None,
            image_width=None,
            image_height=None,
            detections=[],
            labels=[],
            jpeg_bytes=None,
            model=None,
            reason="Initializing",
        )

        self._capture_thread = threading.Thread(
            target=self._capture_loop,
            name=f"vision-live-capture:{vehicle_id}",
            daemon=True,
        )
        self._infer_thread = threading.Thread(
            target=self._infer_loop,
            name=f"vision-live-infer:{vehicle_id}",
            daemon=True,
        )

    def start(self) -> None:
        self._capture_thread.start()
        self._infer_thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._capture_thread.join(timeout=2.0)
        except Exception:
            pass
        try:
            self._infer_thread.join(timeout=2.0)
        except Exception:
            pass

    def wait_latest(self, *, timeout_s: float) -> _LiveVisionSample:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while not self._stop.is_set() and self._latest.captured_at is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=min(remaining, 0.25))
            return self._latest

    def get_latest(self) -> _LiveVisionSample:
        with self._lock:
            return self._latest

    def _set_latest(self, sample: _LiveVisionSample) -> None:
        with self._cond:
            self._latest = sample
            self._cond.notify_all()

    def _capture_loop(self) -> None:
        assert cv2 is not None

        url = self.stream_url
        cap = None
        consecutive_failures = 0

        while not self._stop.is_set():
            try:
                if cap is None:
                    cap = cv2.VideoCapture(url)
                    try:
                        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    except Exception:
                        pass

                if not cap or not cap.isOpened():
                    consecutive_failures += 1
                    model_path = _select_live_model_path()
                    self._set_latest(
                        _LiveVisionSample(
                            captured_at=None,
                            image_width=None,
                            image_height=None,
                            detections=[],
                            labels=[],
                            jpeg_bytes=None,
                            model=os.path.basename(model_path) if model_path else None,
                            reason="Unable to open stream",
                        )
                    )
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                    time.sleep(min(2.0, 0.25 * consecutive_failures))
                    continue

                ok, frame = cap.read()
                if not ok or frame is None:
                    consecutive_failures += 1
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                    time.sleep(min(1.0, 0.1 * consecutive_failures))
                    continue

                consecutive_failures = 0
                ts = time.monotonic()

                # Keep queue very small to avoid latency; drop older frames.
                try:
                    if self._frame_queue.full():
                        try:
                            _ = self._frame_queue.get_nowait()
                        except Exception:
                            pass
                    self._frame_queue.put_nowait((ts, frame))
                except Exception:
                    time.sleep(0.01)
                    continue

            except Exception:
                logger.debug("Live capture loop failed", exc_info=True)
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    cap = None
                time.sleep(0.25)

        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    def _infer_loop(self) -> None:
        assert cv2 is not None

        settings = get_base_settings()
        model_path = _select_live_model_path()
        model_name = os.path.basename(model_path) if model_path else None

        model = None
        if model_path:
            try:
                model = _get_yolo_model(model_path, settings.VISION_MODEL_DEVICE)
            except Exception:
                logger.warning("Unable to load YOLO model for live detections", exc_info=True)
                model = None

        if model is None:
            self._set_latest(
                _LiveVisionSample(
                    captured_at=None,
                    image_width=None,
                    image_height=None,
                    detections=[],
                    labels=[],
                    jpeg_bytes=None,
                    model=model_name,
                    reason="No YOLO model configured for live detections",
                )
            )

        while not self._stop.is_set():
            try:
                try:
                    _ts, frame = self._frame_queue.get(timeout=0.5)
                except queue.Empty:
                    continue

                if model is None:
                    continue

                results = model.predict(
                    source=frame,
                    conf=float(settings.VISION_MODEL_CONFIDENCE),
                    device=settings.VISION_MODEL_DEVICE,
                    verbose=False,
                )

                detections: list[VisionDetection] = []
                labels: list[str] = []
                image_w = None
                image_h = None

                try:
                    # OpenCV frames are HxWxC
                    image_h = int(getattr(frame, "shape", [None, None])[0] or 0) or None
                    image_w = int(getattr(frame, "shape", [None, None])[1] or 0) or None
                except Exception:
                    image_w = None
                    image_h = None

                for result in results or []:
                    boxes = getattr(result, "boxes", None)
                    if boxes is None:
                        continue
                    names = getattr(result, "names", {}) or {}
                    for box in boxes:
                        cls_id = int(getattr(box, "cls", [0])[0]) if getattr(box, "cls", None) is not None else 0
                        label = str(names.get(cls_id, cls_id))
                        confidence = float(getattr(box, "conf", [0.0])[0]) if getattr(box, "conf", None) is not None else 0.0
                        coords = getattr(box, "xyxy", None)
                        bbox = None
                        if coords is not None:
                            x1, y1, x2, y2 = [float(v) for v in coords[0].tolist()]
                            bbox = BoundingBox(
                                x=x1,
                                y=y1,
                                width=max(0.0, x2 - x1),
                                height=max(0.0, y2 - y1),
                                coordinate_space="pixel",
                            )
                        detections.append(
                            VisionDetection(
                                label=label,
                                confidence=max(0.0, min(1.0, confidence)),
                                bbox=bbox,
                                metadata={"class_id": cls_id, "source": "yolo"},
                            )
                        )
                        labels.append(label)

                jpeg_bytes = None
                try:
                    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(_VISION_LIVE_JPEG_QUALITY)])
                    if ok:
                        jpeg_bytes = bytes(buf.tobytes())
                except Exception:
                    jpeg_bytes = None

                self._set_latest(
                    _LiveVisionSample(
                        captured_at=datetime.now(timezone.utc),
                        image_width=image_w,
                        image_height=image_h,
                        detections=detections,
                        labels=sorted(set(labels)),
                        jpeg_bytes=jpeg_bytes,
                        model=model_name,
                        reason=None,
                    )
                )

            except Exception:
                logger.debug("Live inference loop failed", exc_info=True)
                time.sleep(0.05)


def _ensure_live_processor(vehicle_id: UUID, stream_url: str) -> _LiveVisionProcessor:
    if cv2 is None:
        raise HTTPException(status_code=500, detail="OpenCV is not available on the server")

    allowed_url = _assert_live_stream_url_allowed(stream_url)
    key = str(vehicle_id)

    with _VISION_LIVE_PROCESSORS_LOCK:
        existing = _VISION_LIVE_PROCESSORS.get(key)
        if existing is not None and str(existing.stream_url) == allowed_url:
            return existing

        if existing is not None:
            try:
                existing.stop()
            except Exception:
                pass

        proc = _LiveVisionProcessor(vehicle_id=vehicle_id, stream_url=allowed_url)
        proc.start()
        _VISION_LIVE_PROCESSORS[key] = proc
        return proc


def shutdown_live_processors() -> None:
    with _VISION_LIVE_PROCESSORS_LOCK:
        processors = list(_VISION_LIVE_PROCESSORS.values())
        _VISION_LIVE_PROCESSORS.clear()
    for proc in processors:
        try:
            proc.stop()
        except Exception:
            pass


def _is_person_detection(det: VisionDetection) -> bool:
    try:
        return str(det.label or "").strip().lower() == "person"
    except Exception:
        return False


def _is_animal_detection(det: VisionDetection) -> bool:
    try:
        return str(det.label or "").strip().lower() in ANIMAL_LABELS
    except Exception:
        return False


def _parse_float(value: object) -> float | None:
    try:
        num = float(value)  # type: ignore[arg-type]
    except Exception:
        return None
    if not math.isfinite(num):
        return None
    return num


def _meters_to_lat_lng(lat: float, lng: float, *, north_m: float, east_m: float) -> tuple[float, float]:
    # Small-angle approximation.
    r = 6_371_000.0
    d_lat = (north_m / r) * (180.0 / math.pi)
    d_lng = (east_m / (r * math.cos(math.radians(lat)) or 1e-9)) * (180.0 / math.pi)
    return lat + d_lat, lng + d_lng


def _estimate_object_lat_lng_from_bbox(
    *,
    vehicle_lat: float,
    vehicle_lng: float,
    altitude_m: float,
    heading_deg: float,
    bbox: BoundingBox,
    image_width: int,
    image_height: int,
    hfov_deg: float = _VISION_DEFAULT_CAMERA_HFOV_DEG,
    vfov_deg: float = _VISION_DEFAULT_CAMERA_VFOV_DEG,
) -> tuple[float, float] | None:
    # Assumes a nadir (down-facing) camera and flat ground. This is an approximation.
    if altitude_m <= 0 or image_width <= 0 or image_height <= 0:
        return None
    if bbox.coordinate_space != "pixel":
        return None

    cx = bbox.x + (bbox.width / 2.0)
    cy = bbox.y + (bbox.height / 2.0)

    half_w = image_width / 2.0
    half_h = image_height / 2.0
    if half_w <= 0 or half_h <= 0:
        return None

    # Pixel offsets from center.
    dx = cx - half_w
    dy = cy - half_h

    # Ground half-width/half-height at current altitude.
    half_ground_w = altitude_m * math.tan(math.radians(hfov_deg) / 2.0)
    half_ground_h = altitude_m * math.tan(math.radians(vfov_deg) / 2.0)

    east_body = (dx / half_w) * half_ground_w
    north_body = -(dy / half_h) * half_ground_h  # pixel-down means south

    theta = math.radians(heading_deg % 360.0)
    north = north_body * math.cos(theta) - east_body * math.sin(theta)
    east = north_body * math.sin(theta) + east_body * math.cos(theta)

    return _meters_to_lat_lng(vehicle_lat, vehicle_lng, north_m=north, east_m=east)


async def ensure_vehicle_mission_vision_monitor(org_id: UUID, vehicle_id: UUID) -> None:
    """Ensure a background task is watching this vehicle while a mission is active.

    This is a best-effort dev/MVP mechanism. It starts when a mission transitions
    into `in_progress` (or `paused`) and stops when no active mission remains.
    """

    key = f"{org_id}:{vehicle_id}"
    async with _VISION_MISSION_MONITOR_LOCK:
        existing = _VISION_MISSION_MONITOR_TASKS.get(key)
        if existing is not None and not existing.done():
            return
        _VISION_MISSION_MONITOR_TASKS[key] = asyncio.create_task(
            _vehicle_mission_vision_monitor_loop(org_id, vehicle_id),
            name=f"vision-mission-monitor:{key}",
        )


async def stop_vehicle_mission_vision_monitor(org_id: UUID, vehicle_id: UUID) -> None:
    key = f"{org_id}:{vehicle_id}"
    async with _VISION_MISSION_MONITOR_LOCK:
        task = _VISION_MISSION_MONITOR_TASKS.pop(key, None)
    if task is not None and not task.done():
        task.cancel()


async def _dedupe_allow(redis_key: str, ttl_s: int) -> bool:
    try:
        redis = get_redis()
    except Exception:
        return True
    try:
        ok = await redis.set(redis_key, "1", ex=int(ttl_s), nx=True)
        return bool(ok)
    except Exception:
        return True


async def _resolve_vehicle_active_mission_info(
    db: AsyncSession,
    org_id: UUID,
    vehicle_id: UUID,
) -> tuple[UUID, str, dict | None, MissionStatus] | None:
    # Prefer in-progress, then paused, then latest assigned.
    result = await db.execute(
        select(Mission.id, Mission.type, Mission.settings, MissionAssignment.status)
        .join(MissionAssignment, MissionAssignment.mission_id == Mission.id)
        .where(
            Mission.organization_id == org_id,
            MissionAssignment.vehicle_id == vehicle_id,
            MissionAssignment.active.is_(True),
        )
        .order_by(
            (MissionAssignment.status != MissionStatus.IN_PROGRESS),
            (MissionAssignment.status != MissionStatus.PAUSED),
            Mission.updated_at.desc(),
        )
        .limit(1)
    )
    row = result.first()
    if not row:
        return None
    mission_id, mission_type, settings, status = row
    try:
        mission_id = UUID(str(mission_id))
    except Exception:
        return None
    return mission_id, str(mission_type or ""), settings if isinstance(settings, dict) else None, status


def _extract_camera_fov(settings: dict | None) -> tuple[float, float]:
    if not settings:
        return _VISION_DEFAULT_CAMERA_HFOV_DEG, _VISION_DEFAULT_CAMERA_VFOV_DEG
    hfov = _parse_float(settings.get("camera_hfov_deg"))
    vfov = _parse_float(settings.get("camera_vfov_deg"))
    hfov = hfov if hfov and 10.0 <= hfov <= 170.0 else _VISION_DEFAULT_CAMERA_HFOV_DEG
    vfov = vfov if vfov and 10.0 <= vfov <= 170.0 else _VISION_DEFAULT_CAMERA_VFOV_DEG
    return hfov, vfov


def _analyze_snapshot_bytes_raw(image_bytes: bytes) -> tuple[list[VisionDetection], list[str]]:
    # Run YOLO once (COCO model) and do mission-specific filtering in Python.
    fd, tmp_path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    path = Path(tmp_path)
    try:
        path.write_bytes(image_bytes)
        detections, labels, _ = _run_analysis_for_path(
            path,
            VisionMediaSubject.PERSON,
            category=None,
            allow_heuristic_fallback=True,
        )
        return detections, labels
    finally:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


async def _store_snapshot_media_record(
    *,
    org_id: UUID,
    vehicle_id: UUID,
    mission_id: UUID | None,
    mission_type: str | None,
    subject_type: VisionMediaSubject,
    capture_reason: VisionCaptureReason,
    image_bytes: bytes,
    detections: list[VisionDetection],
    labels: list[str],
    plant_result: PlantAnalysisResult | None,
    metadata: dict | None,
) -> VisionMediaResponse:
    record_id = uuid4()
    now = datetime.now(timezone.utc)

    storage_root = _storage_root()
    storage_path = storage_root / f"{record_id}.jpg"
    storage_path.write_bytes(image_bytes)

    response = VisionMediaResponse(
        id=record_id,
        organization_id=org_id,
        vehicle_id=vehicle_id,
        mission_id=mission_id,
        mission_type=mission_type,
        subject_type=subject_type,
        capture_reason=capture_reason,
        media_type=VisionMediaType.IMAGE,
        category=(labels[0] if labels else subject_type.value),
        labels=list(labels),
        tags=[],
        notes=None,
        metadata=metadata or None,
        original_filename="snapshot.jpg",
        content_type="image/jpeg",
        size_bytes=len(image_bytes),
        storage_path=str(storage_path),
        analysis_status=VisionAnalysisStatus.COMPLETED,
        review_status=VisionReviewStatus.UNREVIEWED,
        detections=detections,
        plant_result=plant_result,
        reviewed_by=None,
        reviewed_at=None,
        analyzed_at=now,
        deleted_at=None,
        created_at=now,
        updated_at=now,
    )

    payload = {
        **response.model_dump(mode="json"),
        "detections": [d.model_dump(mode="json") for d in detections],
        "plant_result": plant_result.model_dump(mode="json") if plant_result else None,
        "analysis_status": VisionAnalysisStatus.COMPLETED.value,
        "analyzed_at": now.isoformat(),
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    await _collection().insert_one(payload)
    return response


async def _vehicle_mission_vision_monitor_loop(org_id: UUID, vehicle_id: UUID) -> None:
    last_plant_check_at = 0.0
    try:
        while True:
            try:
                session = await get_direct_postgres_session()
                async with session as db:
                    info = await _resolve_vehicle_active_mission_info(db, org_id, vehicle_id)
                    if not info:
                        return
                    mission_id, mission_type, mission_settings, status = info
                    if status not in {MissionStatus.IN_PROGRESS, MissionStatus.PAUSED}:
                        return

                    mission_type = (mission_type or "").strip()
                    if mission_type not in {
                        "cattle_surveillance",
                        "crop_surveillance",
                        "farm_surveillance",
                        "farm_security",
                    }:
                        await asyncio.sleep(_VISION_MISSION_MONITOR_INTERVAL_S)
                        continue

                    # Get stream url
                    from backend.services.fleet.service import get_vehicle  # local import
                    vehicle = await get_vehicle(db, org_id, vehicle_id, user=None)
                    stream_url = str(vehicle.stream_url or "").strip() if hasattr(vehicle, "stream_url") else ""
                    if not stream_url:
                        await asyncio.sleep(_VISION_MISSION_MONITOR_INTERVAL_S)
                        continue

                    # Latest telemetry (for geo estimation)
                    from backend.services.telemetry.service import get_latest_snapshot  # local import
                    telemetry = await get_latest_snapshot(str(vehicle_id))
                    t_lat = _parse_float((telemetry or {}).get("lat"))
                    t_lng = _parse_float((telemetry or {}).get("lng"))
                    t_alt = _parse_float((telemetry or {}).get("alt"))
                    t_heading = _parse_float((telemetry or {}).get("heading"))

                    image_bytes: bytes | None = None
                    image_size: tuple[int, int] | None = None
                    detections_raw: list[VisionDetection] = []
                    labels_raw: list[str] = []

                    # Prefer continuous live processor (OpenCV capture + YOLO inference).
                    try:
                        proc = _ensure_live_processor(vehicle_id, stream_url)
                        sample = proc.wait_latest(timeout_s=0.75)
                        if sample and sample.jpeg_bytes:
                            image_bytes = sample.jpeg_bytes
                            if sample.image_width and sample.image_height:
                                image_size = (int(sample.image_width), int(sample.image_height))
                            detections_raw = list(sample.detections or [])
                            labels_raw = list(sample.labels or [])
                    except Exception:
                        # Fall back to snapshot polling if the live processor cannot start.
                        image_bytes = None

                    if image_bytes is None:
                        snapshot_url = _snapshot_url_from_stream_url(stream_url)
                        image_bytes = await asyncio.to_thread(_fetch_snapshot_bytes, snapshot_url)
                        image_size = await asyncio.to_thread(_try_get_image_size, image_bytes)
                        detections_raw, labels_raw = await asyncio.to_thread(_analyze_snapshot_bytes_raw, image_bytes)

                    hfov, vfov = _extract_camera_fov(mission_settings)
                    polygon = _normalize_polygon((mission_settings or {}).get("geofence_polygon") or (mission_settings or {}).get("geofence"))

                    def _zone_state_for_point(lat: float, lng: float) -> str | None:
                        if not polygon:
                            return None
                        return "inside" if _point_in_polygon(lat, lng, polygon) else "outside"

                    # ── Farm security: person in restricted zone ──
                    if mission_type == "farm_security":
                        persons = [d for d in detections_raw if _is_person_detection(d)]
                        if persons:
                            det = next((d for d in persons if d.bbox and image_size), persons[0])
                            est = None
                            if image_size and det.bbox and t_lat is not None and t_lng is not None and t_alt is not None and t_heading is not None:
                                est = _estimate_object_lat_lng_from_bbox(
                                    vehicle_lat=t_lat,
                                    vehicle_lng=t_lng,
                                    altitude_m=max(0.5, min(5000.0, t_alt)),
                                    heading_deg=t_heading,
                                    bbox=det.bbox,
                                    image_width=image_size[0],
                                    image_height=image_size[1],
                                    hfov_deg=hfov,
                                    vfov_deg=vfov,
                                )
                            point_lat, point_lng = (est if est else (t_lat, t_lng)) if t_lat is not None and t_lng is not None else (None, None)
                            if point_lat is not None and point_lng is not None:
                                zone_state = _zone_state_for_point(point_lat, point_lng) or "inside"
                                if zone_state == "inside":
                                    if await _dedupe_allow(
                                        f"aero:vision:dedupe:person:{org_id}:{vehicle_id}",
                                        _VISION_MISSION_ALERT_DEDUPE_S,
                                    ):
                                        metadata = {
                                            "gps": {"lat": point_lat, "lng": point_lng, "alt": t_alt, "heading": t_heading},
                                            "zone_state": "inside",
                                            "alert_message": "Person detected in restricted zone.",
                                            "mission_type": mission_type,
                                        }
                                        record = await _store_snapshot_media_record(
                                            org_id=org_id,
                                            vehicle_id=vehicle_id,
                                            mission_id=mission_id,
                                            mission_type=mission_type,
                                            subject_type=VisionMediaSubject.PERSON,
                                            capture_reason=VisionCaptureReason.PERSON_RESTRICTED_ZONE,
                                            image_bytes=image_bytes,
                                            detections=persons,
                                            labels=["person"],
                                            plant_result=None,
                                            metadata=metadata,
                                        )
                                        await _emit_detection_alerts(db, org_id, record, persons, None)
                                        await db.commit()

                    # ── Cattle surveillance: animal outside zone ──
                    if mission_type in {"cattle_surveillance", "farm_surveillance"}:
                        animals = [d for d in detections_raw if _is_animal_detection(d)]
                        if animals and (polygon is not None):
                            triggered_det = None
                            triggered_point = None
                            for det in animals:
                                if not (image_size and det.bbox and t_lat is not None and t_lng is not None and t_alt is not None and t_heading is not None):
                                    continue
                                est = _estimate_object_lat_lng_from_bbox(
                                    vehicle_lat=t_lat,
                                    vehicle_lng=t_lng,
                                    altitude_m=max(0.5, min(5000.0, t_alt)),
                                    heading_deg=t_heading,
                                    bbox=det.bbox,
                                    image_width=image_size[0],
                                    image_height=image_size[1],
                                    hfov_deg=hfov,
                                    vfov_deg=vfov,
                                )
                                if not est:
                                    continue
                                zone = _zone_state_for_point(est[0], est[1])
                                if zone == "outside":
                                    triggered_det = det
                                    triggered_point = est
                                    break
                            if triggered_det and triggered_point:
                                if await _dedupe_allow(
                                    f"aero:vision:dedupe:animal:{org_id}:{vehicle_id}",
                                    _VISION_MISSION_ALERT_DEDUPE_S,
                                ):
                                    label = str(triggered_det.label or "animal").strip().lower() or "animal"
                                    metadata = {
                                        "gps": {"lat": triggered_point[0], "lng": triggered_point[1], "alt": t_alt, "heading": t_heading},
                                        "zone_state": "outside",
                                        "alert_message": f"{label.title()} detected outside the selected zone.",
                                        "mission_type": mission_type,
                                    }
                                    record = await _store_snapshot_media_record(
                                        org_id=org_id,
                                        vehicle_id=vehicle_id,
                                        mission_id=mission_id,
                                        mission_type=mission_type,
                                        subject_type=VisionMediaSubject.ANIMAL,
                                        capture_reason=VisionCaptureReason.ANIMAL_GEOFENCE,
                                        image_bytes=image_bytes,
                                        detections=animals,
                                        labels=sorted({str(d.label).lower() for d in animals if d.label}),
                                        plant_result=None,
                                        metadata=metadata,
                                    )
                                    await _emit_detection_alerts(db, org_id, record, animals, None)
                                    await db.commit()

                    # ── Crop surveillance: plant health (Plant.id when configured) ──
                    if mission_type in {"crop_surveillance", "farm_surveillance"}:
                        now_ts = asyncio.get_running_loop().time()
                        if now_ts - last_plant_check_at >= _VISION_MISSION_PLANT_INTERVAL_S and _plant_id_enabled():
                            last_plant_check_at = now_ts
                            try:
                                raw = await asyncio.to_thread(_call_plant_id_api, image_bytes)
                                plant_result, compact = _plant_result_from_plant_id(raw or {}) if isinstance(raw, dict) else (None, None)
                            except Exception:
                                plant_result, compact = None, None

                            if plant_result and plant_result.health_status == "unhealthy":
                                if await _dedupe_allow(
                                    f"aero:vision:dedupe:plant:{org_id}:{vehicle_id}",
                                    max(_VISION_MISSION_ALERT_DEDUPE_S, int(_VISION_MISSION_PLANT_INTERVAL_S)),
                                ):
                                    if t_lat is not None and t_lng is not None:
                                        gps_meta = {"lat": t_lat, "lng": t_lng, "alt": t_alt, "heading": t_heading}
                                    else:
                                        gps_meta = None
                                    metadata = {
                                        **({"gps": gps_meta} if gps_meta else {}),
                                        "alert_message": "Plant health flagged for review.",
                                        "mission_type": mission_type,
                                        **({"plant_id": compact} if compact else {}),
                                    }
                                    record = await _store_snapshot_media_record(
                                        org_id=org_id,
                                        vehicle_id=vehicle_id,
                                        mission_id=mission_id,
                                        mission_type=mission_type,
                                        subject_type=VisionMediaSubject.PLANT,
                                        capture_reason=VisionCaptureReason.PLANT_TRIGGER,
                                        image_bytes=image_bytes,
                                        detections=[],
                                        labels=[plant_result.disease] if plant_result.disease else ["plant"],
                                        plant_result=plant_result,
                                        metadata=metadata,
                                    )
                                    await _emit_detection_alerts(db, org_id, record, [], plant_result)
                                    await db.commit()

            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Vision mission monitor iteration failed", exc_info=True)

            await asyncio.sleep(_VISION_MISSION_MONITOR_INTERVAL_S)
    except asyncio.CancelledError:
        return
    finally:
        key = f"{org_id}:{vehicle_id}"
        async with _VISION_MISSION_MONITOR_LOCK:
            task = _VISION_MISSION_MONITOR_TASKS.get(key)
            if task is not None and task.done():
                _VISION_MISSION_MONITOR_TASKS.pop(key, None)


def _is_fire_label(label: str) -> bool:
    value = str(label or "").strip().lower()
    if not value:
        return False
    return any(hint in value for hint in FIRE_LABEL_HINTS)


def _select_model_path(subject_type: VisionMediaSubject) -> str | None:
    """Select the YOLO model path for a given subject.

    - person/animal: prefer COCO override
    - fire: require fire override (COCO/default models typically cannot detect fire)
    - everything else: fall back to default model path
    """

    settings = get_base_settings()
    if subject_type in {VisionMediaSubject.ALL, VisionMediaSubject.PERSON, VisionMediaSubject.ANIMAL}:
        return settings.VISION_MODEL_PATH_COCO or settings.VISION_MODEL_PATH
    if subject_type == VisionMediaSubject.FIRE:
        return settings.VISION_MODEL_PATH_FIRE
    return settings.VISION_MODEL_PATH


def _plant_id_enabled() -> bool:
    settings = get_base_settings()
    return bool(settings.PLANT_ID_API_URL and settings.PLANT_ID_API_KEY)


def _call_plant_id_api(image_bytes: bytes) -> dict | None:
    """Call Plant.id identify API.

    This is best-effort and intentionally tolerant of schema differences between
    Plant.id API versions. Failures should not break the overall vision pipeline.
    """

    settings = get_base_settings()
    if not (settings.PLANT_ID_API_URL and settings.PLANT_ID_API_KEY):
        return None

    # Plant.id commonly expects base64-encoded image(s) in JSON.
    encoded = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "images": [encoded],
        "plant_language": settings.PLANT_ID_LANGUAGE or "en",
        # Request health assessment when supported; ignored by APIs that don't recognize it.
        "health": "auto",
    }

    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        # Plant.id uses Api-Key header in common examples.
        "Api-Key": str(settings.PLANT_ID_API_KEY),
    }

    req = urllib.request.Request(str(settings.PLANT_ID_API_URL), data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=float(settings.PLANT_ID_TIMEOUT_S)) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            _ = exc.read()
        except Exception:
            pass
        return None
    except Exception:
        return None

    if not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _plant_result_from_plant_id(response: dict) -> tuple[PlantAnalysisResult | None, dict | None]:
    """Derive PlantAnalysisResult + compact metadata from a Plant.id response."""

    # Plant.id responses vary by version; normalize best-effort.
    root = response.get("result") if isinstance(response.get("result"), dict) else response

    def _as_list(value: object) -> list:
        return value if isinstance(value, list) else []

    def _as_dict(value: object) -> dict:
        return value if isinstance(value, dict) else {}

    suggestions_raw = _as_list(root.get("suggestions"))
    health_raw = _as_dict(root.get("health_assessment") or root.get("healthAssessment") or {})

    top_suggestions: list[str] = []
    top_probability: float | None = None
    for item in suggestions_raw[:5]:
        if not isinstance(item, dict):
            continue
        name = item.get("plant_name") or item.get("name") or item.get("plantName")
        if isinstance(name, str) and name.strip():
            top_suggestions.append(name.strip())
        prob = item.get("probability") or item.get("confidence")
        try:
            prob_f = float(prob)
        except Exception:
            prob_f = None
        if prob_f is not None and (top_probability is None or prob_f > top_probability):
            top_probability = prob_f

    diseases_raw = _as_list(health_raw.get("diseases"))
    disease_name: str | None = None
    disease_probability: float | None = None
    for dis in diseases_raw:
        if not isinstance(dis, dict):
            continue
        name = dis.get("name") or dis.get("disease") or dis.get("title")
        try:
            prob_f = float(dis.get("probability") or dis.get("confidence") or 0.0)
        except Exception:
            prob_f = 0.0
        if isinstance(name, str) and name.strip() and (disease_probability is None or prob_f > disease_probability):
            disease_name = name.strip()
            disease_probability = prob_f

    is_healthy = health_raw.get("is_healthy")
    if is_healthy is None:
        is_healthy = health_raw.get("isHealthy")

    result = PlantAnalysisResult(
        disease=disease_name,
        health_status=(
            "unhealthy"
            if disease_name
            else ("healthy" if bool(is_healthy) else "review_required")
        ),
        severity=("high" if disease_name else "info"),
        confidence=disease_probability if disease_name else top_probability,
        suggestions=(
            [
                *( [f"Possible issue: {disease_name}"] if disease_name else [] ),
                *([f"Top suggestion: {name}" for name in top_suggestions[:3]]),
            ]
            or ["Review the crop manually or run a configured plant model."]
        ),
    )

    compact = {
        "provider": "plant.id",
        "suggestions": top_suggestions[:5],
        "top_probability": top_probability,
        "disease": disease_name,
        "disease_probability": disease_probability,
        "is_healthy": bool(is_healthy) if is_healthy is not None else None,
    }
    return result, compact


def _storage_root() -> Path:
    settings = get_base_settings()
    root = Path(settings.VISION_STORAGE_DIR)
    if not root.is_absolute():
        root = Path(__file__).resolve().parents[3] / root
    root.mkdir(parents=True, exist_ok=True)
    return root


def _point_in_polygon(lat: float, lng: float, polygon: list[list[float]]) -> bool:
    n = len(polygon)
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i][0], polygon[i][1]
        yj, xj = polygon[j][0], polygon[j][1]
        if ((yi > lat) != (yj > lat)) and (lng < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _normalize_polygon(raw: object) -> list[list[float]] | None:
    if not isinstance(raw, list) or len(raw) < 3:
        return None

    polygon: list[list[float]] = []
    for item in raw:
        if isinstance(item, dict) and "lat" in item and "lng" in item:
            try:
                polygon.append([float(item["lat"]), float(item["lng"])])
            except Exception:
                return None
            continue
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                polygon.append([float(item[0]), float(item[1])])
            except Exception:
                return None
            continue
        return None

    return polygon if len(polygon) >= 3 else None


def _extract_capture_lat_lng(metadata: dict | None) -> tuple[float, float] | None:
    if not metadata:
        return None
    gps = metadata.get("gps")
    if not isinstance(gps, dict):
        return None
    try:
        lat = float(gps.get("lat"))
        lng = float(gps.get("lng"))
    except Exception:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None
    return lat, lng


async def _resolve_mission_geofence_polygon(db: AsyncSession, org_id: UUID, mission_id: UUID) -> list[list[float]] | None:
    result = await db.execute(
        select(Mission.settings).where(Mission.id == mission_id, Mission.organization_id == org_id)
    )
    settings = result.scalar_one_or_none()
    if not isinstance(settings, dict):
        return None
    raw = settings.get("geofence_polygon") or settings.get("geofence")
    return _normalize_polygon(raw)


async def _resolve_vehicle_active_geofence_polygon(db: AsyncSession, org_id: UUID, vehicle_id: UUID) -> list[list[float]] | None:
    result = await db.execute(
        select(Mission.settings)
        .join(MissionAssignment, MissionAssignment.mission_id == Mission.id)
        .where(
            Mission.organization_id == org_id,
            MissionAssignment.vehicle_id == vehicle_id,
            MissionAssignment.active.is_(True),
        )
        .order_by(Mission.updated_at.desc())
        .limit(1)
    )
    settings = result.scalar_one_or_none()
    if not isinstance(settings, dict):
        return None
    raw = settings.get("geofence_polygon") or settings.get("geofence")
    return _normalize_polygon(raw)


def _collection():
    return get_mongo_db()[VISION_COLLECTION]


def _parse_list_value(raw: str | None) -> list[str]:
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


def _parse_dict_value(raw: str | None) -> dict | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _as_response(document: dict) -> VisionMediaResponse:
    return VisionMediaResponse.model_validate(document)


def _default_category(subject_type: VisionMediaSubject, category: str | None) -> str:
    return category or subject_type.value


def _media_path_for(storage_path: str) -> Path:
    return Path(storage_path)


def _pick_extension(filename: str | None, media_type: VisionMediaType) -> str:
    if filename:
        suffix = Path(filename).suffix
        if suffix:
            return suffix.lower()
    return ".mp4" if media_type == VisionMediaType.VIDEO else ".jpg"


def _derive_plant_result(detections: list[VisionDetection], subject_type: VisionMediaSubject) -> PlantAnalysisResult | None:
    if not detections:
        if subject_type == VisionMediaSubject.PLANT:
            return PlantAnalysisResult(
                health_status="review_required",
                suggestions=["Review the crop manually or run a configured plant model."],
                severity="info",
            )
        return None

    labels = [d.label.lower() for d in detections if d.label]
    if any("healthy" in label for label in labels):
        return PlantAnalysisResult(
            health_status="healthy",
            suggestions=["Continue monitoring on the next pass."],
            severity="info",
            confidence=max((d.confidence for d in detections), default=None),
        )

    disease_labels = [label for label in labels if any(token in label for token in ("disease", "blight", "rust", "mildew", "rot"))]
    if disease_labels:
        disease = disease_labels[0]
        return PlantAnalysisResult(
            disease=disease,
            health_status="unhealthy",
            severity="high",
            suggestions=["Inspect the affected area.", "Isolate if the disease is spreading.", "Request agronomist review."],
            confidence=max((d.confidence for d in detections), default=None),
        )

    if subject_type == VisionMediaSubject.PLANT:
        return PlantAnalysisResult(
            health_status="review_required",
            suggestions=["The model found plant-like content; verify the category manually."],
            severity="info",
            confidence=max((d.confidence for d in detections), default=None),
        )

    return None


def _heuristic_detections(subject_type: VisionMediaSubject, category: str | None = None) -> list[VisionDetection]:
    # Heuristics are intentionally conservative: they should never generate
    # person/animal/fire detections because those can trigger critical alerts.
    if subject_type != VisionMediaSubject.PLANT:
        return []

    label = category or subject_type.value
    return [VisionDetection(label=label, confidence=0.55, bbox=None, metadata={"mode": "heuristic"})]


@lru_cache(maxsize=4)
def _get_yolo_model(model_path: str, device: str | None):
    try:
        from ultralytics import YOLO
    except Exception as exc:
        raise RuntimeError(f"Ultralytics is not available: {exc}") from exc
    return YOLO(model_path)


def _run_analysis_for_path(
    source_path: Path,
    subject_type: VisionMediaSubject,
    *,
    category: str | None = None,
    allow_heuristic_fallback: bool = True,
) -> tuple[list[VisionDetection], list[str], PlantAnalysisResult | None]:
    settings = get_base_settings()
    model = None
    model_path = _select_model_path(subject_type)

    if model_path:
        try:
            model = _get_yolo_model(model_path, settings.VISION_MODEL_DEVICE)
        except Exception:
            if allow_heuristic_fallback:
                logger.warning("Falling back to heuristic vision analysis because the YOLO model could not be loaded", exc_info=True)
                model = None
            else:
                raise

    if model is None:
        if not allow_heuristic_fallback:
            return [], [], None
        detections = _heuristic_detections(subject_type, category)
        labels = [d.label for d in detections]
        return detections, labels, _derive_plant_result(detections, subject_type)

    if not source_path.exists():
        raise RuntimeError(f"Media file not found: {source_path}")

    try:
        results = model.predict(
            source=str(source_path),
            conf=float(settings.VISION_MODEL_CONFIDENCE),
            device=settings.VISION_MODEL_DEVICE,
            verbose=False,
        )
    except Exception as exc:
        logger.exception("YOLO analysis failed for %s", source_path)
        if allow_heuristic_fallback:
            detections = _heuristic_detections(subject_type, category)
            labels = [d.label for d in detections]
            return detections, labels, _derive_plant_result(detections, subject_type)
        raise RuntimeError(f"YOLO analysis failed: {exc}") from exc

    detections: list[VisionDetection] = []
    labels: list[str] = []
    for result in results:
        boxes = getattr(result, "boxes", None)
        if boxes is None:
            continue
        names = getattr(result, "names", {}) or {}
        for box in boxes:
            cls_id = int(getattr(box, "cls", [0])[0]) if getattr(box, "cls", None) is not None else 0
            label = str(names.get(cls_id, cls_id))
            confidence = float(getattr(box, "conf", [0.0])[0]) if getattr(box, "conf", None) is not None else 0.0
            coords = getattr(box, "xyxy", None)
            bbox = None
            if coords is not None:
                x1, y1, x2, y2 = [float(v) for v in coords[0].tolist()]
                bbox = BoundingBox(x=x1, y=y1, width=max(0.0, x2 - x1), height=max(0.0, y2 - y1), coordinate_space="pixel")
            detections.append(
                VisionDetection(
                    label=label,
                    confidence=max(0.0, min(1.0, confidence)),
                    bbox=bbox,
                    metadata={"class_id": cls_id, "source": "yolo"},
                )
            )
            labels.append(label)

    plant_result = _derive_plant_result(detections, subject_type)
    return detections, sorted(set(labels)), plant_result


def _run_analysis(record: VisionMediaResponse) -> tuple[list[VisionDetection], list[str], PlantAnalysisResult | None]:
    return _run_analysis_for_path(Path(record.storage_path), record.subject_type, category=record.category)


def _is_allowed_private_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_unspecified
    )


def _resolve_host_ips(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        ip = ipaddress.ip_address(host)
        return [ip]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid stream_url") from exc

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        addr = info[4][0]
        try:
            ips.append(ipaddress.ip_address(addr))
        except ValueError:
            continue

    if not ips:
        raise HTTPException(status_code=400, detail="Invalid stream_url")

    # Deduplicate while preserving order.
    seen: set[str] = set()
    unique: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for ip in ips:
        key = str(ip)
        if key in seen:
            continue
        seen.add(key)
        unique.append(ip)
    return unique


def _snapshot_url_from_stream_url(stream_url: str) -> str:
    value = str(stream_url or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="Vehicle has no stream_url configured")

    if value.startswith("/"):
        raise HTTPException(status_code=400, detail="Live detections require an absolute http(s) stream_url")

    parsed = urlparse(value)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="Live detections require an http(s) stream_url (MJPEG)")

    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Invalid stream_url")

    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=400, detail="Invalid stream_url")

    # SSRF guard: only allow private/LAN targets (supports hostnames if they resolve to private IPs).
    ips = _resolve_host_ips(host)
    if not all(_is_allowed_private_ip(ip) for ip in ips):
        raise HTTPException(status_code=400, detail="stream_url host is not allowed")

    path = parsed.path or ""
    if path.endswith("/snapshot.jpg"):
        snapshot_path = path
    elif path.endswith("/mjpeg"):
        snapshot_path = path[: -len("/mjpeg")] + "/snapshot.jpg"
    else:
        # Default to the edge-agent snapshot endpoint at the same origin.
        snapshot_path = "/snapshot.jpg"

    snapshot = parsed._replace(path=snapshot_path)
    return urlunparse(snapshot)


def _fetch_snapshot_bytes(snapshot_url: str, *, timeout_s: float = 5.0, max_bytes: int = 5_000_000) -> bytes:
    req = urllib.request.Request(
        snapshot_url,
        headers={"User-Agent": "aerocommand-vision"},
        method="GET",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            cl = resp.headers.get("Content-Length")
            if cl is not None:
                try:
                    if int(cl) > max_bytes:
                        raise HTTPException(status_code=413, detail="Camera snapshot is too large")
                except ValueError:
                    pass

            data = resp.read(max_bytes + 1)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Unable to fetch camera snapshot") from exc

    if not data:
        raise HTTPException(status_code=502, detail="Empty camera snapshot")
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail="Camera snapshot is too large")
    return data


def _try_get_image_size(image_bytes: bytes) -> tuple[int, int] | None:
    try:
        from PIL import Image  # pillow is commonly present via ultralytics/torch stacks

        with Image.open(BytesIO(image_bytes)) as im:
            w, h = im.size
            if w > 0 and h > 0:
                return int(w), int(h)
    except Exception:
        return None
    return None


def _analyze_snapshot_bytes(
    image_bytes: bytes,
    *,
    subject_type: VisionMediaSubject,
    category: str | None,
) -> tuple[list[VisionDetection], list[str]]:
    fd, tmp_path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    path = Path(tmp_path)
    try:
        path.write_bytes(image_bytes)
        detections, labels, _ = _run_analysis_for_path(
            path,
            subject_type,
            category=category,
            allow_heuristic_fallback=True,
        )
    finally:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass

    if subject_type == VisionMediaSubject.ANIMAL:
        filtered: list[VisionDetection] = []
        for det in detections:
            label = str(det.label or "").strip().lower()
            if label and label in ANIMAL_LABELS:
                filtered.append(det)
        detections = filtered
        labels = sorted({d.label for d in detections if d.label})

    return detections, labels


async def get_live_vehicle_detections(
    db: AsyncSession,
    org_id: UUID,
    vehicle_id: UUID,
    *,
    user: dict | None,
    subject_type: VisionMediaSubject = VisionMediaSubject.ANIMAL,
    category: str | None = None,
) -> VisionLiveDetectionsResponse:
    from backend.services.fleet.service import get_vehicle  # local import to avoid service import cycles

    vehicle = await get_vehicle(db, org_id, vehicle_id, user=user)
    if not vehicle.stream_url:
        raise HTTPException(status_code=400, detail="Vehicle has no stream_url configured")

    # Continuous mode supports COCO-style object detections with dynamic filtering.
    if subject_type in {VisionMediaSubject.ALL, VisionMediaSubject.ANIMAL, VisionMediaSubject.PERSON}:
        proc = _ensure_live_processor(vehicle_id, vehicle.stream_url)
        sample = proc.wait_latest(timeout_s=_VISION_LIVE_WAIT_FIRST_RESULT_S)

        detections_all = list(sample.detections or [])
        detections = _filter_detections_for_subject(detections_all, subject_type)
        labels = sorted({str(d.label) for d in detections if d.label})

        captured_at = sample.captured_at or datetime.now(timezone.utc)
        return VisionLiveDetectionsResponse(
            vehicle_id=vehicle_id,
            subject_type=subject_type,
            captured_at=captured_at,
            image_width=sample.image_width,
            image_height=sample.image_height,
            labels=labels,
            detections=detections,
            model=sample.model,
            reason=sample.reason,
        )

    # Legacy snapshot-based path for subjects that are not supported by the live COCO stream.
    snapshot_url = _snapshot_url_from_stream_url(vehicle.stream_url)
    image_bytes = await asyncio.to_thread(_fetch_snapshot_bytes, snapshot_url)
    image_size = await asyncio.to_thread(_try_get_image_size, image_bytes)
    detections, labels = await asyncio.to_thread(
        _analyze_snapshot_bytes,
        image_bytes,
        subject_type=subject_type,
        category=category,
    )

    model_path = _select_model_path(subject_type)
    model_name = os.path.basename(model_path) if model_path else None
    reason = None
    if not model_path:
        reason = "No YOLO model configured for this subject type"

    return VisionLiveDetectionsResponse(
        vehicle_id=vehicle_id,
        subject_type=subject_type,
        captured_at=datetime.now(timezone.utc),
        image_width=image_size[0] if image_size else None,
        image_height=image_size[1] if image_size else None,
        labels=labels,
        detections=detections,
        model=model_name,
        reason=reason,
    )


async def store_uploaded_media(
    *,
    org_id: UUID,
    file: UploadFile,
    media: VisionMediaCreate,
    metadata: dict | None = None,
    captured_by: str | None = None,
) -> VisionMediaResponse:
    if not file.filename:
        raise HTTPException(status_code=400, detail="File name is required")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    record_id = uuid4()
    now = datetime.now(timezone.utc)
    suffix = _pick_extension(file.filename, media.media_type)
    storage_root = _storage_root()
    storage_path = storage_root / f"{record_id}{suffix}"
    storage_path.write_bytes(content)

    merged_metadata = dict(media.metadata or {})
    if metadata:
        merged_metadata.update(metadata)
    if captured_by:
        merged_metadata.setdefault("captured_by", captured_by)
    merged_metadata.setdefault("source_filename", file.filename)

    response = VisionMediaResponse(
        id=record_id,
        organization_id=org_id,
        vehicle_id=media.vehicle_id,
        mission_id=media.mission_id,
        mission_type=media.mission_type,
        subject_type=media.subject_type,
        capture_reason=media.capture_reason,
        media_type=media.media_type,
        category=_default_category(media.subject_type, media.category),
        labels=list(media.labels),
        tags=list(media.tags),
        notes=media.notes,
        metadata=merged_metadata or None,
        original_filename=file.filename,
        content_type=file.content_type or "application/octet-stream",
        size_bytes=len(content),
        storage_path=str(storage_path),
        analysis_status=VisionAnalysisStatus.PENDING,
        review_status=VisionReviewStatus.UNREVIEWED,
        detections=[],
        plant_result=None,
        reviewed_by=None,
        reviewed_at=None,
        analyzed_at=None,
        deleted_at=None,
        created_at=now,
        updated_at=now,
    )

    await _collection().insert_one(response.model_dump(mode="json"))
    return response


async def inspect_media_capture(
    *,
    file: UploadFile,
    subject_type: VisionMediaSubject,
    capture_reason: VisionCaptureReason,
    category: str | None = None,
) -> VisionInspectResponse:
    if not file.filename:
        raise HTTPException(status_code=400, detail="File name is required")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    model_path = _select_model_path(subject_type)
    if not model_path:
        reason = "Vision model is not configured"
        if subject_type == VisionMediaSubject.FIRE:
            reason = "Fire YOLO model is not configured (VISION_MODEL_PATH_FIRE)"
        return VisionInspectResponse(
            capture_recommended=False,
            subject_type=subject_type,
            capture_reason=capture_reason,
            analysis_status=VisionAnalysisStatus.FAILED,
            model=None,
            reason=reason,
        )

    storage_root = _storage_root()
    suffix = _pick_extension(file.filename, VisionMediaType.IMAGE)
    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, dir=storage_root)
    temp_path = Path(temp_file.name)

    try:
        temp_file.write(content)
        temp_file.flush()
        temp_file.close()

        detections, labels, plant_result = await asyncio.to_thread(
            _run_analysis_for_path,
            temp_path,
            subject_type,
            category=category,
            allow_heuristic_fallback=False,
        )
        confidence = max((d.confidence for d in detections), default=None)

        labels_lower = [str(d.label or "").lower() for d in detections if d.label]
        has_any_detection = bool(detections)
        has_person = any(label == "person" or "person" in label for label in labels_lower)
        has_animal = any(label in ANIMAL_LABELS for label in labels_lower)
        has_fire = any(_is_fire_label(label) for label in labels_lower)

        if subject_type == VisionMediaSubject.PLANT:
            capture_recommended = has_any_detection
            reason = "plant-detections" if capture_recommended else "no-detections"
        elif subject_type == VisionMediaSubject.PERSON:
            capture_recommended = has_person
            reason = "person-detections" if capture_recommended else "no-person"
        elif subject_type == VisionMediaSubject.ANIMAL:
            capture_recommended = has_animal
            reason = "animal-detections" if capture_recommended else "no-animal"
        elif subject_type == VisionMediaSubject.FIRE:
            capture_recommended = has_fire
            reason = "fire-detections" if capture_recommended else "no-fire"
        else:
            capture_recommended = has_any_detection
            reason = "detections" if capture_recommended else "no-detections"
        return VisionInspectResponse(
            capture_recommended=capture_recommended,
            subject_type=subject_type,
            capture_reason=capture_reason,
            analysis_status=VisionAnalysisStatus.COMPLETED,
            labels=labels,
            detections=detections,
            plant_result=plant_result,
            confidence=confidence,
            model=model_path,
            reason=reason,
        )
    except Exception as exc:
        logger.warning("Vision capture inspection failed: %s", exc)
        return VisionInspectResponse(
            capture_recommended=False,
            subject_type=subject_type,
            capture_reason=capture_reason,
            analysis_status=VisionAnalysisStatus.FAILED,
            model=model_path,
            reason=str(exc),
        )
    finally:
        try:
            temp_file.close()
        except Exception:
            pass
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass


async def list_media(
    org_id: UUID,
    *,
    category: str | None = None,
    subject_type: VisionMediaSubject | None = None,
    analysis_status: VisionAnalysisStatus | None = None,
    mission_id: UUID | None = None,
    include_deleted: bool = False,
    limit: int = 100,
) -> VisionMediaListResponse:
    query: dict[str, object] = {"organization_id": str(org_id)}
    if not include_deleted:
        query["deleted_at"] = None
    if category:
        query["category"] = category
    if subject_type:
        query["subject_type"] = subject_type.value
    if analysis_status:
        query["analysis_status"] = analysis_status.value
    if mission_id:
        query["mission_id"] = str(mission_id)

    collection = _collection()
    cursor = collection.find(query).sort("created_at", -1).limit(limit)
    documents = [doc async for doc in cursor]
    total = await collection.count_documents(query)
    return VisionMediaListResponse(items=[_as_response(doc) for doc in documents], total=total)


async def get_media(org_id: UUID, media_id: UUID, *, include_deleted: bool = False) -> VisionMediaResponse:
    query: dict[str, object] = {"id": str(media_id), "organization_id": str(org_id)}
    if not include_deleted:
        query["deleted_at"] = None
    document = await _collection().find_one(query)
    if not document:
        raise HTTPException(status_code=404, detail="Media not found")
    return _as_response(document)


async def update_media(
    org_id: UUID,
    media_id: UUID,
    data: VisionMediaUpdate,
    *,
    reviewed_by: str | None = None,
) -> VisionMediaResponse:
    payload = data.model_dump(exclude_unset=True, mode="json")
    if not payload:
        return await get_media(org_id, media_id)

    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    if "review_status" in payload and reviewed_by:
        payload["reviewed_by"] = reviewed_by
        payload.setdefault("reviewed_at", datetime.now(timezone.utc).isoformat())

    result = await _collection().update_one(
        {"id": str(media_id), "organization_id": str(org_id), "deleted_at": None},
        {"$set": payload},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Media not found")
    return await get_media(org_id, media_id)


async def delete_media(org_id: UUID, media_id: UUID, *, deleted_by: str | None = None) -> VisionMediaResponse:
    record = await get_media(org_id, media_id)
    storage_path = _media_path_for(record.storage_path)
    if storage_path.exists():
        try:
            storage_path.unlink()
        except Exception:
            logger.warning("Failed to delete media file: %s", storage_path, exc_info=True)

    update = {
        "deleted_at": datetime.now(timezone.utc).isoformat(),
        "review_status": VisionReviewStatus.DELETED.value,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if deleted_by:
        update["reviewed_by"] = deleted_by

    await _collection().update_one(
        {"id": str(media_id), "organization_id": str(org_id)},
        {"$set": update},
    )
    return await get_media(org_id, media_id, include_deleted=True)


async def _emit_detection_alerts(
    db: AsyncSession,
    org_id: UUID,
    record: VisionMediaResponse,
    detections: list[VisionDetection],
    plant_result: PlantAnalysisResult | None,
) -> None:
    labels = [d.label.lower() for d in detections if d.label]
    metadata = record.metadata or {}

    zone_state = str(metadata.get("zone_state") or "").lower() or None

    has_fire = any(_is_fire_label(label) for label in labels)
    if (record.subject_type == VisionMediaSubject.FIRE or record.capture_reason == VisionCaptureReason.FIRE_ALERT or has_fire) and has_fire:
        title = "Fire/smoke detected"
        alert = await create_alert(
            db,
            org_id,
            AlertCreate(
                vehicle_id=record.vehicle_id,
                severity=AlertSeverity.CRITICAL,
                category=AlertCategory.SENSOR,
                title=title,
                message=metadata.get("alert_message") or "Potential fire or smoke detected.",
                metadata={
                    "media_id": str(record.id),
                    "mission_id": str(record.mission_id) if record.mission_id else None,
                    "capture_reason": record.capture_reason.value,
                    "subject_type": record.subject_type.value,
                    "zone_state": zone_state,
                },
            ),
        )
        await ws_manager.broadcast_alert(str(org_id), alert.model_dump(mode="json"))
        return

    if (record.subject_type == VisionMediaSubject.PERSON or "person" in labels or record.capture_reason == VisionCaptureReason.PERSON_RESTRICTED_ZONE) and zone_state == "inside":
        alert = await create_alert(
            db,
            org_id,
            AlertCreate(
                vehicle_id=record.vehicle_id,
                severity=AlertSeverity.CRITICAL,
                category=AlertCategory.GEOFENCE,
                title="Person detected in restricted zone",
                message=metadata.get("alert_message") or "Person detected in a restricted zone.",
                metadata={
                    "media_id": str(record.id),
                    "mission_id": str(record.mission_id) if record.mission_id else None,
                    "capture_reason": record.capture_reason.value,
                    "subject_type": record.subject_type.value,
                    "zone_state": zone_state,
                },
            ),
        )
        await ws_manager.broadcast_alert(str(org_id), alert.model_dump(mode="json"))
        return

    if (record.subject_type == VisionMediaSubject.ANIMAL or any(label in ANIMAL_LABELS for label in labels) or record.capture_reason == VisionCaptureReason.ANIMAL_GEOFENCE) and zone_state == "outside":
        label = next((d.label for d in detections if d.label), record.category or "animal")
        alert = await create_alert(
            db,
            org_id,
            AlertCreate(
                vehicle_id=record.vehicle_id,
                severity=AlertSeverity.CRITICAL,
                category=AlertCategory.GEOFENCE,
                title=f"{label.title()} outside fence",
                message=metadata.get("alert_message") or f"{label.title()} detected outside fence.",
                metadata={
                    "media_id": str(record.id),
                    "mission_id": str(record.mission_id) if record.mission_id else None,
                    "capture_reason": record.capture_reason.value,
                    "subject_type": record.subject_type.value,
                    "zone_state": zone_state,
                },
            ),
        )
        await ws_manager.broadcast_alert(str(org_id), alert.model_dump(mode="json"))
        return

    if plant_result and plant_result.health_status in {"unhealthy", "review_required"} and (plant_result.disease or record.subject_type == VisionMediaSubject.PLANT):
        alert = await create_alert(
            db,
            org_id,
            AlertCreate(
                vehicle_id=record.vehicle_id,
                severity=AlertSeverity.WARNING,
                category=AlertCategory.SENSOR,
                title=f"Plant review required{f': {plant_result.disease}' if plant_result.disease else ''}",
                message=metadata.get("alert_message") or "Plant image flagged for manual review.",
                metadata={
                    "media_id": str(record.id),
                    "mission_id": str(record.mission_id) if record.mission_id else None,
                    "capture_reason": record.capture_reason.value,
                    "subject_type": record.subject_type.value,
                    "disease": plant_result.disease,
                    "health_status": plant_result.health_status,
                },
            ),
        )
        await ws_manager.broadcast_alert(str(org_id), alert.model_dump(mode="json"))


async def analyze_media_item(
    db: AsyncSession,
    org_id: UUID,
    media_id: UUID,
    *,
    force: bool = False,
) -> VisionMediaResponse:
    record = await get_media(org_id, media_id)
    if record.analysis_status == VisionAnalysisStatus.COMPLETED and not force:
        return record

    await update_media(
        org_id,
        media_id,
        VisionMediaUpdate(analysis_status=VisionAnalysisStatus.PROCESSING),
    )

    try:
        detections, labels, plant_result = await asyncio.to_thread(_run_analysis, record)
        analysis_status = VisionAnalysisStatus.COMPLETED
        selected_model = _select_model_path(record.subject_type)
        heuristic_only = bool(detections) and all((d.metadata or {}).get("mode") == "heuristic" for d in detections)
        summary = {
            "labels": labels,
            "detection_count": len(detections),
            "model": "heuristic" if (heuristic_only or not selected_model) else selected_model,
        }

        plant_id_compact: dict | None = None

        if record.subject_type == VisionMediaSubject.PLANT and record.media_type == VisionMediaType.IMAGE and _plant_id_enabled():
            try:
                image_bytes = _media_path_for(record.storage_path).read_bytes()
                plant_id_raw = await asyncio.to_thread(_call_plant_id_api, image_bytes)
                if isinstance(plant_id_raw, dict):
                    plant_id_result, compact = _plant_result_from_plant_id(plant_id_raw)
                    if plant_id_result is not None:
                        plant_result = plant_id_result
                    if compact is not None:
                        plant_id_compact = compact
                    summary["plant_id"] = {"status": "ok"}
                else:
                    summary["plant_id"] = {"status": "unavailable"}
            except Exception:
                summary["plant_id"] = {"status": "failed"}

        zone_state: str | None = None
        capture_point = _extract_capture_lat_lng(record.metadata)
        if capture_point:
            polygon = None
            if record.mission_id:
                polygon = await _resolve_mission_geofence_polygon(db, org_id, record.mission_id)
            elif record.vehicle_id:
                polygon = await _resolve_vehicle_active_geofence_polygon(db, org_id, record.vehicle_id)

            if polygon:
                inside = _point_in_polygon(capture_point[0], capture_point[1], polygon)
                zone_state = "inside" if inside else "outside"

        if zone_state:
            for det in detections:
                try:
                    label = str(det.label or "").lower()
                except Exception:
                    label = ""
                if label == "person" or label in ANIMAL_LABELS or record.subject_type in {
                    VisionMediaSubject.PERSON,
                    VisionMediaSubject.ANIMAL,
                }:
                    det.zone_state = zone_state
        if plant_result and not plant_result.health_status:
            plant_result.health_status = "review_required"

        metadata_updates: dict = {"analysis_summary": summary}

        if plant_id_compact is not None:
            metadata_updates["plant_id"] = plant_id_compact

        updated = await update_media(
            org_id,
            media_id,
            VisionMediaUpdate(
                labels=labels,
                analysis_status=analysis_status,
                category=record.category or (labels[0] if labels else record.subject_type.value),
                metadata={
                    **(record.metadata or {}),
                    **metadata_updates,
                    **({"zone_state": zone_state} if zone_state else {}),
                },
            ),
        )
        payload = {
            **updated.model_dump(mode="json"),
            "detections": [d.model_dump(mode="json") for d in detections],
            "plant_result": plant_result.model_dump(mode="json") if plant_result else None,
            "analysis_status": analysis_status.value,
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await _collection().update_one(
            {"id": str(media_id), "organization_id": str(org_id)},
            {"$set": payload},
        )
        final_record = await get_media(org_id, media_id)
        final_record = final_record.model_copy(
            update={
                "detections": detections,
                "plant_result": plant_result,
                "analysis_status": analysis_status,
            }
        )
        await _emit_detection_alerts(db, org_id, final_record, detections, plant_result)
        return final_record
    except Exception as exc:
        await update_media(
            org_id,
            media_id,
            VisionMediaUpdate(analysis_status=VisionAnalysisStatus.FAILED),
        )
        logger.exception("Vision analysis failed for media %s", media_id)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


async def analyze_media_batch(
    db: AsyncSession,
    org_id: UUID,
    request: VisionAnalyzeRequest,
) -> VisionAnalyzeResponse:
    items: list[VisionMediaResponse] = []
    for media_id in request.media_ids:
        items.append(await analyze_media_item(db, org_id, media_id, force=request.force))
    return VisionAnalyzeResponse(items=items, total=len(items))


async def get_media_file(org_id: UUID, media_id: UUID) -> FileResponse:
    record = await get_media(org_id, media_id)
    file_path = _media_path_for(record.storage_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Media file not found")
    return FileResponse(path=str(file_path), filename=record.original_filename, media_type=record.content_type)
