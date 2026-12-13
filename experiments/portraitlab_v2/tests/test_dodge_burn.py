"""Neutral-gray mathematical, precision and spatial contracts (no models)."""
from copy import deepcopy
from pathlib import Path
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from experiments.portraitlab_v2 import dodge_burn as db
from experiments.portraitlab_v2 import geometry_v2 as geometry


@pytest.fixture(autouse=True)
def clean_cache():
    db.configure_cache()
    yield
    db.configure_cache()


def brush(**values):
    return {"mode": "dodge", "points": [[48, 39]], "radius": 18,
            "hardness": 0., "flow": .2, "opacity": .8, **values}


def picture(width=101, height=81):
    # Non-8-bit values with fine spatial texture should never be blurred.
    return np.random.default_rng(42).uniform(.015, .97, (height, width, 3)).astype(np.float32)


def stitched(width, height, channels, renderer):
    out = np.empty((height, width, *channels), np.float32)
    for y in range(0, height, 19):
        for x in range(0, width, 23):
            bounds = x, y, min(x+23, width), min(y+19, height)
            out[y:bounds[3], x:bounds[2]] = renderer(bounds)
    return out


def linear(encoded):
    encoded = np.asarray(encoded)
    return np.where(encoded <= .04045, encoded/12.92, ((encoded+.055)/1.055)**2.4)


@pytest.mark.parametrize("settings", [{}, {"enabled": False, "strokes": ["a"]},
                                      {"opacity": 0, "strokes": ["a"]}])
def test_identity_needs_no_stroke_or_model(settings):
    rgb = picture()
    result = db.render_region(rgb, (0, 0, 101, 81), settings, [], (101, 81))
    assert np.array_equal(result, rgb)
    assert result is not rgb
    assert result.dtype == np.float32


def test_neutral_gray_and_highlights_are_bit_identical():
    rgb = picture()
    rgb[20:30] *= 3
    assert np.array_equal(db.blend_gray(rgb, np.full(rgb.shape[:2], .5, np.float32)), rgb)
    brighter = db.blend_gray(rgb, np.ones(rgb.shape[:2], np.float32))
    assert np.array_equal(brighter[rgb >= 1], rgb[rgb >= 1])


def test_official_softlight_reference_values_and_layer_opacity():
    rgb = linear(np.array([[[.25, .64, .04]]])).astype(np.float32)
    dark = db.blend_gray(rgb, np.zeros((1, 1), np.float32))
    light = db.blend_gray(rgb, np.ones((1, 1), np.float32))
    # Black blend source squares the encoded base; white uses D(Cb).
    np.testing.assert_allclose(dark, linear(np.array([[[.0625, .4096, .0016]]])), rtol=2e-6, atol=1e-8)
    np.testing.assert_allclose(light, linear(np.array([[[.5, .8, ((16*.04-12)*.04+4)*.04]]])), rtol=2e-6, atol=1e-8)
    half = db.blend_gray(rgb, np.ones((1, 1), np.float32), .5)
    assert np.all(half > rgb) and np.all(half < light)


def test_dodge_burn_preserves_untouched_pixels_and_precision():
    rgb = picture()
    for mode in ("dodge", "burn"):
        stroke = brush(mode=mode)
        gray = db.gray_region((0, 0, 101, 81), [stroke], (101, 81))
        result = db.render_region(rgb, (0, 0, 101, 81), {"strokes": ["one"]}, [stroke], (101, 81))
        assert np.array_equal(result[gray == .5], rgb[gray == .5])
        assert (np.all(result >= rgb) if mode == "dodge" else np.all(result <= rgb))
        assert np.max(np.abs(result-rgb)) > .005
        assert result.dtype == np.float32
        assert np.any(np.abs(result*255-np.rint(result*255)) > .01)


def test_restore_full_core_returns_exactly_neutral():
    strokes = [brush(flow=1, opacity=1, hardness=1),
               brush(mode="restore", flow=1, opacity=1, hardness=1)]
    gray = db.gray_region((0, 0, 101, 81), strokes, (101, 81))
    assert np.array_equal(gray, np.full_like(gray, .5))


