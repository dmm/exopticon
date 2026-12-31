"""Lightweight object tracker with tentative-to-confirmed track promotion."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .protocol import BBox, Detection, TrackEvent, TrackObservation, TrackPayload

_US_PER_SEC = 1_000_000


@dataclass(slots=True)
class TrackerConfig:
    """Configuration for multi-frame track association and false-positive filtering."""

    iou_threshold: float = 0.2
    max_center_distance_norm: float = 0.15
    confirm_min_hits: int = 3
    confirm_min_peak_confidence: float = 0.55
    tentative_max_age_sec: float = 1.5
    confirmed_max_age_sec: float = 3.0
    observation_interval_sec: float = 0.5
    update_interval_sec: float = 5.0
    max_observations: int = 120


@dataclass(slots=True)
class _ActiveTrack:
    camera_name: str
    track_id: int
    label: str
    start_time_us: int
    last_seen_us: int
    last_bbox: BBox
    hits: int
    confidence_sum: float
    max_confidence: float
    best_frame_time_us: int
    best_confidence: float
    best_bbox: BBox
    confirmed: bool = False
    confirmed_time_us: int | None = None
    last_obs_us: int = -(1 << 60)
    last_update_emitted_us: int = -(1 << 60)
    observations: list[TrackObservation] = field(default_factory=list)

    def to_payload(self) -> TrackPayload:
        confirmed_us = (
            self.confirmed_time_us
            if self.confirmed_time_us is not None
            else self.start_time_us
        )
        return TrackPayload(
            camera_name=self.camera_name,
            worker_track_id=self.track_id,
            label=self.label,
            start_time_us=self.start_time_us,
            confirmed_time_us=confirmed_us,
            end_time_us=self.last_seen_us,
            detection_count=self.hits,
            max_confidence=round(self.max_confidence, 4),
            mean_confidence=round(self.confidence_sum / max(1, self.hits), 4),
            best_frame_time_us=self.best_frame_time_us,
            best_bbox=BBox(
                x1=round(self.best_bbox.x1, 1),
                y1=round(self.best_bbox.y1, 1),
                x2=round(self.best_bbox.x2, 1),
                y2=round(self.best_bbox.y2, 1),
            ),
            observations=list(self.observations),
        )


class ObjectTracker:
    """Associates per-frame detections into confirmed high-level tracks.

    Tracks start tentative and promote to confirmed (alertable) after reaching
    `confirm_min_hits` detections and `confirm_min_peak_confidence`.
    """

    def __init__(
        self,
        camera_name: str,
        frame_width: int,
        frame_height: int,
        config: TrackerConfig | None = None,
        *,
        retain_finished: bool = True,
    ) -> None:
        self.camera_name = camera_name
        self._frame_diag = math.hypot(max(1, frame_width), max(1, frame_height))
        self.config = config or TrackerConfig()
        self._retain_finished = retain_finished

        self._tentative_max_age_us = int(round(self.config.tentative_max_age_sec * _US_PER_SEC))
        self._confirmed_max_age_us = int(round(self.config.confirmed_max_age_sec * _US_PER_SEC))
        self._obs_interval_us = int(round(self.config.observation_interval_sec * _US_PER_SEC))
        self._update_interval_us = int(round(self.config.update_interval_sec * _US_PER_SEC))

        self._next_id = 1
        self._active: list[_ActiveTrack] = []
        self._finished_confirmed: list[TrackPayload] = []
        self._tentative_discarded: int = 0
        self._pending_events: list[TrackEvent] = []

    @property
    def active_confirmed_count(self) -> int:
        return sum(1 for t in self._active if t.confirmed)

    @property
    def active_track_ids(self) -> set[int]:
        return {t.track_id for t in self._active}

    def drain_events(self) -> list[TrackEvent]:
        """Return and clear pending TrackEvents."""
        events = self._pending_events
        self._pending_events = []
        return events

    def _pair_score(self, track: _ActiveTrack, det: Detection) -> float | None:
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

    def expire(self, time_us: int) -> None:
        """Close any active tracks that have gone unseen past their max age."""
        remaining: list[_ActiveTrack] = []
        for track in self._active:
            age_us = time_us - track.last_seen_us
            max_age_us = (
                self._confirmed_max_age_us
                if track.confirmed
                else self._tentative_max_age_us
            )
            if age_us > max_age_us:
                if track.confirmed:
                    closed = track.to_payload()
                    if self._retain_finished:
                        self._finished_confirmed.append(closed)
                    self._pending_events.append(
                        TrackEvent(kind="track_closed", track=closed)
                    )
                else:
                    self._tentative_discarded += 1
            else:
                remaining.append(track)
        self._active = remaining

    def update(
        self, time_us: int, detections: list[Detection]
    ) -> list[tuple[int, BBox]]:
        """Process detections for a single frame at `time_us`.

        Returns `(track_id, bbox)` pairs for tracks whose best frame updated on
        this frame so callers can lazily capture preview snapshots.
        """
        self.expire(time_us)
        best_frame_updates: list[tuple[int, BBox]] = []

        # Greedy best-score bipartite matching.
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
            track.last_seen_us = time_us
            track.last_bbox = det.bbox
            track.hits += 1
            track.confidence_sum += det.confidence

            if det.confidence > track.max_confidence:
                track.max_confidence = det.confidence

            if (det.confidence > track.best_confidence) or (
                det.confidence == track.best_confidence
                and det.bbox.area > track.best_bbox.area
            ):
                track.best_frame_time_us = time_us
                track.best_confidence = det.confidence
                track.best_bbox = det.bbox
                best_frame_updates.append((track.track_id, det.bbox))

            if time_us - track.last_obs_us >= self._obs_interval_us:
                track.observations.append(
                    TrackObservation(
                        time_us=time_us,
                        confidence=round(det.confidence, 4),
                        bbox=det.bbox,
                    )
                )
                if (
                    self.config.max_observations > 0
                    and len(track.observations) > self.config.max_observations
                ):
                    track.observations = track.observations[
                        -self.config.max_observations :
                    ]
                track.last_obs_us = time_us

            if (
                not track.confirmed
                and track.hits >= self.config.confirm_min_hits
                and track.max_confidence >= self.config.confirm_min_peak_confidence
            ):
                track.confirmed = True
                track.confirmed_time_us = time_us
                track.last_update_emitted_us = time_us
                self._pending_events.append(
                    TrackEvent(kind="track_confirmed", track=track.to_payload())
                )
            elif (
                track.confirmed
                and self._update_interval_us > 0
                and (time_us - track.last_update_emitted_us) >= self._update_interval_us
            ):
                track.last_update_emitted_us = time_us
                self._pending_events.append(
                    TrackEvent(kind="track_updated", track=track.to_payload())
                )

        # Create tentative tracks for unmatched detections.
        for d_idx, det in enumerate(detections):
            if d_idx in matched_dets:
                continue
            track_id = self._next_id
            self._next_id += 1
            obs = TrackObservation(
                time_us=time_us,
                confidence=round(det.confidence, 4),
                bbox=det.bbox,
            )
            confirmed = (
                self.config.confirm_min_hits <= 1
                and det.confidence >= self.config.confirm_min_peak_confidence
            )
            new_track = _ActiveTrack(
                camera_name=self.camera_name,
                track_id=track_id,
                label=det.label,
                start_time_us=time_us,
                last_seen_us=time_us,
                last_bbox=det.bbox,
                hits=1,
                confidence_sum=det.confidence,
                max_confidence=det.confidence,
                best_frame_time_us=time_us,
                best_confidence=det.confidence,
                best_bbox=det.bbox,
                confirmed=confirmed,
                confirmed_time_us=time_us if confirmed else None,
                last_obs_us=time_us,
                last_update_emitted_us=time_us if confirmed else -(1 << 60),
                observations=[obs],
            )
            self._active.append(new_track)
            best_frame_updates.append((track_id, det.bbox))
            if confirmed:
                self._pending_events.append(
                    TrackEvent(kind="track_confirmed", track=new_track.to_payload())
                )

        return best_frame_updates

    def finalize(self) -> tuple[list[TrackPayload], int]:
        """Close all active tracks and return `(confirmed_tracks, tentative_discarded)`."""
        for track in self._active:
            if track.confirmed:
                closed = track.to_payload()
                if self._retain_finished:
                    self._finished_confirmed.append(closed)
                self._pending_events.append(
                    TrackEvent(kind="track_closed", track=closed)
                )
            else:
                self._tentative_discarded += 1
        self._active.clear()
        tracks = sorted(
            self._finished_confirmed,
            key=lambda t: (t.start_time_us, t.worker_track_id),
        )
        return tracks, self._tentative_discarded
