"""Unit tests for TensorRT metadata serialization and detector factory dispatch."""

from __future__ import annotations

from pathlib import Path

import pytest

from exopticon_analysis.detector import DetectorConfig, create_detector
from exopticon_analysis.trt import TrtEngineMetadata, metadata_path_for


def test_trt_engine_metadata_roundtrips_json_dict_preserving_int_class_keys() -> None:
    meta = TrtEngineMetadata(
        model_name="yolo11m.pt",
        input_h=544,
        input_w=960,
        min_batch=1,
        opt_batch=8,
        max_batch=16,
        half=True,
        is_rtdetr=False,
        end2end=False,
        stride=32,
        names={0: "person", 2: "car"},
    )

    restored = TrtEngineMetadata.from_dict(meta.to_dict())

    assert restored == meta
    assert restored.names[0] == "person"


def test_metadata_path_appends_json_suffix() -> None:
    engine = Path("/tmp/yolo11m_960_b16_fp16.engine")
    assert metadata_path_for(engine) == Path("/tmp/yolo11m_960_b16_fp16.engine.json")


def test_create_detector_routes_engine_suffix_to_tensorrt_and_errors_when_missing(
    tmp_path: Path,
) -> None:
    missing_engine = tmp_path / "missing.engine"
    with pytest.raises(FileNotFoundError, match="TensorRT engine not found"):
        create_detector(DetectorConfig(model_name=str(missing_engine)))
