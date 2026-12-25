"""Swappable GPU-resident object detector implementations."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Protocol

import torch
import torch.nn.functional as F

from .models import BBox, Detection


@dataclass(slots=True)
class DetectorConfig:
    """Configuration for GPU object detection."""

    model_name: str = "yolo11m.pt"
    imgsz: int = 960
    confidence_threshold: float = 0.35
    iou_threshold: float = 0.45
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
    """Protocol for batched object detectors accepting (B, 3, H, W) RGB tensors."""

    @property
    def input_hw(self) -> tuple[int, int]: ...

    @property
    def input_dtype(self) -> torch.dtype: ...

    @property
    def is_square_input(self) -> bool: ...

    def warmup(self, frame_height: int, frame_width: int) -> None: ...

    def detect_batch(self, frames_bchw: torch.Tensor) -> list[list[Detection]]: ...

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
    square_stretch: bool = False,
    dtype: torch.dtype = torch.float16,
) -> tuple[torch.Tensor, LetterboxTransform]:
    """Resize/letterbox a single (3, H, W) uint8 RGB tensor on GPU into fixed (3, target_h, target_w)."""
    _, orig_h, orig_w = frame_chw.shape
    inp = frame_chw.unsqueeze(0).to(torch.float32)

    if square_stretch:
        resized = F.interpolate(
            inp, size=(target_h, target_w), mode="bilinear", align_corners=False
        )
        resized.mul_(1.0 / 255.0)
        return (
            resized.squeeze(0).to(dtype),
            LetterboxTransform(
                orig_w=orig_w,
                orig_h=orig_h,
                scale_x=orig_w / target_w,
                scale_y=orig_h / target_h,
                pad_x=0.0,
                pad_y=0.0,
            ),
        )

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
        inp, size=(new_h, new_w), mode="bilinear", align_corners=False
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


def _letterbox_gpu(
    frames_bchw: torch.Tensor,
    target_long_edge: int,
    *,
    stride: int = 32,
    square: bool = False,
    dtype: torch.dtype = torch.float16,
) -> tuple[torch.Tensor, float, float, float, float]:
    """Resize and pad (B, 3, H, W) uint8 RGB tensor on GPU to [0, 1] float.

    Returns:
        batch: Padded tensor of shape (B, 3, in_h, in_w) normalized to [0, 1].
        scale_x: Input width / resized width factor.
        scale_y: Input height / resized height factor.
        pad_x: Left padding in input pixels.
        pad_y: Top padding in input pixels.
    """
    _, _, orig_h, orig_w = frames_bchw.shape

    if square:
        in_h = target_long_edge
        in_w = target_long_edge
        resized = F.interpolate(
            frames_bchw.to(torch.float32),
            size=(in_h, in_w),
            mode="bilinear",
            align_corners=False,
        )
        resized.mul_(1.0 / 255.0)
        return (
            resized.to(dtype),
            orig_w / in_w,
            orig_h / in_h,
            0.0,
            0.0,
        )

    scale = min(target_long_edge / orig_w, target_long_edge / orig_h)
    new_w = max(1, int(round(orig_w * scale)))
    new_h = max(1, int(round(orig_h * scale)))

    pad_w = (math.ceil(new_w / stride) * stride) - new_w
    pad_h = (math.ceil(new_h / stride) * stride) - new_h
    pad_left = pad_w // 2
    pad_right = pad_w - pad_left
    pad_top = pad_h // 2
    pad_bottom = pad_h - pad_top

    resized = F.interpolate(
        frames_bchw.to(torch.float32),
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
        resized.to(dtype),
        orig_w / new_w,
        orig_h / new_h,
        float(pad_left),
        float(pad_top),
    )


class UltralyticsGpuDetector:
    """Zero-copy GPU-resident detector using Ultralytics YOLO or RT-DETR weights.

    Avoids `model.predict()`'s hidden full-frame GPU->CPU numpy conversion by
    running GPU letterbox preprocessing, direct nn.Module forward pass, and
    GPU NMS/filtering, copying only the tiny surviving detection boxes to CPU.
    """

    def __init__(self, config: DetectorConfig | None = None) -> None:
        from ultralytics import RTDETR, YOLO

        self.config = config or DetectorConfig()
        self.device = torch.device(
            self.config.device if torch.cuda.is_available() else "cpu"
        )
        self._use_half = self.config.half and self.device.type == "cuda"
        self._is_rtdetr = "rtdetr" in self.config.model_name.lower()

        wrapper = (
            RTDETR(self.config.model_name)
            if self._is_rtdetr
            else YOLO(self.config.model_name)
        )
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
        if stride_attr is not None:
            self._stride = max(int(torch.as_tensor(stride_attr).max().item()), 32)
        else:
            self._stride = 32

        if self._is_rtdetr:
            self._fixed_hw = (self.config.imgsz, self.config.imgsz)
        else:
            # 16:9 rectangular canvas padded to model stride for mixed-resolution batching.
            in_w = math.ceil(self.config.imgsz / self._stride) * self._stride
            in_h = math.ceil((in_w * 9.0 / 16.0) / self._stride) * self._stride
            self._fixed_hw = (in_h, in_w)

    @property
    def input_hw(self) -> tuple[int, int]:
        return self._fixed_hw

    @property
    def input_dtype(self) -> torch.dtype:
        return torch.float16 if self._use_half else torch.float32

    @property
    def is_square_input(self) -> bool:
        return self._is_rtdetr

    @torch.inference_mode()
    def warmup(self, frame_height: int, frame_width: int) -> None:
        dummy = torch.zeros(
            (1, 3, frame_height, frame_width),
            dtype=torch.uint8,
            device=self.device,
        )
        self.detect_batch(dummy)
        if self.device.type == "cuda":
            torch.cuda.synchronize(self.device)

    @torch.inference_mode()
    def warmup_prepped(self, batch_size: int = 1) -> None:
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
        """Run batched inference on pre-letterboxed (B, 3, in_h, in_w) GPU tensors.

        Supports mixed-resolution streams in a single GPU batch by un-mapping
        each stream's surviving detections via its per-item LetterboxTransform.
        """
        from ultralytics.utils import nms

        batch_size = int(prepped_bchw.shape[0])
        if batch_size == 0:
            return []

        if prepped_bchw.device != self.device or prepped_bchw.dtype != self.input_dtype:
            prepped_bchw = prepped_bchw.to(
                device=self.device, dtype=self.input_dtype, non_blocking=True
            )

        raw_preds = self._nn_model(prepped_bchw)

        if self._is_rtdetr:
            preds_tensor = (
                raw_preds[0] if isinstance(raw_preds, (list, tuple)) else raw_preds
            )
            return self._postprocess_rtdetr_multi(preds_tensor, transforms)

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

        # Single small CPU transfer for all surviving boxes across the batch.
        rows = (
            torch.cat([p for p in nms_preds if p.shape[0] > 0], dim=0)
            .float()
            .cpu()
            .tolist()
        )

        results: list[list[Detection]] = []
        offset = 0
        for count, tf in zip(counts, transforms):
            frame_dets: list[Detection] = []
            for row in rows[offset : offset + count]:
                x1, y1, x2, y2, conf, cls_id = row
                bx1 = max(0.0, min(float(tf.orig_w), (x1 - tf.pad_x) * tf.scale_x))
                by1 = max(0.0, min(float(tf.orig_h), (y1 - tf.pad_y) * tf.scale_y))
                bx2 = max(0.0, min(float(tf.orig_w), (x2 - tf.pad_x) * tf.scale_x))
                by2 = max(0.0, min(float(tf.orig_h), (y2 - tf.pad_y) * tf.scale_y))
                frame_dets.append(
                    Detection(
                        label=self._names.get(int(cls_id), str(int(cls_id))),
                        confidence=float(conf),
                        bbox=BBox(x1=bx1, y1=by1, x2=bx2, y2=by2),
                    )
                )
            results.append(frame_dets)
            offset += count

        return results

    def _postprocess_rtdetr_multi(
        self, preds: torch.Tensor, transforms: list[LetterboxTransform]
    ) -> list[list[Detection]]:
        from ultralytics.utils import ops

        bboxes, scores, labels = preds.float().split((4, 1, 1), dim=-1)
        class_tensor = (
            torch.tensor(self._class_ids, device=preds.device, dtype=labels.dtype)
            if self._class_ids is not None
            else None
        )

        per_frame_tensors: list[torch.Tensor] = []
        for b, tf in enumerate(transforms):
            box_xyxy = ops.xywh2xyxy(bboxes[b]).clamp_(0.0, 1.0)
            score_b = scores[b].squeeze(-1)
            label_b = labels[b].squeeze(-1)
            mask = score_b >= self.config.confidence_threshold
            if class_tensor is not None:
                mask = mask & (label_b.unsqueeze(-1) == class_tensor).any(dim=-1)
            kept = torch.cat([box_xyxy, scores[b], labels[b]], dim=-1)[mask][
                : self.config.max_det
            ]
            if kept.shape[0] > 0:
                kept[:, 0:4:2].mul_(float(tf.orig_w))
                kept[:, 1:4:2].mul_(float(tf.orig_h))
            per_frame_tensors.append(kept)

        counts = [int(t.shape[0]) for t in per_frame_tensors]
        if sum(counts) == 0:
            return [[] for _ in range(len(transforms))]

        rows = (
            torch.cat([t for t in per_frame_tensors if t.shape[0] > 0], dim=0)
            .cpu()
            .tolist()
        )
        results: list[list[Detection]] = []
        offset = 0
        for count in counts:
            frame_dets = [
                Detection(
                    label=self._names.get(int(r[5]), str(int(r[5]))),
                    confidence=float(r[4]),
                    bbox=BBox(x1=r[0], y1=r[1], x2=r[2], y2=r[3]),
                )
                for r in rows[offset : offset + count]
            ]
            results.append(frame_dets)
            offset += count
        return results


def create_detector(config: DetectorConfig) -> ObjectDetector:
    """Instantiate TensorRtGpuDetector for .engine files, or UltralyticsGpuDetector otherwise."""
    if config.model_name.lower().endswith(".engine"):
        from .trt import TensorRtGpuDetector

        return TensorRtGpuDetector(config)
    return UltralyticsGpuDetector(config)


    @torch.inference_mode()
    def detect_batch(self, frames_bchw: torch.Tensor) -> list[list[Detection]]:
        from ultralytics.utils import nms, ops

        batch_size = frames_bchw.shape[0]
        if batch_size == 0:
            return []

        _, _, orig_h, orig_w = frames_bchw.shape
        if frames_bchw.device != self.device:
            frames_bchw = frames_bchw.to(self.device, non_blocking=True)

        dtype = torch.float16 if self._use_half else torch.float32
        inp, scale_x, scale_y, pad_x, pad_y = _letterbox_gpu(
            frames_bchw,
            self.config.imgsz,
            stride=self._stride,
            square=self._is_rtdetr,
            dtype=dtype,
        )

        raw_preds = self._nn_model(inp)

        if self._is_rtdetr:
            preds_tensor = (
                raw_preds[0] if isinstance(raw_preds, (list, tuple)) else raw_preds
            )
            return self._postprocess_rtdetr(preds_tensor, orig_w, orig_h)

        nms_preds = nms.non_max_suppression(
            raw_preds,
            conf_thres=self.config.confidence_threshold,
            iou_thres=self.config.iou_threshold,
            classes=self._class_ids,
            agnostic=False,
            max_det=self.config.max_det,
            end2end=self._end2end,
        )

        # Single batch pack on GPU -> single small CPU transfer for the whole batch.
        results: list[list[Detection]] = []
        counts = [int(p.shape[0]) for p in nms_preds]
        if sum(counts) == 0:
            return [[] for _ in range(batch_size)]

        packed = torch.cat([p for p in nms_preds if p.shape[0] > 0], dim=0).float()
        packed[:, 0].sub_(pad_x).mul_(scale_x).clamp_(0.0, float(orig_w))
        packed[:, 2].sub_(pad_x).mul_(scale_x).clamp_(0.0, float(orig_w))
        packed[:, 1].sub_(pad_y).mul_(scale_y).clamp_(0.0, float(orig_h))
        packed[:, 3].sub_(pad_y).mul_(scale_y).clamp_(0.0, float(orig_h))
        rows = packed.cpu().tolist()

        offset = 0
        for count in counts:
            frame_dets: list[Detection] = []
            for row in rows[offset : offset + count]:
                x1, y1, x2, y2, conf, cls_id = row
                frame_dets.append(
                    Detection(
                        label=self._names.get(int(cls_id), str(int(cls_id))),
                        confidence=float(conf),
                        bbox=BBox(x1=x1, y1=y1, x2=x2, y2=y2),
                    )
                )
            results.append(frame_dets)
            offset += count

        return results

    def _postprocess_rtdetr(
        self, preds: torch.Tensor, orig_w: int, orig_h: int
    ) -> list[list[Detection]]:
        from ultralytics.utils import ops

        bboxes, scores, labels = preds.float().split((4, 1, 1), dim=-1)
        class_tensor = (
            torch.tensor(self._class_ids, device=preds.device, dtype=labels.dtype)
            if self._class_ids is not None
            else None
        )

        per_frame_tensors: list[torch.Tensor] = []
        for b in range(preds.shape[0]):
            box_xyxy = ops.xywh2xyxy(bboxes[b]).clamp_(0.0, 1.0)
            score_b = scores[b].squeeze(-1)
            label_b = labels[b].squeeze(-1)
            mask = score_b >= self.config.confidence_threshold
            if class_tensor is not None:
                mask = mask & (label_b.unsqueeze(-1) == class_tensor).any(dim=-1)
            kept = torch.cat([box_xyxy, scores[b], labels[b]], dim=-1)[mask][
                : self.config.max_det
            ]
            if kept.shape[0] > 0:
                kept[:, 0:4:2].mul_(float(orig_w))
                kept[:, 1:4:2].mul_(float(orig_h))
            per_frame_tensors.append(kept)

        counts = [int(t.shape[0]) for t in per_frame_tensors]
        if sum(counts) == 0:
            return [[] for _ in range(preds.shape[0])]

        rows = torch.cat([t for t in per_frame_tensors if t.shape[0] > 0], dim=0).cpu().tolist()
        results: list[list[Detection]] = []
        offset = 0
        for count in counts:
            frame_dets = [
                Detection(
                    label=self._names.get(int(r[5]), str(int(r[5]))),
                    confidence=float(r[4]),
                    bbox=BBox(x1=r[0], y1=r[1], x2=r[2], y2=r[3]),
                )
                for r in rows[offset : offset + count]
            ]
            results.append(frame_dets)
            offset += count
        return results


def create_detector(config: DetectorConfig) -> ObjectDetector:
    """Instantiate TensorRtGpuDetector for .engine files, or UltralyticsGpuDetector otherwise."""
    if config.model_name.lower().endswith(".engine"):
        from .trt import TensorRtGpuDetector

        return TensorRtGpuDetector(config)
    return UltralyticsGpuDetector(config)

