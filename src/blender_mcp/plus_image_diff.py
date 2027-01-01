"""Pixel change localization and structural similarity for aligned renders."""

from pathlib import Path

import numpy as np

from plus_ops import _new_output, _verified
from plus_shared import inside
from plus_visual import _load_rgba_topdown, _save_rgba_topdown


def _window_mean(values: np.ndarray, height: int, width: int) -> np.ndarray:
    """Means of all windows fully contained in the image."""
    integral = np.pad(values, ((1, 0), (1, 0)))
    np.cumsum(integral, axis=0, out=integral)
    np.cumsum(integral, axis=1, out=integral)
    sums = integral[height:, width:] - integral[:-height, width:]
    sums -= integral[height:, :-width]
    sums += integral[:-height, :-width]
    return sums / (height * width)


def _luminance(image: np.ndarray) -> np.ndarray:
    weights = np.array([0.2126, 0.7152, 0.0722])
    luma = image[:, :, :3] @ weights
    alpha = image[:, :, 3]
    return 0.5 + alpha * (luma - 0.5)


def _ssim_windows(before: np.ndarray, after: np.ndarray, height: int, width: int) -> np.ndarray:
    x, y = _luminance(before), _luminance(after)
    mx = _window_mean(x, height, width)
    my = _window_mean(y, height, width)
    vx = np.maximum(_window_mean(x * x, height, width) - mx * mx, 0)
    vy = np.maximum(_window_mean(y * y, height, width) - my * my, 0)
    cov = _window_mean(x * y, height, width) - mx * my
    c1, c2 = 0.01 ** 2, 0.03 ** 2
    luminance = (2 * mx * my + c1) / (mx * mx + my * my + c1)
    structure = (2 * cov + c2) / (vx + vy + c2)
    return luminance * structure


def _ssim(before: np.ndarray, after: np.ndarray) -> float:
    """Mean local SSIM with a uniform 7×7 window and unit data range."""
    h, w = before.shape[:2]
    height, width = min(7, h), min(7, w)
    rows, columns = h - height + 1, w - width + 1
    total = 0.0
    # Each tile includes the extra rows required by its final window.
    for start in range(0, rows, 256):
        stop = min(rows, start + 256) + height - 1
        total += _ssim_windows(before[start:stop], after[start:stop], height, width).sum()
    return float(np.clip(total / (rows * columns), -1, 1))


def _draw_box(heatmap: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> None:
    """Outline the outside of the changed region where there is room."""
    height, width = heatmap.shape[:2]
    left, right = max(0, x0 - 1), min(width, x1 + 1)
    top, bottom = max(0, y0 - 1), min(height, y1 + 1)
    color = (0.0, 0.8, 1.0, 1.0)
    if y0 > 0:
        heatmap[top, left:right] = color
    if y1 < height:
        heatmap[y1, left:right] = color
    if x0 > 0:
        heatmap[top:bottom, left] = color
    if x1 < width:
        heatmap[top:bottom, x1] = color


def run(root: Path, request: dict) -> dict:
    root = root.resolve(strict=True)
    threshold = request.get("threshold", 0.03)
    if type(threshold) not in (int, float) or not 0 <= threshold <= 1:
        raise ValueError("image_diff threshold must be a number in 0..1")
    before_path = inside(root, request.get("before"))
    after_path = inside(root, request.get("after"))
    output_name = request.get("output")
    crop_name = request.get("crop_output")
    output_path = inside(root, output_name, ".png")
    crop_path = inside(root, crop_name, ".png") if crop_name is not None else None
    if output_path == crop_path or {before_path, after_path} & {output_path, crop_path}:
        raise ValueError("image_diff outputs must be distinct from one another and the inputs")

    before = _load_rgba_topdown(before_path)
    after = _load_rgba_topdown(after_path)
    if before.shape != after.shape:
        raise ValueError("image_diff inputs must have the same dimensions")
    for image in (before, after):
        if not np.isfinite(image).all():
            raise ValueError("image_diff inputs must contain finite pixel values")
        np.clip(image, 0, 1, out=image)

    replacing = request.get("_replacing", ())
    output_path = _new_output(root, output_name, ".png", replacing)
    if crop_path is not None:
        crop_path = _new_output(root, crop_name, ".png", replacing)

    height, width = before.shape[:2]
    delta = np.abs(before[:, :, 0] - after[:, :, 0])
    for channel in range(1, 4):
        np.maximum(delta, np.abs(before[:, :, channel] - after[:, :, channel]), out=delta)
    changed = delta > threshold
    count = int(np.count_nonzero(changed))
    heatmap = np.zeros_like(after)
    heatmap[:, :, 3] = 1
    bbox = None
    crop = after
    if count:
        rows = np.flatnonzero(np.any(changed, axis=1))
        columns = np.flatnonzero(np.any(changed, axis=0))
        x0, y0, x1, y1 = map(int, (columns[0], rows[0], columns[-1] + 1, rows[-1] + 1))
        bbox = [x0, y0, x1, y1]
        heatmap[:, :, 0][changed] = 0.35 + 0.65 * delta[changed]
        heatmap[:, :, 1][changed] = 0.85 * delta[changed] ** 2
        _draw_box(heatmap, x0, y0, x1, y1)
        crop = after[y0:y1, x0:x1]

    score = _ssim(before, after) if np.any(delta) else 1.0
    _save_rgba_topdown(heatmap, output_path)
    result = {
        **_verified(root, output_path),
        "size": [width, height],
        "threshold": threshold,
        "changed_pixels": count,
        "changed_percent": 100 * count / (width * height),
        "bbox_xyxy": bbox,
        "ssim": score,
    }
    if crop_path is not None:
        _save_rgba_topdown(crop, crop_path)
        verified = _verified(root, crop_path)
        result.update(crop_path=verified["path"], crop_bytes=verified["bytes"],
                      crop_size=[crop.shape[1], crop.shape[0]])
    return result
