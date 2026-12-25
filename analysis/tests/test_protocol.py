"""Unit tests for the stdin/stdout wire protocol shared with EXOPTICON."""

from __future__ import annotations

import io
import json
import struct

import pytest

from exopticon_analysis.protocol import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    CameraRemovedMessage,
    LogEvent,
    MetricsEvent,
    PacketMessage,
    ProtocolError,
    ReadyEvent,
    ShutdownMessage,
    TrackEvent,
    WireBBox,
    WireTrackObservation,
    WireTrackPayload,
    decode_inbound_body,
    decode_worker_event_body,
    encode_inbound_frame,
    encode_worker_event_frame,
    read_inbound_frame,
    read_worker_event_frame,
    write_inbound_frame,
    write_worker_event_frame,
)


def _sample_track() -> WireTrackPayload:
    return WireTrackPayload(
        camera_name="backyard",
        worker_track_id=42,
        label="person",
        start_time_us=1_766_500_000_000_000,
        confirmed_time_us=1_766_500_000_400_000,
        end_time_us=1_766_500_005_000_000,
        detection_count=15,
        max_confidence=0.91,
        mean_confidence=0.84,
        best_frame_time_us=1_766_500_002_000_000,
        best_bbox=WireBBox(x1=120.5, y1=240.0, x2=310.25, y2=680.75),
        observations=[
            WireTrackObservation(
                time_us=1_766_500_000_000_000,
                confidence=0.78,
                bbox=WireBBox(x1=100.0, y1=230.0, x2=290.0, y2=660.0),
            )
        ],
    )


def test_all_inbound_messages_round_trip_with_raw_payload_bytes() -> None:
    cases = [
        PacketMessage(
            camera_name="backyard",
            codec="h264",
            pts_90k=270_000,
            duration_us=66_667,
            utc_us=1_766_500_000_123_456,
            payload=bytes([0x00, 0x00, 0x00, 0x01, 0x67, 0x64, 0xFF]),
        ),
        CameraRemovedMessage(camera_name="frontdoor"),
        ShutdownMessage(),
    ]

    for expected in cases:
        buf = io.BytesIO()
        write_inbound_frame(buf, expected)
        raw = buf.getvalue()

        (outer_len,) = struct.unpack_from(">I", raw, 0)
        assert outer_len == len(raw) - 4

        assert decode_inbound_body(raw[4:]) == expected

        buf.seek(0)
        assert read_inbound_frame(buf) == expected
        assert read_inbound_frame(buf) is None


def test_all_worker_events_round_trip_and_preserve_type_tags() -> None:
    track = _sample_track()
    cases = [
        ("ready", ReadyEvent(model="yolo11s_960_b16_fp16.engine")),
        ("track_confirmed", TrackEvent(kind="track_confirmed", track=track)),
        ("track_updated", TrackEvent(kind="track_updated", track=track)),
        ("track_closed", TrackEvent(kind="track_closed", track=track)),
        (
            "metrics",
            MetricsEvent(
                decoded_frames=300,
                analyzed_frames=100,
                dropped_frames=1,
                active_tracks=2,
                inference_latency_p50_ms=19.3,
                inference_latency_p95_ms=32.7,
            ),
        ),
        ("log", LogEvent(level="info", message="worker ready")),
    ]

    for expected_tag, event in cases:
        buf = io.BytesIO()
        write_worker_event_frame(buf, event)
        raw = buf.getvalue()

        (outer_len,) = struct.unpack_from(">I", raw, 0)
        assert outer_len == len(raw) - 4

        parsed = json.loads(raw[4:].decode("utf-8"))
        assert parsed["type"] == expected_tag

        assert decode_worker_event_body(raw[4:]) == event

        buf.seek(0)
        assert read_worker_event_frame(buf) == event
        assert read_worker_event_frame(buf) is None


def test_truncated_and_oversize_inbound_frames_raise_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        decode_inbound_body(b"\x00\x01")

    with pytest.raises(ProtocolError):
        decode_inbound_body(struct.pack(">I", 50) + b"{}")

    too_large = io.BytesIO(struct.pack(">I", MAX_FRAME_BYTES + 1))
    with pytest.raises(ProtocolError):
        read_inbound_frame(too_large)


def test_unknown_worker_event_type_raises_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        decode_worker_event_body(b'{"type":"unknown_event"}')


def test_ready_event_uses_current_protocol_version() -> None:
    frame = encode_worker_event_frame(ReadyEvent(model="skeleton"))
    decoded = decode_worker_event_body(frame[4:])
    assert isinstance(decoded, ReadyEvent)
    assert decoded.protocol_version == PROTOCOL_VERSION


def test_multiple_back_to_back_inbound_frames_stream_cleanly() -> None:
    stream = io.BytesIO(
        encode_inbound_frame(
            PacketMessage("cam1", "h264", 90_000, 66_667, 1000, b"\x00\x00\x01\x65")
        )
        + encode_inbound_frame(CameraRemovedMessage("cam1"))
        + encode_inbound_frame(ShutdownMessage())
    )

    first = read_inbound_frame(stream)
    second = read_inbound_frame(stream)
    third = read_inbound_frame(stream)
    eof = read_inbound_frame(stream)

    assert isinstance(first, PacketMessage)
    assert first.payload == b"\x00\x00\x01\x65"
    assert second == CameraRemovedMessage("cam1")
    assert third == ShutdownMessage()
    assert eof is None
