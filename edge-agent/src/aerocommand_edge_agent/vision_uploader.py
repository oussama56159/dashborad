from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import shutil
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .config import EdgeAgentSettings
from .telemetry_state import TelemetryState

from backend.shared.schemas.vision import VisionCaptureReason, VisionMediaSubject

logger = logging.getLogger(__name__)

VISION_UPLOAD_ROUTE = "/vision/uploads"


def _extract_capture_overrides(file_path: Path) -> tuple[str | None, str | None]:
    """Allow per-file overrides via filename prefixes.

    Format: <subject_type>__<capture_reason>__<anything>.<ext>
    Example: person__person_restricted_zone__20240101T000000Z_abcd.jpg
    """

    try:
        stem = file_path.stem
    except Exception:
        return None, None

    parts = [part.strip() for part in stem.split("__") if part.strip()]
    if len(parts) < 3:
        return None, None

    subject = parts[0]
    reason = parts[1]

    allowed_subjects = {s.value for s in VisionMediaSubject}
    allowed_reasons = {r.value for r in VisionCaptureReason}
    if subject not in allowed_subjects or reason not in allowed_reasons:
        return None, None

    return subject, reason


def _build_multipart_body(fields: dict[str, str], file_field: str, filename: str, file_bytes: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = f"----aerocommand-{uuid4().hex}"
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
    parts.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode()
    )
    parts.append(f"Content-Type: {content_type or 'application/octet-stream'}\r\n\r\n".encode())
    parts.append(file_bytes)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())

    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _upload_capture_sync(settings: EdgeAgentSettings, file_path: Path, telemetry_state: TelemetryState | None) -> dict:
    if not settings.VISION_API_BASE_URL:
        raise RuntimeError("VISION_API_BASE_URL is not configured")

    capture_bytes = file_path.read_bytes()
    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    endpoint = settings.VISION_API_BASE_URL.rstrip("/") + VISION_UPLOAD_ROUTE

    subject_override, reason_override = _extract_capture_overrides(file_path)

    fields = {
        "vehicle_id": settings.VEHICLE_ID,
        "subject_type": subject_override or settings.VISION_UPLOAD_SUBJECT_TYPE,
        "capture_reason": reason_override or settings.VISION_UPLOAD_CAPTURE_REASON,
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
    metadata.setdefault("capture_file", file_path.name)

    if telemetry_state is not None:
        gps = telemetry_state.gps
        try:
            lat = float(gps.lat or 0.0)
            lng = float(gps.lng or 0.0)
            fix_type = int(gps.fix_type or 0)
        except Exception:
            lat = 0.0
            lng = 0.0
            fix_type = 0

        if fix_type >= 2 and -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
            metadata["gps"] = {
                "lat": lat,
                "lng": lng,
                "alt": float(gps.alt or 0.0),
                "relative_alt": float(gps.relative_alt or 0.0),
                "fix_type": fix_type,
                "satellites_visible": int(gps.satellites_visible or 0),
            }

    if metadata:
        fields["metadata_json"] = json.dumps(metadata)

    body, content_type = _build_multipart_body(fields, "file", file_path.name, capture_bytes, mime_type)
    headers = {
        "Content-Type": content_type,
        "X-Org-Id": settings.ORG_ID,
    }
    if settings.VISION_UPLOAD_TOKEN:
        headers["X-Vision-Upload-Token"] = settings.VISION_UPLOAD_TOKEN

    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=settings.VISION_UPLOAD_TIMEOUT_S) as response:
        response_body = response.read().decode("utf-8")
        if not response_body.strip():
            return {"status": "ok", "file": file_path.name}
        try:
            return json.loads(response_body)
        except Exception:
            return {"status": "ok", "file": file_path.name, "raw": response_body}


async def upload_capture_file(settings: EdgeAgentSettings, file_path: Path, telemetry_state: TelemetryState | None) -> dict:
    return await asyncio.to_thread(_upload_capture_sync, settings, file_path, telemetry_state)


def _archive_destination(settings: EdgeAgentSettings, source: Path) -> Path:
    if settings.VISION_CAPTURE_ARCHIVE_DIR:
        archive_root = Path(settings.VISION_CAPTURE_ARCHIVE_DIR)
    else:
        archive_root = source.parent / "uploaded"
    archive_root.mkdir(parents=True, exist_ok=True)
    return archive_root / source.name


async def run_capture_upload_loop(settings: EdgeAgentSettings, telemetry_state: TelemetryState | None = None) -> None:
    if not settings.VISION_CAPTURE_DIR or not settings.VISION_API_BASE_URL:
        while True:
            await asyncio.sleep(3600)

    capture_dir = Path(settings.VISION_CAPTURE_DIR)
    capture_dir.mkdir(parents=True, exist_ok=True)

    pending: dict[Path, tuple[int, float]] = {}

    def iter_capture_files() -> list[Path]:
        files = [path for path in capture_dir.iterdir() if path.is_file()]
        files.sort(key=lambda path: path.stat().st_mtime)
        return files

    while True:
        try:
            for path in iter_capture_files():
                signature = (path.stat().st_size, path.stat().st_mtime)
                previous = pending.get(path)
                if previous == signature:
                    try:
                        await upload_capture_file(settings, path, telemetry_state)
                        destination = _archive_destination(settings, path)
                        if settings.VISION_UPLOAD_DELETE_AFTER_SEND:
                            path.unlink(missing_ok=True)
                        else:
                            shutil.move(str(path), str(destination))
                        pending.pop(path, None)
                        logger.info("Uploaded vision capture: %s", path.name)
                    except FileNotFoundError:
                        pending.pop(path, None)
                    except urllib.error.HTTPError as exc:
                        logger.warning("Vision upload rejected for %s: %s", path.name, exc.read().decode("utf-8", errors="ignore"))
                        pending.pop(path, None)
                    except Exception:
                        logger.exception("Failed to upload vision capture %s", path)
                        pending.pop(path, None)
                else:
                    pending[path] = signature
        except Exception:
            logger.exception("Vision capture watcher failed")

        await asyncio.sleep(settings.VISION_CAPTURE_POLL_INTERVAL_S)