def test_flow_builds_within_single_stroke_opacity_cap():
    path = [[30, 39], [66, 39]] * 6
    low = brush(points=path, flow=.03, opacity=.3)
    high = brush(points=path, flow=.3, opacity=.3)
    alpha_low = db.stroke_alpha(low, (0, 0, 101, 81), (101, 81))
    alpha_high = db.stroke_alpha(high, (0, 0, 101, 81), (101, 81))
    assert np.all(alpha_high >= alpha_low)
    assert alpha_high.max() <= np.float32(.3)
    once = db.gray_region((0, 0, 101, 81), [high], (101, 81))
    twice = db.gray_region((0, 0, 101, 81), [high, high], (101, 81))
    assert twice.max() > once.max() and once.max() <= np.float32(.65)


def test_sampling_independent_of_collinear_event_frequency_and_stationary_dwell():
    sparse = brush(points=[[20, 39, .2], [80, 39, .8]], pressure=True)
    dense = brush(points=[[x, 39, .2+(x-20)*.01] for x in range(20, 81)], pressure=True)
    stationary = deepcopy(sparse)
    stationary["points"] = [sparse["points"][0]]*200 + [sparse["points"][1]]*200
    a = db.stroke_alpha(sparse, (0, 0, 101, 81), (101, 81))
    np.testing.assert_array_equal(a, db.stroke_alpha(dense, (0, 0, 101, 81), (101, 81)))
    np.testing.assert_array_equal(a, db.stroke_alpha(stationary, (0, 0, 101, 81), (101, 81)))


def test_mouse_default_half_pressure_is_ignored_and_pen_pressure_controls_flow():
    mouse = brush(points=[[48, 39, .5]], pressure=False)
    full = brush(points=[[48, 39, 1]], pressure=True)
    half = brush(points=[[48, 39, .5]], pressure=True)
    zero = brush(points=[[48, 39, 0]], pressure=True)
    args = (0, 0, 101, 81), (101, 81)
    np.testing.assert_array_equal(db.stroke_alpha(mouse, *args), db.stroke_alpha(full, *args))
    assert db.stroke_alpha(half, *args).max() < db.stroke_alpha(full, *args).max()
    assert not db.stroke_alpha(zero, *args).any()


def test_arbitrary_tiles_equal_full_layer_and_float_composite():
    size = 101, 81
    strokes = [brush(points=[[10, 20], [87, 63]], radius=22.7),
               brush(mode="burn", points=[[75, 12], [24, 67]], flow=.27),
               brush(mode="restore", radius=8, points=[[48, 39], [58, 39]])]
    full = db.gray_region((0, 0, *size), strokes, size)
    tiled = stitched(*size, (), lambda b: db.gray_region(b, strokes, size))
    np.testing.assert_array_equal(full, tiled)
    rgb = picture()
    state = {"strokes": ["a", "b", "c"], "opacity": .65}
    full_rgb = db.render_region(rgb, (0, 0, *size), state, strokes, size)
    tile_rgb = stitched(*size, (3,), lambda b: db.render_region(rgb[b[1]:b[3], b[0]:b[2]], b, state, strokes, size))
    np.testing.assert_array_equal(full_rgb, tile_rgb)


def shape():
    return {"edge_protection": .01, "strokes": [
        {"mode": "push", "x": .5, "y": .5, "dx": .035, "dy": -.012, "radius": .25, "strength": 1}]}


def test_saved_geometry_maps_entire_brush_footprint_and_rectangle():
    size = 101, 81
    stroke = db.capture_stroke(brush(points=[[51, 40]], flow=1, opacity=1,
                                     rect=[43, 30, 60, 51], feather=3), size, shape())
    alpha = db.stroke_alpha(stroke, (0, 0, *size), size)
    yy, xx = np.mgrid[:size[1], :size[0]].astype(np.float64)
    source = np.stack([xx/(size[0]-1), yy/(size[1]-1)], axis=-1)
    mapped = geometry.map_points(source, stroke["mapping"]["operations"], image_size=size,
                                 value=stroke["mapping"]["geometry"], inverse=False)
    px, py = mapped[..., 0]*(size[0]-1), mapped[..., 1]*(size[1]-1)
    distance = np.clip(np.hypot(px-51, py-40)/18, 0, 1)
    expected = (1-distance*distance*(3-2*distance)).astype(np.float32)
    edge = np.clip(np.minimum(np.minimum(px-43, 60-px), np.minimum(py-30, 51-py))/3, 0, 1)
    expected *= (edge*edge*(3-2*edge)).astype(np.float32)
    np.testing.assert_allclose(alpha, expected, atol=2e-7, rtol=2e-6)
    tiled = stitched(*size, (), lambda b: db.stroke_alpha(stroke, b, size))
    np.testing.assert_allclose(alpha, tiled, atol=2e-7, rtol=2e-6)
    # Source-space paint must differ from a naive unwarped circle.
    naive = db.stroke_alpha(brush(points=[[51, 40]], flow=1, opacity=1, rect=[43, 30, 60, 51], feather=3), (0, 0, *size), size)
    assert np.max(np.abs(alpha-naive)) > .1
    # A later geometry change moves this captured source field, not the log.
    saved = deepcopy(stroke)
    later = shape(); later["strokes"][0]["dx"] = -.025
    moved = geometry.render_region(alpha, (0, 0, *size), later)
    assert np.max(np.abs(moved-alpha)) > .02
    assert stroke == saved


