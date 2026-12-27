"""Unit tests for multi-stream load-shedding buffer, fixed letterboxing, and benchmark runner."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import torch

from exopticon_analysis.benchmark import (
    BenchmarkConfig,
    LatestFrameSlot,
    MultiStreamBenchmark,
    ReadyFrame,
)
from exopticon_analysis.detector import (
    DetectorConfig,
    LetterboxTransform,
    letterbox_to_fixed_gpu,
)
from exopticon_analysis.models import BBox, Detection


def _ready_frame(stream_id: int, idx: int) -> ReadyFrame:
    return ReadyFrame(
        stream_id=stream_id,
        timestamp_sec=idx * 0.2,
        frame_index=idx,
        ready_wall_sec=time.perf_counter(),
        tensor_chw=torch.zeros((3, 64, 96), dtype=torch.float32),
        transform=LetterboxTransform(1920, 1080, 20.0, 16.875, 0.0, 0.0),
    )


def test_latest_frame_slot_drops_unread_frame_and_keeps_newest() -> None:
    slot = LatestFrameSlot(stream_id=0)

    assert slot.put(_ready_frame(0, 1)) is False
    assert slot.put(_ready_frame(0, 2)) is True
    assert slot.put(_ready_frame(0, 3)) is True

    taken = slot.take()
    assert taken is not None
    assert taken.frame_index == 3
    assert slot.take() is None
    assert slot.produced == 3
    assert slot.dropped == 2
    assert slot.consumed == 1


def test_letterbox_to_fixed_gpu_preserves_aspect_ratio_and_maps_corners_accurately() -> None:
    # 4:3 frame into 16:9 fixed canvas (544x960) should add horizontal padding.
    frame = torch.full((3, 1200, 1600), 255, dtype=torch.uint8)
    prepped, tf = letterbox_to_fixed_gpu(
        frame, target_h=544, target_w=960, dtype=torch.float32
    )

    assert tuple(prepped.shape) == (3, 544, 960)
    assert tf.orig_w == 1600
    assert tf.orig_h == 1200
    assert tf.pad_x > 0.0
    assert tf.pad_y == 0.0
    # Unmapping active content bounds recovers original width and height.
    content_right = 960.0 - tf.pad_x
    recovered_w = (content_right - tf.pad_x) * tf.scale_x
    recovered_h = (544.0 - 2.0 * tf.pad_y) * tf.scale_y
    assert abs(recovered_w - 1600.0) < 5.0
    assert abs(recovered_h - 1200.0) < 5.0


class _SlowStubDetector:
    """Stub detector with configurable latency to trigger deterministic load shedding."""

    def __init__(self, delay_sec: float = 0.0) -> None:
        self.delay_sec = delay_sec
        self.batch_sizes: list[int] = []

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
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        b = int(prepped_bchw.shape[0])
        self.batch_sizes.append(b)
        return [
            [Detection("person", 0.9, BBox(10.0, 10.0, 100.0, 200.0))]
            for _ in range(b)
        ]


class _FastSyntheticProducer:
    def __init__(
        self,
        *,
        stream_id: int,
        slot: LatestFrameSlot,
        ready_signal: threading.Event,
        start_barrier: threading.Barrier,
        stop_event: threading.Event,
        interval_sec: float = 0.01,
        **_: object,
    ) -> None:
        self.stream_id = stream_id
        self.slot = slot
        self.ready_signal = ready_signal
        self.start_barrier = start_barrier
        self.stop_event = stop_event
        self.interval_sec = interval_sec
        self.width = 1920
        self.height = 1080
        self.raw_decoded_frames = 0
        self.error: str | None = None

    def run(self) -> None:
        self.start_barrier.wait(timeout=5.0)
        idx = 0
        while not self.stop_event.is_set():
            self.raw_decoded_frames += 1
            self.slot.put(_ready_frame(self.stream_id, idx))
            self.ready_signal.set()
            idx += 1
            self.stop_event.wait(self.interval_sec)


def test_multistream_benchmark_sheds_load_and_bounds_latency_when_detector_is_slower() -> None:
    detector = _SlowStubDetector(delay_sec=0.05)
    cfg = BenchmarkConfig(
        num_streams=4,
        duration_sec=0.35,
        target_fps=50.0,
        realtime=False,
        max_batch_size=4,
        batch_wait_ms=0.0,
        detector=DetectorConfig(device="cpu", half=False),
    )
    bench = MultiStreamBenchmark(
        cfg,
        detector=detector,
        producer_factory=lambda **kw: _FastSyntheticProducer(interval_sec=0.01, **kw),
    )

    res = bench.run([Path("clip_a.mp4"), Path("clip_b.mp4")])

    assert res.total_sampled_frames > res.total_analyzed_frames
    assert res.total_dropped_frames > 0
    assert res.drop_rate > 0.0
    assert res.batch_count >= 3
    assert res.total_confirmed_tracks == 4
    # Because drop-oldest keeps only the freshest frame, median latency stays near ~1 batch time.
    assert res.latency_p50_ms < 200.0
