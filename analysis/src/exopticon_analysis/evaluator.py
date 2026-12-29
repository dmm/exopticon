"""Ground-truth interval evaluator for automatic FP/FN and latency scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .protocol import TrackPayload


@dataclass(slots=True)
class ClipResult:
    """Replay output for a single video clip."""

    clip_name: str
    duration_sec: float
    wall_sec: float
    base_utc_us: int
    tracks: list[TrackPayload]
    decoded_frames: int = 0
    analyzed_frames: int = 0
    dropped_frames: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_name": self.clip_name,
            "duration_sec": round(self.duration_sec, 3),
            "wall_sec": round(self.wall_sec, 3),
            "decoded_frames": self.decoded_frames,
            "analyzed_frames": self.analyzed_frames,
            "dropped_frames": self.dropped_frames,
            "confirmed_track_count": len(self.tracks),
            "tracks": [t.to_dict() for t in self.tracks],
        }


@dataclass(slots=True)
class GroundTruthInterval:
    start: float
    end: float
    label: str = "person"
    optional: bool = False


@dataclass(slots=True)
class GroundTruthManifest:
    tolerance_sec: float
    clips: dict[str, list[GroundTruthInterval] | None]


@dataclass(slots=True)
class IntervalMatch:
    interval: GroundTruthInterval
    matched: bool
    covering_track_ids: list[int] = field(default_factory=list)
    alert_latency_sec: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.interval.start,
            "end": self.interval.end,
            "label": self.interval.label,
            "optional": self.interval.optional,
            "matched": self.matched,
            "covering_track_ids": self.covering_track_ids,
            "alert_latency_sec": (
                round(self.alert_latency_sec, 3)
                if self.alert_latency_sec is not None
                else None
            ),
        }


@dataclass(slots=True)
class ClipEvaluation:
    clip_name: str
    annotated: bool
    confirmed_tracks: int
    false_positive_track_ids: list[int] = field(default_factory=list)
    false_negative_count: int = 0
    matched_interval_count: int = 0
    required_interval_count: int = 0
    interval_matches: list[IntervalMatch] = field(default_factory=list)

    @property
    def false_positive_count(self) -> int:
        return len(self.false_positive_track_ids)

    @property
    def passed(self) -> bool | None:
        if not self.annotated:
            return None
        return self.false_positive_count == 0 and self.false_negative_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_name": self.clip_name,
            "annotated": self.annotated,
            "passed": self.passed,
            "confirmed_tracks": self.confirmed_tracks,
            "false_positive_count": self.false_positive_count,
            "false_positive_track_ids": self.false_positive_track_ids,
            "false_negative_count": self.false_negative_count,
            "matched_interval_count": self.matched_interval_count,
            "required_interval_count": self.required_interval_count,
            "interval_matches": [m.to_dict() for m in self.interval_matches],
        }


def load_ground_truth(path: Path) -> GroundTruthManifest:
    """Load ground_truth.yaml into a GroundTruthManifest."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    tolerance = float(raw.get("tolerance_sec", 2.0))
    raw_clips = raw.get("clips") or {}
    clips: dict[str, list[GroundTruthInterval] | None] = {}

    for clip_name, entry in raw_clips.items():
        if entry is None:
            clips[clip_name] = None
            continue
        raw_intervals = entry.get("intervals")
        if raw_intervals is None:
            clips[clip_name] = None
            continue
        clips[clip_name] = [
            GroundTruthInterval(
                start=float(item["start"]),
                end=float(item["end"]),
                label=str(item.get("label", "person")),
                optional=bool(item.get("optional", False)),
            )
            for item in raw_intervals
        ]

    return GroundTruthManifest(tolerance_sec=tolerance, clips=clips)


def _rel_sec(utc_us: int, base_utc_us: int) -> float:
    return (utc_us - base_utc_us) / 1_000_000.0


def _overlaps(
    track: TrackPayload,
    base_utc_us: int,
    interval: GroundTruthInterval,
    tolerance_sec: float,
) -> bool:
    if track.label != interval.label:
        return False
    start_sec = _rel_sec(track.start_time_us, base_utc_us)
    end_sec = _rel_sec(track.end_time_us, base_utc_us)
    return (
        end_sec >= (interval.start - tolerance_sec)
        and start_sec <= (interval.end + tolerance_sec)
    )


def evaluate_clip(
    result: ClipResult,
    manifest: GroundTruthManifest,
) -> ClipEvaluation:
    """Score a single ClipResult against a GroundTruthManifest."""
    intervals = manifest.clips.get(result.clip_name)
    if intervals is None:
        return ClipEvaluation(
            clip_name=result.clip_name,
            annotated=False,
            confirmed_tracks=len(result.tracks),
        )

    tol = manifest.tolerance_sec
    matched_track_ids: set[int] = set()
    interval_matches: list[IntervalMatch] = []
    fn_count = 0
    matched_required = 0
    required_count = 0

    for gt in intervals:
        covering = [
            t for t in result.tracks if _overlaps(t, result.base_utc_us, gt, tol)
        ]
        for t in covering:
            matched_track_ids.add(t.worker_track_id)

        alert_latency: float | None = None
        if covering:
            confirm_times = [
                _rel_sec(t.confirmed_time_us, result.base_utc_us) for t in covering
            ]
            alert_latency = min(confirm_times) - gt.start

        matched = len(covering) > 0
        if not gt.optional:
            required_count += 1
            if matched:
                matched_required += 1
            else:
                fn_count += 1

        interval_matches.append(
            IntervalMatch(
                interval=gt,
                matched=matched,
                covering_track_ids=[t.worker_track_id for t in covering],
                alert_latency_sec=alert_latency,
            )
        )

    fp_track_ids = [
        t.worker_track_id
        for t in result.tracks
        if t.worker_track_id not in matched_track_ids
    ]

    return ClipEvaluation(
        clip_name=result.clip_name,
        annotated=True,
        confirmed_tracks=len(result.tracks),
        false_positive_track_ids=fp_track_ids,
        false_negative_count=fn_count,
        matched_interval_count=matched_required,
        required_interval_count=required_count,
        interval_matches=interval_matches,
    )


def summarize_evaluations(evaluations: list[ClipEvaluation]) -> dict[str, Any]:
    """Aggregate evaluation metrics across clips."""
    annotated = [e for e in evaluations if e.annotated]
    unannotated = [e.clip_name for e in evaluations if not e.annotated]
    total_fp = sum(e.false_positive_count for e in annotated)
    total_fn = sum(e.false_negative_count for e in annotated)
    total_matched = sum(e.matched_interval_count for e in annotated)
    total_required = sum(e.required_interval_count for e in annotated)
    latencies = [
        m.alert_latency_sec
        for e in annotated
        for m in e.interval_matches
        if m.matched and m.alert_latency_sec is not None and not m.interval.optional
    ]

    return {
        "annotated_clips": len(annotated),
        "unannotated_clips": unannotated,
        "total_false_positives": total_fp,
        "total_false_negatives": total_fn,
        "matched_intervals": total_matched,
        "required_intervals": total_required,
        "mean_alert_latency_sec": (
            round(sum(latencies) / len(latencies), 3) if latencies else None
        ),
        "all_passed": all(e.passed for e in annotated) if annotated else None,
        "clips": [e.to_dict() for e in evaluations],
    }
