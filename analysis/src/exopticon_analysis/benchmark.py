"""Multi-stream GPU-resident benchmark with drop-oldest load shedding."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import torch

from .detector import (
    DetectorConfig,
    LetterboxTransform,
    ObjectDetector,
    create_detector,
    letterbox_to_fixed_gpu,
)
from .tracker import ObjectTracker, TrackerConfig


@dataclass(slots=True)
class BenchmarkConfig:
    """Configuration for multi-stream NVDEC + batched GPU inference benchmark."""

    num_streams: int = 20
    duration_sec: float = 20.0
    target_fps: float = 5.0
    realtime: bool = True
    max_batch_size: int = 16
    batch_wait_ms: float = 2.0
    gpu_id: int = 0
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    tracker: TrackerConfig = field(default_factory=TrackerConfig)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ReadyFrame:
    """Pre-letterboxed GPU frame waiting in a stream's 1-slot buffer."""

    stream_id: int
    timestamp_sec: float
    frame_index: int
    ready_wall_sec: float
    tensor_chw: torch.Tensor
    transform: LetterboxTransform
    ready_event: torch.cuda.Event | None = None


class LatestFrameSlot:
    """Thread-safe 1-slot drop-oldest buffer for a single video stream.

    If the inference loop falls behind, newly sampled frames overwrite any
    unconsumed frame—strictly bounding latency while recording drop stats.
    """

    def __init__(self, stream_id: int) -> None:
        self.stream_id = stream_id
        self._lock = threading.Lock()
        self._item: ReadyFrame | None = None
        self.produced: int = 0
        self.dropped: int = 0
        self.consumed: int = 0

    def put(self, item: ReadyFrame) -> bool:
        """Deposit a new latest frame. Returns True if an unread frame was dropped."""
        with self._lock:
            overwrote = self._item is not None
            if overwrote:
                self.dropped += 1
            self._item = item
            self.produced += 1
            return overwrote

    def take(self) -> ReadyFrame | None:
        """Atomically take the latest frame if one is waiting."""
        with self._lock:
            item = self._item
            if item is not None:
                self._item = None
                self.consumed += 1
            return item

    def has_item(self) -> bool:
        with self._lock:
            return self._item is not None


@dataclass(slots=True)
class GpuTelemetrySummary:
    samples: int = 0
    gpu_util_mean_pct: float = 0.0
    gpu_util_max_pct: float = 0.0
    nvdec_util_mean_pct: float = 0.0
    nvdec_util_max_pct: float = 0.0
    vram_baseline_mib: float = 0.0
    vram_peak_mib: float = 0.0
    power_mean_w: float = 0.0
    power_max_w: float = 0.0


class _GpuTelemetrySampler:
    """Periodically polls NVML for SM, NVDEC, VRAM, and power utilization."""

    def __init__(self, gpu_id: int = 0, interval_sec: float = 0.25) -> None:
        self.gpu_id = gpu_id
        self.interval_sec = interval_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._available = False
        self._handle: Any = None
        self._baseline_mib = 0.0

        self._gpu_utils: list[float] = []
        self._nvdec_utils: list[float] = []
        self._vram_mibs: list[float] = []
        self._powers: list[float] = []

        try:
            import pynvml

            pynvml.nvmlInit()
            self._pynvml = pynvml
            self._handle = pynvml.nvmlDeviceGetHandleByIndex(gpu_id)
            self._baseline_mib = (
                pynvml.nvmlDeviceGetMemoryInfo(self._handle).used / (1024.0 * 1024.0)
            )
            self._available = True
        except Exception:
            self._available = False

    def start(self) -> None:
        if not self._available:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _sample_once(self) -> None:
        if not self._available:
            return
        try:
            util = self._pynvml.nvmlDeviceGetUtilizationRates(self._handle)
            dec_util, _ = self._pynvml.nvmlDeviceGetDecoderUtilization(self._handle)
            mem = self._pynvml.nvmlDeviceGetMemoryInfo(self._handle)
            pwr = self._pynvml.nvmlDeviceGetPowerUsage(self._handle) / 1000.0
            self._gpu_utils.append(float(util.gpu))
            self._nvdec_utils.append(float(dec_util))
            self._vram_mibs.append(mem.used / (1024.0 * 1024.0))
            self._powers.append(float(pwr))
        except Exception:
            pass

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample_once()
            self._stop.wait(self.interval_sec)

    def stop(self) -> GpuTelemetrySummary:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._sample_once()
        if not self._gpu_utils:
            return GpuTelemetrySummary(vram_baseline_mib=round(self._baseline_mib, 1))
        n = len(self._gpu_utils)
        return GpuTelemetrySummary(
            samples=n,
            gpu_util_mean_pct=round(sum(self._gpu_utils) / n, 1),
            gpu_util_max_pct=round(max(self._gpu_utils), 1),
            nvdec_util_mean_pct=round(sum(self._nvdec_utils) / n, 1),
            nvdec_util_max_pct=round(max(self._nvdec_utils), 1),
            vram_baseline_mib=round(self._baseline_mib, 1),
            vram_peak_mib=round(max(self._vram_mibs), 1),
            power_mean_w=round(sum(self._powers) / n, 1),
            power_max_w=round(max(self._powers), 1),
        )


