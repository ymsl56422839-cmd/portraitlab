"""RAW/16-bit precision, color conversion, original preservation and worker contracts."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import cv2
import numpy as np
from PIL import Image, ImageCms
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from experiments.portraitlab_v2 import raw_processing as raw


def tif():
    try:
        return raw._dependency('tifffile')
    except ValueError:
        pytest.skip('Install optional requirements-raw.lock.txt to test 16-bit TIFF')


def ramp():
    row = np.linspace(0, 65535, 1024).astype(np.uint16)
    rgb = np.stack([row, np.roll(row, 73), np.roll(row, 311)], -1)
    return np.repeat(rgb[None], 32, 0)


@pytest.mark.parametrize('recipe', [[], {'unknown': 1}, {'schema': True},
    {'exposure': float('nan')}, {'exposure': True}, {'temperature': 1999},
    {'white_balance': 'not-a-mode'}, {'highlight_mode': 'not-a-mode'},
    {'white_balance': 'sample', 'sample_rgb': [0, .2, .2]}, {'sample_rgb': [1, 2]}])
def test_invalid_recipe_is_rejected(recipe):
    with pytest.raises(ValueError):
        raw.validate_recipe(recipe)


def test_default_recipe_is_independent():
    first = raw.validate_recipe()
    first['sample_rgb'][0] = .3
    assert raw.validate_recipe()['sample_rgb'] == [1., 1., 1.]


def test_srgb_transfer_roundtrip():
    values = np.linspace(0, 1, 8192, dtype=np.float32)
    np.testing.assert_allclose(raw.linear_to_srgb(raw.srgb_to_linear(values)), values, atol=2e-7)


def test_neutral_development_and_exposure():
    rgb = np.random.default_rng(1).uniform(.001, .48, (32, 64, 3)).astype(np.float32)
    assert np.array_equal(raw.apply_develop(rgb), rgb)
    np.testing.assert_allclose(raw.apply_develop(rgb, {'exposure': 1}), rgb * 2, atol=1e-7)
    assert raw.apply_develop(rgb, {'shadows': .5}).mean() > rgb.mean()
    assert raw.apply_develop(rgb, {'highlights': -.5}).mean() < rgb.mean()


def test_sample_white_balance_neutralizes_baseline():
    rgb = np.full((32, 32, 3), [.2, .4, .6], np.float32)
    result = raw.apply_develop(rgb, {'white_balance': 'sample', 'sample_rgb': [.2, .4, .6]})
    np.testing.assert_allclose(result[..., 0], result[..., 1], atol=1e-6)
    np.testing.assert_allclose(result[..., 2], result[..., 1], atol=1e-6)


def test_16bit_tiff_import_does_not_quantize(tmp_path):
    path = tmp_path / '高位深输入.tif'
    pixels = ramp()
    tif().imwrite(path, pixels, photometric='rgb', metadata=None)
    digest = hashlib.sha256(path.read_bytes()).digest()
    result = raw.decode_source(path)
    assert result.linear.dtype == np.float32 and result.proxy.dtype == np.uint8
    assert result.metadata['source_bits'] == 16
    assert len(np.unique(result.linear[..., 0])) == 1024
    np.testing.assert_allclose(result.linear, raw.srgb_to_linear(pixels / 65535), atol=2e-7)
    assert hashlib.sha256(path.read_bytes()).digest() == digest


def test_16bit_tiff_export_is_independently_readable(tmp_path):
    original = raw.srgb_to_linear(ramp().astype(np.float32) / 65535)
    path = tmp_path / '结果.tiff'
    metadata = raw.write_image(path, original, 'TIFF16')
    assert metadata['bit_depth'] == 16 and not path.with_suffix('.tiff.part').exists()
    with tif().TiffFile(path) as image:
        pixels = image.asarray()
        assert pixels.dtype == np.uint16 and pixels.shape == original.shape
        assert len(np.unique(pixels[..., 0])) == 1024
        assert bytes(image.pages[0].tags[34675].value) == raw.SRGB_PROFILE
    np.testing.assert_allclose(pixels, ramp(), atol=1)
    roundtrip = raw.decode_source(path)
    np.testing.assert_allclose(roundtrip.linear, original, atol=3e-4)


def test_16bit_png_import(tmp_path):
    path = tmp_path / '高位深.png'
    pixels = ramp()
    success, content = cv2.imencode('.png', pixels[..., ::-1])
    assert success
    path.write_bytes(content.tobytes())
    result = raw.decode_source(path)
    assert result.metadata['source_bits'] == 16
    np.testing.assert_allclose(result.linear, raw.srgb_to_linear(pixels / 65535), atol=2e-7)


@pytest.mark.parametrize('orientation', range(1, 9))
def test_tiff_orientation(tmp_path, orientation):
    path = tmp_path / 'orientation.tif'
    pixels = ramp()
    tif().imwrite(path, pixels, photometric='rgb', metadata=None,
        extratags=[(274, 'H', 1, orientation, False)])
    decoded = raw.decode_source(path)
    operation = {2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM, 5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_90}.get(orientation)
    oriented = np.stack([np.asarray(Image.fromarray(pixels[..., i]).transpose(operation))
        if operation is not None else pixels[..., i] for i in range(3)], -1)
    expected = raw.srgb_to_linear(oriented / 65535)
    np.testing.assert_array_equal(decoded.linear, expected)


@pytest.mark.parametrize('white_is_zero', [False, True])
def test_grayscale_tiff(tmp_path, white_is_zero):
    path = tmp_path / 'gray.tif'
    gray = ramp()[..., 0]
    tif().imwrite(path, gray, photometric='miniswhite' if white_is_zero else 'minisblack', metadata=None)
    result = raw.decode_source(path)
    expected = raw.srgb_to_linear((65535 - gray if white_is_zero else gray) / 65535)
    np.testing.assert_array_equal(result.linear[..., 0], expected)
    np.testing.assert_array_equal(result.linear[..., 0], result.linear[..., 1])


def test_unknown_corrupt_and_dimension_limit(tmp_path):
    path = tmp_path / 'image.png'
    path.write_bytes(b'not an image')
    with pytest.raises(ValueError):
        raw.decode_source(path)
    Image.new('RGB', (64, 64)).save(path)
    with pytest.raises(ValueError):
        raw.decode_source(path, max_pixels=1024)
    with pytest.raises(ValueError):
        raw.decode_source(path, max_pixels=True)
    Image.new('RGB', (15, 64)).save(path)
    with pytest.raises(ValueError):
        raw.decode_source(path)


def test_fingerprint_changes_with_recipe_and_original(tmp_path):
    path = tmp_path / 'original.png'
    Image.new('RGB', (32, 32), '#778899').save(path)
    first = raw.source_fingerprint(path)
    assert raw.source_fingerprint(path) == first
    assert raw.source_fingerprint(path, {'exposure': .2}) != first
    Image.new('RGB', (32, 32), '#8899aa').save(path)
    assert raw.source_fingerprint(path) != first


@pytest.mark.parametrize('format, expected', [('png', 'PNG'), ('jpeg', 'JPEG')])
def test_raster_export_has_srgb_profile(format, expected):
    content = raw.encode_image(np.full((32, 32, 3), .18, np.float32), format)
    with Image.open(io.BytesIO(content)) as image:
        assert image.format == expected and image.size == (32, 32)
        assert image.info['icc_profile'] == raw.SRGB_PROFILE


@pytest.mark.parametrize('format', ['png', 'jpeg', 'tiff16'])
def test_streamed_export_clips_extended_values_without_full_encoder(tmp_path, monkeypatch, format):
    def forbidden(*args, **kwargs):
        raise AssertionError('write_image must not allocate a full encoded bytes object')
    monkeypatch.setattr(raw, 'encode_image', forbidden)
    linear = np.full((32, 48, 3), 1.5, np.float32)
    path = tmp_path / ('output.' + format)
    metadata = raw.write_image(path, linear, format)
    assert metadata['icc_embedded'] is True
    if format == 'tiff16':
        assert np.all(tif().imread(path) == 65535)
    else:
        with Image.open(path) as image:
            assert np.all(np.asarray(image) == 255)
    assert set(p.name for p in tmp_path.iterdir()) == {path.name}
    linear[0, 0, 0] = np.nan
    original = path.read_bytes()
    with pytest.raises(ValueError):
        raw.write_image(path, linear, format)
    assert path.read_bytes() == original


def test_matrix_icc_float_path_agrees_with_independent_littlecms():
    # Harmless profile-description mutation avoids canonical-sRGB fast path.
    profile = raw.SRGB_PROFILE.replace(b'\x00s\x00R\x00G\x00B', b'\x00x\x00R\x00G\x00B')
    assert profile != raw.SRGB_PROFILE
    rgb = np.random.default_rng(123).integers(20, 235, (32, 32, 3), dtype=np.uint8)
    converted, note = raw._icc_to_linear(rgb.astype(np.float32) / 255, profile)
    assert 'matrix/shaper' in note
    independent = ImageCms.profileToProfile(Image.fromarray(rgb),
        ImageCms.ImageCmsProfile(io.BytesIO(profile)), ImageCms.createProfile('sRGB'), outputMode='RGB')
    np.testing.assert_allclose(raw.to_proxy(converted).astype(float), np.asarray(independent), atol=1)


def test_worker_atomic_outputs_and_stale_rejection(tmp_path):
    source = tmp_path / '原件.png'
    Image.new('RGB', (32, 48), '#758697').save(source)
    request = tmp_path / 'request.json'
    output = tmp_path / 'isolated-output'
    request.write_text(json.dumps({'source': str(source), 'output_dir': str(output)}), encoding='utf-8')
    script = Path(raw.__file__).with_name('raw_worker.py')
    run = subprocess.run([sys.executable, '-B', str(script), '--request', str(request)],
        capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr + run.stdout
    assert json.loads(run.stdout)['ok'] is True
    assert np.load(output / 'linear.npy', allow_pickle=False).dtype == np.float32
    assert np.load(output / 'proxy.npy', allow_pickle=False).dtype == np.uint8
    assert json.loads((output / 'metadata.json').read_text(encoding='utf-8'))['width'] == 32
    again = subprocess.run([sys.executable, '-B', str(script), '--request', str(request)],
        capture_output=True, text=True, timeout=30)
    assert again.returncode == 1 and json.loads(again.stdout)['ok'] is False


def test_real_raw_sample_when_provided():
    sample = os.environ.get('PORTRAITLAB_TEST_RAW_SAMPLE')
    if not sample:
        pytest.skip('Set PORTRAITLAB_TEST_RAW_SAMPLE to a local licensed camera RAW')
    digest = hashlib.sha256(Path(sample).read_bytes()).digest()
    result = raw.decode_source(sample)
    assert result.is_raw and result.linear.dtype == np.float32 and result.proxy.dtype == np.uint8
    assert result.metadata['source_bits'] == 'sensor RAW'
    assert result.linear.max() > result.linear.min()
    for mode in ('auto', 'custom', 'sample'):
        recipe = {'white_balance': mode, 'temperature': 5500}
        if mode == 'sample':
            recipe['sample_rgb'] = [.3, .35, .4]
        altered = raw.decode_source(sample, recipe)
        assert altered.linear.shape == result.linear.shape and np.isfinite(altered.linear).all()
    assert hashlib.sha256(Path(sample).read_bytes()).digest() == digest
