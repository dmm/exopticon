"""Unit tests for ground-truth interval evaluation."""

from __future__ import annotations

from pathlib import Path

from exopticon_analysis.evaluator import (
    ClipResult,
    GroundTruthInterval,
    GroundTruthManifest,
    evaluate_clip,
    load_ground_truth,
    summarize_evaluations,
)
from exopticon_analysis.protocol import BBox, TrackPayload

BASE_US = 1_766_500_000_000_000


def _make_track(
    track_id: int,
    start: float,
    end: float,
    confirmed_sec: float | None = None,
    label: str = "person",
) -> TrackPayload:
    conf = confirmed_sec if confirmed_sec is not None else start + 0.4
    return TrackPayload(
        camera_name="cam",
        worker_track_id=track_id,
        label=label,
        start_time_us=BASE_US + int(round(start * 1_000_000)),
        confirmed_time_us=BASE_US + int(round(conf * 1_000_000)),
        end_time_us=BASE_US + int(round(end * 1_000_000)),
        detection_count=5,
        max_confidence=0.85,
        mean_confidence=0.78,
        best_frame_time_us=BASE_US + int(round(start * 1_000_000)),
        best_bbox=BBox(0, 0, 100, 200),
    )


def _make_result(clip_name: str, tracks: list[TrackPayload]) -> ClipResult:
    return ClipResult(
        clip_name=clip_name,
        duration_sec=120.0,
        wall_sec=5.0,
        base_utc_us=BASE_US,
        tracks=tracks,
    )


def test_empty_ground_truth_flags_confirmed_track_as_false_positive() -> None:
    manifest = GroundTruthManifest(tolerance_sec=2.0, clips={"idle.mp4": []})
    result = _make_result("idle.mp4", [_make_track(1, 30.0, 34.0)])

    ev = evaluate_clip(result, manifest)

    assert ev.annotated is True
    assert ev.passed is False
    assert ev.false_positive_track_ids == [1]
    assert ev.false_negative_count == 0


def test_split_tracks_covering_one_interval_pass_without_false_positives() -> None:
    manifest = GroundTruthManifest(
        tolerance_sec=2.0,
        clips={"linger.mp4": [GroundTruthInterval(10.0, 50.0, label="person")]},
    )
    result = _make_result(
        "linger.mp4",
        [
            _make_track(1, 10.6, 22.0, confirmed_sec=11.0),
            _make_track(2, 35.0, 49.0, confirmed_sec=35.4),
        ],
    )

    ev = evaluate_clip(result, manifest)

    assert ev.passed is True
    assert ev.false_positive_count == 0
    assert ev.false_negative_count == 0
    assert ev.interval_matches[0].covering_track_ids == [1, 2]
    assert ev.interval_matches[0].alert_latency_sec == 1.0


def test_unmatched_required_interval_counts_as_false_negative_while_optional_does_not() -> None:
    manifest = GroundTruthManifest(
        tolerance_sec=1.0,
        clips={
            "edge.mp4": [
                GroundTruthInterval(10.0, 20.0, label="person", optional=False),
                GroundTruthInterval(40.0, 41.0, label="person", optional=True),
            ]
        },
    )
    result = _make_result("edge.mp4", [])

    ev = evaluate_clip(result, manifest)

    assert ev.passed is False
    assert ev.false_negative_count == 1
    assert ev.required_interval_count == 1
    assert ev.matched_interval_count == 0


def test_null_intervals_clip_is_marked_unannotated_and_skipped_in_summary(
    tmp_path: Path,
) -> None:
    gt_file = tmp_path / "gt.yaml"
    gt_file.write_text(
        "tolerance_sec: 2.0\n"
        "clips:\n"
        "  idle.mp4:\n"
        "    intervals: []\n"
        "  todo.mp4:\n"
        "    intervals: null\n",
        encoding="utf-8",
    )
    manifest = load_ground_truth(gt_file)

    ev_idle = evaluate_clip(_make_result("idle.mp4", []), manifest)
    ev_todo = evaluate_clip(
        _make_result("todo.mp4", [_make_track(1, 5.0, 8.0)]), manifest
    )
    summary = summarize_evaluations([ev_idle, ev_todo])

    assert ev_todo.annotated is False
    assert ev_todo.passed is None
    assert summary["annotated_clips"] == 1
    assert summary["unannotated_clips"] == ["todo.mp4"]
    assert summary["total_false_positives"] == 0
    assert summary["all_passed"] is True
