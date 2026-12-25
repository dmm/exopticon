"""End-to-end GPU-resident video analysis pipeline."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import torch

from .decoder import NvdecVideoDecoder, VideoBatchDecoder
from .detector import DetectorConfig, ObjectDetector, create_detector
from .models import ClipResult, StageTimings
from .motion import GpuMotionDetector, MotionConfig
from .tracker import ObjectTracker, TrackerConfig
from .viz import save_crop_snapshot, save_track_snapshot


@dataclass(slots=True)
class PipelineConfig:
    target_fps: float = 5.0
    batch_size: int = 8
    gpu_id: int = 0
    save_snapshots: bool = False
    save_crops: bool = False
    motion: MotionConfig = field(default_factory=MotionConfig)
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    tracker: TrackerConfig = field(default_factory=TrackerConfig)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AnalysisPipeline:
    """Runs decode -> GPU motion -> batched GPU detection -> CPU tracking."""

    def __init__(
        self,
        config: PipelineConfig | None = None,
        detector: ObjectDetector | None = None,
    ) -> None:
        self.config = config or PipelineConfig()
        self.detector = detector or create_detector(self.config.detector)
        self._warmed_shapes: set[tuple[int, int]] = set()

    def run_clip(
        self,
        clip_path: Path,
        *,
        snapshot_dir: Path | None = None,
        decoder: VideoBatchDecoder | None = None,
    ) -> ClipResult:
        clip_path = Path(clip_path)
        dec = decoder or NvdecVideoDecoder(
            clip_path,
            target_fps=self.config.target_fps,
            batch_size=self.config.batch_size,
            gpu_id=self.config.gpu_id,
        )
        meta = dec.metadata

        shape_key = (meta.height, meta.width)
        if shape_key not in self._warmed_shapes:
            self.detector.warmup(meta.height, meta.width)
            self._warmed_shapes.add(shape_key)

        motion = GpuMotionDetector(self.config.motion)
        tracker = ObjectTracker(meta.width, meta.height, self.config.tracker)
        timings = StageTimings()

        # Keep lazy CPU copies ONLY for frames that set a new best_frame when snapshots are requested.
        want_images = self.config.save_snapshots or self.config.save_crops
        best_frame_rgb: dict[int, np.ndarray] = {}

        use_cuda_events = torch.cuda.is_available() and self.config.detector.device.startswith(
            "cuda"
        )
        motion_events: list[tuple[torch.cuda.Event, torch.cuda.Event]] = []
        detect_events: list[tuple[torch.cuda.Event, torch.cuda.Event]] = []

        t_wall_start = time.perf_counter()
        batch_iter = dec.iter_batches()

        while True:
            t_dec0 = time.perf_counter()
            try:
                batch = next(batch_iter)
            except StopIteration:
                timings.decode_sec += time.perf_counter() - t_dec0
                break
            timings.decode_sec += time.perf_counter() - t_dec0

            b_size = int(batch.frames_bchw.shape[0])
            timings.decoded_frames += batch.raw_decoded_count
            timings.sampled_frames += b_size
            if b_size == 0:
                continue

            # Stage 1: GPU-resident motion detection across the whole batch.
            if use_cuda_events:
                m_start = torch.cuda.Event(enable_timing=True)
                m_end = torch.cuda.Event(enable_timing=True)
                m_start.record()
                triggered_gpu, _ = motion.process_batch(batch.frames_bchw)
                m_end.record()
                motion_events.append((m_start, m_end))
            else:
                t_m0 = time.perf_counter()
                triggered_gpu, _ = motion.process_batch(batch.frames_bchw)
                timings.motion_sec += time.perf_counter() - t_m0

            # Single tiny sync per batch (B booleans) to know which frames need detection.
            triggered_list: list[bool] = triggered_gpu.cpu().tolist()
            active_indices = [i for i, flag in enumerate(triggered_list) if flag]
            timings.motion_triggered_frames += len(active_indices)

            # Stage 2: Batched GPU object detection on motion-triggered frames only.
            dets_by_pos: dict[int, list] = {}
            if active_indices:
                idx_tensor = torch.tensor(
                    active_indices, dtype=torch.long, device=batch.frames_bchw.device
                )
                active_frames = batch.frames_bchw.index_select(0, idx_tensor)
                timings.detected_frames += len(active_indices)

                if use_cuda_events:
                    d_start = torch.cuda.Event(enable_timing=True)
                    d_end = torch.cuda.Event(enable_timing=True)
                    d_start.record()
                    batch_dets = self.detector.detect_batch(active_frames)
                    d_end.record()
                    detect_events.append((d_start, d_end))
                else:
                    t_d0 = time.perf_counter()
                    batch_dets = self.detector.detect_batch(active_frames)
                    timings.detect_sec += time.perf_counter() - t_d0

                for pos, dets in zip(active_indices, batch_dets):
                    dets_by_pos[pos] = dets

            # Stage 3: CPU tracking across the batch.
            t_tr0 = time.perf_counter()
            frame_updates: list[tuple[int, int]] = []  # (batch_pos, track_id)
            for pos in range(b_size):
                ts = batch.timestamps_sec[pos]
                f_idx = batch.frame_indices[pos]
                if pos in dets_by_pos:
                    updated = tracker.update(ts, f_idx, dets_by_pos[pos])
                    if want_images:
                        for track_id, _ in updated:
                            frame_updates.append((pos, track_id))
                else:
                    tracker.step_no_motion(ts)
            timings.track_sec += time.perf_counter() - t_tr0

            # Lazily copy only winning best_frame pixels to CPU when snapshots are enabled.
            if want_images and frame_updates:
                t_s0 = time.perf_counter()
                cached_pos: dict[int, np.ndarray] = {}
                for pos, track_id in frame_updates:
                    if pos not in cached_pos:
                        cached_pos[pos] = (
                            batch.frames_bchw[pos]
                            .permute(1, 2, 0)
                            .contiguous()
                            .cpu()
                            .numpy()
                        )
                    best_frame_rgb[track_id] = cached_pos[pos]
                timings.snapshot_sec += time.perf_counter() - t_s0

        if use_cuda_events:
            torch.cuda.synchronize()
            timings.motion_sec = (
                sum(s.elapsed_time(e) for s, e in motion_events) / 1000.0
            )
            timings.detect_sec = (
                sum(s.elapsed_time(e) for s, e in detect_events) / 1000.0
            )

        confirmed_tracks, tentative_discarded = tracker.finalize()

        # Persist snapshots only for confirmed tracks (never for discarded tentative tracks).
        if want_images and snapshot_dir is not None and confirmed_tracks:
            t_s0 = time.perf_counter()
            clip_stem = clip_path.stem
            for track in confirmed_tracks:
                rgb = best_frame_rgb.get(track.track_id)
                if rgb is None:
                    continue
                if self.config.save_snapshots:
                    snap_path = save_track_snapshot(rgb, track, snapshot_dir, clip_stem)
                    track.best_frame.snapshot_path = str(snap_path)
                if self.config.save_crops:
                    crop_path = (
                        snapshot_dir
                        / "crops"
                        / f"{clip_stem}_track{track.track_id:03d}_{track.best_frame.timestamp_sec:06.1f}s_crop.jpg"
                    )
                    save_crop_snapshot(rgb, track.best_frame.bbox, crop_path)
            timings.snapshot_sec += time.perf_counter() - t_s0

        timings.total_wall_sec = time.perf_counter() - t_wall_start

        return ClipResult(
            clip_name=clip_path.name,
            clip_path=str(clip_path),
            width=meta.width,
            height=meta.height,
            duration_sec=dec.last_timestamp_sec,
            tracks=confirmed_tracks,
            tentative_discarded=tentative_discarded,
            timings=timings,
            config=self.config.to_dict(),
        )
