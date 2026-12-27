"""Lightweight object tracker with tentative-to-confirmed track promotion."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from .models import BBox, BestFrame, Detection, Track, TrackObservation


@dataclass(slots=True)
class TrackLifecycleEvent:
    """Streaming lifecycle event emitted by ObjectTracker for live workers."""

    kind: Literal["track_confirmed", "track_updated", "track_closed"]
    track: Track


@dataclass(slots=True)
class TrackerConfig:
    """Configuration for multi-frame track association and false-positive filtering."""

    iou_threshold: float = 0.2
    max_center_distance_norm: float = 0.15
    confirm_min_hits: int = 3
    confirm_min_peak_confidence: float = 0.45
    tentative_max_age_sec: float = 1.5
    confirmed_max_age_sec: float = 3.0
    observation_interval_sec: float = 0.5
    update_interval_sec: float = 5.0
    max_observations: int = 120


@dataclass(slots=True)
class _ActiveTrack:
    track_id: int
    label: str
    start_sec: float
    last_seen_sec: float
    last_bbox: BBox
    hits: int
    confidence_sum: float
    max_confidence: float
    best_frame: BestFrame
    confirmed: bool = False
    confirmed_sec: float | None = None
    last_obs_sec: float = -1e9
    last_update_emitted_sec: float = -1e9
    observations: list[TrackObservation] = field(default_factory=list)

    def to_track(self) -> Track:
        return Track(
            track_id=self.track_id,
            label=self.label,
            confirmed=self.confirmed,
            start_sec=self.start_sec,
            confirmed_sec=self.confirmed_sec,
            end_sec=self.last_seen_sec,
            detection_count=self.hits,
            max_confidence=self.max_confidence,
            mean_confidence=self.confidence_sum / max(1, self.hits),
            best_frame=self.best_frame,
            observations=list(self.observations),
        )


class ObjectTracker:
    """Associates per-frame detections into confirmed high-level tracks.

    Tracks start as tentative and only promote to confirmed (alertable) after
    reaching `confirm_min_hits` detections and `confirm_min_peak_confidence`.
    """

    def __init__(
        self,
        frame_width: int,
        frame_height: int,
        config: TrackerConfig | None = None,
    ) -> None:
        self.frame_width = max(1, frame_width)
        self.frame_height = max(1, frame_height)
        self._frame_diag = math.hypot(self.frame_width, self.frame_height)
        self.config = config or TrackerConfig()

        self._next_id = 1
        self._active: list[_ActiveTrack] = []
        self._finished_confirmed: list[Track] = []
        self._tentative_discarded: int = 0
        self._pending_events: list[TrackLifecycleEvent] = []

    @property
    def active_confirmed_count(self) -> int:
        return sum(1 for t in self._active if t.confirmed)

    def drain_events(self) -> list[TrackLifecycleEvent]:
        """Return and clear pending lifecycle events (for live streaming workers)."""
        events = self._pending_events
        self._pending_events = []
        return events

    def _pair_score(self, track: _ActiveTrack, det: Detection) -> float | None:
        """Return association score (higher is better) or None if incompatible."""
        if track.label != det.label:
            return None

        iou = track.last_bbox.iou(det.bbox)
        if iou >= self.config.iou_threshold:
            return 1.0 + iou

        tx, ty = track.last_bbox.center
        dx, dy = det.bbox.center
        dist_norm = math.hypot(tx - dx, ty - dy) / self._frame_diag
        if dist_norm <= self.config.max_center_distance_norm:
            return 1.0 - (dist_norm / max(self.config.max_center_distance_norm, 1e-6))

        return None

    def _expire_stale(self, timestamp_sec: float) -> None:
        remaining: list[_ActiveTrack] = []
        for track in self._active:
            age = timestamp_sec - track.last_seen_sec
            max_age = (
                self.config.confirmed_max_age_sec
                if track.confirmed
                else self.config.tentative_max_age_sec
            )
            if age > max_age:
                if track.confirmed:
                    closed = track.to_track()
                    self._finished_confirmed.append(closed)
                    self._pending_events.append(
                        TrackLifecycleEvent(kind="track_closed", track=closed)
                    )
                else:
                    self._tentative_discarded += 1
            else:
                remaining.append(track)
        self._active = remaining

    def update(
        self,
        timestamp_sec: float,
        frame_index: int,
        detections: list[Detection],
    ) -> list[tuple[int, BBox]]:
        """Process detections for a frame.

        Returns:
            List of `(track_id, bbox)` for tracks whose `best_frame` was updated
            on this frame (so the caller can lazily capture snapshots).
        """
        self._expire_stale(timestamp_sec)
        best_frame_updates: list[tuple[int, BBox]] = []

        # Greedy best-score bipartite matching (simple and deterministic).
        candidates: list[tuple[float, int, int]] = []
        for t_idx, track in enumerate(self._active):
            for d_idx, det in enumerate(detections):
                score = self._pair_score(track, det)
                if score is not None:
                    candidates.append((score, t_idx, d_idx))
        candidates.sort(key=lambda item: item[0], reverse=True)

        matched_tracks: set[int] = set()
        matched_dets: set[int] = set()
        for _, t_idx, d_idx in candidates:
            if t_idx in matched_tracks or d_idx in matched_dets:
                continue
            matched_tracks.add(t_idx)
            matched_dets.add(d_idx)

            track = self._active[t_idx]
            det = detections[d_idx]
            track.last_seen_sec = timestamp_sec
            track.last_bbox = det.bbox
            track.hits += 1
            track.confidence_sum += det.confidence

            is_better = (det.confidence > track.best_frame.confidence) or (
                det.confidence == track.best_frame.confidence
                and det.bbox.area > track.best_frame.bbox.area
            )
            if det.confidence > track.max_confidence:
                track.max_confidence = det.confidence

            if is_better:
                track.best_frame = BestFrame(
                    timestamp_sec=timestamp_sec,
                    frame_index=frame_index,
                    confidence=det.confidence,
                    bbox=det.bbox,
                )
                best_frame_updates.append((track.track_id, det.bbox))

            if (
                timestamp_sec - track.last_obs_sec
                >= self.config.observation_interval_sec
            ):
                track.observations.append(
                    TrackObservation(
                        timestamp_sec=timestamp_sec,
                        frame_index=frame_index,
                        confidence=det.confidence,
                        bbox=det.bbox,
                    )
                )
                if (
                    self.config.max_observations > 0
                    and len(track.observations) > self.config.max_observations
                ):
                    track.observations = track.observations[-self.config.max_observations :]
                track.last_obs_sec = timestamp_sec

            if (
                not track.confirmed
                and track.hits >= self.config.confirm_min_hits
                and track.max_confidence >= self.config.confirm_min_peak_confidence
            ):
                track.confirmed = True
                track.confirmed_sec = timestamp_sec
                track.last_update_emitted_sec = timestamp_sec
                self._pending_events.append(
                    TrackLifecycleEvent(kind="track_confirmed", track=track.to_track())
                )
            elif (
                track.confirmed
                and self.config.update_interval_sec > 0.0
                and (timestamp_sec - track.last_update_emitted_sec)
                >= self.config.update_interval_sec
            ):
                track.last_update_emitted_sec = timestamp_sec
                self._pending_events.append(
                    TrackLifecycleEvent(kind="track_updated", track=track.to_track())
                )

        # Create tentative tracks for unmatched detections.
        for d_idx, det in enumerate(detections):
            if d_idx in matched_dets:
                continue
            track_id = self._next_id
            self._next_id += 1
            best_frame = BestFrame(
                timestamp_sec=timestamp_sec,
                frame_index=frame_index,
                confidence=det.confidence,
                bbox=det.bbox,
            )
            obs = TrackObservation(
                timestamp_sec=timestamp_sec,
                frame_index=frame_index,
                confidence=det.confidence,
                bbox=det.bbox,
            )
            confirmed = (
                self.config.confirm_min_hits <= 1
                and det.confidence >= self.config.confirm_min_peak_confidence
            )
            new_track = _ActiveTrack(
                track_id=track_id,
                label=det.label,
                start_sec=timestamp_sec,
                last_seen_sec=timestamp_sec,
                last_bbox=det.bbox,
                hits=1,
                confidence_sum=det.confidence,
                max_confidence=det.confidence,
                best_frame=best_frame,
                confirmed=confirmed,
                confirmed_sec=timestamp_sec if confirmed else None,
                last_obs_sec=timestamp_sec,
                last_update_emitted_sec=timestamp_sec if confirmed else -1e9,
                observations=[obs],
            )
            self._active.append(new_track)
            if confirmed:
                self._pending_events.append(
                    TrackLifecycleEvent(kind="track_confirmed", track=new_track.to_track())
                )
            best_frame_updates.append((track_id, det.bbox))

        return best_frame_updates

    def step_no_motion(self, timestamp_sec: float) -> None:
        """Advance tracker clock on a frame where detection was skipped."""
        self._expire_stale(timestamp_sec)

    def finalize(self) -> tuple[list[Track], int]:
        """Flush all active tracks and return `(confirmed_tracks, tentative_discarded)`."""
        for track in self._active:
            if track.confirmed:
                closed = track.to_track()
                self._finished_confirmed.append(closed)
                self._pending_events.append(
                    TrackLifecycleEvent(kind="track_closed", track=closed)
                )
            else:
                self._tentative_discarded += 1
        self._active.clear()
        tracks = sorted(self._finished_confirmed, key=lambda t: (t.start_sec, t.track_id))
        return tracks, self._tentative_discarded
