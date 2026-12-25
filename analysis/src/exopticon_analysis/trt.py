"""TensorRT FP16 engine export and zero-copy GPU-resident inference."""

from __future__ import annotations

import json
import math
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import torch

from .detector import (
    DetectorConfig,
    LetterboxTransform,
    letterbox_to_fixed_gpu,
)
from .models import BBox, Detection


@dataclass(slots=True)
class TrtEngineMetadata:
    """Sidecar metadata persisted alongside a serialized TensorRT engine."""

    model_name: str
    input_h: int
    input_w: int
    min_batch: int
    opt_batch: int
    max_batch: int
    half: bool
    is_rtdetr: bool
    end2end: bool
    stride: int
    names: dict[int, str]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["names"] = {str(k): v for k, v in self.names.items()}
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrtEngineMetadata:
        return cls(
            model_name=str(data["model_name"]),
            input_h=int(data["input_h"]),
            input_w=int(data["input_w"]),
            min_batch=int(data["min_batch"]),
            opt_batch=int(data["opt_batch"]),
            max_batch=int(data["max_batch"]),
            half=bool(data["half"]),
            is_rtdetr=bool(data["is_rtdetr"]),
            end2end=bool(data.get("end2end", False)),
            stride=int(data.get("stride", 32)),
            names={int(k): str(v) for k, v in data["names"].items()},
        )


def metadata_path_for(engine_path: Path) -> Path:
    return engine_path.with_suffix(engine_path.suffix + ".json")


def _trt_dtype_to_torch(trt_dtype: Any) -> torch.dtype:
    import tensorrt as trt

    mapping = {
        trt.DataType.FLOAT: torch.float32,
        trt.DataType.HALF: torch.float16,
        trt.DataType.INT32: torch.int32,
        trt.DataType.INT64: torch.int64,
        trt.DataType.INT8: torch.int8,
        trt.DataType.BOOL: torch.bool,
    }
    if trt_dtype not in mapping:
        raise ValueError(f"Unsupported TensorRT dtype: {trt_dtype}")
    return mapping[trt_dtype]


def export_tensorrt_engine(
    model_name: str,
    output_path: Path,
    *,
    imgsz: int = 960,
    max_batch: int = 16,
    opt_batch: int | None = None,
    half: bool = True,
    workspace_gb: float = 4.0,
    gpu_id: int = 0,
) -> tuple[Path, TrtEngineMetadata]:
    """Export an Ultralytics YOLO/RT-DETR .pt checkpoint to a dynamic-batch TensorRT engine."""
    import tensorrt as trt
    from ultralytics import RTDETR, YOLO

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU is required for TensorRT engine export")

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    device = torch.device(f"cuda:{gpu_id}")

    is_rtdetr = "rtdetr" in model_name.lower()
    wrapper = RTDETR(model_name) if is_rtdetr else YOLO(model_name)
    nn_model = wrapper.model.fuse().to(device).eval()
    if half:
        nn_model = nn_model.half()
    else:
        nn_model = nn_model.float()

    names = {int(k): str(v) for k, v in wrapper.names.items()}
    end2end = bool(getattr(nn_model, "end2end", False))
    stride_attr = getattr(nn_model, "stride", None)
    stride = (
        max(int(torch.as_tensor(stride_attr).max().item()), 32)
        if stride_attr is not None
        else 32
    )

    if is_rtdetr:
        in_h, in_w = imgsz, imgsz
    else:
        in_w = math.ceil(imgsz / stride) * stride
        in_h = math.ceil((in_w * 9.0 / 16.0) / stride) * stride

    # Configure Ultralytics Detect head for clean ONNX export.
    for m in nn_model.modules():
        if hasattr(m, "export"):
            m.export = True
        if hasattr(m, "format"):
            m.format = "onnx"

    opt_b = max(1, min(max_batch, opt_batch if opt_batch is not None else min(8, max_batch)))

    with tempfile.TemporaryDirectory() as tmpdir:
        onnx_path = Path(tmpdir) / "model.onnx"
        dummy_dtype = torch.float16 if half else torch.float32
        dummy = torch.zeros((1, 3, in_h, in_w), dtype=dummy_dtype, device=device)

        with torch.inference_mode():
            # Verify forward output shape and structure before ONNX export.
            test_out = nn_model(dummy)
            if isinstance(test_out, (list, tuple)):
                out_names = [f"output{i}" for i in range(len(test_out))]
            else:
                out_names = ["output0"]

            dynamic_axes: dict[str, dict[int, str]] = {"images": {0: "batch"}}
            for name in out_names:
                dynamic_axes[name] = {0: "batch"}

            torch.onnx.export(
                nn_model,
                dummy,
                str(onnx_path),
                opset_version=17,
                do_constant_folding=True,
                input_names=["images"],
                output_names=out_names,
                dynamic_axes=dynamic_axes,
                dynamo=False,
            )

        # Build TensorRT engine from ONNX with dynamic batch optimization profile.
        # TensorRT 11 uses strongly typed FP16 graphs (no legacy BuilderFlag.FP16).
        logger = trt.Logger(trt.Logger.WARNING)
        builder = trt.Builder(logger)
        net_flags = 0
        if hasattr(trt.NetworkDefinitionCreationFlag, "EXPLICIT_BATCH"):
            net_flags |= 1 << int(trt.NetworkDefinitionCreationFlag.EXPLICIT_BATCH)
        if hasattr(trt.NetworkDefinitionCreationFlag, "STRONGLY_TYPED"):
            net_flags |= 1 << int(trt.NetworkDefinitionCreationFlag.STRONGLY_TYPED)
        network = builder.create_network(net_flags)
        parser = trt.OnnxParser(network, logger)
        if not parser.parse_from_file(str(onnx_path)):
            errors = [str(parser.get_error(i)) for i in range(parser.num_errors)]
            raise RuntimeError("TensorRT ONNX parse failed:\n" + "\n".join(errors))

        config = builder.create_builder_config()
        config.set_memory_pool_limit(
            trt.MemoryPoolType.WORKSPACE, int(workspace_gb * (1 << 30))
        )
        if half and hasattr(trt.BuilderFlag, "FP16"):
            config.set_flag(trt.BuilderFlag.FP16)

        profile = builder.create_optimization_profile()
        input_name = network.get_input(0).name
        profile.set_shape(
            input_name,
            min=(1, 3, in_h, in_w),
            opt=(opt_b, 3, in_h, in_w),
            max=(max_batch, 3, in_h, in_w),
        )
        config.add_optimization_profile(profile)

        serialized = builder.build_serialized_network(network, config)
        if serialized is None:
            raise RuntimeError("TensorRT engine build returned None")

        output_path.write_bytes(bytes(serialized))

    meta = TrtEngineMetadata(
        model_name=model_name,
        input_h=in_h,
        input_w=in_w,
        min_batch=1,
        opt_batch=opt_b,
        max_batch=max_batch,
        half=half,
        is_rtdetr=is_rtdetr,
        end2end=end2end,
        stride=stride,
        names=names,
    )
    meta_path = metadata_path_for(output_path)
    meta_path.write_text(json.dumps(meta.to_dict(), indent=2), encoding="utf-8")
    return output_path, meta


