from __future__ import annotations

import asyncio
import json
import logging
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

try:
    import cv2
except Exception:  # pragma: no cover - optional dependency in lightweight environments
    cv2 = None

from .config import EdgeAgentSettings

logger = logging.getLogger(__name__)

VISION_INSPECT_ROUTE = "/vision/inspect"


def _subjects_for_mission_type(settings: EdgeAgentSettings) -> list[dict[str, object]]:
    mission_type = str(settings.VISION_UPLOAD_MISSION_TYPE or "").strip().lower()

    def subject(subject_type: str, capture_reason: str, *, allow_fallback: bool) -> dict[str, object]:
        return {
            "subject_type": subject_type,
            "capture_reason": capture_reason,
            "allow_fallback": allow_fallback,
        }

    if mission_type == "crop_surveillance":
        return [subject("plant", "plant_trigger", allow_fallback=True)]
    if mission_type == "cattle_surveillance":
        return [subject("animal", "animal_geofence", allow_fallback=False)]
    if mission_type == "farm_security":
        return [subject("person", "person_restricted_zone", allow_fallback=False)]
    if mission_type == "fire_surveillance":
        return [subject("fire", "fire_alert", allow_fallback=False)]
    if mission_type == "farm_surveillance":
        return [
            subject("plant", "plant_trigger", allow_fallback=True),
            subject("animal", "animal_geofence", allow_fallback=False),
        ]

    # Fallback: preserve legacy behavior (single configured subject).
    return [
        subject(
            str(settings.VISION_UPLOAD_SUBJECT_TYPE or "plant").strip().lower() or "plant",
            str(settings.VISION_UPLOAD_CAPTURE_REASON or "plant_trigger").strip().lower() or "plant_trigger",
            allow_fallback=True,
        )
    ]


def _capture_source(settings: EdgeAgentSettings):
    if cv2 is None:
        return None

    source = settings.VISION_LIVE_CAMERA_URL
    if source:
        capture = cv2.VideoCapture(str(source))
    else:
        capture = cv2.VideoCapture(int(settings.VISION_LIVE_CAMERA_INDEX))

    if not capture.isOpened():
        try:
            capture.release()
        except Exception:
            pass
        return None

    try:
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, float(settings.VISION_LIVE_FRAME_WIDTH))
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, float(settings.VISION_LIVE_FRAME_HEIGHT))
    except Exception:
        pass

    return capture


def _is_plant_like(frame, settings: EdgeAgentSettings) -> tuple[bool, float, int]:
    if cv2 is None:
        return False, 0.0, 0

    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    lower_green = (25, 35, 25)
    upper_green = (95, 255, 255)
    mask = cv2.inRange(hsv, lower_green, upper_green)

    green_pixels = int(cv2.countNonZero(mask))
    total_pixels = int(mask.shape[0] * mask.shape[1]) if mask is not None else 0
    green_ratio = 0.0 if total_pixels <= 0 else green_pixels / float(total_pixels)

    return (
        green_ratio >= float(settings.VISION_LIVE_GREEN_RATIO_THRESHOLD)
        and green_pixels >= int(settings.VISION_LIVE_MIN_GREEN_PIXELS),
        green_ratio,
        green_pixels,
    )


def _ensure_capture_dir(settings: EdgeAgentSettings) -> Path | None:
    if not settings.VISION_CAPTURE_DIR:
        return None

    capture_dir = Path(settings.VISION_CAPTURE_DIR)
    capture_dir.mkdir(parents=True, exist_ok=True)
    return capture_dir


def _build_multipart_body(fields: dict[str, str], file_field: str, filename: str, file_bytes: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = f"----aerocommand-inspect-{uuid4().hex}"
    parts: list[bytes] = []

    def add_text_field(name: str, value: str) -> None:
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        parts.append(value.encode())
        parts.append(b"\r\n")

    for key, value in fields.items():
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        add_text_field(key, text)

    parts.append(f"--{boundary}\r\n".encode())
    parts.append(f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode())
    parts.append(f"Content-Type: {content_type or 'application/octet-stream'}\r\n\r\n".encode())
    parts.append(file_bytes)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())

    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _inspect_frame_with_backend(
    settings: EdgeAgentSettings,
    frame,
    *,
    subject_type: str,
    capture_reason: str,
) -> dict | None:
    if not settings.VISION_API_BASE_URL:
        return None

    ok, encoded = cv2.imencode(".jpg", frame)
    if not ok:
        return None

    fields = {
        "vehicle_id": settings.VEHICLE_ID,
        "subject_type": subject_type,
        "capture_reason": capture_reason,
        "media_type": settings.VISION_UPLOAD_MEDIA_TYPE,
        "mission_type": settings.VISION_UPLOAD_MISSION_TYPE,
        "category": settings.VISION_UPLOAD_CATEGORY or "",
        "labels": ",".join(settings.vision_labels),
        "tags": ",".join(settings.vision_tags),
        "notes": settings.VISION_UPLOAD_NOTES or "",
    }
    metadata = settings.vision_metadata or {}
    metadata.setdefault("captured_at", datetime.now(timezone.utc).isoformat())
    metadata.setdefault("source", "edge-agent")
    metadata.setdefault("capture_mode", "backend_inspect")
    metadata.setdefault("inspect_subject_type", subject_type)
    metadata.setdefault("inspect_capture_reason", capture_reason)
    if metadata:
        fields["metadata_json"] = json.dumps(metadata)

    body, content_type = _build_multipart_body(fields, "file", f"inspect_{uuid4().hex}.jpg", encoded.tobytes(), "image/jpeg")
    headers = {
        "Content-Type": content_type,
        "X-Org-Id": settings.ORG_ID,
    }
    if settings.VISION_UPLOAD_TOKEN:
        headers["X-Vision-Upload-Token"] = settings.VISION_UPLOAD_TOKEN

    request = urllib.request.Request(settings.VISION_API_BASE_URL.rstrip("/") + VISION_INSPECT_ROUTE, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=settings.VISION_UPLOAD_TIMEOUT_S) as response:
        response_body = response.read().decode("utf-8")
        if not response_body.strip():
            return None
        try:
            return json.loads(response_body)
        except Exception:
            return None


