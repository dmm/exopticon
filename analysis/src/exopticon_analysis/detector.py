"""GPU-resident PyTorch FP16 YOLO detector."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Protocol

import torch
import torch.nn.functional as F

from .protocol import BBox, Detection


@dataclass(slots=True)
class DetectorConfig:
    """Configuration for GPU object detection."""

    model_name: str = "yolo11s.pt"
    imgsz: int = 960
    confidence_threshold: float = 0.35
    iou_threshold: float = 0.45
    min_box_area_frac: float = 0.0006
    max_det: int = 50
    half: bool = True
    device: str = "cuda:0"
    labels: tuple[str, ...] = field(default_factory=lambda: ("person",))


@dataclass(slots=True)
class LetterboxTransform:
    """Mapping from fixed detector input coordinates back to original frame pixels."""

    orig_w: int
    orig_h: int
    scale_x: float
    scale_y: float
    pad_x: float
    pad_y: float


class ObjectDetector(Protocol):
    """Protocol for batched detectors operating on pre-letterboxed (B, 3, H, W) tensors."""

    @property
    def input_hw(self) -> tuple[int, int]: ...

    @property
    def input_dtype(self) -> torch.dtype: ...

    def warmup(self, batch_size: int = 1) -> None: ...

    def detect_prepped_batch(
        self,
        prepped_bchw: torch.Tensor,
        transforms: list[LetterboxTransform],
    ) -> list[list[Detection]]: ...


def letterbox_to_fixed_gpu(
    frame_chw: torch.Tensor,
    target_h: int,
    target_w: int,
    *,
    dtype: torch.dtype = torch.float16,
) -> tuple[torch.Tensor, LetterboxTransform]:
    """Letterbox a single (3, H, W) uint8 RGB tensor on GPU into (3, target_h, target_w)."""
    _, orig_h, orig_w = frame_chw.shape
    scale = min(target_w / orig_w, target_h / orig_h)
    new_w = max(1, min(target_w, int(round(orig_w * scale))))
    new_h = max(1, min(target_h, int(round(orig_h * scale))))

    pad_w = target_w - new_w
    pad_h = target_h - new_h
    pad_left = pad_w // 2
    pad_right = pad_w - pad_left
    pad_top = pad_h // 2
    pad_bottom = pad_h - pad_top

    resized = F.interpolate(
        frame_chw.unsqueeze(0).to(torch.float32),
        size=(new_h, new_w),
        mode="bilinear",
        align_corners=False,
    )
    resized.mul_(1.0 / 255.0)
    if pad_w > 0 or pad_h > 0:
        resized = F.pad(
            resized,
            (pad_left, pad_right, pad_top, pad_bottom),
            mode="constant",
            value=114.0 / 255.0,
        )

    return (
        resized.squeeze(0).to(dtype),
        LetterboxTransform(
            orig_w=orig_w,
            orig_h=orig_h,
            scale_x=orig_w / new_w,
            scale_y=orig_h / new_h,
            pad_x=float(pad_left),
            pad_y=float(pad_top),
        ),
    )


class YoloDetector:
    """Zero-copy GPU-resident YOLO detector (PyTorch FP16/FP32).

    Runs GPU letterboxing, direct nn.Module forward pass, and GPU NMS, copying
    only surviving detection boxes back to CPU.
    """

    def __init__(self, config: DetectorConfig | None = None) -> None:
        from ultralytics import YOLO

        self.config = config or DetectorConfig()
        self.device = torch.device(
            self.config.device if torch.cuda.is_available() else "cpu"
        )
        self._use_half = self.config.half and self.device.type == "cuda"

        wrapper = YOLO(self.config.model_name)
        self._nn_model = wrapper.model.fuse().to(self.device).eval()
        if self._use_half:
            self._nn_model = self._nn_model.half()

        self._names: dict[int, str] = {
            int(k): str(v) for k, v in wrapper.names.items()
        }
        wanted = set(self.config.labels)
        self._class_ids: list[int] | None = (
            [cid for cid, name in self._names.items() if name in wanted]
            if wanted
            else None
        )
        if wanted and not self._class_ids:
            raise ValueError(
                f"None of requested labels {sorted(wanted)} exist in model classes"
            )
        self._end2end = bool(getattr(self._nn_model, "end2end", False))
        stride_attr = getattr(self._nn_model, "stride", None)
        stride = (
            max(int(torch.as_tensor(stride_attr).max().item()), 32)
            if stride_attr is not None
            else 32
        )

        # 16:9 rectangular canvas padded to model stride for mixed-resolution batching.
        in_w = math.ceil(self.config.imgsz / stride) * stride
        in_h = math.ceil((in_w * 9.0 / 16.0) / stride) * stride
        self._fixed_hw = (in_h, in_w)

    @property
    def input_hw(self) -> tuple[int, int]:
        return self._fixed_hw

    @property
    def input_dtype(self) -> torch.dtype:
        return torch.float16 if self._use_half else torch.float32

    @torch.inference_mode()
    def warmup(self, batch_size: int = 1) -> None:
        in_h, in_w = self._fixed_hw
        dummy = torch.zeros(
            (batch_size, 3, in_h, in_w),
            dtype=self.input_dtype,
            device=self.device,
        )
        transforms = [
            LetterboxTransform(in_w, in_h, 1.0, 1.0, 0.0, 0.0)
            for _ in range(batch_size)
        ]
        self.detect_prepped_batch(dummy, transforms)
        if self.device.type == "cuda":
            torch.cuda.synchronize(self.device)

    @torch.inference_mode()
    def detect_prepped_batch(
        self,
        prepped_bchw: torch.Tensor,
        transforms: list[LetterboxTransform],
    ) -> list[list[Detection]]:
        """Run batched inference on pre-letterboxed (B, 3, in_h, in_w) GPU tensors."""
        from ultralytics.utils import nms

        batch_size = int(prepped_bchw.shape[0])
        if batch_size == 0:
            return []

        if prepped_bchw.device != self.device or prepped_bchw.dtype != self.input_dtype:
            prepped_bchw = prepped_bchw.to(
                device=self.device, dtype=self.input_dtype, non_blocking=True
            )

        raw_preds = self._nn_model(prepped_bchw)
        nms_preds = nms.non_max_suppression(
            raw_preds,
            conf_thres=self.config.confidence_threshold,
            iou_thres=self.config.iou_threshold,
            classes=self._class_ids,
            agnostic=False,
            max_det=self.config.max_det,
            end2end=self._end2end,
        )

        counts = [int(p.shape[0]) for p in nms_preds]
        if sum(counts) == 0:
            return [[] for _ in range(batch_size)]

        rows = (
            torch.cat([p for p in nms_preds if p.shape[0] > 0], dim=0)
            .float()
            .cpu()
            .tolist()
        )

        results: list[list[Detection]] = []
        offset = 0
        min_area_frac = max(0.0, float(self.config.min_box_area_frac))
        for count, tf in zip(counts, transforms):
            frame_dets: list[Detection] = []
            min_area = min_area_frac * float(max(1, tf.orig_w * tf.orig_h))
            for x1, y1, x2, y2, conf, cls_id in rows[offset : offset + count]:
                bx1 = max(0.0, min(float(tf.orig_w), (x1 - tf.pad_x) * tf.scale_x))
                by1 = max(0.0, min(float(tf.orig_h), (y1 - tf.pad_y) * tf.scale_y))
                bx2 = max(0.0, min(float(tf.orig_w), (x2 - tf.pad_x) * tf.scale_x))
                by2 = max(0.0, min(float(tf.orig_h), (y2 - tf.pad_y) * tf.scale_y))
                bbox = BBox(x1=bx1, y1=by1, x2=bx2, y2=by2)
                if min_area > 0.0 and bbox.area < min_area:
                    continue
                frame_dets.append(
                    Detection(
                        label=self._names.get(int(cls_id), str(int(cls_id))),
                        confidence=float(conf),
                        bbox=bbox,
                    )
                )
            results.append(frame_dets)
            offset += count

        return results
