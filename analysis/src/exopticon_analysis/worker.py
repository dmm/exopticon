"""Analysis worker process communicating with EXOPTICON over stdin/stdout.

This module intentionally uses only the Python standard library so `--skeleton`
mode starts quickly and runs without GPU or PyTorch dependencies (including in
CI integration tests).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from typing import BinaryIO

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
    open_protocol_streams,
    read_inbound_frame,
    write_worker_event_frame,
)


@dataclass(slots=True)
class SkeletonWorkerConfig:
    """Configuration for the integration-testing skeleton worker."""

    synthetic_track_packets: int = 0
    metrics_interval_packets: int = 100
    label: str = "person"


@dataclass(slots=True)
class _SyntheticCameraState:
    packets_seen: int = 0
    active_track: WireTrackPayload | None = None


class SkeletonWorker:
    """Zero-GPU worker implementing the full EXOPTICON stdin/stdout protocol.

    When `synthetic_track_packets > 0`, emits a deterministic synthetic track
    lifecycle (`track_confirmed` at packet N, `track_updated` on subsequent
    packets, and `track_closed` on `camera_removed` or `shutdown`) so
    EXOPTICON integration can be verified end-to-end without a GPU.
    """

    def __init__(self, config: SkeletonWorkerConfig | None = None) -> None:
        self.config = config or SkeletonWorkerConfig()
        self._next_track_id = 1
        self._cameras: dict[str, _SyntheticCameraState] = {}
        self._total_packets = 0

    def _active_track_count(self) -> int:
        return sum(1 for st in self._cameras.values() if st.active_track is not None)

    def _emit_metrics(self, out_stream: BinaryIO) -> None:
        write_worker_event_frame(
            out_stream,
            MetricsEvent(
                decoded_frames=self._total_packets,
                analyzed_frames=self._total_packets,
                dropped_frames=0,
                active_tracks=self._active_track_count(),
                inference_latency_p50_ms=0.0,
                inference_latency_p95_ms=0.0,
            ),
        )

    def _close_camera_track(self, camera_name: str, out_stream: BinaryIO) -> None:
        state = self._cameras.get(camera_name)
        if state is None or state.active_track is None:
            return
        track = state.active_track
        state.active_track = None
        write_worker_event_frame(
            out_stream,
            TrackEvent(kind="track_closed", track=track),
        )

    def _handle_packet(self, msg: PacketMessage, out_stream: BinaryIO) -> None:
        self._total_packets += 1
        state = self._cameras.setdefault(msg.camera_name, _SyntheticCameraState())
        state.packets_seen += 1

        threshold = self.config.synthetic_track_packets
        if threshold > 0:
            bbox = WireBBox(x1=100.0, y1=120.0, x2=260.0, y2=440.0)
            obs = WireTrackObservation(
                time_us=msg.utc_us,
                confidence=0.9,
                bbox=bbox,
            )
            if state.active_track is None and state.packets_seen >= threshold:
                track_id = self._next_track_id
                self._next_track_id += 1
                track = WireTrackPayload(
                    camera_name=msg.camera_name,
                    worker_track_id=track_id,
                    label=self.config.label,
                    start_time_us=msg.utc_us,
                    confirmed_time_us=msg.utc_us,
                    end_time_us=msg.utc_us,
                    detection_count=state.packets_seen,
                    max_confidence=0.9,
                    mean_confidence=0.9,
                    best_frame_time_us=msg.utc_us,
                    best_bbox=bbox,
                    observations=[obs],
                )
                state.active_track = track
                write_worker_event_frame(
                    out_stream,
                    TrackEvent(kind="track_confirmed", track=track),
                )
            elif state.active_track is not None:
                track = state.active_track
                track.end_time_us = msg.utc_us
                track.detection_count = state.packets_seen
                track.observations.append(obs)
                write_worker_event_frame(
                    out_stream,
                    TrackEvent(kind="track_updated", track=track),
                )

        interval = self.config.metrics_interval_packets
        if interval > 0 and self._total_packets % interval == 0:
            self._emit_metrics(out_stream)

    def run(self, in_stream: BinaryIO, out_stream: BinaryIO) -> int:
        write_worker_event_frame(out_stream, ReadyEvent(model="skeleton"))

        try:
            while True:
                msg = read_inbound_frame(in_stream)
                if msg is None or isinstance(msg, ShutdownMessage):
                    break
                if isinstance(msg, PacketMessage):
                    self._handle_packet(msg, out_stream)
                elif isinstance(msg, CameraRemovedMessage):
                    self._close_camera_track(msg.camera_name, out_stream)
                    self._cameras.pop(msg.camera_name, None)
                    write_worker_event_frame(
                        out_stream,
                        LogEvent(
                            level="info",
                            message=f"removed camera state for {msg.camera_name}",
                        ),
                    )
        except ProtocolError as exc:
            write_worker_event_frame(
                out_stream,
                LogEvent(level="error", message=f"protocol error: {exc}"),
            )
            return 1

        # Flush any active tracks cleanly on shutdown / EOF.
        for camera_name in list(self._cameras.keys()):
            self._close_camera_track(camera_name, out_stream)
        self._emit_metrics(out_stream)
        return 0


def build_worker_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exopticon-analysis worker",
        description="Run the EXOPTICON stdin/stdout analysis worker process.",
    )
    parser.add_argument(
        "--skeleton",
        action="store_true",
        help="Run zero-GPU skeleton mode for EXOPTICON integration testing.",
    )
    parser.add_argument(
        "--synthetic-track-packets",
        type=int,
        default=0,
        help="In skeleton mode, emit a synthetic track after N packets per camera (0 disables).",
    )
    parser.add_argument(
        "--metrics-interval-packets",
        type=int,
        default=100,
        help="Emit a metrics event every N packets (default: 100).",
    )
    parser.add_argument(
        "--label",
        default="person",
        help="Object label used for synthetic tracks in skeleton mode (default: person).",
    )
    return parser


def run_worker_cli(argv: list[str] | None = None) -> int:
    args = build_worker_parser().parse_args(argv)
    if not args.skeleton:
        print(
            "Only --skeleton mode is implemented so far (GPU worker wiring is next).",
            file=sys.stderr,
        )
        return 2

    # Claim FD 0/1 for binary protocol I/O and redirect stdout -> stderr first.
    proto_in, proto_out = open_protocol_streams()
    try:
        worker = SkeletonWorker(
            SkeletonWorkerConfig(
                synthetic_track_packets=args.synthetic_track_packets,
                metrics_interval_packets=args.metrics_interval_packets,
                label=args.label,
            )
        )
        return worker.run(proto_in, proto_out)
    finally:
        proto_in.close()
        proto_out.close()


if __name__ == "__main__":
    raise SystemExit(run_worker_cli())
