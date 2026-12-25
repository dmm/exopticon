"""GPU-resident NVDEC video decoder with PTS-based frame subsampling."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import torch


@dataclass(slots=True)
class VideoMetadata:
    width: int
    height: int
    average_fps: float


@dataclass(slots=True)
class DecodedBatch:
    """Batch of sampled GPU-resident RGB frames of shape (B, 3, H, W), uint8."""

    frames_bchw: torch.Tensor
    timestamps_sec: list[float]
    frame_indices: list[int]
    raw_decoded_count: int


class VideoBatchDecoder(Protocol):
    """Protocol for streaming decoded frame batches into the pipeline."""

    @property
    def metadata(self) -> VideoMetadata: ...

    @property
    def last_timestamp_sec(self) -> float: ...

    def iter_batches(self) -> Iterator[DecodedBatch]: ...


class NvdecVideoDecoder:
    """Hardware-accelerated NVDEC decoder yielding GPU tensors via PyNvVideoCodec.

    Decodes packets sequentially on NVDEC into RGBP GPU memory, subsamples by
    frame PTS to `target_fps`, and clones only sampled frames into PyTorch's
    GPU allocator so NVDEC surfaces are immediately released back to the pool.
    """

    def __init__(
        self,
        video_path: Path,
        *,
        target_fps: float = 5.0,
        batch_size: int = 8,
        gpu_id: int = 0,
    ) -> None:
        import PyNvVideoCodec as nvc

        self.video_path = Path(video_path)
        self.target_fps = target_fps
        self.batch_size = max(1, batch_size)
        self.gpu_id = gpu_id

        self._demux = nvc.CreateDemuxer(str(self.video_path))
        tb_num = self._demux.GetTimebaseNum()
        tb_den = self._demux.GetTimebaseDen()
        self._timebase = (tb_num / tb_den) if tb_den else (1.0 / 90000.0)
        self._metadata = VideoMetadata(
            width=int(self._demux.Width()),
            height=int(self._demux.Height()),
            average_fps=float(self._demux.FrameRate()),
        )
        self._decoder = nvc.CreateDecoder(
            gpuid=gpu_id,
            codec=self._demux.GetNvCodecId(),
            cudacontext=0,
            cudastream=0,
            usedevicememory=True,
            outputColorType=nvc.OutputColorType.RGBP,
        )
        self._last_timestamp_sec = 0.0

    @property
    def metadata(self) -> VideoMetadata:
        return self._metadata

    @property
    def last_timestamp_sec(self) -> float:
        return self._last_timestamp_sec

    def iter_batches(self) -> Iterator[DecodedBatch]:
        min_step = (1.0 / self.target_fps) if self.target_fps > 0 else 0.0
        next_sample_sec: float | None = None
        first_pts_sec: float | None = None

        tensors: list[torch.Tensor] = []
        timestamps: list[float] = []
        frame_indices: list[int] = []
        raw_in_batch = 0
        raw_index = 0

        for packet in self._demux:
            decoded_frames = self._decoder.Decode(packet)
            for frame in decoded_frames:
                pts_sec = float(frame.getPTS()) * self._timebase
                if first_pts_sec is None:
                    first_pts_sec = pts_sec
                rel_sec = max(0.0, pts_sec - first_pts_sec)
                self._last_timestamp_sec = max(self._last_timestamp_sec, rel_sec)

                current_index = raw_index
                raw_index += 1
                raw_in_batch += 1

                should_sample = (
                    min_step <= 0.0
                    or next_sample_sec is None
                    or rel_sec >= next_sample_sec - 1e-4
                )
                if not should_sample:
                    continue

                if min_step > 0.0:
                    if next_sample_sec is None:
                        next_sample_sec = rel_sec + min_step
                    else:
                        while next_sample_sec <= rel_sec + 1e-4:
                            next_sample_sec += min_step

                # Clone out of the recycled NVDEC surface onto PyTorch's GPU allocator.
                tensor = torch.from_dlpack(frame).clone()
                tensors.append(tensor)
                timestamps.append(rel_sec)
                frame_indices.append(current_index)

                if len(tensors) >= self.batch_size:
                    yield DecodedBatch(
                        frames_bchw=torch.stack(tensors, dim=0),
                        timestamps_sec=timestamps,
                        frame_indices=frame_indices,
                        raw_decoded_count=raw_in_batch,
                    )
                    tensors = []
                    timestamps = []
                    frame_indices = []
                    raw_in_batch = 0

        if tensors:
            yield DecodedBatch(
                frames_bchw=torch.stack(tensors, dim=0),
                timestamps_sec=timestamps,
                frame_indices=frame_indices,
                raw_decoded_count=raw_in_batch,
            )
