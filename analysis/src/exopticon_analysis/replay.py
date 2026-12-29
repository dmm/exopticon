"""Offline replay harness driving the live analysis worker over stdin/stdout.

Supports two modes against any worker command implementing EXOPTICON's protocol:
  1. Accuracy replay (`replay_clips`): feeds clips sequentially with per-clip
     `CameraRemoved` barriers and returns `ClipResult`s for FP/FN evaluation.
  2. Multi-stream IPC benchmark (`replay_multistream`): interleaves N streams
     over stdin via a PTS min-heap and reports throughput, drops, and latency.
"""

from __future__ import annotations

import ctypes
import heapq
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from .evaluator import ClipResult
from .protocol import (
    CameraRemovedMessage,
    LogEvent,
    MetricsEvent,
    PacketMessage,
    ReadyEvent,
    ShutdownMessage,
    TrackEvent,
    TrackPayload,
    WorkerEvent,
    encode_inbound_frame,
    read_worker_event_frame,
)

BASE_UTC_US = 1_766_500_000_000_000


@dataclass(slots=True)
class DemuxedPacket:
    codec: str
    pts_90k: int
    rel_us: int
    duration_us: int
    payload: bytes


@dataclass(slots=True)
class ClipDemuxInfo:
    duration_sec: float = 0.0


PacketStreamFn = Callable[[Path], tuple[ClipDemuxInfo, Iterator[DemuxedPacket]]]


def demux_clip_nvcodec(clip_path: Path) -> tuple[ClipDemuxInfo, Iterator[DemuxedPacket]]:
    """Demux an MP4/MKV clip into Annex-B H.264/H.265 packets using PyNvVideoCodec."""
    import PyNvVideoCodec as nvc

    demux = nvc.CreateDemuxer(str(clip_path))
    tb_num = demux.GetTimebaseNum()
    tb_den = demux.GetTimebaseDen()
    tb = (tb_num / tb_den) if tb_den else (1.0 / 90000.0)
    codec_id = demux.GetNvCodecId()
    codec = "hevc" if codec_id == nvc.cudaVideoCodec.HEVC else "h264"
    fps = float(demux.FrameRate()) or 15.0
    default_dur_us = int(round(1_000_000.0 / fps))

    info = ClipDemuxInfo()

    def _iter() -> Iterator[DemuxedPacket]:
        first_pts_us: int | None = None
        for pkt in demux:
            pts_us = int(round(float(pkt.pts) * tb * 1_000_000.0))
            if first_pts_us is None:
                first_pts_us = pts_us
            rel_us = max(0, pts_us - first_pts_us)
            info.duration_sec = max(info.duration_sec, rel_us / 1_000_000.0)
            raw = ctypes.string_at(pkt.bsl_data, pkt.bsl)
            pts_90k = int(round(rel_us * 90_000 / 1_000_000))
            yield DemuxedPacket(
                codec=codec,
                pts_90k=pts_90k,
                rel_us=rel_us,
                duration_us=default_dur_us,
                payload=raw,
            )

    return info, _iter()


class _WorkerSession:
    """Manages a live analysis worker subprocess and collects its stdout events."""

    def __init__(self, command: list[str]) -> None:
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert self.proc.stdin and self.proc.stdout and self.proc.stderr
        self._stdin = self.proc.stdin
        self._stdout = self.proc.stdout
        self._stderr = self.proc.stderr

        self._cv = threading.Condition()
        self.ready_event: ReadyEvent | None = None
        self.closed_tracks: dict[str, list[TrackPayload]] = {}
        self.confirmed_count: int = 0
        self.removed_cameras: set[str] = set()
        self.latest_metrics: MetricsEvent | None = None
        self.stderr_lines: list[str] = []
        self.reader_error: BaseException | None = None
        self._eof = False

        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name="replay-stdout", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, name="replay-stderr", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        try:
            while True:
                ev = read_worker_event_frame(self._stdout)
                if ev is None:
                    break
                self._record_event(ev)
        except BaseException as exc:
            with self._cv:
                self.reader_error = exc
                self._cv.notify_all()
        finally:
            with self._cv:
                self._eof = True
                self._cv.notify_all()

    def _read_stderr(self) -> None:
        for raw in self._stderr:
            self.stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())

    def _record_event(self, ev: WorkerEvent) -> None:
        with self._cv:
            if isinstance(ev, ReadyEvent):
                self.ready_event = ev
            elif isinstance(ev, TrackEvent):
                if ev.kind == "track_confirmed":
                    self.confirmed_count += 1
                elif ev.kind == "track_closed":
                    self.closed_tracks.setdefault(ev.track.camera_name, []).append(
                        ev.track
                    )
            elif isinstance(ev, MetricsEvent):
                self.latest_metrics = ev
            elif isinstance(ev, LogEvent) and ev.message.startswith(
                "removed camera state for "
            ):
                cam = ev.message.removeprefix("removed camera state for ")
                self.removed_cameras.add(cam)
            self._cv.notify_all()

    def wait_ready(self, timeout_sec: float = 60.0) -> ReadyEvent:
        deadline = time.perf_counter() + timeout_sec
        with self._cv:
            while self.ready_event is None and not self._eof:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise TimeoutError(
                        f"worker did not emit ReadyEvent within {timeout_sec}s"
                    )
                self._cv.wait(timeout=remaining)
            if self.ready_event is None:
                stderr_tail = "\n".join(self.stderr_lines[-10:])
                raise RuntimeError(
                    f"worker exited before ReadyEvent (error={self.reader_error}):\n{stderr_tail}"
                )
            return self.ready_event

    def send(self, msg: PacketMessage | CameraRemovedMessage | ShutdownMessage) -> None:
        self._stdin.write(encode_inbound_frame(msg))

    def flush(self) -> None:
        self._stdin.flush()

    def wait_camera_removed(self, camera_name: str, timeout_sec: float = 30.0) -> None:
        deadline = time.perf_counter() + timeout_sec
        with self._cv:
            while camera_name not in self.removed_cameras and not self._eof:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise TimeoutError(
                        f"worker did not acknowledge CameraRemoved for {camera_name}"
                    )
                self._cv.wait(timeout=remaining)

    def shutdown(self, timeout_sec: float = 15.0) -> int:
        try:
            self.send(ShutdownMessage())
            self.flush()
            self._stdin.close()
        except BrokenPipeError:
            pass
        self._stdout_thread.join(timeout=timeout_sec)
        self._stderr_thread.join(timeout=2.0)
        rc = self.proc.wait(timeout=timeout_sec)
        if self.reader_error is not None:
            raise self.reader_error
        return rc


