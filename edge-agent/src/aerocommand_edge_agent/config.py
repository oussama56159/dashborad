from __future__ import annotations

import json

from pydantic import Field
from pydantic import field_validator
from pydantic_settings import BaseSettings


class EdgeAgentSettings(BaseSettings):
    # Identity
    ORG_ID: str = Field(min_length=1)
    VEHICLE_ID: str = Field(min_length=1)
    CALLSIGN: str | None = None

    # MAVLink
    MAVLINK_CONNECTION: str = Field(
        default="udp:127.0.0.1:14550",
        description="pymavlink connection string, e.g. /dev/ttyAMA0 or udp:0.0.0.0:14550",
    )
    MAVLINK_BAUD: int = 57600
    MAVLINK_SOURCE_SYSTEM: int = 255

    # MQTT
    MQTT_HOST: str = "localhost"
    MQTT_PORT: int = 1883
    MQTT_USERNAME: str | None = None
    MQTT_PASSWORD: str | None = None
    MQTT_CLIENT_ID: str = "aerocommand-edge"
    MQTT_KEEPALIVE: int = 60
    MQTT_QOS: int = Field(default=1, ge=0, le=2)

    # Publishing cadence
    TELEMETRY_HZ: float = Field(default=2.0, gt=0)
    HEARTBEAT_HZ: float = Field(default=1.0, gt=0)

    # Camera stream (optional)
    # Exposes a lightweight MJPEG stream over HTTP so the dashboard can embed it as an <img>.
    CAMERA_STREAM_ENABLED: bool = True
    CAMERA_STREAM_HOST: str = "0.0.0.0"
    CAMERA_STREAM_PORT: int = Field(default=8090, gt=0, le=65535)
    CAMERA_STREAM_PATH: str = "/mjpeg"
    CAMERA_STREAM_TOKEN: str | None = None
    # If set, advertise this URL to the backend (used for dashboard embeds).
    # Useful when the agent is behind NAT or needs a reverse proxy URL.
    CAMERA_STREAM_PUBLIC_URL: str | None = None

    # Capture source for MJPEG stream
    CAMERA_STREAM_CAMERA_INDEX: int = 0
    CAMERA_STREAM_CAMERA_URL: str | None = None
    CAMERA_STREAM_FRAME_WIDTH: int = Field(default=640, gt=0)
    CAMERA_STREAM_FRAME_HEIGHT: int = Field(default=360, gt=0)
    CAMERA_STREAM_FPS: float = Field(default=10.0, gt=0)
    CAMERA_STREAM_JPEG_QUALITY: int = Field(default=70, ge=10, le=95)

    # Battery (optional)
    # If the autopilot doesn't report battery remaining percent (-1/unknown),
    # the agent can estimate it linearly from pack voltage.
    BATTERY_VOLTAGE_EMPTY: float | None = Field(default=None, gt=0)
    BATTERY_VOLTAGE_FULL: float | None = Field(default=None, gt=0)

    # Emergency landing (edge-agent override)
    EMERGENCY_LANDING_ENABLED: bool = True
    EMERGENCY_BATTERY_REMAINING_PCT: float = Field(default=10.0, ge=0, le=100)
    EMERGENCY_COMMS_LOSS_TIMEOUT_S: float = Field(default=10.0, gt=0)
    EMERGENCY_INSTABILITY_ROLL_DEG: float = Field(default=55.0, ge=0, le=180)
    EMERGENCY_INSTABILITY_PITCH_DEG: float = Field(default=55.0, ge=0, le=180)
    EMERGENCY_INSTABILITY_DURATION_S: float = Field(default=2.0, gt=0)

    # Vision uploads
    VISION_API_BASE_URL: str | None = Field(
        default=None,
        description="Backend API base URL, e.g. http://localhost:8000/api/v1",
    )
    VISION_UPLOAD_TOKEN: str | None = None
    VISION_CAPTURE_DIR: str | None = Field(
        default=None,
        description="Directory watched for new captures to upload",
    )
    VISION_CAPTURE_ARCHIVE_DIR: str | None = None
    VISION_CAPTURE_POLL_INTERVAL_S: float = Field(default=5.0, gt=0)
    VISION_UPLOAD_TIMEOUT_S: float = Field(default=30.0, gt=0)
    VISION_UPLOAD_SUBJECT_TYPE: str = "plant"
    VISION_UPLOAD_CAPTURE_REASON: str = "plant_trigger"
    VISION_UPLOAD_MEDIA_TYPE: str = "image"
    VISION_UPLOAD_MISSION_TYPE: str = "farm_surveillance"
    VISION_UPLOAD_CATEGORY: str | None = None
    VISION_UPLOAD_LABELS: str | None = None
    VISION_UPLOAD_TAGS: str | None = None
    VISION_UPLOAD_NOTES: str | None = None
    VISION_UPLOAD_METADATA_JSON: str | None = None
    VISION_UPLOAD_DELETE_AFTER_SEND: bool = False

    # Live plant-trigger capture
    VISION_LIVE_CAPTURE_ENABLED: bool = False
    VISION_LIVE_CAPTURE_INTERVAL_S: float = Field(default=0.5, gt=0)
    VISION_LIVE_CAPTURE_COOLDOWN_S: float = Field(default=8.0, gt=0)
    VISION_LIVE_CAMERA_INDEX: int = 0
    VISION_LIVE_CAMERA_URL: str | None = None
    VISION_LIVE_FRAME_WIDTH: int = Field(default=640, gt=0)
    VISION_LIVE_FRAME_HEIGHT: int = Field(default=360, gt=0)
    VISION_LIVE_GREEN_RATIO_THRESHOLD: float = Field(default=0.12, ge=0, le=1)
    VISION_LIVE_MIN_GREEN_PIXELS: int = Field(default=1200, ge=0)
    VISION_LIVE_SNAPSHOT_PREFIX: str = "plant"
    VISION_LIVE_SNAPSHOT_EXTENSION: str = ".jpg"

    # Precision landing / ArUco
    PRECISION_LANDING_CAMERA_INDEX: int = 0
    PRECISION_LANDING_CAMERA_URL: str | None = None
    PRECISION_LANDING_MARKER_SIZE_M: float = Field(default=0.18, gt=0)
    PRECISION_LANDING_DICTIONARY: str | None = "DICT_4X4_50"
    PRECISION_LANDING_SEARCH_TIMEOUT_S: float = Field(default=10.0, gt=0)
    PRECISION_LANDING_LOST_TIMEOUT_S: float = Field(default=2.0, gt=0)
    PRECISION_LANDING_MAX_DURATION_S: float = Field(default=45.0, gt=0)
    PRECISION_LANDING_TARGET_TOLERANCE_PX: float = Field(default=32.0, gt=0)
    PRECISION_LANDING_LATERAL_GAIN: float = Field(default=0.0025, gt=0)
    PRECISION_LANDING_MAX_LATERAL_SPEED_MPS: float = Field(default=0.45, gt=0)
    PRECISION_LANDING_DESCENT_RATE_MPS: float = Field(default=0.25, gt=0)
    PRECISION_LANDING_TOUCHDOWN_ALT_M: float = Field(default=0.45, gt=0)
    PRECISION_LANDING_CAMERA_MATRIX_JSON: str | None = None
    PRECISION_LANDING_DIST_COEFFS_JSON: str | None = None

    @field_validator(
        "CALLSIGN",
        "VISION_API_BASE_URL",
        "VISION_UPLOAD_TOKEN",
        "VISION_CAPTURE_DIR",
        "VISION_CAPTURE_ARCHIVE_DIR",
        "VISION_UPLOAD_CATEGORY",
        "VISION_UPLOAD_LABELS",
        "VISION_UPLOAD_TAGS",
        "VISION_UPLOAD_NOTES",
        "VISION_UPLOAD_METADATA_JSON",
        "CAMERA_STREAM_TOKEN",
        "CAMERA_STREAM_PUBLIC_URL",
        "CAMERA_STREAM_CAMERA_URL",
        "PRECISION_LANDING_CAMERA_URL",
        "PRECISION_LANDING_DICTIONARY",
        "PRECISION_LANDING_CAMERA_MATRIX_JSON",
        "PRECISION_LANDING_DIST_COEFFS_JSON",
        mode="before",
    )
    @classmethod
    def _empty_vision_values_to_none(cls, value):
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def vision_labels(self) -> list[str]:
        if not self.VISION_UPLOAD_LABELS:
            return []
        return [part.strip() for part in self.VISION_UPLOAD_LABELS.split(",") if part.strip()]

    @property
    def vision_tags(self) -> list[str]:
        if not self.VISION_UPLOAD_TAGS:
            return []
        return [part.strip() for part in self.VISION_UPLOAD_TAGS.split(",") if part.strip()]

    @property
    def vision_metadata(self) -> dict | None:
        if not self.VISION_UPLOAD_METADATA_JSON:
            return None
        try:
            parsed = json.loads(self.VISION_UPLOAD_METADATA_JSON)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
        "extra": "ignore",
    }


def get_settings() -> EdgeAgentSettings:
    return EdgeAgentSettings()
