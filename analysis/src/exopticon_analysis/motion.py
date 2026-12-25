"""GPU-resident motion detection using EMA background subtraction in PyTorch."""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn.functional as F


@dataclass(slots=True)
class MotionConfig:
    """Configuration for GPU EMA background-subtraction motion detection."""

    enabled: bool = True
    downscale_width: int = 320
    ema_alpha: float = 0.05
    pixel_diff_threshold: float = 25.0
    min_motion_fraction: float = 0.002
    blur_kernel: int = 5
    always_detect_first_frame: bool = True


class GpuMotionDetector:
    """Simple GPU-resident motion detector operating on (B, 3, H, W) RGB tensors.

    Keeps all preprocessing and background updates on the tensor's device so
    callers can transfer only a tiny (B,) decision tensor back to the CPU once
    per batch.
    """

    def __init__(self, config: MotionConfig | None = None) -> None:
        self.config = config or MotionConfig()
        self._bg: torch.Tensor | None = None
        self._luma_weights: torch.Tensor | None = None

    def reset(self) -> None:
        self._bg = None

    def _to_downscaled_gray(self, frames_bchw: torch.Tensor) -> torch.Tensor:
        """Convert (B, 3, H, W) RGB tensor to blurred (B, 1, h, w) float32 luma [0..255]."""
        _, _, h, w = frames_bchw.shape
        device = frames_bchw.device

        if (
            self._luma_weights is None
            or self._luma_weights.device != device
        ):
            self._luma_weights = torch.tensor(
                [0.299, 0.587, 0.114],
                device=device,
                dtype=torch.float32,
            ).view(1, 3, 1, 1)

        gray = (frames_bchw.to(torch.float32) * self._luma_weights).sum(
            dim=1, keepdim=True
        )

        target_w = min(self.config.downscale_width, w)
        target_h = max(1, int(round(h * (target_w / w))))
        if target_w != w or target_h != h:
            gray = F.interpolate(
                gray,
                size=(target_h, target_w),
                mode="bilinear",
                align_corners=False,
            )

        k = self.config.blur_kernel
        if k > 1:
            pad = k // 2
            gray = F.avg_pool2d(gray, kernel_size=k, stride=1, padding=pad)

        return gray

    @torch.inference_mode()
    def process_batch(
        self, frames_bchw: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Evaluate motion for a batch of frames on their native device.

        Args:
            frames_bchw: Tensor of shape (B, 3, H, W), uint8 or float in [0, 255].

        Returns:
            triggered: Bool tensor of shape (B,) on the same device.
            motion_fractions: Float32 tensor of shape (B,) in [0, 1] on the same device.
        """
        batch_size = frames_bchw.shape[0]
        device = frames_bchw.device

        if batch_size == 0:
            return (
                torch.empty(0, dtype=torch.bool, device=device),
                torch.empty(0, dtype=torch.float32, device=device),
            )

        if not self.config.enabled:
            return (
                torch.ones(batch_size, dtype=torch.bool, device=device),
                torch.ones(batch_size, dtype=torch.float32, device=device),
            )

        gray_batch = self._to_downscaled_gray(frames_bchw)
        fractions = torch.empty(batch_size, dtype=torch.float32, device=device)
        triggered = torch.empty(batch_size, dtype=torch.bool, device=device)

        alpha = self.config.ema_alpha
        pix_thresh = self.config.pixel_diff_threshold
        min_frac = self.config.min_motion_fraction

        for i in range(batch_size):
            frame_gray = gray_batch[i]
            if self._bg is None or self._bg.shape != frame_gray.shape:
                self._bg = frame_gray.clone()
                fractions[i] = 1.0 if self.config.always_detect_first_frame else 0.0
                triggered[i] = self.config.always_detect_first_frame
                continue

            diff = (frame_gray - self._bg).abs()
            frac = (diff > pix_thresh).to(torch.float32).mean()
            fractions[i] = frac
            triggered[i] = frac >= min_frac

            # Update EMA background model in-place on device.
            self._bg.mul_(1.0 - alpha).add_(frame_gray, alpha=alpha)

        return triggered, fractions
