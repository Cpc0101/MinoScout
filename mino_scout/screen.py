from __future__ import annotations

import base64
import os
import subprocess
import tempfile
import time
from io import BytesIO
from typing import Any, Optional

from mino_scout.executors.base import DeviceRef
from mino_scout.tools.keep_alive.log import SLog
from mino_scout.schemas import CapturedScreen

TAG = "ScreenCapture"

_LAST_CAPTURE_SIZE: dict[str, tuple[int, int]] = {}


def last_capture_size(serial: str) -> tuple[int, int]:
    return _LAST_CAPTURE_SIZE.get(str(serial or "")) or (0, 0)


def remember_capture_size(serial: str, width: int, height: int) -> None:
    if serial and width > 0 and height > 0:
        _LAST_CAPTURE_SIZE[str(serial)] = (int(width), int(height))


def peek_png_size(data: bytes) -> tuple[int, int]:
    try:
        if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return 0, 0
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h
    except Exception:
        return 0, 0


def shot_is_blank(shot: Any, *, white_threshold: float = 244.0, std_threshold: float = 14.0) -> bool:
    if shot is None:
        return True
    try:
        import numpy as np

        arr = np.asarray(shot)
        if arr.size == 0:
            return True
        if (arr.dtype == np.uint8 and arr.size <= 2**32
                and (arr.ndim == 2 or arr.ndim == 3 and arr.shape[2] in (3, 4))
                and isinstance(white_threshold, (int, float))):
            brightness = float(arr.mean())
            if 18.0 + 1e-6 < brightness < white_threshold - 1e-6:
                return False
        gray = arr.mean(axis=2) if arr.ndim == 3 else arr.astype(float)
        mean = float(gray.mean())
        std = float(gray.std())
        if mean >= white_threshold and std <= std_threshold:
            return True
        if mean <= 18.0 and std <= std_threshold:
            return True
        return False
    except Exception:
        return False


def png_is_blank(png_bytes: bytes) -> bool:
    try:
        from PIL import Image

        return shot_is_blank(Image.open(BytesIO(png_bytes)).convert("RGB"))
    except Exception:
        return False


def compress_web_png(png_bytes: bytes, ratio: float) -> tuple[bytes, str, int, int]:
    orig_w, orig_h = peek_png_size(png_bytes)
    if ratio <= 1.0 or not png_bytes:
        return png_bytes, "image/png", orig_w, orig_h
    try:
        from PIL import Image

        img = Image.open(BytesIO(png_bytes)).convert("RGB")
        orig_w, orig_h = img.size
        preview_w = max(1, round(orig_w / ratio))
        preview_h = max(1, round(orig_h / ratio))
        if preview_w < orig_w or preview_h < orig_h:
            img = img.resize((preview_w, preview_h), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=82, optimize=True)
        return buf.getvalue(), "image/jpeg", orig_w, orig_h
    except Exception as exc:
        SLog.w(TAG, f"web screenshot compress failed: {exc}")
        return png_bytes, "image/png", orig_w, orig_h


def _platform_capture(device):
    name = str(getattr(device, "platform", "") or "")
    if name == "android":
        from mino_scout.platform.android.screen import capture as take
    elif name == "ios":
        from mino_scout.platform.ios.screen import capture as take
    elif getattr(device, "is_web", False) or name == "web":
        from mino_scout.platform.web.screen import capture as take
    elif name == "mac":
        from mino_scout.platform.mac.actions import capture as take
    elif name == "win":
        from mino_scout.platform.win.actions import capture as take
    else:
        take = None
    return take


def capture(
    device: DeviceRef,
    *,
    timeout_sec: float = 15.0,
    compress_ratio: float = 2.0,
    allow_blank: bool = False,
    screenshot_params: dict[str, Any] | None = None,
) -> CapturedScreen:
    started = time.time()
    take = _platform_capture(device)
    if take is None:
        shot = CapturedScreen(ok=False, source="screen", error="设备平台没有实现截图通道")
    else:
        shot = take(device, timeout_sec=timeout_sec, compress_ratio=compress_ratio, screenshot_params=screenshot_params)

    if shot.has_image():
        if device.platform in {"mac", "win"} or allow_blank or not png_is_blank(base64.b64decode(shot.image_base64)):
            SLog.i(
                TAG,
                f"capture ok via {shot.source} {shot.width}x{shot.height} "
                f"mime={shot.image_mime} bytes={len(shot.image_base64)} {shot.elapsed_ms}ms",
            )
            return shot
        shot.remote_detail = {**dict(shot.remote_detail or {}), "blank": True}
        shot.error = "截到空白帧（设备可能息屏）"
        SLog.w(TAG, shot.error)
        return shot

    if not shot.elapsed_ms:
        shot.elapsed_ms = int((time.time() - started) * 1000)
    SLog.w(TAG, f"capture via {shot.source} 失败: {shot.error}")
    return shot


def cleanup(shot: Optional[CapturedScreen]) -> None:
    if shot is None or not shot.path:
        return
    try:
        os.remove(shot.path)
    except OSError:
        pass
