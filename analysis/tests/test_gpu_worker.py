"""Unit tests for GpuAnalysisWorker using synthetic packet decoders and stub detector."""

from __future__ import annotations

import io
import time

import torch

from exopticon_analysis.detector import DetectorConfig, LetterboxTransform
from exopticon_analysis.gpu_worker import GpuAnalysisWorker, GpuWorkerConfig
from exopticon_analysis.models import BBox, Detection
from exopticon_analysis.protocol import (
    CameraRemovedMessage,
    MetricsEvent,
    PacketMessage,
    ReadyEvent,
    ShutdownMessage,
    TrackEvent,
    encode_inbound_frame,
    read_worker_event_frame,
)
from exopticon_analysis.tracker import TrackerConfig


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

    @property
    def is_square_input(self) -> bool:
        return False

    def warmup(self, frame_height: int, frame_width: int) -> None:
        return None

    def detect_batch(self, frames_bchw: torch.Tensor) -> list[list[Detection]]:
        return [[] for _ in range(int(frames_bchw.shape[0]))]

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

    # Stream paced via a tiny pipe-like wrapper so inference thread consumes frames between arrivals.
    r_fd, w_fd = __import__("os").pipe()
    in_stream = __import__("os").fdopen(r_fd, "rb", buffering=0)
    writer = __import__("os").fdopen(w_fd, "wb", buffering=0)
    outbound = io.BytesIO()

    cfg = GpuWorkerConfig(
        target_fps=5.0,
        max_batch_size=4,
        batch_wait_ms=0.0,
        metrics_interval_sec=60.0,
        detector=DetectorConfig(model_name="stub-trt", device="cpu", half=False),
        tracker=TrackerConfig(
            confirm_min_hits=2,
            confirm_min_peak_confidence=0.5,
            update_interval_sec=0.3,
        ),
    )
    worker = GpuAnalysisWorker(
        cfg, detector=_IntensityStubDetector(), decoder_factory=make_decoder
    )

    def feed_packets() -> None:
        try:
            # 3 bright frames on "front" spaced 250ms apart -> confirm at #2, update at #3.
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

            # 2 bright frames on "back" -> confirm, then Shutdown closes it.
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

    feeder = __import__("threading").Thread(target=feed_packets)
    feeder.start()
    try:
        rc = worker.run(in_stream, outbound)
    finally:
        in_stream.close()
        feeder.join(timeout=5.0)

    assert rc == 0
    assert len(decoders) == 2
    assert all(d.closed for d in decoders)

    events = _drain_events(outbound)
    assert isinstance(events[0], ReadyEvent)
    assert events[0].model == "stub-trt"

    track_events = [e for e in events if isinstance(e, TrackEvent)]
    front_kinds = [e.kind for e in track_events if e.track.camera_name == "front"]
    back_kinds = [e.kind for e in track_events if e.track.camera_name == "back"]
    assert front_kinds[0] == "track_confirmed"
    assert front_kinds[-1] == "track_closed"
    assert back_kinds == ["track_confirmed", "track_closed"]

    # UTC timestamps round-trip cleanly back into epoch microseconds.
    back_closed = [
        e.track
        for e in track_events
        if e.track.camera_name == "back" and e.kind == "track_closed"
    ][0]
    assert back_closed.start_time_us == base_us + 10 * 250_000
    assert back_closed.end_time_us == base_us + 11 * 250_000

    assert isinstance(events[-1], MetricsEvent)
    assert events[-1].decoded_frames == 5
    assert events[-1].analyzed_frames == 5
