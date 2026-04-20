from __future__ import annotations

import asyncio
import enum
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable

try:
    import cv2
except Exception:  # pragma: no cover - optional dependency in lightweight environments
    cv2 = None

try:
    import numpy as np
except Exception:  # pragma: no cover - optional dependency in lightweight environments
    np = None

from pymavlink import mavutil

from backend.shared.schemas.command import CommandAck, CommandStatus

from .config import EdgeAgentSettings
from .mavlink_reader import MavlinkReader
from .telemetry_state import TelemetryState

logger = logging.getLogger(__name__)


class PrecisionLandingState(str, enum.Enum):
    SEARCH = "search"
    TRACK = "track"
    ALIGN = "align"
    DESCEND = "descend"
    TOUCHDOWN = "touchdown"
    FALLBACK = "fallback"


@dataclass(slots=True)
class PrecisionLandingObservation:
    detected: bool
    center_x: float | None = None
    center_y: float | None = None
    area: float | None = None
    lateral_error_x_m: float | None = None
    lateral_error_y_m: float | None = None
    distance_m: float | None = None


class PrecisionLandingController:
    def __init__(
        self,
        *,
        reader: MavlinkReader,
        telemetry_state: TelemetryState,
        settings: EdgeAgentSettings,
        command_id: str,
        land_target: tuple[float, float, float] | None = None,
        publish_json: Callable[[str, dict], Awaitable[None]],
        ack_topic: str,
    ) -> None:
        self.reader = reader
        self.telemetry_state = telemetry_state
        self.settings = settings
        self.command_id = command_id
        self.land_target = land_target
        self.publish_json = publish_json
        self.ack_topic = ack_topic
        self._state = PrecisionLandingState.SEARCH

    async def run(self) -> None:
        await self._publish_ack(CommandStatus.IN_PROGRESS, "Precision landing started")

        capture = self._open_capture()
        if capture is None:
            await self._send_standard_land("Precision landing camera unavailable")
            return

        try:
            await self._send_standard_land("Precision landing sequence started", publish_completion=False)

            search_started_at = asyncio.get_running_loop().time()
            last_marker_at = search_started_at
            camera_matrix, dist_coeffs = self._load_calibration()

            while True:
                elapsed_s = asyncio.get_running_loop().time() - search_started_at
                if elapsed_s >= float(self.settings.PRECISION_LANDING_MAX_DURATION_S):
                    self._state = PrecisionLandingState.FALLBACK
                    await self._publish_ack(
                        CommandStatus.COMPLETED,
                        "Precision landing timed out; standard LAND remains active",
                    )
                    return

                frame = await asyncio.to_thread(capture.read)
                ok = False
                image = None
                if isinstance(frame, tuple) and len(frame) == 2:
                    ok, image = frame
                if not ok or image is None:
                    await asyncio.sleep(0.05)
                    continue

                observation = self._detect_marker(image, camera_matrix, dist_coeffs)
                if observation.detected:
                    last_marker_at = asyncio.get_running_loop().time()
                    aligned = self._is_aligned(observation)
                    self._state = PrecisionLandingState.ALIGN if aligned else PrecisionLandingState.TRACK
                    await self._apply_correction(observation)
                    if aligned:
                        self._state = PrecisionLandingState.DESCEND
                    if self._touchdown_reached(observation):
                        self._state = PrecisionLandingState.TOUCHDOWN
                        await self._publish_ack(CommandStatus.COMPLETED, "Precision landing touchdown reached")
                        return
                else:
                    if asyncio.get_running_loop().time() - last_marker_at >= float(self.settings.PRECISION_LANDING_LOST_TIMEOUT_S):
                        self._state = PrecisionLandingState.FALLBACK
                        await self._publish_ack(
                            CommandStatus.COMPLETED,
                            "ArUco marker lost; standard LAND remains active",
                        )
                        return
                    self._state = PrecisionLandingState.SEARCH

                await asyncio.sleep(0.08)
        except asyncio.CancelledError:
            logger.info("Precision landing task cancelled for command %s", self.command_id)
            raise
        except Exception as exc:
            logger.exception("Precision landing failed: %s", exc)
            self._state = PrecisionLandingState.FALLBACK
            await self._publish_ack(CommandStatus.FAILED, f"Precision landing failed: {exc}")
            await self._send_standard_land("Precision landing failed; falling back to LAND")
        finally:
            try:
                capture.release()
            except Exception:
                pass

    def _open_capture(self):
        if cv2 is None:
            return None

        source = self.settings.PRECISION_LANDING_CAMERA_URL
        if source:
            capture = cv2.VideoCapture(str(source))
        else:
            capture = cv2.VideoCapture(int(self.settings.PRECISION_LANDING_CAMERA_INDEX))

        if not capture.isOpened():
            try:
                capture.release()
            except Exception:
                pass
            return None
        return capture

    def _load_calibration(self):
        if cv2 is None or np is None:
            return None, None

        camera_matrix = None
        if self.settings.PRECISION_LANDING_CAMERA_MATRIX_JSON:
            try:
                matrix_values = np.asarray(json.loads(self.settings.PRECISION_LANDING_CAMERA_MATRIX_JSON), dtype=float)
                if matrix_values.ndim == 2:
                    camera_matrix = matrix_values
            except Exception:
                camera_matrix = None

        dist_coeffs = None
        if self.settings.PRECISION_LANDING_DIST_COEFFS_JSON:
            try:
                coeff_values = np.asarray(json.loads(self.settings.PRECISION_LANDING_DIST_COEFFS_JSON), dtype=float)
                dist_coeffs = coeff_values.reshape(-1, 1) if coeff_values.ndim == 1 else coeff_values
            except Exception:
                dist_coeffs = None

        return camera_matrix, dist_coeffs

    def _detect_marker(self, frame, camera_matrix, dist_coeffs) -> PrecisionLandingObservation:
        if cv2 is None:
            return PrecisionLandingObservation(detected=False)

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        dictionary = self._resolve_dictionary()
        if dictionary is None:
            return PrecisionLandingObservation(detected=False)

        parameters = cv2.aruco.DetectorParameters()
        if hasattr(cv2.aruco, "ArucoDetector"):
            detector = cv2.aruco.ArucoDetector(dictionary, parameters)
            corners, ids, _rejected = detector.detectMarkers(gray)
        else:
            corners, ids, _rejected = cv2.aruco.detectMarkers(gray, dictionary, parameters=parameters)

        if ids is None or len(ids) == 0 or not corners:
            return PrecisionLandingObservation(detected=False)

        marker_corners = corners[0][0]
        center_x = float(marker_corners[:, 0].mean())
        center_y = float(marker_corners[:, 1].mean())
        area = float(abs(cv2.contourArea(marker_corners.astype("float32"))))

        image_height, image_width = gray.shape[:2]
        pixel_error_x = center_x - (image_width / 2.0)
        pixel_error_y = center_y - (image_height / 2.0)

        lateral_error_x_m = None
        lateral_error_y_m = None
        distance_m = None

        if camera_matrix is not None and dist_coeffs is not None and np is not None:
            try:
                pose = cv2.aruco.estimatePoseSingleMarkers(
                    corners[:1],
                    float(self.settings.PRECISION_LANDING_MARKER_SIZE_M),
                    camera_matrix,
                    dist_coeffs,
                )
                if len(pose) == 3:
                    _rvecs, tvecs, _obj_points = pose
                    if tvecs is not None and len(tvecs):
                        tvec = tvecs[0][0]
                        lateral_error_x_m = float(tvec[0])
                        lateral_error_y_m = float(tvec[1])
                        distance_m = float(abs(tvec[2]))
            except Exception:
                lateral_error_x_m = None
                lateral_error_y_m = None
                distance_m = None

        if lateral_error_x_m is None:
            lateral_error_x_m = float(pixel_error_x * float(self.settings.PRECISION_LANDING_LATERAL_GAIN))
        if lateral_error_y_m is None:
            lateral_error_y_m = float(pixel_error_y * float(self.settings.PRECISION_LANDING_LATERAL_GAIN))

        if distance_m is None:
            distance_m = float(self.telemetry_state.gps.relative_alt or 0.0)

        return PrecisionLandingObservation(
            detected=True,
            center_x=center_x,
            center_y=center_y,
            area=area,
            lateral_error_x_m=lateral_error_x_m,
            lateral_error_y_m=lateral_error_y_m,
            distance_m=distance_m,
        )

    def _resolve_dictionary(self):
        if cv2 is None:
            return None

        dictionary_name = self.settings.PRECISION_LANDING_DICTIONARY or "DICT_4X4_50"
        attr_name = dictionary_name if dictionary_name.startswith("DICT_") else f"DICT_{dictionary_name}"
        dictionary_id = getattr(cv2.aruco, attr_name, None)
        if dictionary_id is None:
            return None
        return cv2.aruco.getPredefinedDictionary(dictionary_id)

    async def _apply_correction(self, observation: PrecisionLandingObservation) -> None:
        vx = 0.0
        vy = 0.0
        vz = float(self.settings.PRECISION_LANDING_DESCENT_RATE_MPS)

        if observation.lateral_error_x_m is not None:
            vy = self._clamp(-observation.lateral_error_x_m, float(self.settings.PRECISION_LANDING_MAX_LATERAL_SPEED_MPS))
        if observation.lateral_error_y_m is not None:
            vx = self._clamp(-observation.lateral_error_y_m, float(self.settings.PRECISION_LANDING_MAX_LATERAL_SPEED_MPS))

        if observation.distance_m is not None and observation.distance_m <= float(self.settings.PRECISION_LANDING_TOUCHDOWN_ALT_M):
            vz = max(0.12, float(self.settings.PRECISION_LANDING_DESCENT_RATE_MPS) * 0.5)

        await self._send_velocity_target(vx=vx, vy=vy, vz=vz)

    async def _send_velocity_target(self, *, vx: float, vy: float, vz: float) -> None:
        try:
            self.reader.master.mav.set_position_target_local_ned_send(
                int(datetime.now(tz=timezone.utc).timestamp() * 1000) & 0xFFFFFFFF,
                int(getattr(self.reader.master, "target_system", 1) or 1),
                int(getattr(self.reader.master, "target_component", 1) or 1),
                mavutil.mavlink.MAV_FRAME_LOCAL_NED,
                0b0000110111000111,
                0.0,
                0.0,
                0.0,
                float(vx),
                float(vy),
                float(vz),
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
            )
        except Exception as exc:
            logger.info("Precision landing velocity target send failed: %s", exc)

    async def _send_standard_land(self, reason: str, *, publish_completion: bool = True) -> None:
        lat = 0.0
        lng = 0.0
        alt = 0.0
        if self.land_target is not None:
            try:
                lat, lng, alt = (float(self.land_target[0]), float(self.land_target[1]), float(self.land_target[2]))
            except Exception:
                lat, lng, alt = (0.0, 0.0, 0.0)
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
                lat, lng, alt = (0.0, 0.0, 0.0)

        try:
            self.reader.master.mav.command_long_send(
                int(getattr(self.reader.master, "target_system", 1) or 1),
                int(getattr(self.reader.master, "target_component", 1) or 1),
                mavutil.mavlink.MAV_CMD_NAV_LAND,
                0,
                0,
                0,
                0,
                0,
                float(lat),
                float(lng),
                float(alt),
            )
        except Exception as exc:
            logger.info("Standard LAND send failed during precision landing fallback: %s", exc)
            await self._publish_ack(CommandStatus.FAILED, f"{reason}: LAND fallback failed ({exc})")
            return

        if publish_completion:
            await self._publish_ack(CommandStatus.COMPLETED, reason)

    async def _publish_ack(self, status: CommandStatus, message: str | None) -> None:
        payload = CommandAck(
            command_id=self.command_id,
            vehicle_id=self.settings.VEHICLE_ID,
            status=status,
            result_code=0 if status != CommandStatus.FAILED else 4,
            message=message,
            timestamp=datetime.now(tz=timezone.utc),
        ).model_dump(mode="json")
        await self.publish_json(self.ack_topic, payload)

    def _touchdown_reached(self, observation: PrecisionLandingObservation) -> bool:
        relative_alt = float(self.telemetry_state.gps.relative_alt or 0.0)
        if relative_alt > 0 and relative_alt <= float(self.settings.PRECISION_LANDING_TOUCHDOWN_ALT_M):
            return True
        if observation.distance_m is not None and observation.distance_m <= float(self.settings.PRECISION_LANDING_TOUCHDOWN_ALT_M):
            return True
        if observation.area is not None and observation.area >= 50000.0:
            return True
        return False

    def _is_aligned(self, observation: PrecisionLandingObservation) -> bool:
        if observation.center_x is None or observation.center_y is None:
            return False

        if self.settings.PRECISION_LANDING_TARGET_TOLERANCE_PX <= 0:
            return False

        if observation.center_x is not None and observation.center_y is not None:
            frame_center_tolerance = float(self.settings.PRECISION_LANDING_TARGET_TOLERANCE_PX)
            if observation.lateral_error_x_m is not None and observation.lateral_error_y_m is not None:
                # Use metric pose if available. Treat values within the configured lateral gain band as aligned.
                metric_tolerance = float(self.settings.PRECISION_LANDING_LATERAL_GAIN) * frame_center_tolerance
                return abs(observation.lateral_error_x_m) <= metric_tolerance and abs(observation.lateral_error_y_m) <= metric_tolerance
        return False

    @staticmethod
    def _clamp(value: float, limit: float) -> float:
        if value > limit:
            return limit
        if value < -limit:
            return -limit
        return value
