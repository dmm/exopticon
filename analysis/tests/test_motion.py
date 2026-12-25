"""Unit tests for GPU/tensor EMA motion detection."""

from __future__ import annotations

import torch

from exopticon_analysis.motion import GpuMotionDetector, MotionConfig


def _solid_frame(value: int, height: int = 120, width: int = 160) -> torch.Tensor:
    return torch.full((3, height, width), value, dtype=torch.uint8)


def test_static_scene_does_not_trigger_motion_after_first_frame() -> None:
    detector = GpuMotionDetector(
        MotionConfig(
            downscale_width=160,
            pixel_diff_threshold=20.0,
            min_motion_fraction=0.01,
            always_detect_first_frame=True,
        )
    )
    batch = torch.stack([_solid_frame(100) for _ in range(5)], dim=0)

    triggered, fractions = detector.process_batch(batch)

    assert triggered.tolist() == [True, False, False, False, False]
    assert fractions[1:].max().item() == 0.0


def test_moving_patch_triggers_motion_only_on_changed_frame() -> None:
    detector = GpuMotionDetector(
        MotionConfig(
            downscale_width=160,
            pixel_diff_threshold=25.0,
            min_motion_fraction=0.02,
            blur_kernel=3,
            always_detect_first_frame=False,
        )
    )
    f0 = _solid_frame(50)
    f1 = _solid_frame(50)
    f2 = _solid_frame(50)
    f2[:, 20:70, 30:80] = 220  # 50x50 patch = 13% of 120x160 frame
    f3 = _solid_frame(50)

    triggered, fractions = detector.process_batch(torch.stack([f0, f1, f2, f3], dim=0))

    assert triggered.tolist() == [False, False, True, False]
    assert fractions[2].item() > 0.05


def test_disabled_motion_detector_triggers_every_frame() -> None:
    detector = GpuMotionDetector(MotionConfig(enabled=False))
    batch = torch.stack([_solid_frame(80) for _ in range(4)], dim=0)

    triggered, _ = detector.process_batch(batch)

    assert triggered.tolist() == [True, True, True, True]