async def run_plant_capture_loop(settings: EdgeAgentSettings) -> None:
    if not settings.VISION_LIVE_CAPTURE_ENABLED:
        while True:
            await asyncio.sleep(3600)

    if cv2 is None:
        logger.warning("OpenCV is not available; live plant capture loop is disabled")
        while True:
            await asyncio.sleep(3600)

    capture_dir = _ensure_capture_dir(settings)
    if capture_dir is None:
        logger.warning("VISION_CAPTURE_DIR is not configured; live plant capture loop is disabled")
        while True:
            await asyncio.sleep(3600)

    capture = _capture_source(settings)
    if capture is None:
        logger.warning("Unable to open live camera source; live plant capture loop is disabled")
        while True:
            await asyncio.sleep(3600)

    subjects = _subjects_for_mission_type(settings)
    last_snapshot_at: dict[str, float] = {}

    try:
        while True:
            ok, frame = await asyncio.to_thread(capture.read)
            if not ok or frame is None:
                await asyncio.sleep(settings.VISION_LIVE_CAPTURE_INTERVAL_S)
                continue

            now = asyncio.get_running_loop().time()
            for subj in subjects:
                subject_type = str(subj.get("subject_type") or "unknown").strip().lower()
                capture_reason = str(subj.get("capture_reason") or "unknown").strip().lower()
                allow_fallback = bool(subj.get("allow_fallback"))

                should_capture = False
                trigger_score = 0.0
                trigger_detail = 0
                backend_result = None

                if settings.VISION_API_BASE_URL:
                    try:
                        backend_result = await asyncio.to_thread(
                            _inspect_frame_with_backend,
                            settings,
                            frame,
                            subject_type=subject_type,
                            capture_reason=capture_reason,
                        )
                    except Exception:
                        if allow_fallback:
                            logger.exception(
                                "Backend inspection failed for %s; falling back to local heuristic where available",
                                subject_type,
                            )
                        else:
                            backend_result = None

                if isinstance(backend_result, dict):
                    backend_status = str(backend_result.get("analysis_status") or "").lower()
                    if backend_status == "failed":
                        if allow_fallback and subject_type == "plant":
                            should_capture, trigger_score, trigger_detail = _is_plant_like(frame, settings)
                        else:
                            should_capture = False
                    else:
                        should_capture = bool(backend_result.get("capture_recommended"))
                        trigger_score = float(backend_result.get("confidence") or 0.0)
                        trigger_detail = len(backend_result.get("labels") or [])
                else:
                    if allow_fallback and subject_type == "plant":
                        should_capture, trigger_score, trigger_detail = _is_plant_like(frame, settings)
                    else:
                        should_capture = False

                last_at = float(last_snapshot_at.get(subject_type) or 0.0)
                if should_capture and (now - last_at) >= float(settings.VISION_LIVE_CAPTURE_COOLDOWN_S):
                    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    # Use filename prefixes so the uploader can override subject_type/capture_reason per file.
                    snapshot_name = (
                        f"{subject_type}__{capture_reason}__{timestamp}_{uuid4().hex[:8]}"
                        f"{settings.VISION_LIVE_SNAPSHOT_EXTENSION}"
                    )
                    snapshot_path = capture_dir / snapshot_name
                    try:
                        await asyncio.to_thread(cv2.imwrite, str(snapshot_path), frame)
                        last_snapshot_at[subject_type] = now
                        logger.info(
                            "Saved %s capture %s (score=%.3f detail=%s)",
                            subject_type,
                            snapshot_path.name,
                            trigger_score,
                            trigger_detail,
                        )
                    except Exception:
                        logger.exception("Failed to save live %s capture", subject_type)

            await asyncio.sleep(settings.VISION_LIVE_CAPTURE_INTERVAL_S)
    finally:
        try:
            capture.release()
        except Exception:
            pass