def test_native_proxy_shared_samples_and_tiles_match_exactly():
    size, proxy = (101, 81), (51, 41)
    strokes = [db.capture_stroke(brush(points=[[9, 12], [91, 67]], pressure=True), size, shape()),
               db.capture_stroke(brush(mode="burn", rect=[35, 31, 77, 63], feather=4), size)]
    full = db.gray_region((0, 0, *size), strokes, size)
    small = db.gray_region((0, 0, *proxy), strokes, size, render_size=proxy)
    np.testing.assert_allclose(small, full[::2, ::2], atol=2e-7)
    tiled = stitched(*proxy, (), lambda b: db.gray_region(b, strokes, size, render_size=proxy))
    np.testing.assert_allclose(small, tiled, atol=2e-7)


def test_rectangle_scope_is_explicit_and_feathers_inward():
    stroke = brush(flow=1, opacity=1, hardness=1, radius=40, rect=[40, 30, 60, 50], feather=4)
    alpha = db.stroke_alpha(stroke, (0, 0, 101, 81), (101, 81))
    assert not alpha[:, :40].any() and not alpha[:, 60:].any()
    assert not alpha[:30].any() and not alpha[50:].any()
    assert 0 == alpha[39, 40] < alpha[39, 41] < alpha[39, 42] < alpha[39, 44] == 1
    assert db.stroke_alpha(brush(flow=1), (0, 0, 101, 81), (101, 81))[39, 39] > 0


def test_cache_uses_only_new_stroke_and_does_not_expose_mutable_storage(monkeypatch):
    size, bounds = (101, 81), (0, 0, 101, 81)
    first = brush()
    expected = db.gray_region(bounds, [first], size)
    expected[:] = 0
    assert db.gray_region(bounds, [first], size).min() == .5
    calls = []
    original = db._alpha
    def tracked(*args):
        calls.append(args[0]["mode"])
        return original(*args)
    monkeypatch.setattr(db, "_alpha", tracked)
    db.gray_region(bounds, [first, brush(mode="burn")], size)
    assert calls == ["burn"]
    db.configure_cache(40000)
    for n in range(4):
        db.gray_region(bounds, [brush(points=[[40+n, 39]])], size)
    assert db.cache_info()["bytes"] <= 40000
    db.configure_cache(0)
    db.gray_region(bounds, [first], size)
    assert db.cache_info()["bytes"] == 0


@pytest.mark.parametrize("values", [{"mode": "ev"}, {"radius": True}, {"flow": float("nan")},
                                   {"points": []}, {"points": [[1, 2, 2]]}, {"pressure": .5},
                                   {"mapping": {}}, {"rect": [4, 3, 2, 1]},
                                   {"radius": .25, "points": [[0, 0], [100000, 100000]]}])
def test_invalid_or_unbounded_gestures_fail(values):
    with pytest.raises(ValueError):
        db.validate_stroke(brush(**values))


def test_invalid_state_size_record_and_image_fail_clearly():
    for state in ({"strokes": ["../file"]}, {"strokes": ["a", "a"]}, {"enabled": 1}, {"strokes": [{}]}):
        with pytest.raises(ValueError):
            db.validate_settings(state)
    with pytest.raises(ValueError):
        db.capture_stroke(brush(points=[[-100, 0]]), (101, 81))
    record = db.capture_stroke(brush(), (101, 81))
    with pytest.raises(ValueError):
        db.gray_region((0, 0, 51, 41), [record], (51, 41))
    with pytest.raises(ValueError):
        db.blend_gray(picture().astype(np.uint8), np.full((81, 101), .5))
    with pytest.raises(ValueError):
        db.blend_gray(-picture(), np.full((81, 101), .5))
