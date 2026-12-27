# EXOPTICON Video Analysis Prototype

Standalone GPU-resident prototyping and benchmarking harness for `decode -> motion -> detect -> track`.

## Architecture

1. **Decode (`decoder.py`)**: NVDEC hardware decoding via `PyNvVideoCodec` directly into GPU RGB tensors, subsampled by PTS to a configurable analysis FPS (default 5 FPS).
2. **Motion (`motion.py`)**: GPU-resident PyTorch EMA background subtraction across frame batches; transfers only a `(B,)` boolean mask back to CPU per batch.
3. **Detection (`detector.py`)**: GPU letterbox + FP16 forward pass + GPU NMS using Ultralytics (`yolo11m.pt` by default, or `rtdetr-l.pt`, etc.) without full-frame GPU→CPU copies.
4. **Tracking (`tracker.py`)**: IoU/centroid tracker on CPU with `tentative -> confirmed` track promotion to suppress transient false positives, recording best-frame metadata for downstream async analysis (e.g. face detection).
5. **Evaluation (`evaluator.py`)**: Scores confirmed tracks against `corpus/ground_truth.yaml` for automatic FP/FN detection and alert latency measurement.

## Quickstart

Run across all clips in `../corpus` with snapshots and ground-truth scoring:

```bash
uv run --directory analysis exopticon-analysis run ../corpus \
  --ground-truth ../corpus/ground_truth.yaml \
  --output-dir outputs/baseline \
  --save-snapshots
```

Re-score an existing `results.json` after updating `corpus/ground_truth.yaml`:

```bash
uv run --directory analysis exopticon-analysis eval outputs/baseline/results.json \
  --ground-truth ../corpus/ground_truth.yaml
```

Run a multi-stream realtime benchmark (20 streams @ 5 FPS with drop-oldest load shedding):

```bash
uv run --directory analysis exopticon-analysis bench ../corpus \
  --streams 20 --duration 20 --target-fps 5.0 \
  --output-json outputs/bench_20streams.json
```

Export a dynamic-batch FP16 TensorRT engine and benchmark with it:

```bash
uv run --directory analysis exopticon-analysis export-trt \
  --model yolo11m.pt --imgsz 960 --max-batch-size 16
uv run --directory analysis exopticon-analysis bench ../corpus \
  --model yolo11m_960_b16_fp16.engine --streams 20 --duration 15
```

Run EXOPTICON with the supervised GPU TensorRT analysis worker (or `--skeleton` without GPU):

```bash
EXOPTICON_ANALYSIS_CMD="uv run --directory analysis exopticon-analysis worker --model yolo11s_960_b16_fp16.engine" cargo run -p exopticon
```

Run unit tests:

```bash
uv run --directory analysis pytest
```
