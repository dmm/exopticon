"""Unit tests for the offline live-IPC replay harness."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterator

from exopticon_analysis.replay import (
    ClipDemuxInfo,
    DemuxedPacket,
    replay_clips,
    replay_multistream,
)

# Minimal test-only subprocess stub implementing the wire protocol without a GPU.
_STUB_WORKER_CODE = """
from exopticon_analysis.protocol import (
    BBox, CameraRemovedMessage, LogEvent, MetricsEvent, PacketMessage,
    ReadyEvent, ShutdownMessage, TrackEvent, TrackPayload,
    open_protocol_streams, read_inbound_frame, write_worker_event_frame,
)

pin, pout = open_protocol_streams()
write_worker_event_frame(pout, ReadyEvent(model="test-stub"))
tracks = {}
counts = {}
total = 0
next_id = 1

def close_cam(cam):
    trk = tracks.pop(cam, None)
    if trk is not None:
        write_worker_event_frame(pout, TrackEvent(kind="track_closed", track=trk))

while True:
    msg = read_inbound_frame(pin)
    if msg is None or isinstance(msg, ShutdownMessage):
        break
    if isinstance(msg, PacketMessage):
        total += 1
        c = counts.get(msg.camera_name, 0) + 1
        counts[msg.camera_name] = c
        if msg.camera_name not in tracks and c >= 2:
            trk = TrackPayload(
                camera_name=msg.camera_name, worker_track_id=next_id, label="person",
                start_time_us=msg.utc_us, confirmed_time_us=msg.utc_us, end_time_us=msg.utc_us,
                detection_count=c, max_confidence=0.9, mean_confidence=0.9,
                best_frame_time_us=msg.utc_us, best_bbox=BBox(0, 0, 100, 200),
            )
            next_id += 1
            tracks[msg.camera_name] = trk
            write_worker_event_frame(pout, TrackEvent(kind="track_confirmed", track=trk))
        elif msg.camera_name in tracks:
            tracks[msg.camera_name].end_time_us = msg.utc_us
            tracks[msg.camera_name].detection_count = c
    elif isinstance(msg, CameraRemovedMessage):
        close_cam(msg.camera_name)
        counts.pop(msg.camera_name, None)
        write_worker_event_frame(pout, LogEvent(level="info", message=f"removed camera state for {msg.camera_name}"))

for cam in list(tracks):
    close_cam(cam)
write_worker_event_frame(pout, MetricsEvent(total, total, 0, 0, 0.0, 0.0))
"""

_STUB_WORKER_CMD = [sys.executable, "-c", _STUB_WORKER_CODE]


def _synthetic_demux(clip_path: Path) -> tuple[ClipDemuxInfo, Iterator[DemuxedPacket]]:
    info = ClipDemuxInfo(duration_sec=0.6)

    def _gen() -> Iterator[DemuxedPacket]:
        for i in range(4):
            yield DemuxedPacket(
                codec="h264",
                pts_90k=i * 18_000,
                rel_us=i * 200_000,
                duration_us=200_000,
                payload=bytes([0, 0, 0, 1, 0x65, i]),
            )

    return info, _gen()


def test_replay_clips_collects_closed_tracks_per_clip_from_live_worker() -> None:
    ready, results, metrics = replay_clips(
        [Path("clip_a.mp4"), Path("clip_b.mp4")],
        _STUB_WORKER_CMD,
        speed=0.0,
        demux_fn=_synthetic_demux,
    )

    assert ready.model == "test-stub"
    assert len(results) == 2
    assert [r.clip_name for r in results] == ["clip_a.mp4", "clip_b.mp4"]
    for res in results:
        assert len(res.tracks) == 1
        assert res.tracks[0].label == "person"
        assert res.tracks[0].detection_count == 4
    assert metrics is not None
    assert metrics.decoded_frames == 8


def test_replay_multistream_interleaves_streams_over_stdin_pipe() -> None:
    res = replay_multistream(
        [Path("clip_a.mp4"), Path("clip_b.mp4")],
        _STUB_WORKER_CMD,
        num_streams=4,
        duration_sec=0.3,
        realtime=False,
        demux_fn=_synthetic_demux,
    )

    assert res.model == "test-stub"
    assert res.packets_sent > 0
    assert res.decoded_frames == res.packets_sent
    assert res.confirmed_tracks == 4
    assert res.closed_tracks == 4


def test_cli_replay_enables_no_drop_by_default_for_accuracy_mode_only() -> None:
    from exopticon_analysis.cli import _worker_cmd_from_args, build_parser

    parser = build_parser()

    acc_args = parser.parse_args(["replay", "clip.mp4"])
    assert acc_args.speed == 0.0
    assert acc_args.allow_drops is False
    cmd_acc = _worker_cmd_from_args(acc_args, force_no_drop=True)
    assert "--no-drop" in cmd_acc

    allow_args = parser.parse_args(["replay", "clip.mp4", "--allow-drops"])
    cmd_allow = _worker_cmd_from_args(allow_args, force_no_drop=False)
    assert "--no-drop" not in cmd_allow

    multi_args = parser.parse_args(["replay", "clip.mp4", "--streams", "4"])
    cmd_multi = _worker_cmd_from_args(multi_args, force_no_drop=False)
    assert "--no-drop" not in cmd_multi
