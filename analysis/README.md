# EXOPTICON Video Analysis Worker

Minimal GPU-resident video analysis worker and offline replay harness for EXOPTICON.

## Architecture

- **`protocol.py`**: Shared data models (`BBox`, `Detection`, `TrackPayload`) and length-delimited `stdin`/`stdout` wire framing.
- **`detector.py`**: GPU-resident PyTorch FP16 YOLO detector (`YoloDetector`) with GPU letterboxing and GPU NMS.
- **`tracker.py`**: IoU/centroid tracker (`ObjectTracker`) with `tentative -> confirmed` track promotion and lifecycle events.
- **`worker.py`**: Two-threaded live worker (`GpuAnalysisWorker`):
  - Reader/Decoder thread: demuxes `stdin` frames, runs per-camera NVDEC decoding via `PyNvVideoCodec`, subsamples to `target_fps`, and deposits GPU-letterboxed frames into per-camera 1-slot drop-oldest buffers.
  - Inference/Tracker thread: drains ready slots in round-robin batches, runs batched YOLO detection, updates per-camera trackers, and emits track/metrics events on `stdout`.
- **`replay.py` + `evaluator.py`**: Offline testing harness that replays `.mp4`/`.mkv` clips through a live worker subprocess over `stdin`/`stdout` and scores confirmed tracks against `corpus/ground_truth.yaml`.

## Usage

Run EXOPTICON with the supervised GPU analysis worker:

```bash
EXOPTICON_ANALYSIS_CMD="uv run --directory analysis exopticon-analysis worker --model yolo11s.pt" cargo run -p exopticon
```

Replay corpus clips through the live worker and score against ground truth:

```bash
uv run --directory analysis exopticon-analysis replay ../corpus \
  --model yolo11s.pt \
  --ground-truth ../corpus/ground_truth.yaml \
  --output-json outputs/worker_replay.json --strict
```

Run a multi-stream realtime IPC replay benchmark:

```bash
uv run --directory analysis exopticon-analysis replay ../corpus \
  --model yolo11s.pt \
  --streams 20 --duration 15 --realtime \
  --output-json outputs/worker_replay_20.json
```

Run unit tests:

```bash
uv run --directory analysis pytest
```
