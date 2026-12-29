"""CLI entry point for the EXOPTICON analysis worker and offline replay harness."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any

from .evaluator import (
    ClipEvaluation,
    ClipResult,
    evaluate_clip,
    load_ground_truth,
    summarize_evaluations,
)
from .worker import add_worker_args, run_worker_from_args


def _discover_clips(inputs: list[Path]) -> list[Path]:
    clips: list[Path] = []
    for path in inputs:
        if path.is_dir():
            clips.extend(
                sorted(
                    p
                    for p in path.iterdir()
                    if p.is_file() and p.suffix.lower() in (".mp4", ".mkv")
                )
            )
        elif path.is_file():
            clips.append(path)
        else:
            raise FileNotFoundError(f"Input path does not exist: {path}")
    return clips


def _print_replay_summary(
    results: list[ClipResult], evaluations: list[ClipEvaluation] | None
) -> None:
    eval_by_name = {e.clip_name: e for e in evaluations} if evaluations else {}

    header = f"{'CLIP':<38} {'DUR':>6} {'WALL':>6} {'RTx':>6} {'TRK':>4} {'EVAL':>14}"
    print(header)
    print("-" * len(header))

    total_dur = 0.0
    total_wall = 0.0
    for r in results:
        total_dur += r.duration_sec
        total_wall += r.wall_sec
        rt = (r.duration_sec / r.wall_sec) if r.wall_sec > 0 else 0.0

        ev = eval_by_name.get(r.clip_name)
        if ev is None:
            eval_str = "-"
        elif not ev.annotated:
            eval_str = "unannotated"
        else:
            status = "PASS" if ev.passed else "FAIL"
            eval_str = f"{status} FP={ev.false_positive_count} FN={ev.false_negative_count}"

        print(
            f"{r.clip_name:<38} {r.duration_sec:>5.1f}s {r.wall_sec:>5.2f}s "
            f"{rt:>5.1f}x {len(r.tracks):>4} {eval_str:>14}"
        )
        for trk in r.tracks:
            start_s = (trk.start_time_us - r.base_utc_us) / 1_000_000.0
            conf_s = (trk.confirmed_time_us - r.base_utc_us) / 1_000_000.0
            end_s = (trk.end_time_us - r.base_utc_us) / 1_000_000.0
            print(
                f"    track #{trk.worker_track_id}: {trk.label} "
                f"{start_s:5.1f}s -> {end_s:5.1f}s "
                f"(confirmed@{conf_s:.1f}s, hits={trk.detection_count}, "
                f"max_conf={trk.max_confidence:.2f})"
            )

    print("-" * len(header))
    overall_rt = (total_dur / total_wall) if total_wall > 0 else 0.0
    print(
        f"TOTAL: {len(results)} clip(s), {total_dur:.1f}s video in {total_wall:.2f}s "
        f"({overall_rt:.1f}x realtime)"
    )

    if evaluations:
        summary = summarize_evaluations(evaluations)
        print(
            f"EVAL:  annotated={summary['annotated_clips']}/{len(evaluations)} "
            f"FP={summary['total_false_positives']} "
            f"FN={summary['total_false_negatives']} "
            f"matched={summary['matched_intervals']}/{summary['required_intervals']}"
        )


def _print_multistream_summary(res: Any) -> None:
    mode = "realtime-paced" if res.realtime else "max-throughput (unpaced)"
    mb_per_s = (res.bytes_sent / (1024.0 * 1024.0)) / max(res.elapsed_sec, 1e-6)
    print(
        f"LIVE-IPC REPLAY ({res.num_streams} streams, {mode}, "
        f"{res.elapsed_sec:.2f}s, model={res.model})"
    )
    print("-" * 72)
    print(f"  Pipe ingest:   {res.packets_sent} packets ({mb_per_s:.2f} MiB/s)")
    print(f"  Decode:        {res.decoded_frames} frames ({res.raw_decode_fps:.1f} raw FPS)")
    print(
        f"  Load shedding: {res.analyzed_frames} analyzed, {res.dropped_frames} dropped "
        f"({res.drop_rate * 100.0:.2f}%)"
    )
    print(
        f"  Inference:     {res.analyzed_fps_total:.1f} inf FPS total "
        f"({res.analyzed_fps_per_stream:.2f} FPS/stream)"
    )
    print(f"  Latency:       p50={res.latency_p50_ms:.1f}ms  p95={res.latency_p95_ms:.1f}ms")
    print(f"  Tracks:        confirmed={res.confirmed_tracks}, closed={res.closed_tracks}")
    print("-" * 72)


def _worker_cmd_from_args(
    args: argparse.Namespace, *, force_no_drop: bool = False
) -> list[str]:
    if args.worker_cmd:
        return shlex.split(args.worker_cmd)
    cmd = [
        sys.executable,
        "-m",
        "exopticon_analysis.worker",
        "--model",
        args.model,
        "--label",
        args.label,
        "--imgsz",
        str(args.imgsz),
        "--target-fps",
        str(args.target_fps),
        "--max-batch-size",
        str(args.max_batch_size),
        "--batch-wait-ms",
        str(args.batch_wait_ms),
        "--conf",
        str(args.conf),
        "--min-box-area-frac",
        str(args.min_box_area_frac),
        "--confirm-hits",
        str(args.confirm_hits),
        "--confirm-peak-conf",
        str(args.confirm_peak_conf),
        "--metrics-interval-sec",
        str(args.metrics_interval_sec),
        "--gpu-id",
        str(args.gpu_id),
    ]
    if args.fp32:
        cmd.append("--fp32")
    if args.no_drop or force_no_drop:
        cmd.append("--no-drop")
    return cmd


def _cmd_replay(args: argparse.Namespace) -> int:
    from .replay import replay_clips, replay_multistream

    clips = _discover_clips([Path(p) for p in args.inputs])
    if not clips:
        print("No .mp4/.mkv clips found.", file=sys.stderr)
        return 1

    multistream = args.streams > 1 or args.realtime or args.max_throughput
    worker_cmd = _worker_cmd_from_args(
        args, force_no_drop=(not multistream and not args.allow_drops)
    )

    if multistream:
        res = replay_multistream(
            clips,
            worker_cmd,
            num_streams=args.streams,
            duration_sec=args.duration,
            realtime=not args.max_throughput,
        )
        _print_multistream_summary(res)
        if args.output_json:
            out_path = Path(args.output_json)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
            print(f"Saved replay benchmark JSON to {out_path}")
        return 0

    ready, results, final_metrics = replay_clips(clips, worker_cmd, speed=args.speed)

    evaluations: list[ClipEvaluation] | None = None
    eval_summary: dict[str, Any] | None = None
    if args.ground_truth is not None:
        gt_path = Path(args.ground_truth)
        if gt_path.is_file():
            manifest = load_ground_truth(gt_path)
            evaluations = [evaluate_clip(r, manifest) for r in results]
            eval_summary = summarize_evaluations(evaluations)
        else:
            print(f"Warning: ground truth file not found: {gt_path}", file=sys.stderr)

    speed_str = "unpaced" if args.speed <= 0.0 else f"{args.speed:.1f}x"
    print(f"WORKER REPLAY (model={ready.model}, speed={speed_str})")
    _print_replay_summary(results, evaluations)
    if final_metrics is not None:
        print(
            f"WORKER METRICS: decoded={final_metrics.decoded_frames} "
            f"analyzed={final_metrics.analyzed_frames} "
            f"dropped={final_metrics.dropped_frames} "
            f"p50={final_metrics.inference_latency_p50_ms:.1f}ms "
            f"p95={final_metrics.inference_latency_p95_ms:.1f}ms"
        )
        if final_metrics.dropped_frames > 0:
            print(
                f"WARNING: {final_metrics.dropped_frames} sampled frame(s) were dropped "
                "during accuracy replay; results may be non-deterministic.",
                file=sys.stderr,
            )

    if args.output_json:
        payload: dict[str, Any] = {"clips": [r.to_dict() for r in results]}
        if eval_summary is not None:
            payload["evaluation"] = eval_summary
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Saved replay JSON to {out_path}")

    if eval_summary is not None and eval_summary["all_passed"] is False and args.strict:
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exopticon-analysis",
        description="EXOPTICON GPU video analysis worker and offline replay harness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    worker_p = sub.add_parser(
        "worker",
        help="Run the supervised EXOPTICON stdin/stdout analysis worker.",
    )
    add_worker_args(worker_p)
    worker_p.set_defaults(func=run_worker_from_args)

    replay_p = sub.add_parser(
        "replay",
        help="Replay corpus videos through a live stdin/stdout worker for evaluation or benchmarking.",
    )
    replay_p.add_argument(
        "inputs",
        nargs="+",
        help="Path(s) to .mp4/.mkv files or a directory of clips.",
    )
    replay_p.add_argument(
        "--worker-cmd",
        default=None,
        help="Custom worker command line (default spawns `python -m exopticon_analysis.worker`).",
    )
    add_worker_args(replay_p)
    replay_p.add_argument("--ground-truth", default=None, help="Optional ground_truth.yaml for FP/FN scoring.")
    replay_p.add_argument("--speed", type=float, default=0.0, help="Replay speed multiplier in accuracy mode (0=unpaced, default: 0.0).")
    replay_p.add_argument("--allow-drops", action="store_true", help="Disable --no-drop backpressure in single-stream accuracy replay.")
    replay_p.add_argument("--streams", type=int, default=1, help="Concurrent streams (>1 enters multi-stream IPC benchmark mode).")
    replay_p.add_argument("--duration", type=float, default=15.0, help="Duration in seconds for multi-stream mode (default: 15.0).")
    replay_p.add_argument("--realtime", action="store_true", help="Force realtime-paced multi-stream mode.")
    replay_p.add_argument("--max-throughput", action="store_true", help="Run unpaced multi-stream saturation test.")
    replay_p.add_argument("--output-json", default=None, help="Optional path to save replay results JSON.")
    replay_p.add_argument("--strict", action="store_true", help="Exit non-zero if any annotated clip has FP or FN.")
    replay_p.set_defaults(func=_cmd_replay)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