@dataclass(slots=True)
class StreamStats:
    stream_id: int
    clip_name: str
    width: int
    height: int
    raw_decoded_frames: int
    sampled_frames: int
    analyzed_frames: int
    dropped_frames: int
    confirmed_tracks: int
    tentative_discarded: int
    error: str | None = None


@dataclass(slots=True)
class BenchmarkResult:
    config: dict[str, Any]
    elapsed_sec: float
    total_raw_decoded_frames: int
    raw_decode_fps: float
    total_sampled_frames: int
    total_analyzed_frames: int
    total_dropped_frames: int
    drop_rate: float
    analyzed_fps_total: float
    analyzed_fps_per_stream_mean: float
    analyzed_fps_per_stream_min: float
    batch_count: int
    mean_batch_size: float
    infer_wall_sec: float
    infer_ms_per_batch: float
    infer_ms_per_frame: float
    latency_p50_ms: float
    latency_p95_ms: float
    latency_p99_ms: float
    latency_max_ms: float
    total_confirmed_tracks: int
    total_tentative_discarded: int
    telemetry: GpuTelemetrySummary
    streams: list[StreamStats]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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


class _NvdecStreamProducer:
    """Decodes one video stream on NVDEC, letterboxes sampled frames on GPU, and fills a LatestFrameSlot."""

    def __init__(
        self,
        stream_id: int,
        clip_path: Path,
        slot: LatestFrameSlot,
        ready_signal: threading.Event,
        start_barrier: threading.Barrier,
        stop_event: threading.Event,
        *,
        target_fps: float,
        realtime: bool,
        gpu_id: int,
        target_hw: tuple[int, int],
        target_dtype: torch.dtype,
        square_stretch: bool,
    ) -> None:
        self.stream_id = stream_id
        self.clip_path = clip_path
        self.slot = slot
        self.ready_signal = ready_signal
        self.start_barrier = start_barrier
        self.stop_event = stop_event
        self.target_fps = target_fps
        self.realtime = realtime
        self.gpu_id = gpu_id
        self.target_hw = target_hw
        self.target_dtype = target_dtype
        self.square_stretch = square_stretch

        self.width = 0
        self.height = 0
        self.raw_decoded_frames = 0
        self.error: str | None = None

    def _open_demux_and_decoder(self) -> tuple[Any, Any, float]:
        import PyNvVideoCodec as nvc

        demux = nvc.CreateDemuxer(str(self.clip_path))
        tb_num = demux.GetTimebaseNum()
        tb_den = demux.GetTimebaseDen()
        tb = (tb_num / tb_den) if tb_den else (1.0 / 90000.0)
        self.width = int(demux.Width())
        self.height = int(demux.Height())
        dec = nvc.CreateDecoder(
            gpuid=self.gpu_id,
            codec=demux.GetNvCodecId(),
            cudacontext=0,
            cudastream=0,
            usedevicememory=True,
            outputColorType=nvc.OutputColorType.RGBP,
        )
        return demux, dec, tb

    def run(self) -> None:
        in_h, in_w = self.target_hw
        cuda_stream = (
            torch.cuda.Stream(device=self.gpu_id)
            if torch.cuda.is_available()
            else None
        )
        demux = None
        dec = None
        tb = 1.0 / 90000.0

        try:
            demux, dec, tb = self._open_demux_and_decoder()
        except Exception as exc:
            self.error = repr(exc)
            try:
                self.start_barrier.wait(timeout=30.0)
            except threading.BrokenBarrierError:
                pass
            return

        # Wait until all N decoders and the GPU model are ready before timing starts.
        try:
            self.start_barrier.wait(timeout=60.0)
        except threading.BrokenBarrierError:
            return

        t_wall_origin = time.perf_counter()
        min_step = (1.0 / self.target_fps) if self.target_fps > 0 else 0.0
        next_sample_sec: float | None = None
        loop_time_offset = 0.0
        raw_index = 0

        try:
            while not self.stop_event.is_set():
                first_pts_sec: float | None = None
                last_rel_sec = 0.0

                for pkt in demux:
                    if self.stop_event.is_set():
                        break
                    for frame in dec.Decode(pkt):
                        if self.stop_event.is_set():
                            break
                        pts_sec = float(frame.getPTS()) * tb
                        if first_pts_sec is None:
                            first_pts_sec = pts_sec
                        rel_sec = max(0.0, pts_sec - first_pts_sec)
                        last_rel_sec = max(last_rel_sec, rel_sec)
                        stream_ts = loop_time_offset + rel_sec

                        if self.realtime:
                            target_wall = t_wall_origin + stream_ts
                            delay = target_wall - time.perf_counter()
                            if delay > 0.001:
                                if self.stop_event.wait(delay):
                                    break

                        self.raw_decoded_frames += 1
                        cur_idx = raw_index
                        raw_index += 1

                        should_sample = (
                            min_step <= 0.0
                            or next_sample_sec is None
                            or stream_ts >= next_sample_sec - 1e-4
                        )
                        if not should_sample:
                            continue

                        if min_step > 0.0:
                            if next_sample_sec is None:
                                next_sample_sec = stream_ts + min_step
                            else:
                                while next_sample_sec <= stream_ts + 1e-4:
                                    next_sample_sec += min_step

                        # Letterbox directly on GPU so NVDEC surface is freed immediately
                        # and mixed-resolution streams share a single (3, in_h, in_w) shape.
                        with torch.inference_mode():
                            if cuda_stream is not None:
                                with torch.cuda.stream(cuda_stream):
                                    raw_chw = torch.from_dlpack(frame)
                                    prepped, tf = letterbox_to_fixed_gpu(
                                        raw_chw,
                                        in_h,
                                        in_w,
                                        square_stretch=self.square_stretch,
                                        dtype=self.target_dtype,
                                    )
                                    ev = torch.cuda.Event()
                                    ev.record(cuda_stream)
                            else:
                                raw_chw = torch.from_dlpack(frame)
                                prepped, tf = letterbox_to_fixed_gpu(
                                    raw_chw,
                                    in_h,
                                    in_w,
                                    square_stretch=self.square_stretch,
                                    dtype=self.target_dtype,
                                )
                                ev = None

                        self.slot.put(
                            ReadyFrame(
                                stream_id=self.stream_id,
                                timestamp_sec=stream_ts,
                                frame_index=cur_idx,
                                ready_wall_sec=time.perf_counter(),
                                tensor_chw=prepped,
                                transform=tf,
                                ready_event=ev,
                            )
                        )
                        self.ready_signal.set()

                if self.stop_event.is_set():
                    break
                # Loop clip seamlessly for benchmarks longer than clip duration.
                loop_time_offset += last_rel_sec + (1.0 / 15.0)
                demux, dec, tb = self._open_demux_and_decoder()
        except Exception as exc:
            self.error = repr(exc)


