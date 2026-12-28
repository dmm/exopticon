"""Shared data models and length-delimited stdin/stdout wire protocol for EXOPTICON.

Framing:
  - Inbound (EXOPTICON -> Worker, stdin):
      [u32 BE total_len][u32 BE header_json_len][UTF-8 JSON header][raw bytes]
      where total_len == 4 + header_json_len + len(raw_bytes)
  - Outbound (Worker -> EXOPTICON, stdout):
      [u32 BE payload_len][UTF-8 JSON event]
"""

from __future__ import annotations

import json
import os
import struct
import sys
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Literal

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 16 * 1024 * 1024

_U32_BE = struct.Struct(">I")


class ProtocolError(ValueError):
    """Raised when an incoming or outgoing wire frame is malformed."""


@dataclass(slots=True)
class BBox:
    """Axis-aligned bounding box in original frame pixel coordinates."""

    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def width(self) -> float:
        return max(0.0, self.x2 - self.x1)

    @property
    def height(self) -> float:
        return max(0.0, self.y2 - self.y1)

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x1 + self.x2) * 0.5, (self.y1 + self.y2) * 0.5)

    def iou(self, other: BBox) -> float:
        ix1 = max(self.x1, other.x1)
        iy1 = max(self.y1, other.y1)
        ix2 = min(self.x2, other.x2)
        iy2 = min(self.y2, other.y2)
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        if inter <= 0.0:
            return 0.0
        union = self.area + other.area - inter
        return inter / union if union > 0.0 else 0.0

    def to_dict(self) -> dict[str, float]:
        return {
            "x1": round(self.x1, 1),
            "y1": round(self.y1, 1),
            "x2": round(self.x2, 1),
            "y2": round(self.y2, 1),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BBox:
        return cls(
            x1=float(data["x1"]),
            y1=float(data["y1"]),
            x2=float(data["x2"]),
            y2=float(data["y2"]),
        )


@dataclass(slots=True)
class Detection:
    """Single-frame object detection output."""

    label: str
    confidence: float
    bbox: BBox


@dataclass(slots=True)
class TrackObservation:
    """Sampled observation along a track."""

    time_us: int
    confidence: float
    bbox: BBox

    def to_dict(self) -> dict[str, Any]:
        return {
            "time_us": self.time_us,
            "confidence": round(self.confidence, 4),
            "bbox": self.bbox.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrackObservation:
        return cls(
            time_us=int(data["time_us"]),
            confidence=float(data["confidence"]),
            bbox=BBox.from_dict(data["bbox"]),
        )


@dataclass(slots=True)
class TrackPayload:
    """Confirmed object track shared across tracking, wire protocol, and evaluation."""

    camera_name: str
    worker_track_id: int
    label: str
    start_time_us: int
    confirmed_time_us: int
    end_time_us: int
    detection_count: int
    max_confidence: float
    mean_confidence: float
    best_frame_time_us: int
    best_bbox: BBox
    observations: list[TrackObservation] = field(default_factory=list)
    snapshot_jpeg_b64: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "camera_name": self.camera_name,
            "worker_track_id": self.worker_track_id,
            "label": self.label,
            "start_time_us": self.start_time_us,
            "confirmed_time_us": self.confirmed_time_us,
            "end_time_us": self.end_time_us,
            "detection_count": self.detection_count,
            "max_confidence": round(self.max_confidence, 4),
            "mean_confidence": round(self.mean_confidence, 4),
            "best_frame_time_us": self.best_frame_time_us,
            "best_bbox": self.best_bbox.to_dict(),
            "observations": [obs.to_dict() for obs in self.observations],
        }
        if self.snapshot_jpeg_b64 is not None:
            data["snapshot_jpeg_b64"] = self.snapshot_jpeg_b64
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrackPayload:
        raw_snap = data.get("snapshot_jpeg_b64")
        return cls(
            camera_name=str(data["camera_name"]),
            worker_track_id=int(data["worker_track_id"]),
            label=str(data["label"]),
            start_time_us=int(data["start_time_us"]),
            confirmed_time_us=int(data["confirmed_time_us"]),
            end_time_us=int(data["end_time_us"]),
            detection_count=int(data["detection_count"]),
            max_confidence=float(data["max_confidence"]),
            mean_confidence=float(data["mean_confidence"]),
            best_frame_time_us=int(data["best_frame_time_us"]),
            best_bbox=BBox.from_dict(data["best_bbox"]),
            observations=[
                TrackObservation.from_dict(o) for o in data.get("observations", [])
            ],
            snapshot_jpeg_b64=str(raw_snap) if raw_snap is not None else None,
        )


# --- Inbound messages (EXOPTICON -> Worker) ---


@dataclass(slots=True)
class PacketMessage:
    camera_name: str
    codec: str
    pts_90k: int
    duration_us: int
    utc_us: int
    payload: bytes

    def header_dict(self) -> dict[str, Any]:
        return {
            "type": "packet",
            "camera_name": self.camera_name,
            "codec": self.codec,
            "pts_90k": self.pts_90k,
            "duration_us": self.duration_us,
            "utc_us": self.utc_us,
        }


@dataclass(slots=True)
class CameraRemovedMessage:
    camera_name: str

    def header_dict(self) -> dict[str, Any]:
        return {"type": "camera_removed", "camera_name": self.camera_name}


@dataclass(slots=True)
class ShutdownMessage:
    def header_dict(self) -> dict[str, Any]:
        return {"type": "shutdown"}


InboundMessage = PacketMessage | CameraRemovedMessage | ShutdownMessage


# --- Outbound events (Worker -> EXOPTICON) ---


@dataclass(slots=True)
class ReadyEvent:
    model: str
    protocol_version: int = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "ready",
            "protocol_version": self.protocol_version,
            "model": self.model,
        }