def replay_clips(
    clip_paths: list[Path],
    worker_command: list[str],
    *,
    speed: float = 0.0,
    demux_fn: PacketStreamFn | None = None,
) -> tuple[ReadyEvent, list[ClipResult], MetricsEvent | None]:
    """Replay clips sequentially through a live worker and return ClipResults."""
    demuxer = demux_fn or demux_clip_nvcodec
    session = _WorkerSession(worker_command)
    ready = session.wait_ready()
    results: list[ClipResult] = []

    try:
        for clip_path in clip_paths:
            cam_name = clip_path.name
            info, packets = demuxer(clip_path)

            t_wall0 = time.perf_counter()
            prev = session.latest_metrics
            prev_decoded = prev.decoded_frames if prev else 0
            prev_analyzed = prev.analyzed_frames if prev else 0
            prev_dropped = prev.dropped_frames if prev else 0
            raw_packets = 0

            for pkt in packets:
                if speed > 0.0:
                    target_wall = t_wall0 + (pkt.rel_us / 1_000_000.0) / speed
                    delay = target_wall - time.perf_counter()
                    if delay > 0.001:
                        time.sleep(delay)

                session.send(
                    PacketMessage(
                        camera_name=cam_name,
                        codec=pkt.codec,
                        pts_90k=pkt.pts_90k,
                        duration_us=pkt.duration_us,
                        utc_us=BASE_UTC_US + pkt.rel_us,
                        payload=pkt.payload,
                    )
                )
                session.flush()
                raw_packets += 1

            session.send(CameraRemovedMessage(camera_name=cam_name))
            session.flush()
            session.wait_camera_removed(cam_name)
            wall_sec = time.perf_counter() - t_wall0

            tracks = session.closed_tracks.pop(cam_name, [])
            tracks.sort(key=lambda t: (t.start_time_us, t.worker_track_id))

            cur = session.latest_metrics
            decoded_delta = (cur.decoded_frames - prev_decoded) if cur else raw_packets
            analyzed_delta = (cur.analyzed_frames - prev_analyzed) if cur else 0
            dropped_delta = (cur.dropped_frames - prev_dropped) if cur else 0
            results.append(
                ClipResult(
                    clip_name=clip_path.name,
                    duration_sec=info.duration_sec,
                    wall_sec=wall_sec,
                    base_utc_us=BASE_UTC_US,
                    tracks=tracks,
                    decoded_frames=max(0, decoded_delta) or raw_packets,
                    analyzed_frames=max(0, analyzed_delta),
                    dropped_frames=max(0, dropped_delta),
                )
            )
    finally:
        rc = session.shutdown()

    if rc != 0:
        stderr_tail = "\n".join(session.stderr_lines[-10:])
        raise RuntimeError(f"worker exited with status {rc}:\n{stderr_tail}")

    return ready, results, session.latest_metrics


