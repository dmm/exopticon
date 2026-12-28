"""Unit tests for object tracking and tentative-to-confirmed track promotion."""

from __future__ import annotations

from exopticon_analysis.protocol import BBox, Detection
from exopticon_analysis.tracker import ObjectTracker, TrackerConfig

US = 1_000_000


def _person(x1: float, y1: float, x2: float, y2: float, conf: float = 0.8) -> Detection:
    return Detection(label="person", confidence=conf, bbox=BBox(x1, y1, x2, y2))


def test_single_frame_false_positive_is_discarded_without_confirmation() -> None:
    tracker = ObjectTracker(
        "front",
        1920,
        1080,
        TrackerConfig(confirm_min_hits=3, tentative_max_age_sec=1.5),
    )

    tracker.update(1 * US, [_person(100, 100, 200, 300, conf=0.75)])
    tracker.expire(3 * US)
    tracks, discarded = tracker.finalize()

    assert tracks == []
    assert discarded == 1


def test_consistent_detections_promote_track_and_record_best_frame() -> None:
    tracker = ObjectTracker(
        "front",
        1920,
        1080,
        TrackerConfig(
            confirm_min_hits=3,
            confirm_min_peak_confidence=0.6,
            confirmed_max_age_sec=3.0,
        ),
    )

    tracker.update(10_000_000, [_person(100, 100, 200, 300, conf=0.55)])
    tracker.update(10_200_000, [_person(105, 100, 205, 300, conf=0.88)])
    tracker.update(10_400_000, [_person(110, 100, 210, 300, conf=0.72)])
    tracks, discarded = tracker.finalize()

    assert discarded == 0
    assert len(tracks) == 1
    track = tracks[0]
    assert track.camera_name == "front"
    assert track.start_time_us == 10_000_000
    assert track.confirmed_time_us == 10_400_000
    assert track.end_time_us == 10_400_000
    assert track.detection_count == 3
    assert track.best_frame_time_us == 10_200_000
    assert track.max_confidence == 0.88


def test_low_confidence_track_never_confirms_even_with_many_hits() -> None:
    tracker = ObjectTracker(
        "front",
        1920,
        1080,
        TrackerConfig(confirm_min_hits=2, confirm_min_peak_confidence=0.6),
    )

    tracker.update(1_000_000, [_person(10, 10, 80, 180, conf=0.40)])
    tracker.update(1_200_000, [_person(12, 10, 82, 180, conf=0.45)])
    tracker.update(1_400_000, [_person(14, 10, 84, 180, conf=0.48)])
    tracks, discarded = tracker.finalize()

    assert tracks == []
    assert discarded == 1


def test_gap_exceeding_confirmed_max_age_splits_lingering_person_cleanly() -> None:
    tracker = ObjectTracker(
        "front",
        1920,
        1080,
        TrackerConfig(confirm_min_hits=2, confirmed_max_age_sec=3.0),
    )

    tracker.update(1_000_000, [_person(100, 100, 200, 300, conf=0.8)])
    tracker.update(1_200_000, [_person(102, 100, 202, 300, conf=0.85)])
    tracker.expire(5_000_000)
    tracker.update(6_000_000, [_person(100, 100, 200, 300, conf=0.82)])
    tracker.update(6_200_000, [_person(102, 100, 202, 300, conf=0.84)])
    tracks, discarded = tracker.finalize()

    assert discarded == 0
    assert len(tracks) == 2
    assert (tracks[0].start_time_us, tracks[0].end_time_us) == (1_000_000, 1_200_000)
    assert (tracks[1].start_time_us, tracks[1].end_time_us) == (6_000_000, 6_200_000)


def test_streaming_lifecycle_events_emit_confirmed_updated_and_closed_in_order() -> None:
    tracker = ObjectTracker(
        "front",
        1920,
        1080,
        TrackerConfig(
            confirm_min_hits=2,
            confirm_min_peak_confidence=0.5,
            update_interval_sec=5.0,
            confirmed_max_age_sec=3.0,
            observation_interval_sec=0.5,
            max_observations=3,
        ),
    )

    tracker.update(1_000_000, [_person(100, 100, 200, 300, conf=0.7)])
    assert tracker.drain_events() == []

    tracker.update(1_200_000, [_person(102, 100, 202, 300, conf=0.8)])
    ev_confirm = tracker.drain_events()
    assert [e.kind for e in ev_confirm] == ["track_confirmed"]
    assert tracker.active_confirmed_count == 1

    # Before update_interval_sec (5s), no update event yet.
    tracker.update(3_000_000, [_person(104, 100, 204, 300, conf=0.85)])
    assert tracker.drain_events() == []

    # At >= 5s since confirmation, emits track_updated and bounds observations to max_observations.
    tracker.update(4_000_000, [_person(106, 100, 206, 300, conf=0.86)])
    tracker.update(6_500_000, [_person(108, 100, 208, 300, conf=0.90)])
    ev_update = tracker.drain_events()
    assert [e.kind for e in ev_update] == ["track_updated"]
    assert len(ev_update[0].track.observations) == 3

    # Advancing past confirmed_max_age_sec emits track_closed.
    tracker.expire(10_000_000)
    ev_close = tracker.drain_events()
    assert [e.kind for e in ev_close] == ["track_closed"]
    assert tracker.active_confirmed_count == 0


def test_retain_finished_false_does_not_accumulate_closed_tracks_in_memory() -> None:
    tracker = ObjectTracker(
        "front",
        1920,
        1080,
        TrackerConfig(confirm_min_hits=1, confirm_min_peak_confidence=0.5, confirmed_max_age_sec=1.0),
        retain_finished=False,
    )

    tracker.update(1_000_000, [_person(100, 100, 200, 300, conf=0.9)])
    tracker.expire(3_000_000)
    ev = tracker.drain_events()
    assert [e.kind for e in ev] == ["track_confirmed", "track_closed"]
    tracks, _ = tracker.finalize()
    assert tracks == []
