"""
WebSocket connection manager for real-time telemetry streaming.
Manages per-vehicle and fleet-wide subscriptions from dashboard clients.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class TelemetryWebSocketManager:
    """
    Manages WebSocket connections and channel-based subscriptions.

    Channels:
        vehicle:{vehicle_id}  – single vehicle telemetry
        fleet:{fleet_id}      – all vehicles in a fleet
        org:{org_id}          – all vehicles in an organization
        alerts:{org_id}       – alert stream
    """

    def __init__(self):
        # channel_name -> set of WebSocket connections
        self._subscriptions: dict[str, set[WebSocket]] = defaultdict(set)
        # ws -> set of channels
        self._ws_channels: dict[WebSocket, set[str]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket, channels: list[str]) -> None:
        """Accept a WebSocket connection and subscribe to channels."""
        await ws.accept()
        await self.subscribe(ws, channels)
        logger.info("WS connected: subscribed to %s", channels)

    async def subscribe(self, ws: WebSocket, channels: list[str]) -> None:
        """Subscribe an already-connected WebSocket to channels."""
        if not channels:
            return
        async with self._lock:
            for channel in channels:
                self._subscriptions[channel].add(ws)
                self._ws_channels[ws].add(channel)

    async def unsubscribe(self, ws: WebSocket, channels: list[str]) -> None:
        """Unsubscribe a WebSocket from the given channels."""
        if not channels:
            return
        async with self._lock:
            current = self._ws_channels.get(ws)
            for channel in channels:
                self._subscriptions[channel].discard(ws)
                if current is not None:
                    current.discard(channel)
                if not self._subscriptions[channel]:
                    self._subscriptions.pop(channel, None)

            if current is not None and not current:
                self._ws_channels.pop(ws, None)

    async def disconnect(self, ws: WebSocket) -> None:
        """Remove a WebSocket from all subscriptions."""
        async with self._lock:
            channels = list(self._ws_channels.get(ws, set()))
        await self.unsubscribe(ws, channels)
        logger.info("WS disconnected: removed from %s channels", len(channels))

    async def broadcast_to_channel(self, channel: str, data: dict) -> None:
        """Send data to all WebSocket connections subscribed to a channel."""
        async with self._lock:
            subscribers = set(self._subscriptions.get(channel, set()))
        if not subscribers:
            return

        message = json.dumps(data)
        dead_connections: list[WebSocket] = []

        for ws in subscribers:
            try:
                await ws.send_text(message)
            except Exception:
                dead_connections.append(ws)

        for ws in dead_connections:
            await self.disconnect(ws)

    async def broadcast_telemetry(self, vehicle_id: str, org_id: str, data: dict) -> None:
        """Broadcast telemetry to all relevant channels."""
        # Send to vehicle-specific subscribers
        await self.broadcast_to_channel(f"vehicle:{vehicle_id}", {
            "type": "telemetry",
            "vehicle_id": vehicle_id,
            "data": data,
        })

        # Send to org-wide subscribers
        await self.broadcast_to_channel(f"org:{org_id}", {
            "type": "telemetry",
            "vehicle_id": vehicle_id,
            "data": data,
        })

    async def broadcast_alert(self, org_id: str, alert: dict) -> None:
        """Broadcast alert to org subscribers."""
        await self.broadcast_to_channel(f"alerts:{org_id}", {
            "type": "alert",
            "data": alert,
        })

    async def broadcast_mission(self, vehicle_id: str, org_id: str, data: dict) -> None:
        """Broadcast mission assignment/status updates."""
        await self.broadcast_to_channel(f"vehicle:{vehicle_id}", {
            "type": "mission",
            "vehicle_id": vehicle_id,
            "data": data,
        })
        await self.broadcast_to_channel(f"org:{org_id}", {
            "type": "mission",
            "vehicle_id": vehicle_id,
            "data": data,
        })

    @property
    def connection_count(self) -> int:
        return len(self._ws_channels)

    @property
    def channel_count(self) -> int:
        return len(self._subscriptions)


# Singleton instance
ws_manager = TelemetryWebSocketManager()

