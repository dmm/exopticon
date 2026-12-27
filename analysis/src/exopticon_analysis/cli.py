"""CLI harness for running and evaluating the video analysis pipeline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .evaluator import (
    ClipEvaluation,
    evaluate_clip,
    load_ground_truth,
    summarize_evaluations,
)
from .models import BBox, BestFrame, ClipResult, StageTimings, Track, TrackObservation


def _discover_clips(inputs: list[Path]) -> list[Path]:
    clips: list[Path] = []
    for path in inputs:
        if path.is_dir():
            clips.extend(sorted(path.glob("*.mp4")))
        elif path.is_file():
            clips.append(path)
        else:
            raise FileNotFoundError(f"Input path does not exist: {path}")
    return clips


def _print_run_summary(
    results: list[ClipResult], evaluations: list[ClipEvaluation] | None
) -> None:
    eval_by_name = {e.clip_name: e for e in evaluations} if evaluations else {}

    header = (
        f"{'CLIP':<38} {'DUR':>6} {'WALL':>6} {'RTx':>6} "
        f"{'MOT%':>6} {'TRK':>4} {'TENT':>5} {'EVAL':>14}"
    )
    print(header)
    print("-" * len(header))

    total_dur = 0.0
    total_wall = 0.0
    for r in results:
        t = r.timings
        total_dur += r.duration_sec
        total_wall += t.total_wall_sec
        rt = t.realtime_factor(r.duration_sec)
        mot_pct = t.motion_pass_rate * 100.0

        ev = eval_by_name.get(r.clip_name)
        if ev is None:
            eval_str = "-"
        elif not ev.annotated:
            eval_str = "unannotated"
        else:
            status = "PASS" if ev.passed else "FAIL"
            eval_str = f"{status} FP={ev.false_positive_count} FN={ev.false_negative_count}"

        print(
            f"{r.clip_name:<38} {r.duration_sec:>5.1f}s {t.total_wall_sec:>5.2f}s "
            f"{rt:>5.1f}x {mot_pct:>5.1f}% {len(r.tracks):>4} "
            f"{r.tentative_discarded:>5} {eval_str:>14}"
        )
        for trk in r.tracks:
            print(
                f"    track #{trk.track_id}: {trk.label} "
                f"{trk.start_sec:5.1f}s -> {trk.end_sec:5.1f}s "
                f"(confirmed@{trk.confirmed_sec:.1f}s, hits={trk.detection_count}, "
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


def _clip_result_from_dict(data: dict[str, Any]) -> ClipResult:
    tracks: list[Track] = []
    for td in data.get("tracks", []):
        bf = td["best_frame"]
        bf_box = bf["bbox"]
        obs = [
            TrackObservation(
                timestamp_sec=float(o["timestamp_sec"]),
                frame_index=int(o["frame_index"]),
                confidence=float(o["confidence"]),
                bbox=BBox(**o["bbox"]),
            )
            for o in td.get("observations", [])
        ]
        tracks.append(
            Track(
                track_id=int(td["track_id"]),
                label=str(td["label"]),
                confirmed=bool(td["confirmed"]),
                start_sec=float(td["start_sec"]),
                confirmed_sec=(
                    float(td["confirmed_sec"])
                    if td.get("confirmed_sec") is not None
                    else None
                ),
                end_sec=float(td["end_sec"]),
                detection_count=int(td["detection_count"]),
                max_confidence=float(td["max_confidence"]),
                mean_confidence=float(td["mean_confidence"]),
                best_frame=BestFrame(
                    timestamp_sec=float(bf["timestamp_sec"]),
                    frame_index=int(bf["frame_index"]),
                    confidence=float(bf["confidence"]),
                    bbox=BBox(**bf_box),
                    snapshot_path=bf.get("snapshot_path"),
                ),
                observations=obs,
            )
        )
    t_raw = data.get("timings", {})
    timings = StageTimings(
        total_wall_sec=float(t_raw.get("total_wall_sec", 0.0)),
        decode_sec=float(t_raw.get("decode_sec", 0.0)),
        motion_sec=float(t_raw.get("motion_sec", 0.0)),
        detect_sec=float(t_raw.get("detect_sec", 0.0)),
        track_sec=float(t_raw.get("track_sec", 0.0)),
        snapshot_sec=float(t_raw.get("snapshot_sec", 0.0)),
        decoded_frames=int(t_raw.get("decoded_frames", 0)),
        sampled_frames=int(t_raw.get("sampled_frames", 0)),
        motion_triggered_frames=int(t_raw.get("motion_triggered_frames", 0)),
        detected_frames=int(t_raw.get("detected_frames", 0)),
    )
    return ClipResult(
        clip_name=str(data["clip_name"]),
        clip_path=str(data.get("clip_path", "")),
        width=int(data.get("width", 0)),
        height=int(data.get("height", 0)),
        duration_sec=float(data.get("duration_sec", 0.0)),
        tracks=tracks,
        tentative_discarded=int(data.get("tentative_discarded", 0)),
        timings=timings,
        config=data.get("config", {}),
    )


def _cmd_run(args: argparse.Namespace) -> int:
    from .detector import DetectorConfig
    from .motion import MotionConfig
    from .pipeline import AnalysisPipeline, PipelineConfig
    from .tracker import TrackerConfig

    clips = _discover_clips([Path(p) for p in args.inputs])
    if not clips:
        print("No .mp4 clips found.", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    snapshot_dir = output_dir / "snapshots"

    config = PipelineConfig(
        target_fps=args.target_fps,
        batch_size=args.batch_size,
        gpu_id=args.gpu_id,
        save_snapshots=args.save_snapshots,
        save_crops=args.save_crops,
        motion=MotionConfig(
            enabled=not args.no_motion,
            downscale_width=args.motion_width,
            ema_alpha=args.motion_alpha,
            pixel_diff_threshold=args.motion_pixel_thresh,
            min_motion_fraction=args.motion_area_thresh,
        ),
        detector=DetectorConfig(
            model_name=args.model,
            imgsz=args.imgsz,
            confidence_threshold=args.conf,
            half=not args.fp32,
            device=f"cuda:{args.gpu_id}",
            labels=tuple(args.labels),
        ),
        tracker=TrackerConfig(
            confirm_min_hits=args.confirm_hits,
            confirm_min_peak_confidence=args.confirm_peak_conf,
            tentative_max_age_sec=args.tentative_max_age,
            confirmed_max_age_sec=args.confirmed_max_age,
        ),
    )

    pipeline = AnalysisPipeline(config)
    results: list[ClipResult] = []
    for clip in clips:
        res = pipeline.run_clip(clip, snapshot_dir=snapshot_dir)
        results.append(res)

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

    payload: dict[str, Any] = {
        "clips": [r.to_dict() for r in results],
    }
    if eval_summary is not None:
        payload["evaluation"] = eval_summary

    results_path = output_dir / "results.json"
    results_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    _print_run_summary(results, evaluations)
    print(f"\nSaved JSON results to {results_path}")
    if args.save_snapshots:
        print(f"Saved best-frame snapshots to {snapshot_dir}")

    if eval_summary is not None and eval_summary["all_passed"] is False and args.strict:
        return 2
    return 0


def _print_benchmark_summary(res: Any) -> None:
    cfg = res.config
    mode = "realtime-paced" if cfg["realtime"] else "max-throughput (unpaced)"
    print(f"MULTI-STREAM BENCHMARK ({cfg['num_streams']} streams, {mode}, {res.elapsed_sec:.2f}s)")
    print("-" * 78)
    print(
        f"  Decode:        {res.total_raw_decoded_frames} raw frames "
        f"({res.raw_decode_fps:.1f} raw FPS total)"
    )
    print(
        f"  Load shedding: {res.total_sampled_frames} sampled -> "
        f"{res.total_analyzed_frames} analyzed, "
        f"{res.total_dropped_frames} dropped ({res.drop_rate * 100.0:.2f}%)"
    )
    print(
        f"  Inference:     {res.analyzed_fps_total:.1f} inf FPS total "
        f"(mean {res.analyzed_fps_per_stream_mean:.2f} / min {res.analyzed_fps_per_stream_min:.2f} FPS/stream)"
    )
    print(
        f"  Batching:      {res.batch_count} batches, mean batch={res.mean_batch_size:.2f}, "
        f"{res.infer_ms_per_batch:.2f} ms/batch ({res.infer_ms_per_frame:.2f} ms/frame)"
    )
    print(
        f"  Latency:       p50={res.latency_p50_ms:.1f}ms  "
        f"p95={res.latency_p95_ms:.1f}ms  "
        f"p99={res.latency_p99_ms:.1f}ms  "
        f"max={res.latency_max_ms:.1f}ms"
    )
    print(
        f"  Tracks:        confirmed={res.total_confirmed_tracks}, "
        f"tentative_discarded={res.total_tentative_discarded}"
    )
    tel = res.telemetry
    if tel.samples > 0:
        print(
            f"  GPU telemetry: SM={tel.gpu_util_mean_pct:.1f}% (max {tel.gpu_util_max_pct:.0f}%)  "
            f"NVDEC={tel.nvdec_util_mean_pct:.1f}% (max {tel.nvdec_util_max_pct:.0f}%)  "
            f"VRAM={tel.vram_peak_mib:.0f} MiB (+{tel.vram_peak_mib - tel.vram_baseline_mib:.0f} MiB)  "
            f"Power={tel.power_mean_w:.1f}W (max {tel.power_max_w:.1f}W)"
        )
    errors = [s for s in res.streams if s.error is not None]
    if errors:
        print(f"  ERRORS:        {len(errors)} stream(s) errored:")
        for s in errors[:5]:
            print(f"    stream {s.stream_id} ({s.clip_name}): {s.error}")
    print("-" * 78)


def _cmd_bench(args: argparse.Namespace) -> int:
    from .benchmark import BenchmarkConfig, MultiStreamBenchmark
    from .detector import DetectorConfig
    from .tracker import TrackerConfig

    clips = _discover_clips([Path(p) for p in args.inputs])
    if not clips:
        print("No .mp4 clips found.", file=sys.stderr)
        return 1

    cfg = BenchmarkConfig(
        num_streams=args.streams,
        duration_sec=args.duration,
        target_fps=args.target_fps,
        realtime=not args.max_throughput,
        max_batch_size=args.max_batch_size,
        batch_wait_ms=0.0 if args.max_throughput else args.batch_wait_ms,
        gpu_id=args.gpu_id,
        detector=DetectorConfig(
            model_name=args.model,
            imgsz=args.imgsz,
            confidence_threshold=args.conf,
            half=not args.fp32,
            device=f"cuda:{args.gpu_id}",
            labels=tuple(args.labels),
        ),
        tracker=TrackerConfig(
            confirm_min_hits=args.confirm_hits,
            confirm_min_peak_confidence=args.confirm_peak_conf,
        ),
    )

    bench = MultiStreamBenchmark(cfg)
    result = bench.run(clips)
    _print_benchmark_summary(result)

    if args.output_json:
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
        print(f"Saved benchmark JSON to {out_path}")

    return 1 if any(s.error is not None for s in result.streams) else 0


def _cmd_export_trt(args: argparse.Namespace) -> int:
    import time
    from .trt import export_tensorrt_engine

    model_path = Path(args.model)
    if args.output:
        out_path = Path(args.output)
    else:
        precision = "fp32" if args.fp32 else "fp16"
        out_path = Path(
            f"{model_path.stem}_{args.imgsz}_b{args.max_batch_size}_{precision}.engine"
        )

    t0 = time.perf_counter()
    engine_path, meta = export_tensorrt_engine(
        args.model,
        out_path,
        imgsz=args.imgsz,
        max_batch=args.max_batch_size,
        opt_batch=args.opt_batch_size,
        half=not args.fp32,
        workspace_gb=args.workspace_gb,
        gpu_id=args.gpu_id,
    )
    elapsed = time.perf_counter() - t0
    size_mb = engine_path.stat().st_size / (1024.0 * 1024.0)
    print(
        f"Exported TensorRT engine to {engine_path} ({size_mb:.1f} MiB) in {elapsed:.1f}s"
    )
    print(
        f"  input=({meta.min_batch}..{meta.max_batch}, 3, {meta.input_h}, {meta.input_w}) "
        f"opt_batch={meta.opt_batch} half={meta.half}"
    )
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    from .worker import run_worker_cli

    worker_args: list[str] = []
    if args.skeleton:
        worker_args.append("--skeleton")
    if args.fp32:
        worker_args.append("--fp32")
    worker_args.extend(
        [
            "--synthetic-track-packets",
            str(args.synthetic_track_packets),
            "--metrics-interval-packets",
            str(args.metrics_interval_packets),
            "--label",
            args.label,
            "--model",
            args.model,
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
            "--confirm-hits",
            str(args.confirm_hits),
            "--confirm-peak-conf",
            str(args.confirm_peak_conf),
            "--metrics-interval-sec",
            str(args.metrics_interval_sec),
            "--gpu-id",
            str(args.gpu_id),
        ]
    )
    return run_worker_cli(worker_args)


def _cmd_eval(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.results_json).read_text(encoding="utf-8"))
    results = [_clip_result_from_dict(item) for item in raw.get("clips", [])]
    manifest = load_ground_truth(Path(args.ground_truth))
    evaluations = [evaluate_clip(r, manifest) for r in results]
    summary = summarize_evaluations(evaluations)

    _print_run_summary(results, evaluations)
    if args.output_json:
        Path(args.output_json).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    if summary["all_passed"] is False and args.strict:
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exopticon-analysis",
        description="GPU-resident surveillance video analysis prototype and benchmark harness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run analysis pipeline on video clip(s) or a directory.")
    run_p.add_argument(
        "inputs",
        nargs="+",
        help="Path(s) to .mp4 files or a directory containing .mp4 clips.",
    )
    run_p.add_argument(
        "--output-dir",
        default="outputs/latest",
        help="Directory for results.json and optional snapshots (default: outputs/latest).",
    )
    run_p.add_argument(
        "--ground-truth",
        default=None,
        help="Optional ground_truth.yaml to evaluate FP/FN against.",
    )
    run_p.add_argument("--model", default="yolo11m.pt", help="Ultralytics model name/path (default: yolo11m.pt).")
    run_p.add_argument("--imgsz", type=int, default=960, help="Detector long-edge input size (default: 960).")
    run_p.add_argument("--target-fps", type=float, default=5.0, help="Target analysis FPS via PTS subsampling (default: 5.0).")
    run_p.add_argument("--batch-size", type=int, default=8, help="GPU batch size per chunk (default: 8).")
    run_p.add_argument("--gpu-id", type=int, default=0, help="CUDA GPU index (default: 0).")
    run_p.add_argument("--fp32", action="store_true", help="Disable FP16 inference and use FP32.")
    run_p.add_argument("--conf", type=float, default=0.35, help="Detector confidence threshold (default: 0.35).")
    run_p.add_argument("--labels", nargs="+", default=["person"], help="Object labels to detect (default: person).")

    run_p.add_argument("--no-motion", action="store_true", help="Disable motion gating and detect on every sampled frame.")
    run_p.add_argument("--motion-width", type=int, default=320, help="Downscaled width for GPU motion detection (default: 320).")
    run_p.add_argument("--motion-alpha", type=float, default=0.05, help="EMA background adaptation rate (default: 0.05).")
    run_p.add_argument("--motion-pixel-thresh", type=float, default=25.0, help="Grayscale pixel diff threshold [0..255] (default: 25.0).")
    run_p.add_argument("--motion-area-thresh", type=float, default=0.002, help="Min fraction of changed pixels to trigger detection (default: 0.002).")

    run_p.add_argument("--confirm-hits", type=int, default=3, help="Min detections to promote a track to confirmed (default: 3).")
    run_p.add_argument("--confirm-peak-conf", type=float, default=0.45, help="Min peak confidence to confirm a track (default: 0.45).")
    run_p.add_argument("--tentative-max-age", type=float, default=1.5, help="Seconds before discarding an unconfirmed track (default: 1.5).")
    run_p.add_argument("--confirmed-max-age", type=float, default=3.0, help="Seconds before closing a confirmed track (default: 3.0).")

    run_p.add_argument("--save-snapshots", action="store_true", help="Save annotated best-frame JPEGs for confirmed tracks.")
    run_p.add_argument("--save-crops", action="store_true", help="Save padded object crops for confirmed tracks.")
    run_p.add_argument("--strict", action="store_true", help="Exit with non-zero code if any annotated clip has FP or FN.")
    run_p.set_defaults(func=_cmd_run)

    eval_p = sub.add_parser("eval", help="Re-evaluate a saved results.json against ground_truth.yaml.")
    eval_p.add_argument("results_json", help="Path to saved results.json.")
    eval_p.add_argument("--ground-truth", required=True, help="Path to ground_truth.yaml.")
    eval_p.add_argument("--output-json", default=None, help="Optional path to save evaluation summary JSON.")
    eval_p.add_argument("--strict", action="store_true", help="Exit with non-zero code if any annotated clip has FP or FN.")
    eval_p.set_defaults(func=_cmd_eval)

    bench_p = sub.add_parser(
        "bench",
        help="Run N concurrent NVDEC streams into a batched GPU detector with drop-oldest load shedding.",
    )
    bench_p.add_argument(
        "inputs",
        nargs="+",
        help="Path(s) to .mp4 files or a directory containing .mp4 clips (cycled across streams).",
    )
    bench_p.add_argument("--streams", type=int, default=20, help="Number of concurrent streams (default: 20).")
    bench_p.add_argument("--duration", type=float, default=20.0, help="Benchmark duration in seconds (default: 20.0).")
    bench_p.add_argument("--target-fps", type=float, default=5.0, help="Target analysis FPS per stream (default: 5.0).")
    bench_p.add_argument("--max-batch-size", type=int, default=16, help="Maximum GPU inference batch size (default: 16).")
    bench_p.add_argument("--batch-wait-ms", type=float, default=2.0, help="Coalescing window in ms for realtime batching (default: 2.0).")
    bench_p.add_argument("--max-throughput", action="store_true", help="Disable realtime pacing to measure peak saturation throughput.")
    bench_p.add_argument("--model", default="yolo11m.pt", help="Ultralytics model name/path (default: yolo11m.pt).")
    bench_p.add_argument("--imgsz", type=int, default=960, help="Detector long-edge input size (default: 960).")
    bench_p.add_argument("--conf", type=float, default=0.35, help="Detector confidence threshold (default: 0.35).")
    bench_p.add_argument("--labels", nargs="+", default=["person"], help="Object labels to detect (default: person).")
    bench_p.add_argument("--confirm-hits", type=int, default=3, help="Min detections to confirm a track (default: 3).")
    bench_p.add_argument("--confirm-peak-conf", type=float, default=0.45, help="Min peak confidence to confirm a track (default: 0.45).")
    bench_p.add_argument("--fp32", action="store_true", help="Disable FP16 inference and use FP32.")
    bench_p.add_argument("--gpu-id", type=int, default=0, help="CUDA GPU index (default: 0).")
    bench_p.add_argument("--output-json", default=None, help="Optional path to save structured benchmark JSON.")
    bench_p.set_defaults(func=_cmd_bench)

    trt_p = sub.add_parser(
        "export-trt",
        help="Export a YOLO/RT-DETR .pt checkpoint to a dynamic-batch TensorRT .engine file.",
    )
    trt_p.add_argument("--model", default="yolo11m.pt", help="Source Ultralytics .pt model (default: yolo11m.pt).")
    trt_p.add_argument("--output", default=None, help="Output .engine path (auto-named if omitted).")
    trt_p.add_argument("--imgsz", type=int, default=960, help="Detector long-edge input size (default: 960).")
    trt_p.add_argument("--max-batch-size", type=int, default=16, help="Maximum dynamic batch size (default: 16).")
    trt_p.add_argument("--opt-batch-size", type=int, default=8, help="Optimal dynamic batch size for TRT tuning (default: 8).")
    trt_p.add_argument("--workspace-gb", type=float, default=4.0, help="TensorRT builder workspace limit in GiB (default: 4.0).")
    trt_p.add_argument("--fp32", action="store_true", help="Build FP32 engine instead of FP16.")
    trt_p.add_argument("--gpu-id", type=int, default=0, help="CUDA GPU index (default: 0).")
    trt_p.set_defaults(func=_cmd_export_trt)

    worker_p = sub.add_parser(
        "worker",
        help="Run the supervised EXOPTICON stdin/stdout analysis worker.",
    )
    worker_p.add_argument(
        "--skeleton",
        action="store_true",
        help="Run zero-GPU skeleton mode for EXOPTICON integration testing.",
    )
    worker_p.add_argument(
        "--synthetic-track-packets",
        type=int,
        default=0,
        help="In skeleton mode, emit a synthetic track after N packets per camera (0 disables).",
    )
    worker_p.add_argument(
        "--metrics-interval-packets",
        type=int,
        default=100,
        help="Emit a metrics event every N packets (default: 100).",
    )
    worker_p.add_argument(
        "--label",
        default="person",
        help="Primary object label (default: person).",
    )
    worker_p.add_argument(
        "--model",
        default="yolo11s.pt",
        help="Detector model (.engine TensorRT or .pt PyTorch; default: yolo11s.pt).",
    )
    worker_p.add_argument("--imgsz", type=int, default=960, help="Detector long-edge size (default: 960).")
    worker_p.add_argument("--target-fps", type=float, default=5.0, help="Target analysis FPS per camera (default: 5.0).")
    worker_p.add_argument("--max-batch-size", type=int, default=16, help="Maximum GPU batch size (default: 16).")
    worker_p.add_argument("--batch-wait-ms", type=float, default=2.0, help="Batch coalescing window in ms (default: 2.0).")
    worker_p.add_argument("--conf", type=float, default=0.35, help="Detector confidence threshold (default: 0.35).")
    worker_p.add_argument("--confirm-hits", type=int, default=3, help="Min detections to confirm a track (default: 3).")
    worker_p.add_argument("--confirm-peak-conf", type=float, default=0.45, help="Min peak confidence to confirm a track (default: 0.45).")
    worker_p.add_argument("--metrics-interval-sec", type=float, default=5.0, help="Seconds between metrics events (default: 5.0).")
    worker_p.add_argument("--fp32", action="store_true", help="Disable FP16 inference and use FP32.")
    worker_p.add_argument("--gpu-id", type=int, default=0, help="CUDA GPU index (default: 0).")
    worker_p.set_defaults(func=_cmd_worker)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
