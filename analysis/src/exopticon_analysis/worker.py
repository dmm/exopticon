"""Live GPU analysis worker (NVDEC decode -> GPU letterbox -> batched YOLO -> tracker).

Runs a 2-thread architecture over EXOPTICON's stdin/stdout wire protocol:
  - Thread A (Reader/Decoder): reads length-delimited H.264/H.265 packets from
    stdin, feeds per-camera NVDEC decoders, subsamples by UTC timestamp to
    `target_fps`, letterboxes sampled frames directly on GPU into a fixed
    `(3, in_h, in_w)` tensor, and deposits them into per-camera 1-slot
    drop-oldest `LatestFrameSlot`s with a CUDA Event handoff.
  - Thread B (Inference/Tracker/Writer): drains ready slots in round-robin
    batches, waits on CUDA Events without CPU-GPU stalls, runs batched PyTorch
    YOLO detection + GPU NMS, updates per-camera `ObjectTracker`s, and writes
    `TrackConfirmed`/`TrackUpdated`/`TrackClosed`/`Metrics` events to stdout.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import math
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, Protocol

from .protocol import (
    BBox,
    CameraRemovedMessage,
    LogEvent,
    MetricsEvent,
    PacketMessage,
    ProtocolError,
    ReadyEvent,
    ShutdownMessage,
    TrackEvent,
    open_protocol_streams,
    read_inbound_frame,
    write_worker_event_frame,
)
from .tracker import ObjectTracker, TrackerConfig

if TYPE_CHECKING:
    import torch

    from .detector import DetectorConfig, LetterboxTransform, ObjectDetector


@dataclass(slots=True)
class ReadyFrame:
    """Pre-letterboxed GPU frame waiting in a stream's 1-slot buffer."""

    time_us: int
    ready_wall_sec: float
    tensor_chw: torch.Tensor
    transform: LetterboxTransform
    ready_event: Any = None


