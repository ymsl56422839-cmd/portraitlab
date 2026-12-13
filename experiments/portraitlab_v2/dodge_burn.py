"""Deterministic 50% gray Soft Light painting in display-referred sRGB.

SPDX-License-Identifier: AGPL-3.0-only
The caller owns immutable stroke files and history (IDs, not raster copies).
Pixels/brush radii use full-resolution pixel centres. Captured geometry freezes
the complete brush footprint and rectangle in display space at gesture time.
Rendering precedes the editor's final spatial warp; subsequent shaping carries
the painted layer with the photograph. No model, file access, or 8-bit rounding.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import math
from numbers import Integral, Real
import re
import sys
from threading import RLock

import numpy as np

from . import geometry_v2 as geometry

ALGORITHM = "portraitlab-neutral-gray-softlight-srgb-1"
SCHEMA = 1
MAX_STROKES, MAX_POINTS, MAX_DABS = 2048, 8192, 20000
DEFAULT_SETTINGS = {"enabled": True, "opacity": 1., "strokes": []}
_BRUSH_FIELDS = {"mode", "points", "radius", "hardness", "flow", "opacity", "pressure", "rect", "feather"}
_CACHE = OrderedDict()
_CACHE_LOCK = RLock()
_CACHE_LIMIT = 128 * 1024 * 1024
_CACHE_BYTES = 0


def _number(value, low, high, name):
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, Real):
        raise ValueError(f"{name} 必须为有限数值。")
    try:
        result = float(value)
    except (ValueError, OverflowError):
        raise ValueError(f"{name} 必须为有限数值。") from None
    if not math.isfinite(result) or not low <= result <= high:
        raise ValueError(f"{name} 必须在 {low:g} 到 {high:g} 之间。")
    return result


def _size(image_size):
    if (not isinstance(image_size, (tuple, list)) or len(image_size) != 2
            or any(isinstance(v, (bool, np.bool_)) or not isinstance(v, Integral)
                   or not 2 <= v <= 100000 for v in image_size)):
        raise ValueError("image_size 须为 2 到 100000 像素的 (width,height)。")
    return tuple(map(int, image_size))


def _bounds(bounds, image_size):
    if (not isinstance(bounds, (tuple, list)) or len(bounds) != 4
            or any(isinstance(v, (bool, np.bool_)) or not isinstance(v, Integral) for v in bounds)):
        raise ValueError("bounds 须为整数 [x0,y0,x1,y1]。")
    a, b, c, d = map(int, bounds)
    if not 0 <= a < c <= image_size[0] or not 0 <= b < d <= image_size[1]:
        raise ValueError("中性灰图块超出图像范围。")
    return a, b, c, d


def validate_settings(value=None):
    """Layer state contains opaque stroke IDs; stroke payloads live separately."""
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(DEFAULT_SETTINGS):
        raise ValueError("中性灰设置包含未知字段。")
    enabled, ids = value.get("enabled", True), value.get("strokes", [])
    if type(enabled) is not bool:
        raise ValueError("中性灰开关必须为布尔值。")
    if (not isinstance(ids, list) or len(ids) > MAX_STROKES
            or any(not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", s) for s in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError(f"中性灰笔迹须为最多 {MAX_STROKES} 个不重复的有效 ID。")
    return {"enabled": enabled, "opacity": _number(value.get("opacity", 1), 0, 1, "灰层不透明度"),
            "strokes": ids.copy()}


def validate_stroke(value):
    """Validate a client brush gesture; never accept client geometry snapshots."""
    if not isinstance(value, dict) or set(value) - _BRUSH_FIELDS:
        raise ValueError("中性灰笔迹包含未知字段。")
    mode = value.get("mode")
    if not isinstance(mode, str) or mode not in ("dodge", "burn", "restore"):
        raise ValueError("中性灰笔刷支持减淡 dodge、加深 burn 或恢复 restore。")
    pressure = value.get("pressure", False)
    if type(pressure) is not bool:
        raise ValueError("压感开关必须为布尔值。")
    points = value.get("points")
    if not isinstance(points, list) or not 1 <= len(points) <= MAX_POINTS:
        raise ValueError(f"一笔须包含 1 到 {MAX_POINTS} 个坐标。")
    cleaned = []
    for point in points:
        if not isinstance(point, (tuple, list)) or len(point) not in (2, 3):
            raise ValueError("笔迹坐标须为 [x,y] 或 [x,y,pressure]。")
        p = [_number(point[0], -100000, 200000, "笔迹 x"),
             _number(point[1], -100000, 200000, "笔迹 y"),
             _number(point[2] if len(point) == 3 else 1., 0, 1, "笔迹压感")]
        if not pressure:
            p[2] = 1.
        # Default brush is not an airbrush: stationary events never add dabs.
        if not cleaned or p[:2] != cleaned[-1][:2]:
            cleaned.append(p)
    rect = value.get("rect")
    if rect is not None:
        if not isinstance(rect, (tuple, list)) or len(rect) != 4:
            raise ValueError("笔刷选框须为 [x0,y0,x1,y1]。")
        rect = [_number(v, -100000, 200000, "选框坐标") for v in rect]
        if rect[0] >= rect[2] or rect[1] >= rect[3]:
            raise ValueError("笔刷选框必须具有正宽度和高度。")
    clean = {"mode": mode, "points": cleaned,
             "radius": _number(value.get("radius", 30), .25, 8192, "笔刷半径"),
             "hardness": _number(value.get("hardness", 0), 0, 1, "笔刷硬度"),
             "flow": _number(value.get("flow", .08), 0, 1, "笔刷流量"),
             "opacity": _number(value.get("opacity", 1), 0, 1, "笔触不透明度"),
             "pressure": pressure, "rect": rect,
             "feather": _number(value.get("feather", 0), 0, 8192, "选框羽化")}
    _dabs(clean)  # Validate the work budget before accepting the gesture.
    return clean


def _dabs(stroke):
    points = np.asarray(stroke["points"], np.float64)
    if len(points) == 1:
        return points
    distance = np.concatenate(([0.], np.cumsum(np.linalg.norm(np.diff(points[:, :2], axis=0), axis=1))))
    spacing = max(.5, stroke["radius"] * .15)
    count = int(math.floor(distance[-1] / spacing)) + 1
    if count + 1 > MAX_DABS:
        raise ValueError(f"单笔路径过长，最多支持 {MAX_DABS} 个等距笔刷采样，请分笔绘制。")
    at = np.arange(count, dtype=np.float64) * spacing
    if distance[-1] - at[-1] > 1e-8:
        at = np.append(at, distance[-1])
    return np.stack([np.interp(at, distance, points[:, i]) for i in range(3)], axis=-1)


def capture_stroke(value, image_size, geometry_value=None, analysis=None, **kwargs):
    """Freeze server-owned geometry into a serializable immutable stroke record.

    Accept ``geometry=`` as an alias for integration convenience. Neither API
    accepts operations from the client brush payload; they are built here.
    """
    if "geometry" in kwargs and geometry_value is None:
        geometry_value = kwargs.pop("geometry")
    if kwargs:
        raise TypeError("Unexpected capture_stroke arguments")
    size = _size(image_size)
    brush = validate_stroke(value)
    radius = brush["radius"]
    if any(not -radius <= p[0] <= size[0]-1+radius or not -radius <= p[1] <= size[1]-1+radius
           for p in brush["points"]):
        raise ValueError("笔迹坐标超出图像及笔刷边缘范围。")
    state = geometry.validate_geometry(geometry_value)
    operations, _ = geometry.build_operations(state, analysis, *size)
    # Face landmarks are no longer needed once the operations are frozen.
    return {**brush, "schema": SCHEMA, "image_size": list(size),
            "mapping": {"operations": operations,
                        "geometry": {**state, "faces": [], "strokes": []}}}


def validate_record(value, image_size=None):
    """Validate a stored record, or a bare gesture for model-free unit callers."""
    if not isinstance(value, dict):
        raise ValueError("中性灰笔迹记录无效。")
    captured = bool(set(value) & {"schema", "image_size", "mapping"})
    if not captured:
        return validate_stroke(value)
    if set(value) - (_BRUSH_FIELDS | {"schema", "image_size", "mapping"}) or type(value.get("schema")) is not int or value["schema"] != SCHEMA:
        raise ValueError("中性灰笔迹版本或字段无效。")
    size = _size(value.get("image_size"))
    if image_size is not None and size != _size(image_size):
        raise ValueError("中性灰笔迹与图像尺寸不一致。")
    mapping = value.get("mapping")
    if not isinstance(mapping, dict) or set(mapping) != {"operations", "geometry"}:
        raise ValueError("中性灰笔迹坐标映射无效。")
    clean = validate_stroke({k: v for k, v in value.items() if k in _BRUSH_FIELDS})
    state = geometry.validate_geometry(mapping["geometry"])
    operations = geometry.legacy._operations(mapping["operations"])
    return {**clean, "schema": SCHEMA, "image_size": list(size),
            "mapping": {"operations": operations, "geometry": state}}


def _hash(stroke):
    return hashlib.sha256(json.dumps(stroke, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def configure_cache(max_bytes=128 * 1024 * 1024):
    """Set a process-local LRU memory ceiling; zero disables all raster caching."""
    global _CACHE_LIMIT
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, Integral) or not 0 <= max_bytes <= 128 * 1024 * 1024:
        raise ValueError("中性灰缓存上限须为 0 到 128 MiB 的整数。")
    with _CACHE_LOCK:
        _CACHE_LIMIT = int(max_bytes)
        clear_cache()


def clear_cache():
    global _CACHE_BYTES
    with _CACHE_LOCK:
        _CACHE.clear()
        _CACHE_BYTES = 0


def cache_info():
    with _CACHE_LOCK:
        return {"bytes": _CACHE_BYTES, "max_bytes": _CACHE_LIMIT, "entries": len(_CACHE)}


def _get(key):
    with _CACHE_LOCK:
        result = _CACHE.get(key)
        if result is not None:
            _CACHE.move_to_end(key)
        return result


def _put(key, array):
    global _CACHE_BYTES
    def key_bytes(value):
        return sys.getsizeof(value) + (sum(key_bytes(v) for v in value) if isinstance(value, tuple) else 0)
    # Include conservative key/entry overhead, not just pixel buffers.
    size_bytes = array.nbytes + key_bytes(key) + 256
    with _CACHE_LOCK:
        if not _CACHE_LIMIT or size_bytes > _CACHE_LIMIT:
            return
        # Keep only the latest composed prefix for each tile. Alpha masks have
        # independent content keys, so undo/replay can still reuse them.
        remove = [k for k in _CACHE if k == key or (key[0] == "gray" and k[:3] == key[:3])]
        for old in remove:
            _CACHE_BYTES -= _CACHE.pop(old).nbytes + key_bytes(old) + 256
        while _CACHE and _CACHE_BYTES + size_bytes > _CACHE_LIMIT:
            old, expired = _CACHE.popitem(last=False)
            _CACHE_BYTES -= expired.nbytes + key_bytes(old) + 256
        frozen = array.copy()
        frozen.flags.writeable = False
        _CACHE[key] = frozen
        _CACHE_BYTES += size_bytes


def _shift(stroke, size):
    ops = stroke.get("mapping", {}).get("operations", [])
    return (sum(abs(op["dx"]) for op in ops) * (size[0]-1),
            sum(abs(op["dy"]) for op in ops) * (size[1]-1))


def _stroke_bounds(stroke, size):
    points = np.asarray(stroke["points"], np.float64)
    lo, hi = points[:, :2].min(axis=0)-stroke["radius"], points[:, :2].max(axis=0)+stroke["radius"]
    if stroke["rect"] is not None:
        lo = np.maximum(lo, stroke["rect"][:2])
        hi = np.minimum(hi, stroke["rect"][2:])
    if np.any(hi <= lo) or not stroke["opacity"] or not stroke["flow"]:
        return (0, 0, 0, 0)
    delta = np.asarray(_shift(stroke, size))
    lo = np.maximum(0, np.floor(lo-delta-1)).astype(int)
    hi = np.minimum(size, np.ceil(hi+delta+1)).astype(int)
    if np.any(hi <= lo):
        return (0, 0, 0, 0)
    return int(lo[0]), int(lo[1]), int(hi[0]), int(hi[1])


def stroke_bounds(stroke, image_size):
    """Conservative native source-space half-open bounds (empty => all zero)."""
    size = _size(image_size)
    return _stroke_bounds(validate_record(stroke, size), size)


def _intersection(a, b):
    left, top, right, bottom = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return None if left >= right or top >= bottom else (left, top, right, bottom)


def _smooth(t):
    t = np.clip(t, 0, 1)
    return t*t*(3-2*t)


def _render_bounds(stroke, size, render_size):
    native = _stroke_bounds(stroke, size)
    if native == (0, 0, 0, 0) or size == render_size:
        return native
    scale_x, scale_y = (size[0]-1)/(render_size[0]-1), (size[1]-1)/(render_size[1]-1)
    return (max(0, math.floor(native[0]/scale_x)-1), max(0, math.floor(native[1]/scale_y)-1),
            min(render_size[0], math.ceil(native[2]/scale_x)+1),
            min(render_size[1], math.ceil(native[3]/scale_y)+1))


def _alpha(stroke, bounds, size, digest, render_size):
    key = ("alpha", (size, render_size), bounds, digest)
    cached = _get(key)
    if cached is not None:
        return cached
    x0, y0, x1, y1 = bounds
    result = np.zeros((y1-y0, x1-x0), np.float32)
    work = _intersection(bounds, _render_bounds(stroke, size, render_size))
    if work is None:
        return result
    left, top, right, bottom = work
    yy, xx = np.mgrid[top:bottom, left:right].astype(np.float64)
    scale_x, scale_y = (size[0]-1)/(render_size[0]-1), (size[1]-1)/(render_size[1]-1)
    xx *= scale_x
    yy *= scale_y
    mapping = stroke.get("mapping", {})
    if mapping.get("operations"):
        normalized = np.stack([xx/(size[0]-1), yy/(size[1]-1)], axis=-1)
        mapped = geometry.map_points(normalized, mapping["operations"], image_size=size,
                                     value=mapping["geometry"], inverse=False)
        xx, yy = mapped[..., 0]*(size[0]-1), mapped[..., 1]*(size[1]-1)
    remaining = np.ones(xx.shape, np.float32)
    radius, hard = stroke["radius"], stroke["hardness"]
    shift_x, shift_y = _shift(stroke, size)
    for cx, cy, pressure in _dabs(stroke):
        flow = stroke["flow"] * pressure
        if not flow:
            continue
        # Restrict each dab using the conservative displacement envelope.
        a, c = max(left, math.floor((cx-radius-shift_x-1)/scale_x)), min(right, math.ceil((cx+radius+shift_x+1)/scale_x)+1)
        b, d = max(top, math.floor((cy-radius-shift_y-1)/scale_y)), min(bottom, math.ceil((cy+radius+shift_y+1)/scale_y)+1)
        if a >= c or b >= d:
            continue
        sl = (slice(b-top, d-top), slice(a-left, c-left))
        distance = np.hypot(xx[sl]-cx, yy[sl]-cy)/radius
        falloff = (distance < 1).astype(np.float32) if hard == 1 else (1-_smooth((distance-hard)/(1-hard))).astype(np.float32)
        remaining[sl] *= 1 - np.float32(flow) * falloff
    alpha = (1-remaining) * np.float32(stroke["opacity"])
    rect = stroke["rect"]
    if rect is not None:
        # Rectangles are half-open in display coordinates, with inward feather.
        inside = (xx >= rect[0]) & (xx < rect[2]) & (yy >= rect[1]) & (yy < rect[3])
        scope = inside.astype(np.float32)
        if stroke["feather"]:
            distance = np.minimum(np.minimum(xx-rect[0], rect[2]-xx), np.minimum(yy-rect[1], rect[3]-yy))
            scope *= _smooth(distance/stroke["feather"]).astype(np.float32)
        alpha *= scope
    result[top-y0:bottom-y0, left-x0:right-x0] = alpha
    _put(key, result)
    return result


def stroke_alpha(stroke, bounds, image_size, *, render_size=None):
    """Return float32 source-space coverage, independent of tile boundaries.

    With render_size, bounds is in proxy pixels. Evaluate the original brush
    field at proxy pixel centres; never resample/re-space the gesture itself.
    """
    size = _size(image_size)
    rendered = size if render_size is None else _size(render_size)
    region = _bounds(bounds, rendered)
    clean = validate_record(stroke, size)
    return _alpha(clean, region, size, _hash(clean), rendered).copy()


def gray_region(bounds, strokes, image_size, *, render_size=None):
    """Return the editable gray layer (0.5 is neutral), without layer opacity.

    render_size optionally evaluates this same continuous source-space field
    on a smaller grid. Geometry/rect/radius/spacing remain in native coordinates.
    """
    size = _size(image_size)
    rendered = size if render_size is None else _size(render_size)
    region = _bounds(bounds, rendered)
    if not isinstance(strokes, (list, tuple)) or len(strokes) > MAX_STROKES:
        raise ValueError(f"中性灰最多支持 {MAX_STROKES} 笔。")
    clean = [validate_record(s, size) for s in strokes]
    hashes = tuple(_hash(s) for s in clean)
    key = ("gray", (size, rendered), region, hashes)
    cached = _get(key)
    if cached is not None:
        return cached.copy()
    gray = np.full((region[3]-region[1], region[2]-region[0]), .5, np.float32)
    start = 0
    with _CACHE_LOCK:
        for previous, values in reversed(_CACHE.items()):
            if previous[:3] == key[:3] and hashes[:len(previous[3])] == previous[3]:
                start, gray = len(previous[3]), values.copy()
                break
    for stroke, digest in zip(clean[start:], hashes[start:]):
        if _intersection(region, _render_bounds(stroke, size, rendered)) is None:
            continue
        alpha = _alpha(stroke, region, size, digest, rendered)
        target = {"dodge": 1., "burn": 0., "restore": .5}[stroke["mode"]]
        gray += (np.float32(target)-gray) * alpha
    if hashes:
        _put(key, gray)
    return gray


def blend_gray(linear_rgb, gray, opacity=1.):
    """Blend a 50% gray layer using W3C Soft Light in encoded sRGB.

    Input/output are float32 linear RGB. Inactive pixels are bit-identical.
    Display-referred [0,1] channels are blended; scene highlights >=1 are kept
    unchanged, rather than clipped or darkened by extending Soft Light beyond
    its definition. The layer is not a replacement for RAW highlight recovery.
    https://www.w3.org/TR/compositing-1/#blendingsoftlight
    """
    opacity = _number(opacity, 0, 1, "灰层不透明度")
    if (not isinstance(linear_rgb, np.ndarray) or linear_rgb.ndim != 3 or linear_rgb.shape[2] != 3
            or linear_rgb.dtype != np.float32 or not np.isfinite(linear_rgb).all() or (linear_rgb < 0).any()):
        raise ValueError("中性灰输入须为非负有限 float32 线性 RGB。")
    gray = np.asarray(gray)
    if gray.shape != linear_rgb.shape[:2] or not np.isfinite(gray).all() or (gray < 0).any() or (gray > 1).any():
        raise ValueError("中性灰层须为对应图像大小的 [0,1] 有限数组。")
    result = linear_rgb.copy()
    active = gray != .5
    if not opacity or not np.any(active):
        return result
    base_linear = linear_rgb[active].astype(np.float64)
    base = np.clip(base_linear, 0, 1)
    encoded = np.where(base <= .0031308, 12.92*base, 1.055*np.power(base, 1/2.4)-.055)
    layer = gray[active].astype(np.float64)[:, None]
    d = np.where(encoded <= .25, ((16*encoded-12)*encoded+4)*encoded, np.sqrt(encoded))
    soft = np.where(layer <= .5, encoded-(1-2*layer)*encoded*(1-encoded),
                    encoded+(2*layer-1)*(d-encoded))
    blended = encoded+(soft-encoded)*opacity
    decoded = np.where(blended <= .04045, blended/12.92, np.power((blended+.055)/1.055, 2.4))
    decoded[base_linear >= 1] = base_linear[base_linear >= 1]
    result[active] = decoded.astype(np.float32)
    return result


def render_region(linear_rgb, bounds, settings, strokes, image_size):
    """Composite a native linear RGB tile. ``strokes`` resolves state IDs in order."""
    size = _size(image_size)
    region = _bounds(bounds, size)
    state = validate_settings(settings)
    if not isinstance(linear_rgb, np.ndarray) or linear_rgb.shape != (region[3]-region[1], region[2]-region[0], 3):
        raise ValueError("中性灰输入图块尺寸与 bounds 不一致。")
    # Identity paths still validate pixel values, but need no stroke I/O/model.
    if not state["enabled"] or not state["opacity"] or not state["strokes"]:
        return blend_gray(linear_rgb, np.full(linear_rgb.shape[:2], .5, np.float32), 0.)
    if not isinstance(strokes, (list, tuple)) or len(strokes) != len(state["strokes"]):
        raise ValueError("中性灰笔迹记录与设置中的 ID 数量不一致。")
    return blend_gray(linear_rgb, gray_region(region, strokes, size), state["opacity"])
