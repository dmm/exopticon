"""Data models for detections, tracks, timings, and evaluation results."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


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


@dataclass(slots=True)
class Detection:
    """Single-frame object detection output."""

    label: str
    confidence: float
    bbox: BBox


@dataclass(slots=True)
class TrackObservation:
    """Sampled observation along a track for timeline/path inspection."""

    timestamp_sec: float
    frame_index: int
    confidence: float
    bbox: BBox

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_sec": round(self.timestamp_sec, 3),
            "frame_index": self.frame_index,
            "confidence": round(self.confidence, 4),
            "bbox": self.bbox.to_dict(),
        }


@dataclass(slots=True)
class BestFrame:
    """Representative frame metadata for downstream async analysis (e.g. face detection)."""

    timestamp_sec: float
    frame_index: int
    confidence: float
    bbox: BBox
    snapshot_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "timestamp_sec": round(self.timestamp_sec, 3),
            "frame_index": self.frame_index,
            "confidence": round(self.confidence, 4),
            "bbox": self.bbox.to_dict(),
        }
        if self.snapshot_path is not None:
            data["snapshot_path"] = self.snapshot_path
        return data


@dataclass(slots=True)
class Track:
    """High-level object track suitable for alerting, timeline display, and search."""

    track_id: int
    label: str
    confirmed: bool
    start_sec: float
    confirmed_sec: float | None
    end_sec: float
    detection_count: int
    max_confidence: float
    mean_confidence: float
    best_frame: BestFrame
    observations: list[TrackObservation] = field(default_factory=list)

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "label": self.label,
            "confirmed": self.confirmed,
            "start_sec": round(self.start_sec, 3),
            "confirmed_sec": (
                round(self.confirmed_sec, 3) if self.confirmed_sec is not None else None
            ),
            "end_sec": round(self.end_sec, 3),
            "duration_sec": round(self.duration_sec, 3),
            "detection_count": self.detection_count,
            "max_confidence": round(self.max_confidence, 4),
            "mean_confidence": round(self.mean_confidence, 4),
            "best_frame": self.best_frame.to_dict(),
            "observations": [obs.to_dict() for obs in self.observations],
        }


@dataclass(slots=True)
class StageTimings:
    """Per-stage wall-clock timing and frame counts for benchmarking."""

    total_wall_sec: float = 0.0
    decode_sec: float = 0.0
    motion_sec: float = 0.0
    detect_sec: float = 0.0
    track_sec: float = 0.0
    snapshot_sec: float = 0.0
    decoded_frames: int = 0
    sampled_frames: int = 0
    motion_triggered_frames: int = 0
    detected_frames: int = 0

    @property
    def motion_pass_rate(self) -> float:
        if self.sampled_frames == 0:
            return 0.0
        return self.motion_triggered_frames / self.sampled_frames

    def realtime_factor(self, clip_duration_sec: float) -> float:
        if self.total_wall_sec <= 0.0:
            return 0.0
        return clip_duration_sec / self.total_wall_sec

    def to_dict(self, clip_duration_sec: float) -> dict[str, Any]:
        d = asdict(self)
        for key in (
            "total_wall_sec",
            "decode_sec",
            "motion_sec",
            "detect_sec",
            "track_sec",
            "snapshot_sec",
        ):
            d[key] = round(d[key], 4)
        d["motion_pass_rate"] = round(self.motion_pass_rate, 4)
        d["realtime_factor"] = round(self.realtime_factor(clip_duration_sec), 2)
        d["sampled_fps_achieved"] = (
            round(self.sampled_frames / self.total_wall_sec, 2)
            if self.total_wall_sec > 0.0
            else 0.0
        )
        return d


@dataclass(slots=True)
class ClipResult:
    """Complete pipeline output for a single video clip."""

    clip_name: str
    clip_path: str
    width: int
    height: int
    duration_sec: float
    tracks: list[Track]
    tentative_discarded: int
    timings: StageTimings
    config: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_name": self.clip_name,
            "clip_path": self.clip_path,
            "width": self.width,
            "height": self.height,
            "duration_sec": round(self.duration_sec, 3),
            "confirmed_track_count": len(self.tracks),
            "tentative_discarded": self.tentative_discarded,
            "timings": self.timings.to_dict(self.duration_sec),
            "config": self.config,
            "tracks": [t.to_dict() for t in self.tracks],
        }
