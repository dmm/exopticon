"""Snapshot and debug visualization helpers."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .models import BBox, Track


def save_track_snapshot(
    frame_rgb_hwc: np.ndarray,
    track: Track,
    output_dir: Path,
    clip_stem: str,
) -> Path:
    """Save an annotated full-frame JPEG for a confirmed track's best frame."""
    output_dir.mkdir(parents=True, exist_ok=True)
    img = Image.fromarray(frame_rgb_hwc)
    draw = ImageDraw.Draw(img)

    bbox = track.best_frame.bbox
    draw.rectangle(
        [bbox.x1, bbox.y1, bbox.x2, bbox.y2],
        outline=(0, 255, 80),
        width=max(2, int(round(img.width / 640))),
    )
    caption = (
        f"track #{track.track_id} {track.label} "
        f"conf={track.best_frame.confidence:.2f} "
        f"t={track.best_frame.timestamp_sec:.1f}s "
        f"[{track.start_sec:.1f}s..{track.end_sec:.1f}s]"
    )
    text_y = max(4.0, bbox.y1 - 24.0)
    draw.rectangle(
        [bbox.x1, text_y, min(img.width - 1, bbox.x1 + 420), text_y + 20],
        fill=(0, 0, 0),
    )
    draw.text((bbox.x1 + 4, text_y + 4), caption, fill=(255, 255, 255))

    filename = (
        f"{clip_stem}_track{track.track_id:03d}_"
        f"{track.best_frame.timestamp_sec:06.1f}s.jpg"
    )
    out_path = output_dir / filename
    img.save(out_path, format="JPEG", quality=88)
    return out_path


def save_crop_snapshot(
    frame_rgb_hwc: np.ndarray,
    bbox: BBox,
    output_path: Path,
    pad_fraction: float = 0.1,
) -> Path:
    """Save a padded object crop (previewing what downstream face/attr jobs receive)."""
    h, w = frame_rgb_hwc.shape[:2]
    pad_x = bbox.width * pad_fraction
    pad_y = bbox.height * pad_fraction
    x1 = max(0, int(round(bbox.x1 - pad_x)))
    y1 = max(0, int(round(bbox.y1 - pad_y)))
    x2 = min(w, int(round(bbox.x2 + pad_x)))
    y2 = min(h, int(round(bbox.y2 + pad_y)))
    if x2 <= x1 or y2 <= y1:
        x1, y1, x2, y2 = 0, 0, w, h

    output_path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(frame_rgb_hwc[y1:y2, x1:x2]).save(
        output_path, format="JPEG", quality=92
    )
    return output_path
