"""Integration tests for AnalysisPipeline using synthetic decoders and detectors."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import torch

from exopticon_analysis.decoder import DecodedBatch, VideoMetadata
from exopticon_analysis.detector import DetectorConfig
from exopticon_analysis.models import BBox, Detection
from exopticon_analysis.motion import MotionConfig
from exopticon_analysis.pipeline import AnalysisPipeline, PipelineConfig
from exopticon_analysis.tracker import TrackerConfig


class _SyntheticDecoder:
    def __init__(self, batches: list[DecodedBatch], width: int, height: int) -> None:
        self._batches = batches
        self._metadata = VideoMetadata(width=width, height=height, average_fps=5.0)
        self._last_ts = batches[-1].timestamps_sec[-1] if batches else 0.0

    @property
    def metadata(self) -> VideoMetadata:
        return self._metadata

    @property
    def last_timestamp_sec(self) -> float:
        return self._last_ts

    def iter_batches(self) -> Iterator[DecodedBatch]:
        yield from self._batches


class _StubDetector:
    """Returns a person detection whenever frame mean intensity exceeds threshold."""

    def __init__(self) -> None:
        self.calls: int = 0
        self.frames_seen: int = 0

    def warmup(self, frame_height: int, frame_width: int) -> None:
        return None

    def detect_batch(self, frames_bchw: torch.Tensor) -> list[list[Detection]]:
        self.calls += 1
        self.frames_seen += int(frames_bchw.shape[0])
        out: list[list[Detection]] = []
        for i in range(frames_bchw.shape[0]):
            if frames_bchw[i].float().mean().item() > 100.0:
                out.append(
                    [Detection("person", 0.9, BBox(20.0, 20.0, 80.0, 100.0))]
                )
            else:
                out.append([])
        return out


def test_pipeline_skips_detector_on_static_frames_and_saves_snapshot_for_confirmed_track(
    tmp_path: Path,
) -> None:
    static = torch.full((3, 120, 160), 40, dtype=torch.uint8)
    moving = torch.full((3, 120, 160), 40, dtype=torch.uint8)
    moving[:, 10:110, 10:150] = 220

    # 3 static frames, then 3 moving frames with person, then 2 static frames.
    frames = torch.stack(
        [static, static, static, moving, moving, moving, static, static], dim=0
    )
    batch = DecodedBatch(
        frames_bchw=frames,
        timestamps_sec=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4],
        frame_indices=list(range(8)),
        raw_decoded_count=24,
    )
    decoder = _SyntheticDecoder([batch], width=160, height=120)
    detector = _StubDetector()

    cfg = PipelineConfig(
        save_snapshots=True,
        motion=MotionConfig(
            downscale_width=160,
            pixel_diff_threshold=35.0,
            min_motion_fraction=0.05,
            always_detect_first_frame=False,
        ),
        detector=DetectorConfig(device="cpu", half=False),
        tracker=TrackerConfig(confirm_min_hits=3, confirm_min_peak_confidence=0.5),
    )
    pipeline = AnalysisPipeline(cfg, detector=detector)
    snap_dir = tmp_path / "snapshots"

    result = pipeline.run_clip(
        Path("synthetic_clip.mp4"), snapshot_dir=snap_dir, decoder=decoder
    )

    assert detector.calls == 1
    assert detector.frames_seen == 3
    assert result.timings.sampled_frames == 8
    assert result.timings.motion_triggered_frames == 3
    assert len(result.tracks) == 1
    track = result.tracks[0]
    assert track.confirmed is True
    assert track.best_frame.snapshot_path is not None
    assert Path(track.best_frame.snapshot_path).is_file()
