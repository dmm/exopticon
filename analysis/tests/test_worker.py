"""Unit tests for GpuAnalysisWorker using synthetic packet decoders and stub detector."""

from __future__ import annotations

import io
import os
import threading
import time

import torch

from exopticon_analysis.detector import DetectorConfig, LetterboxTransform
from exopticon_analysis.protocol import (
    BBox,
    CameraRemovedMessage,
    Detection,
    MetricsEvent,
    PacketMessage,
    ReadyEvent,
    ShutdownMessage,
    TrackEvent,
    encode_inbound_frame,
    read_worker_event_frame,
)
from exopticon_analysis.tracker import TrackerConfig
from exopticon_analysis.worker import GpuAnalysisWorker, GpuWorkerConfig


class _StubDecoder:
    """Returns a bright or dark RGB tensor based on the first payload byte."""

    def __init__(self) -> None:
        self.closed = False

    def decode(
        self, payload: bytes, codec: str, utc_us: int
    ) -> list[tuple[torch.Tensor, int]]:
        val = int(payload[0]) if payload else 0
        return [(torch.full((3, 108, 192), val, dtype=torch.uint8), utc_us)]

    def close(self) -> None:
        self.closed = True


class _IntensityStubDetector:
    @property
    def input_hw(self) -> tuple[int, int]:
        return (64, 96)

    @property
    def input_dtype(self) -> torch.dtype:
        return torch.float32

    def warmup(self, batch_size: int = 1) -> None:
        return None

    def detect_prepped_batch(
        self,
        prepped_bchw: torch.Tensor,
        transforms: list[LetterboxTransform],
    ) -> list[list[Detection]]:
        out: list[list[Detection]] = []
        for i in range(int(prepped_bchw.shape[0])):
            if prepped_bchw[i].float().mean().item() > 0.5:
                out.append([Detection("person", 0.9, BBox(10.0, 20.0, 80.0, 100.0))])
            else:
                out.append([])
        return out


def _drain_events(buf: io.BytesIO) -> list[object]:
    buf.seek(0)
    events: list[object] = []
    while True:
        ev = read_worker_event_frame(buf)
        if ev is None:
            break
        events.append(ev)
    return events


def test_gpu_analysis_worker_decodes_subsamples_tracks_and_closes_on_removal_and_shutdown() -> None:
    decoders: list[_StubDecoder] = []

    def make_decoder(_codec: str) -> _StubDecoder:
        dec = _StubDecoder()
        decoders.append(dec)
        return dec

    base_us = 1_766_500_000_000_000
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    in_stream = os.fdopen(in_r, "rb", buffering=0)
    writer = os.fdopen(in_w, "wb", buffering=0)
    out_reader = os.fdopen(out_r, "rb", buffering=0)
    out_stream = os.fdopen(out_w, "wb", buffering=0)

    cfg = GpuWorkerConfig(
        target_fps=5.0,
        max_batch_size=4,
        batch_wait_ms=0.0,
        metrics_interval_sec=60.0,
        detector=DetectorConfig(model_name="stub-yolo", device="cpu", half=False),
        tracker=TrackerConfig(
            confirm_min_hits=2,
            confirm_min_peak_confidence=0.5,
            update_interval_sec=0.3,
        ),
    )
    worker = GpuAnalysisWorker(
        cfg, detector=_IntensityStubDetector(), decoder_factory=make_decoder
    )

    events: list[object] = []
    ready_seen = threading.Event()

    def collect_events() -> None:
        try:
            while True:
                ev = read_worker_event_frame(out_reader)
                if ev is None:
                    break
                events.append(ev)
                if isinstance(ev, ReadyEvent):
                    ready_seen.set()
        finally:
            out_reader.close()

    def feed_packets() -> None:
        try:
            assert ready_seen.wait(timeout=10.0)
            for i in range(3):
                writer.write(
                    encode_inbound_frame(
                        PacketMessage(
                            "front",
                            "h264",
                            i * 22_500,
                            250_000,
                            base_us + i * 250_000,
                            bytes([220]),
                        )
                    )
                )
                writer.flush()
                time.sleep(0.03)
            writer.write(encode_inbound_frame(CameraRemovedMessage("front")))
            writer.flush()
            time.sleep(0.03)

            for i in range(2):
                writer.write(
                    encode_inbound_frame(
                        PacketMessage(
                            "back",
                            "h264",
                            i * 22_500,
                            250_000,
                            base_us + (10 + i) * 250_000,
                            bytes([220]),
                        )
                    )
                )
                writer.flush()
                time.sleep(0.03)
            writer.write(encode_inbound_frame(ShutdownMessage()))
            writer.flush()
        finally:
            writer.close()

    collector = threading.Thread(target=collect_events)
    feeder = threading.Thread(target=feed_packets)
    collector.start()
    feeder.start()
    try:
        rc = worker.run(in_stream, out_stream)
    finally:
        in_stream.close()
        out_stream.close()
        feeder.join(timeout=5.0)
        collector.join(timeout=5.0)

    assert rc == 0
    assert len(decoders) == 2
    assert all(d.closed for d in decoders)

    assert isinstance(events[0], ReadyEvent)
    assert events[0].model == "stub-yolo"

    track_events = [e for e in events if isinstance(e, TrackEvent)]
    front_kinds = [e.kind for e in track_events if e.track.camera_name == "front"]
    back_kinds = [e.kind for e in track_events if e.track.camera_name == "back"]
    assert front_kinds[0] == "track_confirmed"
    assert front_kinds[-1] == "track_closed"
    assert back_kinds == ["track_confirmed", "track_closed"]

    back_confirmed = [
        e.track
        for e in track_events
        if e.track.camera_name == "back" and e.kind == "track_confirmed"
    ][0]
    assert back_confirmed.snapshot_jpeg_b64 is not None
    jpeg_bytes = __import__("base64").b64decode(back_confirmed.snapshot_jpeg_b64)
    assert jpeg_bytes.startswith(b"\xff\xd8\xff")

    back_closed = [
        e.track
        for e in track_events
        if e.track.camera_name == "back" and e.kind == "track_closed"
    ][0]
    assert back_closed.start_time_us == base_us + 10 * 250_000
    assert back_closed.end_time_us == base_us + 11 * 250_000
    # Snapshot was already emitted on track_confirmed and did not improve afterward.
    assert back_closed.snapshot_jpeg_b64 is None

    assert isinstance(events[-1], MetricsEvent)
    assert events[-1].decoded_frames == 5
    assert events[-1].analyzed_frames == 5
