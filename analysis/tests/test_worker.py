"""Unit tests for the stdlib-only skeleton analysis worker."""

from __future__ import annotations

import io

from exopticon_analysis.protocol import (
    CameraRemovedMessage,
    LogEvent,
    MetricsEvent,
    PacketMessage,
    ReadyEvent,
    ShutdownMessage,
    TrackEvent,
    encode_inbound_frame,
    read_worker_event_frame,
)
from exopticon_analysis.worker import SkeletonWorker, SkeletonWorkerConfig


def _drain_events(buf: io.BytesIO) -> list[object]:
    buf.seek(0)
    events: list[object] = []
    while True:
        ev = read_worker_event_frame(buf)
        if ev is None:
            break
        events.append(ev)
    return events


def test_skeleton_worker_emits_ready_metrics_and_exits_cleanly_on_shutdown() -> None:
    inbound = io.BytesIO(
        encode_inbound_frame(PacketMessage("front", "h264", 90_000, 66_667, 1000, b"\x00\x01"))
        + encode_inbound_frame(PacketMessage("front", "h264", 96_000, 66_667, 2000, b"\x00\x02"))
        + encode_inbound_frame(ShutdownMessage())
    )
    outbound = io.BytesIO()

    rc = SkeletonWorker(
        SkeletonWorkerConfig(synthetic_track_packets=0, metrics_interval_packets=10)
    ).run(inbound, outbound)

    assert rc == 0
    events = _drain_events(outbound)
    assert isinstance(events[0], ReadyEvent)
    assert events[0].model == "skeleton"
    assert isinstance(events[-1], MetricsEvent)
    assert events[-1].decoded_frames == 2
    assert events[-1].active_tracks == 0


def test_skeleton_worker_synthetic_tracks_confirm_update_and_close_on_removal_and_shutdown() -> None:
    inbound = io.BytesIO(
        encode_inbound_frame(PacketMessage("front", "h264", 90_000, 66_667, 1_000, b"\x01"))
        + encode_inbound_frame(PacketMessage("front", "h264", 96_000, 66_667, 2_000, b"\x02"))
        + encode_inbound_frame(PacketMessage("front", "h264", 102_000, 66_667, 3_000, b"\x03"))
        + encode_inbound_frame(CameraRemovedMessage("front"))
        + encode_inbound_frame(PacketMessage("back", "h264", 90_000, 66_667, 4_000, b"\x04"))
        + encode_inbound_frame(PacketMessage("back", "h264", 96_000, 66_667, 5_000, b"\x05"))
        + encode_inbound_frame(ShutdownMessage())
    )
    outbound = io.BytesIO()

    rc = SkeletonWorker(
        SkeletonWorkerConfig(synthetic_track_packets=2, metrics_interval_packets=100)
    ).run(inbound, outbound)

    assert rc == 0
    events = _drain_events(outbound)
    track_events = [e for e in events if isinstance(e, TrackEvent)]

    assert [(e.kind, e.track.camera_name, e.track.detection_count) for e in track_events] == [
        ("track_confirmed", "front", 2),
        ("track_updated", "front", 3),
        ("track_closed", "front", 3),
        ("track_confirmed", "back", 2),
        ("track_closed", "back", 2),
    ]
    assert any(isinstance(e, LogEvent) and "front" in e.message for e in events)
