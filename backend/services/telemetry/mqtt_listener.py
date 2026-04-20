"""MQTT listener for telemetry + heartbeat messages."""
from __future__ import annotations

import logging

from backend.shared.mqtt_runtime import get_mqtt

from .service import process_telemetry, process_heartbeat

logger = logging.getLogger(__name__)


async def start_telemetry_listener() -> None:
    """Subscribe to telemetry topics and route messages into the telemetry pipeline.

    Expected topics:
      - aerocommand/{org_id}/telemetry/{vehicle_id}/raw
      - aerocommand/{org_id}/telemetry/{vehicle_id}/heartbeat

    Note: This function registers handlers and returns; the shared MQTT runtime
    keeps the connection alive in the background.
    """

    mqtt = await get_mqtt()

    async def _handle(topic: str, payload: dict) -> None:
        parts = topic.split("/")
        if len(parts) < 5:
            return

        # aerocommand/{org_id}/telemetry/{vehicle_id}/{sub}
        org_id = parts[1]
        domain = parts[2]
        if domain != "telemetry":
            return

        vehicle_id = parts[3]
        sub = parts[4]

        try:
            if sub == "raw":
                await process_telemetry(org_id, vehicle_id, payload)
            elif sub == "heartbeat":
                await process_heartbeat(org_id, vehicle_id, payload)
        except Exception as exc:
            logger.error("Telemetry MQTT handler failed for %s: %s", topic, exc)

    await mqtt.subscribe("aerocommand/+/telemetry/+/raw", _handle)
    await mqtt.subscribe("aerocommand/+/telemetry/+/heartbeat", _handle)