class TensorRtGpuDetector:
    """Zero-copy GPU-resident TensorRT detector implementing ObjectDetector."""

    def __init__(self, config: DetectorConfig) -> None:
        import tensorrt as trt

        self.config = config
        self.engine_path = Path(config.model_name)
        meta_path = metadata_path_for(self.engine_path)
        if not self.engine_path.is_file():
            raise FileNotFoundError(f"TensorRT engine not found: {self.engine_path}")
        if not meta_path.is_file():
            raise FileNotFoundError(
                f"TensorRT metadata sidecar not found: {meta_path} "
                f"(export via `exopticon-analysis export-trt`)"
            )

        self.meta = TrtEngineMetadata.from_dict(
            json.loads(meta_path.read_text(encoding="utf-8"))
        )
        self.device = torch.device(config.device)
        if self.device.type != "cuda":
            raise RuntimeError("TensorRtGpuDetector requires a CUDA device")

        self._trt = trt
        self._logger = trt.Logger(trt.Logger.WARNING)
        self._runtime = trt.Runtime(self._logger)
        self._engine = self._runtime.deserialize_cuda_engine(
            self.engine_path.read_bytes()
        )
        if self._engine is None:
            raise RuntimeError(f"Failed to deserialize TensorRT engine: {self.engine_path}")
        self._context = self._engine.create_execution_context()
        self._infer_stream = torch.cuda.Stream(device=self.device)

        # Inspect IO tensor bindings.
        self._input_name: str = ""
        self._output_names: list[str] = []
        for idx in range(self._engine.num_io_tensors):
            name = self._engine.get_tensor_name(idx)
            mode = self._engine.get_tensor_mode(name)
            if mode == trt.TensorIOMode.INPUT:
                self._input_name = name
            else:
                self._output_names.append(name)
        if not self._input_name or not self._output_names:
            raise RuntimeError("TensorRT engine missing input or output bindings")

        self._input_dtype = _trt_dtype_to_torch(
            self._engine.get_tensor_dtype(self._input_name)
        )
        self._output_dtypes = {
            name: _trt_dtype_to_torch(self._engine.get_tensor_dtype(name))
            for name in self._output_names
        }
        self._output_buffers: dict[str, torch.Tensor] = {}

        wanted = set(self.config.labels)
        self._class_ids: list[int] | None = (
            [cid for cid, name in self.meta.names.items() if name in wanted]
            if wanted
            else None
        )
        if wanted and not self._class_ids:
            raise ValueError(
                f"None of requested labels {sorted(wanted)} exist in engine classes"
            )

    @property
    def input_hw(self) -> tuple[int, int]:
        return (self.meta.input_h, self.meta.input_w)

    @property
    def input_dtype(self) -> torch.dtype:
        return self._input_dtype

    @property
    def is_square_input(self) -> bool:
        return self.meta.is_rtdetr

    def _get_output_buffer(self, name: str, shape: tuple[int, ...]) -> torch.Tensor:
        needed = 1
        for dim in shape:
            needed *= dim
        buf = self._output_buffers.get(name)
        dtype = self._output_dtypes[name]
        if buf is None or buf.numel() < needed:
            buf = torch.empty(needed, dtype=dtype, device=self.device)
            self._output_buffers[name] = buf
        return buf[:needed].view(shape)

    @torch.inference_mode()
    def warmup(self, frame_height: int, frame_width: int) -> None:
        self.warmup_prepped(batch_size=min(self.meta.opt_batch, self.meta.max_batch))

    @torch.inference_mode()
    def warmup_prepped(self, batch_size: int = 1) -> None:
        b = max(1, min(batch_size, self.meta.max_batch))
        in_h, in_w = self.input_hw
        dummy = torch.zeros(
            (b, 3, in_h, in_w), dtype=self._input_dtype, device=self.device
        )
        transforms = [
            LetterboxTransform(in_w, in_h, 1.0, 1.0, 0.0, 0.0) for _ in range(b)
        ]
        self.detect_prepped_batch(dummy, transforms)
        torch.cuda.synchronize(self.device)

    @torch.inference_mode()
    def detect_batch(self, frames_bchw: torch.Tensor) -> list[list[Detection]]:
        batch_size = int(frames_bchw.shape[0])
        if batch_size == 0:
            return []
        if frames_bchw.device != self.device:
            frames_bchw = frames_bchw.to(self.device, non_blocking=True)

        in_h, in_w = self.input_hw
        prepped_list: list[torch.Tensor] = []
        transforms: list[LetterboxTransform] = []
        for i in range(batch_size):
            prepped, tf = letterbox_to_fixed_gpu(
                frames_bchw[i],
                in_h,
                in_w,
                square_stretch=self.meta.is_rtdetr,
                dtype=self._input_dtype,
            )
            prepped_list.append(prepped)
            transforms.append(tf)

        return self.detect_prepped_batch(torch.stack(prepped_list, dim=0), transforms)

    @torch.inference_mode()
    def detect_prepped_batch(
        self,
        prepped_bchw: torch.Tensor,
        transforms: list[LetterboxTransform],
    ) -> list[list[Detection]]:
        batch_size = int(prepped_bchw.shape[0])
        if batch_size == 0:
            return []

        if batch_size > self.meta.max_batch:
            out: list[list[Detection]] = []
            for start in range(0, batch_size, self.meta.max_batch):
                end = min(batch_size, start + self.meta.max_batch)
                out.extend(
                    self.detect_prepped_batch(
                        prepped_bchw[start:end], transforms[start:end]
                    )
                )
            return out

        if (
            prepped_bchw.device != self.device
            or prepped_bchw.dtype != self._input_dtype
            or not prepped_bchw.is_contiguous()
        ):
            prepped_bchw = prepped_bchw.to(
                device=self.device, dtype=self._input_dtype, non_blocking=True
            ).contiguous()

        self._context.set_input_shape(self._input_name, tuple(prepped_bchw.shape))
        self._context.set_tensor_address(self._input_name, int(prepped_bchw.data_ptr()))

        outputs: dict[str, torch.Tensor] = {}
        for name in self._output_names:
            shape = tuple(int(d) for d in self._context.get_tensor_shape(name))
            buf = self._get_output_buffer(name, shape)
            self._context.set_tensor_address(name, int(buf.data_ptr()))
            outputs[name] = buf

        caller_stream = torch.cuda.current_stream(self.device)
        self._infer_stream.wait_stream(caller_stream)
        with torch.cuda.stream(self._infer_stream):
            ok = self._context.execute_async_v3(int(self._infer_stream.cuda_stream))
            if not ok:
                raise RuntimeError("TensorRT execute_async_v3 failed")
        caller_stream.wait_stream(self._infer_stream)

        primary_out = outputs[self._output_names[0]]
        if self.meta.is_rtdetr:
            return self._postprocess_rtdetr_multi(primary_out, transforms)
        return self._postprocess_yolo_multi(primary_out, transforms)

    def _postprocess_yolo_multi(
        self, raw_preds: torch.Tensor, transforms: list[LetterboxTransform]
    ) -> list[list[Detection]]:
        from ultralytics.utils import nms

        nms_preds = nms.non_max_suppression(
            raw_preds,
            conf_thres=self.config.confidence_threshold,
            iou_thres=self.config.iou_threshold,
            classes=self._class_ids,
            agnostic=False,
            max_det=self.config.max_det,
            end2end=self.meta.end2end,
        )

        counts = [int(p.shape[0]) for p in nms_preds]
        if sum(counts) == 0:
            return [[] for _ in range(len(transforms))]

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
                        label=self.meta.names.get(int(cls_id), str(int(cls_id))),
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
                    label=self.meta.names.get(int(r[5]), str(int(r[5]))),
                    confidence=float(r[4]),
                    bbox=BBox(x1=r[0], y1=r[1], x2=r[2], y2=r[3]),
                )
                for r in rows[offset : offset + count]
            ]
            results.append(frame_dets)
            offset += count
        return results