@dataclass(slots=True)
class TrackEvent:
    kind: Literal["track_confirmed", "track_updated", "track_closed"]
    track: TrackPayload

    def to_dict(self) -> dict[str, Any]:
        d = self.track.to_dict()
        d["type"] = self.kind
        return d


@dataclass(slots=True)
class MetricsEvent:
    decoded_frames: int
    analyzed_frames: int
    dropped_frames: int
    active_tracks: int
    inference_latency_p50_ms: float
    inference_latency_p95_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "metrics",
            "decoded_frames": self.decoded_frames,
            "analyzed_frames": self.analyzed_frames,
            "dropped_frames": self.dropped_frames,
            "active_tracks": self.active_tracks,
            "inference_latency_p50_ms": self.inference_latency_p50_ms,
            "inference_latency_p95_ms": self.inference_latency_p95_ms,
        }


@dataclass(slots=True)
class LogEvent:
    level: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"type": "log", "level": self.level, "message": self.message}


WorkerEvent = ReadyEvent | TrackEvent | MetricsEvent | LogEvent


def _read_exact(stream: BinaryIO, size: int) -> bytes | None:
    """Read exactly `size` bytes; returns None on clean EOF before any bytes."""
    if size == 0:
        return b""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            if not chunks:
                return None
            raise ProtocolError(
                f"unexpected EOF after {size - remaining} of {size} bytes"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks) if len(chunks) > 1 else chunks[0]


def encode_inbound_frame(message: InboundMessage) -> bytes:
    """Encode an inbound message to `[total_len][header_len][header_json][payload]`."""
    header_bytes = json.dumps(
        message.header_dict(), separators=(",", ":")
    ).encode("utf-8")
    payload = message.payload if isinstance(message, PacketMessage) else b""
    total_len = 4 + len(header_bytes) + len(payload)
    if total_len > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"inbound frame exceeds max size ({total_len} > {MAX_FRAME_BYTES})"
        )
    return (
        _U32_BE.pack(total_len)
        + _U32_BE.pack(len(header_bytes))
        + header_bytes
        + payload
    )


def decode_inbound_body(body: bytes) -> InboundMessage:
    """Decode an inbound frame body (after the outer 4-byte `total_len` prefix)."""
    if len(body) > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"inbound frame exceeds max size ({len(body)} > {MAX_FRAME_BYTES})"
        )
    if len(body) < 4:
        raise ProtocolError("inbound frame shorter than 4-byte header length")

    (header_len,) = _U32_BE.unpack_from(body, 0)
    payload_offset = 4 + header_len
    if payload_offset > len(body):
        raise ProtocolError(
            f"inbound header length {header_len} exceeds frame body length {len(body) - 4}"
        )

    try:
        header = json.loads(body[4:payload_offset].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"invalid inbound header JSON: {exc}") from exc

    if not isinstance(header, dict):
        raise ProtocolError("inbound header JSON must be an object")

    msg_type = header.get("type")
    payload = body[payload_offset:]
    try:
        if msg_type == "packet":
            return PacketMessage(
                camera_name=str(header["camera_name"]),
                codec=str(header["codec"]),
                pts_90k=int(header["pts_90k"]),
                duration_us=int(header["duration_us"]),
                utc_us=int(header["utc_us"]),
                payload=payload,
            )
        if msg_type == "camera_removed":
            return CameraRemovedMessage(camera_name=str(header["camera_name"]))
        if msg_type == "shutdown":
            return ShutdownMessage()
    except (KeyError, TypeError, ValueError) as exc:
        raise ProtocolError(
            f"invalid fields for inbound type {msg_type!r}: {exc}"
        ) from exc

    raise ProtocolError(f"unknown inbound message type: {msg_type!r}")


