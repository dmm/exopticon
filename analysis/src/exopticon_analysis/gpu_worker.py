"""Live GPU analysis worker (NVDEC packet decode -> GPU letterbox -> batched TRT -> tracker).

Runs a 2-thread architecture over EXOPTICON's stdin/stdout wire protocol:
  - Thread A (Reader/Decoder): reads length-delimited H.264/H.265 packets from
    stdin, feeds per-camera NVDEC decoders, subsamples by UTC timestamp to
    `target_fps`, letterboxes sampled frames directly on GPU into a fixed
    `(3, in_h, in_w)` tensor, and deposits them into per-camera 1-slot
    drop-oldest `LatestFrameSlot`s with a CUDA Event handoff.
  - Thread B (Inference/Tracker/Writer): drains ready slots in round-robin
    batches, waits on CUDA Events without CPU-GPU stalls, runs batched
    TensorRT/PyTorch detection + GPU NMS, updates per-camera `ObjectTracker`s,
    and writes `TrackConfirmed`/`TrackUpdated`/`TrackClosed`/`Metrics` events
    to stdout.
"""

from __future__ import annotations

import contextlib
import math
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import BinaryIO, Callable, Protocol

import numpy as np
import torch

from .benchmark import LatestFrameSlot, ReadyFrame
from .detector import (
    DetectorConfig,
    LetterboxTransform,
    ObjectDetector,
    create_detector,
    letterbox_to_fixed_gpu,
)
from .models import Track
from .protocol import (
    CameraRemovedMessage,
    LogEvent,
    MetricsEvent,
    PacketMessage,
    ProtocolError,
    ReadyEvent,
    ShutdownMessage,
    TrackEvent,
    WireBBox,
    WireTrackObservation,
    WireTrackPayload,
    read_inbound_frame,
    write_worker_event_frame,
)
from .tracker import ObjectTracker, TrackerConfig, TrackLifecycleEvent


@dataclass(slots=True)
class GpuWorkerConfig:
    """Configuration for the live GPU analysis worker."""

    target_fps: float = 5.0
    max_batch_size: int = 16
    batch_wait_ms: float = 2.0
    metrics_interval_sec: float = 5.0
    gpu_id: int = 0
    detector: DetectorConfig = field(default_factory=DetectorConfig)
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
        self._gpu_id = gpu_id
        self._codec_name = codec.lower()
        nv_codec = self._resolve_codec(nvc, self._codec_name)
        self._decoder = nvc.CreateDecoder(
            gpuid=gpu_id,
            codec=nv_codec,
            cudacontext=0,
            cudastream=0,
            usedevicememory=True,
            outputColorType=nvc.OutputColorType.RGBP,
        )

    @staticmethod
    def _resolve_codec(nvc: object, codec: str) -> object:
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
            # Caller immediately letterboxes on GPU before the next Decode() recycles
            # NVDEC's surface; clone only when multiple frames return in one call.
            tensor = torch.from_dlpack(frame)
            if len(frames) > 1:
                tensor = tensor.clone()
            out.append((tensor, frame_utc_us))
        return out

    def close(self) -> None:
        self._decoder = None


@dataclass(slots=True)
class _CameraDecodeState:
    stream_id: int
    camera_name: str
    decoder: PacketDecoder
    slot: LatestFrameSlot
    base_utc_us: int | None = None
    next_sample_sec: float | None = None
    frame_index: int = 0

    def should_sample(self, rel_sec: float, min_step: float) -> bool:
        if min_step <= 0.0:
            return True
        if self.next_sample_sec is None:
            self.next_sample_sec = rel_sec + min_step
            return True
        if rel_sec < self.next_sample_sec - 1e-4:
            return False
        while self.next_sample_sec <= rel_sec + 1e-4:
            self.next_sample_sec += min_step
        return True


@dataclass(slots=True)
class _CameraTrackState:
    camera_name: str
    base_utc_us: int
    tracker: ObjectTracker
    last_wall_sec: float


@dataclass(slots=True)
class _InferenceState:
    out_stream: BinaryIO
    use_cuda: bool
    track_states: dict[str, _CameraTrackState] = field(default_factory=dict)
    analyzed_frames: int = 0
    window_latencies_ms: list[float] = field(default_factory=list)
    last_metrics_wall: float = field(default_factory=time.perf_counter)
    rr_cursor: int = 0