class LatestFrameSlot:
    """Thread-safe 1-slot buffer for a single camera stream.

    In live mode (`block_on_full=False`), `put()` overwrites any unread frame
    (drop-oldest load shedding). In deterministic replay mode
    (`block_on_full=True`), `put()` blocks until the inference thread consumes
    the pending frame or the slot is closed, guaranteeing zero dropped frames.
    """

    def __init__(self, *, block_on_full: bool = False) -> None:
        self._cond = threading.Condition()
        self._item: ReadyFrame | None = None
        self._block_on_full = block_on_full
        self._closed = False

    def put(self, item: ReadyFrame) -> bool:
        """Deposit a new latest frame. Returns True if an unread frame was dropped."""
        with self._cond:
            if self._block_on_full:
                while self._item is not None and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return False
                self._item = item
                return False
            overwrote = self._item is not None
            self._item = item
            return overwrote

    def take(self) -> ReadyFrame | None:
        """Atomically take the latest frame if one is waiting."""
        with self._cond:
            item = self._item
            self._item = None
            if item is not None and self._block_on_full:
                self._cond.notify_all()
            return item

    def close(self) -> None:
        """Unblock any producer waiting in `put()`."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()


@dataclass(slots=True)
class GpuWorkerConfig:
    """Configuration for the live GPU analysis worker."""

    target_fps: float = 5.0
    max_batch_size: int = 16
    batch_wait_ms: float = 2.0
    metrics_interval_sec: float = 5.0
    gpu_id: int = 0
    no_drop: bool = False
    detector: DetectorConfig | None = None
    tracker: TrackerConfig = field(default_factory=TrackerConfig)


class PacketDecoder(Protocol):
    """Per-camera packet decoder yielding `(frame_chw_uint8, utc_us)` pairs."""

    def decode(
        self, payload: bytes, codec: str, utc_us: int
    ) -> list[tuple[torch.Tensor, int]]: ...

    def close(self) -> None: ...


class NvdecPacketDecoder:
    """Per-camera NVDEC decoder accepting raw Annex-B H.264/H.265 packet bytes."""

    def __init__(self, codec: str, *, gpu_id: int = 0) -> None:
        import PyNvVideoCodec as nvc

        self._nvc = nvc
        nv_codec = self._resolve_codec(nvc, codec.lower())
        self._decoder = nvc.CreateDecoder(
            gpuid=gpu_id,
            codec=nv_codec,
            cudacontext=0,
            cudastream=0,
            usedevicememory=True,
            outputColorType=nvc.OutputColorType.RGBP,
        )

    @staticmethod
    def _resolve_codec(nvc: Any, codec: str) -> Any:
        mapping = {
            "h264": nvc.cudaVideoCodec.H264,
            "avc": nvc.cudaVideoCodec.H264,
            "h265": nvc.cudaVideoCodec.HEVC,
            "hevc": nvc.cudaVideoCodec.HEVC,
            "av1": nvc.cudaVideoCodec.AV1,
        }
        if codec not in mapping:
            raise ValueError(f"Unsupported video codec for NVDEC: {codec!r}")
        return mapping[codec]

    def decode(
        self, payload: bytes, codec: str, utc_us: int
    ) -> list[tuple[torch.Tensor, int]]:
        if not payload:
            return []
        import numpy as np
        import torch

        # Keep numpy buffer alive across the C++ Decode() call.
        arr = np.frombuffer(payload, dtype=np.uint8)
        pkt = self._nvc.PacketData()
        pkt.bsl_data = int(arr.ctypes.data)
        pkt.bsl = int(arr.size)
        pkt.pts = int(utc_us)
        pkt.dts = int(utc_us)

        frames = self._decoder.Decode(pkt)
        out: list[tuple[torch.Tensor, int]] = []
        for frame in frames:
            frame_utc_us = int(frame.getPTS()) or utc_us
            tensor = torch.from_dlpack(frame)
            if len(frames) > 1:
                tensor = tensor.clone()
            out.append((tensor, frame_utc_us))
        return out

    def close(self) -> None:
        self._decoder = None


@dataclass(slots=True)
class _CameraDecodeState:
    camera_name: str
    decoder: PacketDecoder
    slot: LatestFrameSlot
    next_sample_us: int | None = None

    def should_sample(self, time_us: int, min_step_us: int) -> bool:
        if min_step_us <= 0:
            return True
        if self.next_sample_us is None:
            self.next_sample_us = time_us + min_step_us
            return True
        if time_us < self.next_sample_us - 100:
            return False
        while self.next_sample_us <= time_us + 100:
            self.next_sample_us += min_step_us
        return True


@dataclass(slots=True)
class _TrackSnapshot:
    jpeg_bytes: bytes
    dirty: bool = True


@dataclass(slots=True)
class _CameraTrackState:
    tracker: ObjectTracker
    last_time_us: int
    last_wall_sec: float
    snapshots: dict[int, _TrackSnapshot] = field(default_factory=dict)


@dataclass(slots=True)
class _InferenceState:
    out_stream: BinaryIO
    use_cuda: bool
    track_states: dict[str, _CameraTrackState] = field(default_factory=dict)
    analyzed_frames: int = 0
    window_latencies_ms: list[float] = field(default_factory=list)
    last_metrics_wall: float = field(default_factory=time.perf_counter)
    last_expire_wall: float = field(default_factory=time.perf_counter)
    rr_cursor: int = 0


_SNAPSHOT_MAX_WIDTH = 640
_SNAPSHOT_JPEG_QUALITY = 80


def _encode_snapshot_jpeg(
    tensor_chw: torch.Tensor,
    transform: LetterboxTransform,
    bbox: BBox,
) -> bytes | None:
    """Unpad a letterboxed GPU frame, draw the detection box, and encode JPEG bytes."""
    import cv2
    import torch
    import torch.nn.functional as F

    _, in_h, in_w = tensor_chw.shape
    pad_x = max(0, int(round(transform.pad_x)))
    pad_y = max(0, int(round(transform.pad_y)))
    unpad_w = max(1, min(in_w - pad_x, int(round(transform.orig_w / transform.scale_x))))
    unpad_h = max(1, min(in_h - pad_y, int(round(transform.orig_h / transform.scale_y))))

    with torch.inference_mode():
        crop = tensor_chw[:, pad_y : pad_y + unpad_h, pad_x : pad_x + unpad_w]
        if unpad_w > _SNAPSHOT_MAX_WIDTH:
            out_w = _SNAPSHOT_MAX_WIDTH
            out_h = max(1, int(round(unpad_h * (out_w / unpad_w))))
            crop = F.interpolate(
                crop.unsqueeze(0).float(),
                size=(out_h, out_w),
                mode="bilinear",
                align_corners=False,
            ).squeeze(0)
        else:
            out_h, out_w = unpad_h, unpad_w
        rgb = (
            (crop.float().clamp(0.0, 1.0) * 255.0)
            .byte()
            .permute(1, 2, 0)
            .contiguous()
            .cpu()
            .numpy()
        )

    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    sx = out_w / max(1, transform.orig_w)
    sy = out_h / max(1, transform.orig_h)
    x1 = max(0, min(out_w - 1, int(round(bbox.x1 * sx))))
    y1 = max(0, min(out_h - 1, int(round(bbox.y1 * sy))))
    x2 = max(0, min(out_w - 1, int(round(bbox.x2 * sx))))
    y2 = max(0, min(out_h - 1, int(round(bbox.y2 * sy))))
    if x2 > x1 and y2 > y1:
        cv2.rectangle(bgr, (x1, y1), (x2, y2), (80, 220, 0), 2)

    ok, encoded = cv2.imencode(
        ".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), _SNAPSHOT_JPEG_QUALITY]
    )
    return encoded.tobytes() if ok else None


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = rank - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


class GpuAnalysisWorker:
    """Live worker running NVDEC + batched PyTorch YOLO + per-camera tracking."""

    def __init__(
        self,
        config: GpuWorkerConfig | None = None,
        *,
        detector: ObjectDetector | None = None,
        decoder_factory: Callable[[str], PacketDecoder] | None = None,
    ) -> None:
        from .detector import DetectorConfig, YoloDetector

        self.config = config or GpuWorkerConfig()
        self._detector_cfg = self.config.detector or DetectorConfig()
        self.detector: ObjectDetector = detector or YoloDetector(self._detector_cfg)
        self._decoder_factory = decoder_factory or (
            lambda codec: NvdecPacketDecoder(codec, gpu_id=self.config.gpu_id)
        )

        self._slots_lock = threading.Lock()
        self._slots: dict[str, LatestFrameSlot] = {}
        self._slots_closed = False
        self._ready_signal = threading.Event()
        self._stop_event = threading.Event()
        self._control_queue: queue.Queue[tuple[str, str, ReadyFrame | None]] = (
            queue.Queue()
        )

        self._stats_lock = threading.Lock()
        self._decoded_frames = 0
        self._dropped_frames = 0

        self._cameras: dict[str, _CameraDecodeState] = {}
        self._decode_cuda_stream: Any = None

    def _use_cuda(self) -> bool:
        import torch

        return torch.cuda.is_available() and self._detector_cfg.device.startswith("cuda")

    def _post_control(
        self, kind: str, arg: str, tail_frame: ReadyFrame | None = None
    ) -> None:
        self._control_queue.put((kind, arg, tail_frame))
        self._ready_signal.set()

    def _close_all_slots(self) -> None:
        with self._slots_lock:
            self._slots_closed = True
            slots = list(self._slots.values())
        for slot in slots:
            slot.close()

    # --- Thread B (inference, tracking, stdout writer) ---

    def _emit_metrics(self, state: _InferenceState) -> None:
        with self._stats_lock:
            decoded = self._decoded_frames
            dropped = self._dropped_frames
        active_tracks = sum(
            st.tracker.active_confirmed_count for st in state.track_states.values()
        )
        sorted_lat = sorted(state.window_latencies_ms)
        write_worker_event_frame(
            state.out_stream,
            MetricsEvent(
                decoded_frames=decoded,
                analyzed_frames=state.analyzed_frames,
                dropped_frames=dropped,
                active_tracks=active_tracks,
                inference_latency_p50_ms=round(_percentile(sorted_lat, 50.0), 2),
                inference_latency_p95_ms=round(_percentile(sorted_lat, 95.0), 2),
            ),
        )

    def _emit_track_events(
        self,
        out_stream: BinaryIO,
        cam_state: _CameraTrackState,
        events: list[TrackEvent],
    ) -> None:
        for ev in events:
            tid = ev.track.worker_track_id
            snap = cam_state.snapshots.get(tid)
            if snap is not None and (ev.kind == "track_confirmed" or snap.dirty):
                ev.track.snapshot_jpeg_b64 = base64.b64encode(snap.jpeg_bytes).decode(
                    "ascii"
                )
                snap.dirty = False
            if ev.kind == "track_closed":
                cam_state.snapshots.pop(tid, None)
            write_worker_event_frame(out_stream, ev)

        active_ids = cam_state.tracker.active_track_ids
        for tid in [k for k in cam_state.snapshots if k not in active_ids]:
            cam_state.snapshots.pop(tid, None)

    def _finalize_camera_tracker(self, state: _InferenceState, camera_name: str) -> None:
        cam_state = state.track_states.pop(camera_name, None)
        if cam_state is None:
            return
        cam_state.tracker.finalize()
        self._emit_track_events(
            state.out_stream, cam_state, cam_state.tracker.drain_events()
        )
        cam_state.snapshots.clear()

    def _drain_control_commands(self, state: _InferenceState) -> None:
        while True:
            try:
                cmd_kind, arg, tail_frame = self._control_queue.get_nowait()
            except queue.Empty:
                return

            if cmd_kind == "camera_removed":
                if tail_frame is not None:
                    self._run_batch(state, [(arg, tail_frame)])
                self._finalize_camera_tracker(state, arg)
                self._emit_metrics(state)
                write_worker_event_frame(
                    state.out_stream,
                    LogEvent(level="info", message=f"removed camera state for {arg}"),
                )
            elif cmd_kind == "log_error":
                write_worker_event_frame(
                    state.out_stream, LogEvent(level="error", message=arg)
                )
            elif cmd_kind == "log_warn":
                write_worker_event_frame(
                    state.out_stream, LogEvent(level="warn", message=arg)
                )

    def _take_next_batch(
        self, state: _InferenceState
    ) -> list[tuple[str, ReadyFrame]]:
        with self._slots_lock:
            slot_entries = list(self._slots.items())
        if not slot_entries:
            return []

        count = len(slot_entries)
        state.rr_cursor %= count
        batch: list[tuple[str, ReadyFrame]] = []

        for step in range(count):
            idx = (state.rr_cursor + step) % count
            cam_name, slot = slot_entries[idx]
            item = slot.take()
            if item is None:
                continue
            batch.append((cam_name, item))
            if len(batch) >= self.config.max_batch_size:
                state.rr_cursor = (idx + 1) % count
                return batch

        state.rr_cursor = (state.rr_cursor + 1) % count
        return batch

    def _run_batch(
        self,
        state: _InferenceState,
        batch_items: list[tuple[str, ReadyFrame]],
    ) -> None:
        import torch

        if state.use_cuda:
            cur_stream = torch.cuda.current_stream(device=self.config.gpu_id)
            for _, item in batch_items:
                if item.ready_event is not None:
                    cur_stream.wait_event(item.ready_event)

        batch_tensor = torch.stack(
            [item.tensor_chw for _, item in batch_items], dim=0
        )
        transforms = [item.transform for _, item in batch_items]
        batch_dets = self.detector.detect_prepped_batch(batch_tensor, transforms)
        t_done = time.perf_counter()
        state.analyzed_frames += len(batch_items)

        for (cam_name, item), dets in zip(batch_items, batch_dets):
            state.window_latencies_ms.append((t_done - item.ready_wall_sec) * 1000.0)
            cam_state = state.track_states.get(cam_name)
            if cam_state is None:
                cam_state = _CameraTrackState(
                    tracker=ObjectTracker(
                        cam_name,
                        item.transform.orig_w,
                        item.transform.orig_h,
                        self.config.tracker,
                        retain_finished=False,
                    ),
                    last_time_us=item.time_us,
                    last_wall_sec=t_done,
                )
                state.track_states[cam_name] = cam_state
            else:
                cam_state.last_time_us = max(cam_state.last_time_us, item.time_us)
                cam_state.last_wall_sec = t_done

            best_updates = cam_state.tracker.update(item.time_us, dets)
            for track_id, bbox in best_updates:
                jpeg = _encode_snapshot_jpeg(item.tensor_chw, item.transform, bbox)
                if jpeg is not None:
                    cam_state.snapshots[track_id] = _TrackSnapshot(
                        jpeg_bytes=jpeg, dirty=True
                    )
            self._emit_track_events(
                state.out_stream, cam_state, cam_state.tracker.drain_events()
            )

    def _expire_idle_tracks(self, state: _InferenceState, now_wall: float) -> None:
        if (now_wall - state.last_expire_wall) < 0.5:
            return
        state.last_expire_wall = now_wall
        max_age = self.config.tracker.confirmed_max_age_sec
        for cam_state in state.track_states.values():
            if cam_state.tracker.active_confirmed_count == 0:
                continue
            idle_sec = now_wall - cam_state.last_wall_sec
            if idle_sec <= max_age:
                continue
            synthetic_us = cam_state.last_time_us + int(round(idle_sec * 1_000_000.0))
            cam_state.tracker.expire(synthetic_us)
            self._emit_track_events(
                state.out_stream, cam_state, cam_state.tracker.drain_events()
            )

    def _maybe_emit_periodic_metrics(
        self, state: _InferenceState, now_wall: float
    ) -> None:
        interval = self.config.metrics_interval_sec
        if interval <= 0.0 or (now_wall - state.last_metrics_wall) < interval:
            return
        self._emit_metrics(state)
        state.window_latencies_ms.clear()
        state.last_metrics_wall = now_wall

    def _inference_loop(
        self, out_stream: BinaryIO, error_box: list[BaseException]
    ) -> None:
        state = _InferenceState(out_stream=out_stream, use_cuda=self._use_cuda())
        wait_sec = max(0.0, self.config.batch_wait_ms / 1000.0)

        try:
            while True:
                self._drain_control_commands(state)

                batch_items = self._take_next_batch(state)
                if batch_items:
                    self._run_batch(state, batch_items)

                now = time.perf_counter()
                if not self.config.no_drop:
                    self._expire_idle_tracks(state, now)
                self._maybe_emit_periodic_metrics(state, now)

                if batch_items:
                    continue

                if self._stop_event.is_set() and self._control_queue.empty():
                    break

                if self._ready_signal.wait(timeout=0.1):
                    self._ready_signal.clear()
                    if (
                        wait_sec > 0.0
                        and not self._stop_event.is_set()
                        and not (self.config.no_drop and len(self._slots) <= 1)
                    ):
                        time.sleep(wait_sec)

            for cam_name in list(state.track_states.keys()):
                self._finalize_camera_tracker(state, cam_name)
            self._emit_metrics(state)
        except BaseException as exc:
            error_box.append(exc)
        finally:
            self._close_all_slots()

    # --- Thread A (stdin reader, NVDEC decode, GPU letterbox) ---

    def _handle_camera_removed(self, camera_name: str) -> None:
        cam = self._cameras.pop(camera_name, None)
        tail_frame: ReadyFrame | None = None
        if cam is not None:
            with self._slots_lock:
                self._slots.pop(camera_name, None)
            tail_frame = cam.slot.take()
            cam.slot.close()
            if self._decode_cuda_stream is not None:
                self._decode_cuda_stream.synchronize()
            cam.decoder.close()
        self._post_control("camera_removed", camera_name, tail_frame)

    def _get_or_open_camera(
        self, camera_name: str, codec: str
    ) -> _CameraDecodeState | None:
        cam = self._cameras.get(camera_name)
        if cam is not None:
            return cam
        try:
            decoder = self._decoder_factory(codec)
        except Exception as exc:
            self._post_control(
                "log_error",
                f"failed to open decoder for {camera_name} ({codec}): {exc}",
            )
            return None

        slot = LatestFrameSlot(block_on_full=self.config.no_drop)
        cam = _CameraDecodeState(
            camera_name=camera_name,
            decoder=decoder,
            slot=slot,
        )
        self._cameras[camera_name] = cam
        with self._slots_lock:
            if self._slots_closed:
                slot.close()
            self._slots[camera_name] = slot
        return cam

    def _letterbox_frame(
        self, raw_chw: torch.Tensor
    ) -> tuple[torch.Tensor, LetterboxTransform, Any]:
        import torch

        from .detector import letterbox_to_fixed_gpu

        in_h, in_w = self.detector.input_hw
        stream = self._decode_cuda_stream
        stream_ctx = (
            torch.cuda.stream(stream) if stream is not None else contextlib.nullcontext()
        )
        with torch.inference_mode(), stream_ctx:
            prepped, tf = letterbox_to_fixed_gpu(
                raw_chw,
                in_h,
                in_w,
                dtype=self.detector.input_dtype,
            )
            ev = None
            if stream is not None:
                ev = torch.cuda.Event()
                ev.record(stream)
        return prepped, tf, ev

    def _handle_packet(self, msg: PacketMessage, min_step_us: int) -> None:
        cam = self._get_or_open_camera(msg.camera_name, msg.codec)
        if cam is None:
            return
        try:
            decoded = cam.decoder.decode(msg.payload, msg.codec, msg.utc_us)
        except Exception as exc:
            self._post_control("log_warn", f"decode error on {msg.camera_name}: {exc}")
            return

        for raw_chw, frame_utc_us in decoded:
            with self._stats_lock:
                self._decoded_frames += 1

            if not cam.should_sample(frame_utc_us, min_step_us):
                continue

            prepped, tf, ev = self._letterbox_frame(raw_chw)
            overwrote = cam.slot.put(
                ReadyFrame(
                    time_us=frame_utc_us,
                    ready_wall_sec=time.perf_counter(),
                    tensor_chw=prepped,
                    transform=tf,
                    ready_event=ev,
                )
            )
            if overwrote:
                with self._stats_lock:
                    self._dropped_frames += 1
            self._ready_signal.set()

    def run(self, in_stream: BinaryIO, out_stream: BinaryIO) -> int:
        import cv2  # noqa: F401 - warm up OpenCV import before serving frames
        import torch

        self.detector.warmup(min(self.config.max_batch_size, 4))
        write_worker_event_frame(
            out_stream, ReadyEvent(model=self._detector_cfg.model_name)
        )

        self._decode_cuda_stream = (
            torch.cuda.Stream(device=self.config.gpu_id) if self._use_cuda() else None
        )
        min_step_us = (
            int(round(1_000_000.0 / self.config.target_fps))
            if self.config.target_fps > 0.0
            else 0
        )

        infer_errors: list[BaseException] = []
        infer_thread = threading.Thread(
            target=self._inference_loop,
            args=(out_stream, infer_errors),
            name="analysis-inference",
            daemon=True,
        )
        infer_thread.start()

        exit_code = 0
        try:
            while not infer_errors:
                msg = read_inbound_frame(in_stream)
                if msg is None or isinstance(msg, ShutdownMessage):
                    break
                if isinstance(msg, CameraRemovedMessage):
                    self._handle_camera_removed(msg.camera_name)
                elif isinstance(msg, PacketMessage):
                    self._handle_packet(msg, min_step_us)
        except ProtocolError as exc:
            self._post_control("log_error", f"protocol error: {exc}")
            exit_code = 1
        finally:
            self._stop_event.set()
            self._close_all_slots()
            self._ready_signal.set()
            infer_thread.join(timeout=10.0)
            if self._decode_cuda_stream is not None:
                self._decode_cuda_stream.synchronize()
            for cam in self._cameras.values():
                cam.decoder.close()
            self._cameras.clear()

        if infer_errors:
            raise infer_errors[0]
        return exit_code


def add_worker_args(parser: argparse.ArgumentParser) -> None:
    """Register standard live worker CLI arguments on `parser`."""
    parser.add_argument(
        "--model",
        default="yolo11s.pt",
        help="Ultralytics YOLO model checkpoint (default: yolo11s.pt).",
    )
    parser.add_argument(
        "--label",
        default="person",
        help="Primary object label (default: person).",
    )
    parser.add_argument(
        "--imgsz",
        type=int,
        default=960,
        help="Detector long-edge size (default: 960).",
    )
    parser.add_argument(
        "--target-fps",
        type=float,
        default=5.0,
        help="Target analysis FPS per camera (default: 5.0).",
    )
    parser.add_argument(
        "--max-batch-size",
        type=int,
        default=16,
        help="Maximum GPU batch size (default: 16).",
    )
    parser.add_argument(
        "--batch-wait-ms",
        type=float,
        default=2.0,
        help="Batch coalescing window in ms (default: 2.0).",
    )
    parser.add_argument(
        "--conf",
        type=float,
        default=0.35,
        help="Detector confidence threshold (default: 0.35).",
    )
    parser.add_argument(
        "--min-box-area-frac",
        type=float,
        default=0.0006,
        help="Min detection bbox area as a fraction of frame area, 0 disables (default: 0.0006).",
    )
    parser.add_argument(
        "--confirm-hits",
        type=int,
        default=3,
        help="Min detections to confirm a track (default: 3).",
    )
    parser.add_argument(
        "--confirm-peak-conf",
        type=float,
        default=0.55,
        help="Min peak confidence to confirm a track (default: 0.55).",
    )
    parser.add_argument(
        "--metrics-interval-sec",
        type=float,
        default=5.0,
        help="Seconds between metrics events (default: 5.0).",
    )
    parser.add_argument(
        "--fp32",
        action="store_true",
        help="Disable FP16 inference and use FP32.",
    )
    parser.add_argument(
        "--gpu-id",
        type=int,
        default=0,
        help="CUDA GPU index (default: 0).",
    )
    parser.add_argument(
        "--no-drop",
        action="store_true",
        help="Block instead of dropping frames when inference is busy (deterministic offline replay).",
    )


def run_worker_from_args(args: argparse.Namespace) -> int:
    """Claim stdin/stdout for binary protocol I/O and run `GpuAnalysisWorker`."""
    # Redirect FD 1 -> stderr BEFORE importing torch/ultralytics/PyNvVideoCodec.
    proto_in, proto_out = open_protocol_streams()
    try:
        from .detector import DetectorConfig

        cfg = GpuWorkerConfig(
            target_fps=args.target_fps,
            max_batch_size=args.max_batch_size,
            batch_wait_ms=args.batch_wait_ms,
            metrics_interval_sec=args.metrics_interval_sec,
            gpu_id=args.gpu_id,
            no_drop=args.no_drop,
            detector=DetectorConfig(
                model_name=args.model,
                imgsz=args.imgsz,
                confidence_threshold=args.conf,
                min_box_area_frac=args.min_box_area_frac,
                half=not args.fp32,
                device=f"cuda:{args.gpu_id}",
                labels=(args.label,),
            ),
            tracker=TrackerConfig(
                confirm_min_hits=args.confirm_hits,
                confirm_min_peak_confidence=args.confirm_peak_conf,
            ),
        )
        return GpuAnalysisWorker(cfg).run(proto_in, proto_out)
    finally:
        proto_in.close()
        proto_out.close()


def run_worker_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="exopticon-analysis worker",
        description="Run the EXOPTICON stdin/stdout analysis worker process.",
    )
    add_worker_args(parser)
    return run_worker_from_args(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(run_worker_cli())
