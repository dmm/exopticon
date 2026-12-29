"""Unit tests for YoloDetector post-processing and minimum bounding-box filtering."""

from __future__ import annotations

import torch

from exopticon_analysis.detector import DetectorConfig, LetterboxTransform, YoloDetector


def _make_stub_detector(
    raw_boxes: list[list[float]], *, min_box_area_frac: float
) -> YoloDetector:
    """Create a YoloDetector instance with a stub end2end model returning fixed NMS boxes."""
    det = object.__new__(YoloDetector)
    det.config = DetectorConfig(
        confidence_threshold=0.35,
        min_box_area_frac=min_box_area_frac,
        half=False,
        device="cpu",
        labels=("person",),
    )
    det.device = torch.device("cpu")
    det._use_half = False
    det._names = {0: "person"}
    det._class_ids = [0]
    det._end2end = True
    det._fixed_hw = (544, 960)
    tensor = (
        torch.tensor([raw_boxes], dtype=torch.float32)
        if raw_boxes
        else torch.zeros((1, 0, 6), dtype=torch.float32)
    )
    det._nn_model = lambda _x: tensor
    return det


def test_min_box_area_frac_filters_tiny_glint_but_keeps_distant_person() -> None:
    # 1920x1080 frame letterboxed to 960x540 (scale=2.0, pad_y=2.0).
    tf = LetterboxTransform(
        orig_w=1920, orig_h=1080, scale_x=2.0, scale_y=2.0, pad_x=0.0, pad_y=2.0
    )
    dummy = torch.zeros((1, 3, 544, 960), dtype=torch.float32)

    # Box 1: 9x23.5 in detector space -> 18x47 px in 1080p (area_frac = 0.000408 < 0.0006)
    # Box 2: 20x50 in detector space  -> 40x100 px in 1080p (area_frac = 0.00193 >= 0.0006)
    raw_boxes = [
        [46.5, 205.5, 55.5, 229.0, 0.58, 0.0],
        [100.0, 102.0, 120.0, 152.0, 0.50, 0.0],
    ]

    det = _make_stub_detector(raw_boxes, min_box_area_frac=0.0006)
    result = det.detect_prepped_batch(dummy, [tf])[0]

    assert len(result) == 1
    assert result[0].confidence == 0.50
    assert result[0].bbox.width == 40.0
    assert result[0].bbox.height == 100.0


def test_min_box_area_frac_zero_disables_filter() -> None:
    tf = LetterboxTransform(
        orig_w=1920, orig_h=1080, scale_x=2.0, scale_y=2.0, pad_x=0.0, pad_y=2.0
    )
    dummy = torch.zeros((1, 3, 544, 960), dtype=torch.float32)
    raw_boxes = [[46.5, 205.5, 55.5, 229.0, 0.58, 0.0]]

    det = _make_stub_detector(raw_boxes, min_box_area_frac=0.0)
    result = det.detect_prepped_batch(dummy, [tf])[0]

    assert len(result) == 1
    assert result[0].bbox.width == 18.0
    assert result[0].bbox.height == 47.0