@dataclass(slots=True)
class MultiStreamReplayResult:
    model: str
    num_streams: int
    duration_sec: float
    realtime: bool
    elapsed_sec: float
    packets_sent: int
    bytes_sent: int
    decoded_frames: int
    analyzed_frames: int
    dropped_frames: int
    drop_rate: float
    raw_decode_fps: float
    analyzed_fps_total: float
    analyzed_fps_per_stream: float
    latency_p50_ms: float
    latency_p95_ms: float
    confirmed_tracks: int
    closed_tracks: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _preload_clip_packets(
    clip_paths: list[Path],
    max_duration_sec: float,
    demux_fn: PacketStreamFn,
) -> list[list[DemuxedPacket]]:
    cutoff_us = int(max_duration_sec * 1_000_000.0)
    loaded: list[list[DemuxedPacket]] = []
    for path in clip_paths:
        _, packets = demux_fn(path)
        clip_pkts: list[DemuxedPacket] = []
        for pkt in packets:
            clip_pkts.append(pkt)
            if pkt.rel_us >= cutoff_us:
                break
        if not clip_pkts:
            raise ValueError(f"No video packets demuxed from {path}")
        loaded.append(clip_pkts)
    return loaded


def replay_multistream(
    clip_paths: list[Path],
    worker_command: list[str],
    *,
    num_streams: int = 20,
    duration_sec: float = 15.0,
    realtime: bool = True,
    demux_fn: PacketStreamFn | None = None,
) -> MultiStreamReplayResult:
    """Interleave N streams over stdin into a single live worker subprocess."""
    demuxer = demux_fn or demux_clip_nvcodec
    clip_packets = _preload_clip_packets(clip_paths, duration_sec + 2.0, demuxer)

    session = _WorkerSession(worker_command)
    ready = session.wait_ready()

    heap: list[tuple[int, int, int, int]] = []
    camera_names = [
        f"stream{i:02d}:{clip_paths[i % len(clip_paths)].name}"
        for i in range(num_streams)
    ]
    for stream_id in range(num_streams):
        pkts = clip_packets[stream_id % len(clip_packets)]
        heapq.heappush(heap, (pkts[0].rel_us, stream_id, 0, 0))

    packets_sent = 0
    bytes_sent = 0
    t_start = time.perf_counter()
    deadline = t_start + duration_sec

    try:
        while heap and time.perf_counter() < deadline:
            stream_us, stream_id, pkt_idx, loop_offset_us = heapq.heappop(heap)
            if realtime:
                target_wall = t_start + (stream_us / 1_000_000.0)
                delay = target_wall - time.perf_counter()
                if delay > 0.001:
                    time.sleep(min(delay, max(0.0, deadline - time.perf_counter())))
                    if time.perf_counter() >= deadline:
                        break

            pkts = clip_packets[stream_id % len(clip_packets)]
            pkt = pkts[pkt_idx]
            session.send(
                PacketMessage(
                    camera_name=camera_names[stream_id],
                    codec=pkt.codec,
                    pts_90k=pkt.pts_90k,
                    duration_us=pkt.duration_us,
                    utc_us=BASE_UTC_US + stream_us,
                    payload=pkt.payload,
                )
            )
            packets_sent += 1
            bytes_sent += len(pkt.payload)
            if packets_sent % 16 == 0:
                session.flush()

            next_idx = pkt_idx + 1
            if next_idx < len(pkts):
                next_us = loop_offset_us + pkts[next_idx].rel_us
                heapq.heappush(heap, (next_us, stream_id, next_idx, loop_offset_us))
            else:
                new_offset = stream_us + pkt.duration_us
                heapq.heappush(
                    heap, (new_offset + pkts[0].rel_us, stream_id, 0, new_offset)
                )

        session.flush()
        elapsed_sec = time.perf_counter() - t_start
    finally:
        rc = session.shutdown()

    if rc != 0:
        stderr_tail = "\n".join(session.stderr_lines[-10:])
        raise RuntimeError(f"worker exited with status {rc}:\n{stderr_tail}")

    metrics = session.latest_metrics or MetricsEvent(0, 0, 0, 0, 0.0, 0.0)
    sampled_total = metrics.analyzed_frames + metrics.dropped_frames
    drop_rate = (metrics.dropped_frames / sampled_total) if sampled_total > 0 else 0.0
    closed_total = sum(len(v) for v in session.closed_tracks.values())

    return MultiStreamReplayResult(
        model=ready.model,
        num_streams=num_streams,
        duration_sec=duration_sec,
        realtime=realtime,
        elapsed_sec=round(elapsed_sec, 3),
        packets_sent=packets_sent,
        bytes_sent=bytes_sent,
        decoded_frames=metrics.decoded_frames,
        analyzed_frames=metrics.analyzed_frames,
        dropped_frames=metrics.dropped_frames,
        drop_rate=round(drop_rate, 4),
        raw_decode_fps=(
            round(metrics.decoded_frames / elapsed_sec, 2) if elapsed_sec > 0 else 0.0
        ),
        analyzed_fps_total=(
            round(metrics.analyzed_frames / elapsed_sec, 2) if elapsed_sec > 0 else 0.0
        ),
        analyzed_fps_per_stream=(
            round(metrics.analyzed_frames / (elapsed_sec * num_streams), 2)
            if elapsed_sec > 0 and num_streams > 0
            else 0.0
        ),
        latency_p50_ms=metrics.inference_latency_p50_ms,
        latency_p95_ms=metrics.inference_latency_p95_ms,
        confirmed_tracks=session.confirmed_count,
        closed_tracks=closed_total,
    )