def read_inbound_frame(stream: BinaryIO) -> InboundMessage | None:
    """Read the next length-prefixed inbound message, or None on clean EOF."""
    len_bytes = _read_exact(stream, 4)
    if len_bytes is None:
        return None
    (total_len,) = _U32_BE.unpack(len_bytes)
    if total_len > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"inbound frame exceeds max size ({total_len} > {MAX_FRAME_BYTES})"
        )
    body = _read_exact(stream, total_len)
    if body is None:
        raise ProtocolError("unexpected EOF reading inbound frame body")
    return decode_inbound_body(body)


def write_inbound_frame(stream: BinaryIO, message: InboundMessage) -> None:
    stream.write(encode_inbound_frame(message))
    stream.flush()


def encode_worker_event_frame(event: WorkerEvent) -> bytes:
    """Encode an outbound WorkerEvent to `[len][utf8 JSON]`."""
    body = json.dumps(event.to_dict(), separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"worker event exceeds max size ({len(body)} > {MAX_FRAME_BYTES})"
        )
    return _U32_BE.pack(len(body)) + body


def decode_worker_event_body(body: bytes) -> WorkerEvent:
    """Decode an outbound WorkerEvent from its JSON payload."""
    if len(body) > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"worker event exceeds max size ({len(body)} > {MAX_FRAME_BYTES})"
        )
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"invalid worker event JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ProtocolError("worker event JSON must be an object")

    ev_type = data.get("type")
    try:
        if ev_type == "ready":
            return ReadyEvent(
                protocol_version=int(data["protocol_version"]),
                model=str(data["model"]),
            )
        if ev_type in ("track_confirmed", "track_updated", "track_closed"):
            return TrackEvent(kind=ev_type, track=TrackPayload.from_dict(data))
        if ev_type == "metrics":
            return MetricsEvent(
                decoded_frames=int(data["decoded_frames"]),
                analyzed_frames=int(data["analyzed_frames"]),
                dropped_frames=int(data["dropped_frames"]),
                active_tracks=int(data["active_tracks"]),
                inference_latency_p50_ms=float(data["inference_latency_p50_ms"]),
                inference_latency_p95_ms=float(data["inference_latency_p95_ms"]),
            )
        if ev_type == "log":
            return LogEvent(
                level=str(data["level"]),
                message=str(data["message"]),
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise ProtocolError(
            f"invalid fields for worker event {ev_type!r}: {exc}"
        ) from exc

    raise ProtocolError(f"unknown worker event type: {ev_type!r}")


def write_worker_event_frame(stream: BinaryIO, event: WorkerEvent) -> None:
    stream.write(encode_worker_event_frame(event))
    stream.flush()


def read_worker_event_frame(stream: BinaryIO) -> WorkerEvent | None:
    """Read the next length-prefixed WorkerEvent, or None on clean EOF."""
    len_bytes = _read_exact(stream, 4)
    if len_bytes is None:
        return None
    (body_len,) = _U32_BE.unpack(len_bytes)
    if body_len > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"worker event exceeds max size ({body_len} > {MAX_FRAME_BYTES})"
        )
    body = _read_exact(stream, body_len)
    if body is None:
        raise ProtocolError("unexpected EOF reading worker event body")
    return decode_worker_event_body(body)


def open_protocol_streams() -> tuple[BinaryIO, BinaryIO]:
    """Claim FD 0/1 for binary protocol I/O and redirect stdout (FD 1) to stderr.

    This ensures stray prints or C-library warnings (FFmpeg, NVDEC, Ultralytics)
    never corrupt the length-delimited binary protocol on stdout.
    """
    sys.stdout.flush()
    proto_out_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    proto_in = os.fdopen(os.dup(0), "rb", buffering=0)
    proto_out = os.fdopen(proto_out_fd, "wb", buffering=0)
    return proto_in, proto_out