class MultiStreamBenchmark:
    """Runs N concurrent stream decoders into a single batched GPU detector."""

    def __init__(
        self,
        config: BenchmarkConfig | None = None,
        detector: ObjectDetector | None = None,
        producer_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config or BenchmarkConfig()
        self.detector = detector or create_detector(self.config.detector)
        self._producer_factory = producer_factory

    def run(self, clip_paths: list[Path]) -> BenchmarkResult:
        if not clip_paths:
            raise ValueError("clip_paths must not be empty")

        cfg = self.config
        n = cfg.num_streams
        in_h, in_w = self.detector.input_hw

        # Warm up detector at target batch shape before launching timing window.
        if hasattr(self.detector, "warmup_prepped"):
            self.detector.warmup_prepped(min(cfg.max_batch_size, n))
        else:
            self.detector.warmup(in_h, in_w)

        slots = [LatestFrameSlot(i) for i in range(n)]
        ready_signal = threading.Event()
        stop_event = threading.Event()
        start_barrier = threading.Barrier(n + 1)

        assigned_clips = [clip_paths[i % len(clip_paths)] for i in range(n)]
        producers: list[Any] = []
        threads: list[threading.Thread] = []

        for i, clip_path in enumerate(assigned_clips):
            if self._producer_factory is not None:
                prod = self._producer_factory(
                    stream_id=i,
                    clip_path=clip_path,
                    slot=slots[i],
                    ready_signal=ready_signal,
                    start_barrier=start_barrier,
                    stop_event=stop_event,
                    target_fps=cfg.target_fps,
                    realtime=cfg.realtime,
                    gpu_id=cfg.gpu_id,
                    target_hw=(in_h, in_w),
                    target_dtype=self.detector.input_dtype,
                    square_stretch=self.detector.is_square_input,
                )
            else:
                prod = _NvdecStreamProducer(
                    stream_id=i,
                    clip_path=clip_path,
                    slot=slots[i],
                    ready_signal=ready_signal,
                    start_barrier=start_barrier,
                    stop_event=stop_event,
                    target_fps=cfg.target_fps,
                    realtime=cfg.realtime,
                    gpu_id=cfg.gpu_id,
                    target_hw=(in_h, in_w),
                    target_dtype=self.detector.input_dtype,
                    square_stretch=self.detector.is_square_input,
                )
            producers.append(prod)
            t = threading.Thread(
                target=prod.run, name=f"stream-{i}", daemon=True
            )
            threads.append(t)
            t.start()

        telemetry = _GpuTelemetrySampler(gpu_id=cfg.gpu_id)

        # Release all producers simultaneously once all decoders are initialized.
        start_barrier.wait(timeout=60.0)
        telemetry.start()
        t_start = time.perf_counter()
        deadline = t_start + cfg.duration_sec

        trackers: dict[int, ObjectTracker] = {}
        latencies_ms: list[float] = []
        batch_sizes: list[int] = []
        infer_wall_sec = 0.0
        rr_cursor = 0
        use_cuda = torch.cuda.is_available() and cfg.detector.device.startswith("cuda")
        wait_sec = max(0.0, cfg.batch_wait_ms / 1000.0)

        while time.perf_counter() < deadline:
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                break

            if not ready_signal.wait(timeout=min(0.05, remaining)):
                continue
            ready_signal.clear()

            # Optional tiny coalesce window in realtime mode so concurrent streams batch cleanly.
            if cfg.realtime and wait_sec > 0.0:
                time.sleep(min(wait_sec, max(0.0, deadline - time.perf_counter())))

            # Drain ready slots in round-robin order for fairness under saturation.
            while time.perf_counter() < deadline:
                batch_items: list[ReadyFrame] = []
                for step in range(n):
                    idx = (rr_cursor + step) % n
                    item = slots[idx].take()
                    if item is not None:
                        batch_items.append(item)
                        if len(batch_items) >= cfg.max_batch_size:
                            rr_cursor = (idx + 1) % n
                            break
                else:
                    rr_cursor = (rr_cursor + 1) % n

                if not batch_items:
                    break

                if use_cuda:
                    cur_stream = torch.cuda.current_stream(device=cfg.gpu_id)
                    for item in batch_items:
                        if item.ready_event is not None:
                            cur_stream.wait_event(item.ready_event)

                batch_tensor = torch.stack([it.tensor_chw for it in batch_items], dim=0)
                transforms = [it.transform for it in batch_items]

                t_inf0 = time.perf_counter()
                batch_dets = self.detector.detect_prepped_batch(batch_tensor, transforms)
                infer_wall_sec += time.perf_counter() - t_inf0

                batch_sizes.append(len(batch_items))
                t_done = time.perf_counter()

                for item, dets in zip(batch_items, batch_dets):
                    trk = trackers.get(item.stream_id)
                    if trk is None:
                        trk = ObjectTracker(
                            item.transform.orig_w,
                            item.transform.orig_h,
                            cfg.tracker,
                        )
                        trackers[item.stream_id] = trk
                    trk.update(item.timestamp_sec, item.frame_index, dets)
                    latencies_ms.append((t_done - item.ready_wall_sec) * 1000.0)

        elapsed_sec = time.perf_counter() - t_start
        stop_event.set()
        telemetry_summary = telemetry.stop()
        for t in threads:
            t.join(timeout=5.0)

        stream_stats: list[StreamStats] = []
        total_confirmed = 0
        total_tentative = 0
        for i in range(n):
            prod = producers[i]
            slot = slots[i]
            trk = trackers.get(i)
            if trk is not None:
                confirmed, discarded = trk.finalize()
                c_count = len(confirmed)
            else:
                c_count, discarded = 0, 0
            total_confirmed += c_count
            total_tentative += discarded
            stream_stats.append(
                StreamStats(
                    stream_id=i,
                    clip_name=assigned_clips[i].name,
                    width=prod.width,
                    height=prod.height,
                    raw_decoded_frames=prod.raw_decoded_frames,
                    sampled_frames=slot.produced,
                    analyzed_frames=slot.consumed,
                    dropped_frames=slot.dropped,
                    confirmed_tracks=c_count,
                    tentative_discarded=discarded,
                    error=prod.error,
                )
            )

        total_raw = sum(s.raw_decoded_frames for s in stream_stats)
        total_sampled = sum(s.sampled_frames for s in stream_stats)
        total_analyzed = sum(s.analyzed_frames for s in stream_stats)
        total_dropped = sum(s.dropped_frames for s in stream_stats)
        per_stream_fps = [
            (s.analyzed_frames / elapsed_sec) if elapsed_sec > 0 else 0.0
            for s in stream_stats
        ]
        lat_sorted = sorted(latencies_ms)
        batch_count = len(batch_sizes)

        return BenchmarkResult(
            config=cfg.to_dict(),
            elapsed_sec=round(elapsed_sec, 3),
            total_raw_decoded_frames=total_raw,
            raw_decode_fps=round(total_raw / elapsed_sec, 2) if elapsed_sec > 0 else 0.0,
            total_sampled_frames=total_sampled,
            total_analyzed_frames=total_analyzed,
            total_dropped_frames=total_dropped,
            drop_rate=(
                round(total_dropped / total_sampled, 4) if total_sampled > 0 else 0.0
            ),
            analyzed_fps_total=(
                round(total_analyzed / elapsed_sec, 2) if elapsed_sec > 0 else 0.0
            ),
            analyzed_fps_per_stream_mean=(
                round(sum(per_stream_fps) / n, 2) if n > 0 else 0.0
            ),
            analyzed_fps_per_stream_min=round(min(per_stream_fps), 2) if per_stream_fps else 0.0,
            batch_count=batch_count,
            mean_batch_size=(
                round(sum(batch_sizes) / batch_count, 2) if batch_count > 0 else 0.0
            ),
            infer_wall_sec=round(infer_wall_sec, 3),
            infer_ms_per_batch=(
                round((infer_wall_sec / batch_count) * 1000.0, 2)
                if batch_count > 0
                else 0.0
            ),
            infer_ms_per_frame=(
                round((infer_wall_sec / total_analyzed) * 1000.0, 2)
                if total_analyzed > 0
                else 0.0
            ),
            latency_p50_ms=round(_percentile(lat_sorted, 50.0), 2),
            latency_p95_ms=round(_percentile(lat_sorted, 95.0), 2),
            latency_p99_ms=round(_percentile(lat_sorted, 99.0), 2),
            latency_max_ms=round(lat_sorted[-1], 2) if lat_sorted else 0.0,
            total_confirmed_tracks=total_confirmed,
            total_tentative_discarded=total_tentative,
            telemetry=telemetry_summary,
            streams=stream_stats,
        )