def _track_to_wire(
    camera_name: str, base_utc_us: int, track: Track
) -> WireTrackPayload:
    def to_utc_us(rel_sec: float) -> int:
        return base_utc_us + int(round(rel_sec * 1_000_000.0))

    confirmed_sec = (
        track.confirmed_sec if track.confirmed_sec is not None else track.start_sec
    )
    return WireTrackPayload(
        camera_name=camera_name,
        worker_track_id=track.track_id,
        label=track.label,
        start_time_us=to_utc_us(track.start_sec),
        confirmed_time_us=to_utc_us(confirmed_sec),
        end_time_us=to_utc_us(track.end_sec),
        detection_count=track.detection_count,
        max_confidence=round(track.max_confidence, 4),
        mean_confidence=round(track.mean_confidence, 4),
        best_frame_time_us=to_utc_us(track.best_frame.timestamp_sec),
        best_bbox=WireBBox(
            x1=round(track.best_frame.bbox.x1, 1),
            y1=round(track.best_frame.bbox.y1, 1),
            x2=round(track.best_frame.bbox.x2, 1),
            y2=round(track.best_frame.bbox.y2, 1),
        ),
        observations=[
            WireTrackObservation(
                time_us=to_utc_us(obs.timestamp_sec),
                confidence=round(obs.confidence, 4),
                bbox=WireBBox(
                    x1=round(obs.bbox.x1, 1),
                    y1=round(obs.bbox.y1, 1),
                    x2=round(obs.bbox.x2, 1),
                    y2=round(obs.bbox.y2, 1),
                ),
            )
            for obs in track.observations
        ],
    )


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
    """Production live worker running NVDEC + batched TensorRT + per-camera tracking."""

    def __init__(
        self,
        config: GpuWorkerConfig | None = None,
        *,
        detector: ObjectDetector | None = None,
        decoder_factory: Callable[[str], PacketDecoder] | None = None,
    ) -> None:
        self.config = config or GpuWorkerConfig()
        self.detector = detector or create_detector(self.config.detector)
        self._decoder_factory = decoder_factory or (
            lambda codec: NvdecPacketDecoder(codec, gpu_id=self.config.gpu_id)
        )

        self._slots_lock = threading.Lock()
        self._slots_by_id: dict[int, tuple[str, LatestFrameSlot]] = {}
        self._camera_base_utc: dict[int, int] = {}
        self._ready_signal = threading.Event()
        self._stop_event = threading.Event()
        self._control_queue: queue.Queue[tuple[str, str]] = queue.Queue()

        self._stats_lock = threading.Lock()
        self._decoded_frames = 0
        self._dropped_frames = 0

        self._cameras: dict[str, _CameraDecodeState] = {}
        self._next_stream_id = 1
        self._decode_cuda_stream: torch.cuda.Stream | None = None

    def _use_cuda(self) -> bool:
        return torch.cuda.is_available() and self.config.detector.device.startswith("cuda")

    def _post_control(self, kind: str, arg: str) -> None:
        self._control_queue.put((kind, arg))
        self._ready_signal.set()

    # --- Thread B (inference, tracking, stdout writer) ---

    def _emit_events(
        self,
        out_stream: BinaryIO,
        camera_name: str,
        base_utc_us: int,
        events: list[TrackLifecycleEvent],
    ) -> None:
        for ev in events:
            wire = _track_to_wire(camera_name, base_utc_us, ev.track)
            write_worker_event_frame(out_stream, TrackEvent(kind=ev.kind, track=wire))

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

    def _drain_control_commands(self, state: _InferenceState) -> None:
        while True:
            try:
                cmd_kind, arg = self._control_queue.get_nowait()
            except queue.Empty:
                return

            if cmd_kind == "camera_removed":
                self._finalize_camera_tracker(state, arg)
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

    def _finalize_camera_tracker(self, state: _InferenceState, camera_name: str) -> None:
        cam_state = state.track_states.pop(camera_name, None)
        if cam_state is None:
            return
        cam_state.tracker.finalize()
        self._emit_events(
            state.out_stream,
            camera_name,
            cam_state.base_utc_us,
            cam_state.tracker.drain_events(),
        )

    def _take_next_batch(
        self, state: _InferenceState
    ) -> list[tuple[str, int, ReadyFrame]]:
        with self._slots_lock:
            slot_entries = list(self._slots_by_id.items())
        if not slot_entries:
            return []

        count = len(slot_entries)
        state.rr_cursor %= count
        batch: list[tuple[str, int, ReadyFrame]] = []

        for step in range(count):
            idx = (state.rr_cursor + step) % count
            stream_id, (cam_name, slot) = slot_entries[idx]
            item = slot.take()
            if item is None:
                continue
            base_utc = self._camera_base_utc.get(stream_id, 0)
            batch.append((cam_name, base_utc, item))
            if len(batch) >= self.config.max_batch_size:
                state.rr_cursor = (idx + 1) % count
                return batch

        state.rr_cursor = (state.rr_cursor + 1) % count
        return batch

    def _run_batch(
        self,
        state: _InferenceState,
        batch_items: list[tuple[str, int, ReadyFrame]],
    ) -> None:
        if state.use_cuda:
            cur_stream = torch.cuda.current_stream(device=self.config.gpu_id)
            for _, _, item in batch_items:
                if item.ready_event is not None:
                    cur_stream.wait_event(item.ready_event)

        batch_tensor = torch.stack(
            [item.tensor_chw for _, _, item in batch_items], dim=0
        )
        transforms = [item.transform for _, _, item in batch_items]
        batch_dets = self.detector.detect_prepped_batch(batch_tensor, transforms)
        t_done = time.perf_counter()
        state.analyzed_frames += len(batch_items)

        for (cam_name, base_utc, item), dets in zip(batch_items, batch_dets):
            state.window_latencies_ms.append((t_done - item.ready_wall_sec) * 1000.0)
            cam_state = self._get_or_create_tracker(
                state, cam_name, base_utc, item.transform, t_done
            )
            cam_state.last_wall_sec = t_done
            cam_state.tracker.update(item.timestamp_sec, item.frame_index, dets)
            events = cam_state.tracker.drain_events()
            if events:
                self._emit_events(
                    state.out_stream, cam_name, cam_state.base_utc_us, events
                )

    def _get_or_create_tracker(
        self,
        state: _InferenceState,
        camera_name: str,
        base_utc_us: int,
        transform: LetterboxTransform,
        now_wall: float,
    ) -> _CameraTrackState:
        cam_state = state.track_states.get(camera_name)
        if cam_state is not None:
            return cam_state
        cam_state = _CameraTrackState(
            camera_name=camera_name,
            base_utc_us=base_utc_us,
            tracker=ObjectTracker(
                transform.orig_w, transform.orig_h, self.config.tracker
            ),
            last_wall_sec=now_wall,
        )
        state.track_states[camera_name] = cam_state
        return cam_state

    def _expire_idle_tracks(self, state: _InferenceState, now_wall: float) -> None:
        max_age = self.config.tracker.confirmed_max_age_sec
        for cam_name, cam_state in state.track_states.items():
            if cam_state.tracker.active_confirmed_count == 0:
                continue
            if (now_wall - cam_state.last_wall_sec) <= max_age:
                continue
            synthetic_ts = (time.time() * 1_000_000.0 - cam_state.base_utc_us) / 1_000_000.0
            cam_state.tracker.step_no_motion(synthetic_ts)
            events = cam_state.tracker.drain_events()
            if events:
                self._emit_events(
                    state.out_stream, cam_name, cam_state.base_utc_us, events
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
                    continue

                now = time.perf_counter()
                self._expire_idle_tracks(state, now)
                self._maybe_emit_periodic_metrics(state, now)

                if self._stop_event.is_set() and self._control_queue.empty():
                    break

                if self._ready_signal.wait(timeout=0.1):
                    self._ready_signal.clear()
                    if wait_sec > 0.0 and not self._stop_event.is_set():
                        time.sleep(wait_sec)

            for cam_name in list(state.track_states.keys()):
                self._finalize_camera_tracker(state, cam_name)
            self._emit_metrics(state)
        except BaseException as exc:
            error_box.append(exc)

    # --- Thread A (stdin reader, NVDEC decode, GPU letterbox) ---

    def _handle_camera_removed(self, camera_name: str) -> None:
        cam = self._cameras.pop(camera_name, None)
        if cam is not None:
            with self._slots_lock:
                self._slots_by_id.pop(cam.stream_id, None)
                self._camera_base_utc.pop(cam.stream_id, None)
            cam.decoder.close()
        self._post_control("camera_removed", camera_name)

    def _get_or_open_camera(self, camera_name: str, codec: str) -> _CameraDecodeState | None:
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

        stream_id = self._next_stream_id
        self._next_stream_id += 1
        slot = LatestFrameSlot(stream_id)
        cam = _CameraDecodeState(
            stream_id=stream_id,
            camera_name=camera_name,
            decoder=decoder,
            slot=slot,
        )
        self._cameras[camera_name] = cam
        with self._slots_lock:
            self._slots_by_id[stream_id] = (camera_name, slot)
        return cam

    def _letterbox_frame(
        self, raw_chw: torch.Tensor
    ) -> tuple[torch.Tensor, LetterboxTransform, torch.cuda.Event | None]:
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
                square_stretch=self.detector.is_square_input,
                dtype=self.detector.input_dtype,
            )
            ev: torch.cuda.Event | None = None
            if stream is not None:
                ev = torch.cuda.Event()
                ev.record(stream)
        return prepped, tf, ev

    def _enqueue_decoded_frame(
        self,
        cam: _CameraDecodeState,
        raw_chw: torch.Tensor,
        frame_utc_us: int,
        min_step: float,
    ) -> None:
        with self._stats_lock:
            self._decoded_frames += 1

        if cam.base_utc_us is None:
            cam.base_utc_us = frame_utc_us
            with self._slots_lock:
                self._camera_base_utc[cam.stream_id] = frame_utc_us

        rel_sec = max(0.0, (frame_utc_us - cam.base_utc_us) / 1_000_000.0)
        cur_idx = cam.frame_index
        cam.frame_index += 1

        if not cam.should_sample(rel_sec, min_step):
            return

        prepped, tf, ev = self._letterbox_frame(raw_chw)
        overwrote = cam.slot.put(
            ReadyFrame(
                stream_id=cam.stream_id,
                timestamp_sec=rel_sec,
                frame_index=cur_idx,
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

    def _handle_packet(self, msg: PacketMessage, min_step: float) -> None:
        cam = self._get_or_open_camera(msg.camera_name, msg.codec)
        if cam is None:
            return
        try:
            decoded = cam.decoder.decode(msg.payload, msg.codec, msg.utc_us)
        except Exception as exc:
            self._post_control("log_warn", f"decode error on {msg.camera_name}: {exc}")
            return
        for raw_chw, frame_utc_us in decoded:
            self._enqueue_decoded_frame(cam, raw_chw, frame_utc_us, min_step)

    def _warmup_detector(self) -> None:
        in_h, in_w = self.detector.input_hw
        if hasattr(self.detector, "warmup_prepped"):
            self.detector.warmup_prepped(min(self.config.max_batch_size, 4))
        else:
            self.detector.warmup(in_h, in_w)

    def run(self, in_stream: BinaryIO, out_stream: BinaryIO) -> int:
        self._warmup_detector()
        write_worker_event_frame(
            out_stream, ReadyEvent(model=self.config.detector.model_name)
        )

        self._decode_cuda_stream = (
            torch.cuda.Stream(device=self.config.gpu_id) if self._use_cuda() else None
        )
        min_step = (1.0 / self.config.target_fps) if self.config.target_fps > 0.0 else 0.0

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
                    self._handle_packet(msg, min_step)
        except ProtocolError as exc:
            self._post_control("log_error", f"protocol error: {exc}")
            exit_code = 1
        finally:
            self._stop_event.set()
            self._ready_signal.set()
            infer_thread.join(timeout=10.0)
            for cam in self._cameras.values():
                cam.decoder.close()
            self._cameras.clear()

        if infer_errors:
            raise infer_errors[0]
        return exit_code
