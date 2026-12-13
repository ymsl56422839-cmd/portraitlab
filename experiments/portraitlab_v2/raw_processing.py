"""High precision source IO and bounded RAW development.

SPDX-License-Identifier: AGPL-3.0-only
The working array is float32 linear-sRGB in [0, 1], not unbounded scene HDR.
LibRaw develops RAW to 16-bit linear-sRGB; the original RAW remains the master.
Model/browser proxies are explicitly separate 8-bit sRGB arrays.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib
import io
import json
import math
import os
from pathlib import Path
import struct
import sys
import tempfile

import cv2
import numpy as np
from PIL import Image, ImageCms, ImageOps

PIPELINE_VERSION = 'raw-linear-srgb-1'
MAX_PIXELS = 80_000_000
MAX_FILE_BYTES = 512 * 1024 * 1024
RAW_EXTENSIONS = frozenset(('.3fr', '.arw', '.cr2', '.cr3', '.crw', '.dcr', '.dng',
    '.erf', '.fff', '.iiq', '.kdc', '.mef', '.mos', '.mrw', '.nef', '.nrw', '.orf',
    '.pef', '.raf', '.raw', '.rw2', '.rwl', '.sr2', '.srf', '.srw', '.x3f'))
RASTER_EXTENSIONS = frozenset(('.jpg', '.jpeg', '.png', '.tif', '.tiff', '.webp'))
SRGB_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
DEFAULT_RECIPE = {'schema': 1, 'white_balance': 'camera', 'temperature': 6500.,
    'tint': 0., 'sample_rgb': [1., 1., 1.], 'exposure': 0., 'highlights': 0.,
    'shadows': 0., 'blacks': 0., 'whites': 0., 'highlight_mode': 'blend'}
DEVELOP_SCHEMA = {
    'temperature': {'label': '色温', 'min': 2000, 'max': 12000, 'default': 6500, 'unit': 'K'},
    'tint': {'label': '色调', 'min': -100, 'max': 100, 'default': 0, 'unit': ''},
    'exposure': {'label': '曝光', 'min': -5, 'max': 5, 'default': 0, 'unit': 'EV'},
    'highlights': {'label': '高光', 'min': -1, 'max': 1, 'default': 0, 'unit': 'percent'},
    'shadows': {'label': '阴影', 'min': -1, 'max': 1, 'default': 0, 'unit': 'percent'},
    'blacks': {'label': '黑场', 'min': -1, 'max': 1, 'default': 0, 'unit': 'percent'},
    'whites': {'label': '白场', 'min': -1, 'max': 1, 'default': 0, 'unit': 'percent'},
}
LUMA = np.array([.2126, .7152, .0722], dtype=np.float32)


@dataclass
class DecodedSource:
    linear: np.ndarray
    proxy: np.ndarray
    metadata: dict
    recipe: dict
    is_raw: bool


def _dependency(name):
    """Load an explicitly configured dependency directory; never install/download."""
    try:
        return importlib.import_module(name)
    except ImportError as original:
        configured = os.environ.get('PORTRAITLAB_RAW_DEPENDENCIES')
        if configured:
            directory = Path(configured).expanduser().resolve()
            if not directory.is_dir():
                raise ValueError('RAW 运行组件目录不存在。') from original
            if str(directory) not in sys.path:
                sys.path.insert(0, str(directory))
            importlib.invalidate_caches()
            try:
                return importlib.import_module(name)
            except ImportError as error:
                raise ValueError(f'{name} 运行组件未能加载，请检查完整软件包。') from error
        raise ValueError(f'缺少 {name} 运行组件，请使用包含 RAW 组件的完整软件包。') from original


def runtime_status():
    result = {'ready': False, 'rawpy': None, 'libraw': None, 'tifffile': None}
    try:
        rawpy, tifffile = _dependency('rawpy'), _dependency('tifffile')
        result.update(ready=True, rawpy=rawpy.__version__,
            libraw='.'.join(map(str, rawpy.libraw_version)), tifffile=tifffile.__version__,
            message='RAW 解码与高位深 TIFF 组件已就绪。')
    except (ValueError, OSError) as error:
        result['message'] = str(error)
    return result


def _number(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(name + '须为有限数值。')
    if not low <= value <= high:
        raise ValueError(f'{name}须在 {low:g}～{high:g} 之间。')
    return float(value)


def validate_recipe(value=None):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(DEFAULT_RECIPE):
        raise ValueError('显影参数包含未知项目。')
    result = {**DEFAULT_RECIPE, 'sample_rgb': list(DEFAULT_RECIPE['sample_rgb']), **value}
    if type(result['schema']) is not int or result['schema'] != 1:
        raise ValueError('显影参数版本不受支持。')
    if result['white_balance'] not in ('camera', 'auto', 'custom', 'sample'):
        raise ValueError('白平衡模式无效。')
    if result['highlight_mode'] not in ('clip', 'blend', 'reconstruct'):
        raise ValueError('高光恢复模式无效。')
    for key, spec in DEVELOP_SCHEMA.items():
        result[key] = _number(result[key], spec['min'], spec['max'], spec['label'])
    sample = result['sample_rgb']
    if not isinstance(sample, (list, tuple)) or len(sample) != 3:
        raise ValueError('白平衡取样须包含三个线性 RGB 数值。')
    result['sample_rgb'] = [_number(x, 0, 1, '白平衡取样') for x in sample]
    if result['white_balance'] == 'sample' and (min(result['sample_rgb']) < .002 or max(result['sample_rgb']) > .98):
        raise ValueError('请在未过曝、具有足够亮度的中性区域取样。')
    return result


def srgb_to_linear(value):
    value = np.asarray(value, dtype=np.float32)
    return np.where(value <= .04045, value / 12.92,
        ((np.maximum(value, 0) + .055) / 1.055) ** 2.4).astype(np.float32)


def linear_to_srgb(value):
    value = np.clip(np.asarray(value, dtype=np.float32), 0, 1)
    return np.where(value <= .0031308, value * 12.92,
        1.055 * np.power(value, 1 / 2.4) - .055).astype(np.float32)


def to_proxy(linear):
    result = np.empty(linear.shape, dtype=np.uint8)
    for top in range(0, linear.shape[0], 128):
        result[top:top + 128] = np.rint(linear_to_srgb(linear[top:top + 128]) * 255).astype(np.uint8)
    return result


def _check_dimensions(width, height, max_pixels=MAX_PIXELS):
    if min(width, height) < 16 or width * height > max_pixels:
        raise ValueError(f'图片须至少 16×16，最多 {max_pixels // 1_000_000} 百万像素。')


def _linear_array(value, *, allow_extended=False):
    if not isinstance(value, np.ndarray) or value.dtype != np.float32 or value.ndim != 3 or value.shape[2] != 3:
        raise ValueError('工作底图须为 float32 线性 RGB。')
    if not value.size:
        raise ValueError('工作底图不能为空。')
    for top in range(0, value.shape[0], 256):
        block = value[top:top + 256]
        if not np.isfinite(block).all():
            raise ValueError('工作底图包含无效数值。')
        if np.min(block) < 0 or (not allow_extended and np.max(block) > 1):
            raise ValueError('当前显影底图只支持 0～1 线性 sRGB，不接受未映射 HDR。')
    return value


def _temperature_rgb(kelvin):
    """Planckian chromaticity approximation; no proprietary camera profile claims."""
    t = float(kelvin)
    x = ((-.2661239e9/t**3 - .2343580e6/t**2 + .8776956e3/t + .179910)
         if t <= 4000 else (-3.0258469e9/t**3 + 2.1070379e6/t**2 + .2226347e3/t + .240390))
    if t <= 2222:
        y = -1.1063814*x**3 - 1.34811020*x*x + 2.18555832*x - .20219683
    elif t <= 4000:
        y = -.9549476*x**3 - 1.37418593*x*x + 2.09137015*x - .16748867
    else:
        y = 3.0817580*x**3 - 5.87338670*x*x + 3.75112997*x - .37001483
    xyz = np.array([x/y, 1., (1-x-y)/y], np.float64)
    rgb = np.array([[3.2404542, -1.5371385, -.4985314], [-.969266, 1.8760108, .041556],
                    [.0556434, -.2040259, 1.0572252]]) @ xyz
    return np.maximum(rgb / max(rgb[1], .01), .03)


def _temperature_gains(recipe):
    gains = _temperature_rgb(6500) / _temperature_rgb(recipe['temperature'])
    gains[1] *= 2 ** (-recipe['tint'] / 150.)
    return (gains / max(gains[1], .001)).astype(np.float32)


def apply_develop(linear, recipe=None, *, white_balance_applied=False):
    """Floating-point post development; signed tone controls do not invent RAW detail."""
    source = _linear_array(linear)
    recipe = validate_recipe(recipe)
    output = source.copy()
    gains = np.ones(3, dtype=np.float32)
    if not white_balance_applied:
        mode = recipe['white_balance']
        if mode == 'custom':
            gains = _temperature_gains(recipe)
        elif mode == 'auto':
            thumb = output[::max(1, output.shape[0] // 512), ::max(1, output.shape[1] // 512)]
            valid = (thumb.min(-1) > .015) & (thumb.max(-1) < .85)
            if np.count_nonzero(valid) >= 16:
                mean = thumb[valid].mean(0)
                gains = np.clip(float(np.mean(mean)) / np.maximum(mean, .01), .25, 4)
        elif mode == 'sample':
            sample = np.asarray(recipe['sample_rgb'], np.float32)
            gains = np.clip(float(sample @ LUMA) / sample, .1, 10)
    for top in range(0, output.shape[0], 128):
        block = output[top:top + 128]
        block *= gains
        block *= 2 ** recipe['exposure']
        bounded = np.clip(block @ LUMA, 0, 1)
        # Exposure-weighted masks change luminance while preserving channel ratios.
        ev = recipe['shadows'] * (1 - bounded) ** 3 + recipe['highlights'] * bounded ** 3
        block *= np.exp2(ev)[..., None]
        if recipe['blacks']:
            block += (recipe['blacks'] * .05 * (1 - bounded) ** 4)[..., None]
        if recipe['whites']:
            block += (recipe['whites'] * .25 * bounded ** 4)[..., None]
        np.clip(block, 0, 1, out=block)
    return np.ascontiguousarray(output, dtype=np.float32)


def _icc_curve(data, values):
    kind = data[:4]
    if kind == b'curv':
        count = struct.unpack_from('>I', data, 8)[0]
        if count == 0:
            return values
        if count == 1:
            return np.power(values, struct.unpack_from('>H', data, 12)[0] / 256.)
        if count > 65536 or len(data) < 12 + 2 * count:
            raise ValueError('ICC 色调曲线不完整。')
        table = np.frombuffer(data, '>u2', count=count, offset=12).astype(np.float64) / 65535
        return np.interp(values, np.linspace(0, 1, count), table)
    if kind == b'para':
        form = struct.unpack_from('>H', data, 8)[0]
        counts = {0: 1, 1: 3, 2: 4, 3: 5, 4: 7}
        if form not in counts or len(data) < 12 + counts[form] * 4:
            raise ValueError('ICC 参数曲线不受支持。')
        p = [v / 65536 for v in struct.unpack_from('>' + 'i' * counts[form], data, 12)]
        g = p[0]
        if form == 0:
            return values ** g
        a, b = p[1:3]
        if a <= 0:
            raise ValueError('ICC 参数曲线无效。')
        upper = np.maximum(a * values + b, 0) ** g
        if form == 1:
            return np.where(values >= -b/a, upper, 0)
        if form == 2:
            return np.where(values >= -b/a, upper + p[3], p[3])
        c, d = p[3:5]
        if form == 3:
            return np.where(values >= d, upper, c*values)
        return np.where(values >= d, upper + p[5], c*values + p[6])
    raise ValueError('高位深输入使用了暂不支持的 ICC 曲线。')


def _icc_to_linear(encoded, profile):
    """Float ICC matrix/shaper transform; never route 16-bit RGB through Pillow RGB8."""
    if not profile:
        return srgb_to_linear(encoded), 'sRGB (untagged input assumed sRGB)'
    data = bytes(profile)
    if len(data) < 132 or len(data) > 4 * 1024 * 1024 or data[36:40] != b'acsp':
        raise ValueError('输入 ICC 配置不完整。')
    count = struct.unpack_from('>I', data, 128)[0]
    if count > 4096 or 132 + count * 12 > len(data):
        raise ValueError('输入 ICC 配置无效。')
    tags = {}
    for i in range(count):
        tag, offset, length = struct.unpack_from('>4sII', data, 132 + 12*i)
        if offset + length > len(data) or length < 8:
            raise ValueError('输入 ICC 标签超出文件范围。')
        tags[tag] = data[offset:offset+length]
    if data[16:20] != b'RGB ' or data[20:24] != b'XYZ ' or not all(k in tags for k in
            (b'rXYZ', b'gXYZ', b'bXYZ', b'rTRC', b'gTRC', b'bTRC')) or any(k in tags for k in (b'A2B0', b'A2B1')):
        raise ValueError('当前高位深导入支持 RGB 矩阵型 ICC；请先转换为 16 位 sRGB TIFF。')
    # Our output profile has exact sRGB primaries/transfer; avoid quantized ICC PCS
    # roundtrip error. Compare the entire tag payload, never just a profile name.
    if data[128:] == SRGB_PROFILE[128:]:
        return srgb_to_linear(encoded), 'embedded canonical sRGB → linear sRGB'
    columns = []
    for name in (b'rXYZ', b'gXYZ', b'bXYZ'):
        tag = tags[name]
        if tag[:4] != b'XYZ ' or len(tag) < 20:
            raise ValueError('ICC 颜色矩阵无效。')
        columns.append([v/65536 for v in struct.unpack_from('>iii', tag, 8)])
    matrix = np.array(columns, np.float64).T
    d50_to_d65 = np.array([[.9555766, -.0230393, .0631636], [-.0282895, 1.0099416, .0210077],
                          [.0122982, -.0204830, 1.3299098]])
    xyz_to_srgb = np.array([[3.2404542, -1.5371385, -.4985314], [-.969266, 1.8760108, .041556],
                           [.0556434, -.2040259, 1.0572252]])
    transform = xyz_to_srgb @ d50_to_d65 @ matrix
    result = np.empty_like(encoded, dtype=np.float32)
    # Bound intermediate allocations on large images; each row block remains high precision.
    for top in range(0, encoded.shape[0], 256):
        block = encoded[top:top+256]
        channels = np.stack([_icc_curve(tags[tag], block[..., i]) for i, tag in
                             enumerate((b'rTRC', b'gTRC', b'bTRC'))], axis=-1)
        result[top:top+256] = np.clip(channels @ transform.T, 0, 1)
    return result, 'ICC RGB matrix/shaper → linear sRGB (out-of-gamut clipped)'


def _orient(array, orientation):
    if orientation == 2: array = np.fliplr(array)
    elif orientation == 3: array = np.flip(array, (0, 1))
    elif orientation == 4: array = np.flipud(array)
    elif orientation == 5: array = np.swapaxes(array, 0, 1)
    elif orientation == 6: array = np.rot90(array, -1)
    elif orientation == 7: array = np.flip(np.swapaxes(array, 0, 1), (0, 1))
    elif orientation == 8: array = np.rot90(array, 1)
    return np.ascontiguousarray(array)


def _raster(path, max_pixels):
    with Image.open(path) as image:
        if image.format not in ('JPEG', 'PNG', 'TIFF', 'WEBP') or getattr(image, 'n_frames', 1) != 1:
            raise ValueError('只接受单帧 JPEG、PNG、TIFF、WebP 或受支持的 RAW。')
        _check_dimensions(*image.size, max_pixels)
        format_name = image.format
        orientation = int(image.getexif().get(274, 1))
        profile = image.info.get('icc_profile')
        bits = image.tag_v2.get(258, (8,)) if format_name == 'TIFF' else (16 if image.mode in ('I;16', 'I;16B', 'I') else 8,)
        if not isinstance(bits, (tuple, list)): bits = (bits,)
        if format_name == 'PNG':
            with path.open('rb') as stream:
                header = stream.read(26)
            bits = (header[24],)
        if max(bits) <= 8:
            transformed = ImageOps.exif_transpose(image)
            if profile:
                try:
                    transformed = ImageCms.profileToProfile(transformed, ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                        ImageCms.createProfile('sRGB'), outputMode='RGB')
                except (ImageCms.PyCMSError, OSError, ValueError) as error:
                    raise ValueError('无法按输入 ICC 配置转换颜色。') from error
            encoded = np.asarray(transformed.convert('RGB'), dtype=np.float32) / 255
            return srgb_to_linear(encoded), {'format': format_name, 'source_bits': 8,
                'color_conversion': 'Pillow/LittleCMS → sRGB' if profile else 'untagged input assumed sRGB'}
    if format_name == 'TIFF':
        tifffile = _dependency('tifffile')
        with tifffile.TiffFile(path) as tif:
            if len(tif.pages) != 1:
                raise ValueError('只支持单页 TIFF。')
            page = tif.pages[0]
            if int(page.photometric) not in (0, 1, 2):
                raise ValueError('高位深 TIFF 须为 RGB 或灰度，请先转换为 16 位 sRGB TIFF。')
            if page.compression not in (1,):
                # Optional imagecodecs is deliberately not silently required.
                try: array = page.asarray()
                except Exception as error:
                    raise ValueError('此高位深 TIFF 压缩方式需要额外解码器，请另存为未压缩 16 位 TIFF。') from error
            else: array = page.asarray()
            if int(page.photometric) == 0 and array.dtype == np.uint16:
                array = 65535 - array
            if page.planarconfig == 2 and array.ndim == 3:
                array = np.moveaxis(array, 0, -1)
            tag = page.tags.get(34675)
            profile = bytes(tag.value) if tag else profile
            orientation = int(page.tags.get(274).value) if 274 in page.tags else orientation
    else:
        array = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_UNCHANGED)
        if array is None:
            raise ValueError('无法解码高位深 PNG。')
        if array.ndim == 3:
            array = array[..., [2, 1, 0]]
    if array.dtype != np.uint16 or array.ndim not in (2, 3):
        raise ValueError('当前高位深栅格输入支持 16 位整数 RGB／灰度，不支持浮点或调色板 TIFF。')
    if array.ndim == 2:
        array = np.repeat(array[..., None], 3, axis=-1)
    elif array.shape[2] in (3, 4):
        array = array[..., :3]
    else:
        raise ValueError('高位深输入须为 RGB 或灰度图。')
    array = _orient(array, orientation)
    linear, conversion = _icc_to_linear(array.astype(np.float32) / 65535, profile)
    return linear, {'format': format_name, 'source_bits': 16, 'color_conversion': conversion}


def _raw(path, recipe, max_pixels):
    rawpy = _dependency('rawpy')
    raw = rawpy.RawPy()
    try:
        # Python opens Unicode paths; LibRaw sees a byte buffer, not an ANSI filename.
        with path.open('rb') as stream:
            raw.open_buffer(stream)
        sizes = raw.sizes
        _check_dimensions(int(sizes.width), int(sizes.height), max_pixels)
        if int(sizes.raw_width) * int(sizes.raw_height) > max_pixels * 1.3:
            raise ValueError('RAW 传感器尺寸超出当前内存限制。')
        raw.unpack()
        mode = recipe['white_balance']
        options = dict(output_bps=16, gamma=(1, 1), no_auto_bright=True,
            output_color=rawpy.ColorSpace.sRGB, use_camera_wb=mode in ('camera', 'sample'),
            use_auto_wb=mode == 'auto', highlight_mode={'clip': rawpy.HighlightMode.Clip,
                'blend': rawpy.HighlightMode.Blend, 'reconstruct': rawpy.HighlightMode.ReconstructDefault}[recipe['highlight_mode']])
        if mode == 'custom':
            daylight = np.asarray(raw.daylight_whitebalance, np.float64)
            if len(daylight) != 4 or min(daylight[:3]) <= 0 or not np.isfinite(daylight).all():
                daylight = np.asarray(raw.camera_whitebalance, np.float64)
            if len(daylight) != 4 or min(daylight[:3]) <= 0 or not np.isfinite(daylight).all():
                raise ValueError('此 RAW 缺少有效白平衡系数，请选择自动白平衡。')
            gains = _temperature_gains(recipe)
            daylight[:3] *= gains
            daylight[3] = daylight[1] if daylight[3] <= 0 else daylight[3] * gains[1]
            options['user_wb'] = list(daylight / daylight[1])
        metadata = {'format': path.suffix.upper().lstrip('.'), 'source_bits': 'sensor RAW',
            'decoder': 'rawpy ' + rawpy.__version__, 'libraw': '.'.join(map(str, rawpy.libraw_version)),
            'sensor_size': [int(sizes.raw_width), int(sizes.raw_height)],
            'camera_white_balance': [float(v) for v in raw.camera_whitebalance],
            'daylight_white_balance': [float(v) for v in raw.daylight_whitebalance],
            'sensor_black_levels': [int(v) for v in raw.black_level_per_channel],
            'sensor_white_level': int(raw.white_level), 'color_conversion': 'LibRaw → 16-bit linear sRGB',
            'development_note': '基础 LibRaw 显影；自定义色温采用日光系数近似，不含 DCP 双光源配置。'}
        decoded = raw.postprocess(**options)
        if decoded.dtype != np.uint16 or decoded.ndim != 3 or decoded.shape[2] != 3:
            raise ValueError('RAW 解码器未返回预期的 16 位 RGB。')
        _check_dimensions(decoded.shape[1], decoded.shape[0], max_pixels)
        linear = decoded.astype(np.float32) / 65535
        return linear, metadata
    except (ValueError, OSError):
        raise
    except Exception as error:
        raise ValueError('无法解码此 RAW：文件可能损坏，或当前解码器不支持该相机／压缩方式。' +
                         ' (' + type(error).__name__ + ')') from error
    finally:
        raw.close()


def decode_source(path, recipe=None, *, max_pixels=MAX_PIXELS):
    path = Path(path)
    recipe = validate_recipe(recipe)
    if type(max_pixels) is not int or not 256 <= max_pixels <= MAX_PIXELS:
        raise ValueError('像素限制须为 256～80000000 的整数。')
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError('原始照片不存在或为空。')
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError('单张原始照片最多支持 512 MiB。')
    is_raw = path.suffix.lower() in RAW_EXTENSIONS
    if not is_raw and path.suffix.lower() not in RASTER_EXTENSIONS:
        raise ValueError('照片格式不受支持。')
    try:
        linear, metadata = _raw(path, recipe, max_pixels) if is_raw else _raster(path, max_pixels)
    except (ValueError, FileNotFoundError, PermissionError):
        raise
    except Exception as error:
        raise ValueError('照片内容无法读取，可能已损坏或格式不受支持。') from error
    linear = apply_develop(linear, recipe,
        white_balance_applied=is_raw and recipe['white_balance'] != 'sample')
    metadata.update(width=linear.shape[1], height=linear.shape[0], is_raw=is_raw,
        working_space='linear-sRGB', working_dtype='float32', working_range=[0, 1],
        scene_hdr=False, pipeline=PIPELINE_VERSION)
    return DecodedSource(linear, to_proxy(linear), metadata, recipe, is_raw)


def source_fingerprint(path, recipe=None):
    with Path(path).open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    recipe = validate_recipe(recipe)
    version = runtime_status() if Path(path).suffix.lower() in RAW_EXTENSIONS else {'decoder': 'raster'}
    serialized = json.dumps({'source': digest, 'recipe': recipe, 'pipeline': PIPELINE_VERSION,
        'decoder': version, 'space': 'linear-sRGB'}, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(serialized).hexdigest()


def encode_image(linear, format='png', quality=95):
    linear = _linear_array(linear, allow_extended=True)
    format = format.lower()
    stream = io.BytesIO()
    if format in ('png', 'jpeg', 'jpg'):
        options = {'icc_profile': SRGB_PROFILE}
        if format in ('jpeg', 'jpg'):
            quality = int(_number(quality, 1, 100, 'JPEG 品质'))
            options.update(quality=quality, subsampling=0)
        else:
            options['compress_level'] = 3
        Image.fromarray(to_proxy(linear)).save(stream, format='JPEG' if format in ('jpeg', 'jpg') else 'PNG', **options)
    elif format in ('tiff16', 'tiff', 'tif'):
        tifffile = _dependency('tifffile')
        encoded = np.rint(linear_to_srgb(linear) * 65535).clip(0, 65535).astype(np.uint16)
        tifffile.imwrite(stream, encoded, photometric='rgb', metadata=None, compression=None,
            extratags=[(34675, 'B', len(SRGB_PROFILE), SRGB_PROFILE, False)])
    else:
        raise ValueError('导出格式须为 PNG、JPEG 或 16 位 TIFF。')
    return stream.getvalue()


def write_image(path, linear, format='png', quality=95):
    path = Path(path)
    format = format.lower()
    linear = _linear_array(linear, allow_extended=True)
    is_tiff = format in ('tiff16', 'tiff', 'tif')
    is_jpeg = format in ('jpeg', 'jpg')
    if not is_tiff and not is_jpeg and format != 'png':
        raise ValueError('导出格式须为 PNG、JPEG 或 16 位 TIFF。')
    if is_jpeg:
        quality = int(_number(quality, 1, 100, 'JPEG 品质'))
    path.parent.mkdir(parents=True, exist_ok=True)
    # The caller controls the destination and ownership; no original-file overwrite logic here.
    descriptor, name = tempfile.mkstemp(prefix='.' + path.name + '-', suffix='.part', dir=path.parent)
    os.close(descriptor)
    temporary = Path(name)
    scratch = None
    mapped = None
    try:
        if is_tiff:
            mapped = _dependency('tifffile').memmap(temporary, shape=linear.shape, dtype=np.uint16,
                photometric='rgb', metadata=None, compression=None,
                extratags=[(34675, 'B', len(SRGB_PROFILE), SRGB_PROFILE, False)])
        else:
            descriptor, name = tempfile.mkstemp(prefix='.' + path.name + '-', suffix='.rgb', dir=path.parent)
            os.close(descriptor)
            scratch = Path(name)
            mapped = np.memmap(scratch, mode='w+', dtype=np.uint8, shape=linear.shape)
        scale = 65535 if is_tiff else 255
        for top in range(0, linear.shape[0], 128):
            mapped[top:top + 128] = np.rint(linear_to_srgb(linear[top:top + 128]) * scale).astype(mapped.dtype)
        mapped.flush()
        if not is_tiff:
            options = {'icc_profile': SRGB_PROFILE}
            options.update({'quality': quality, 'subsampling': 0} if is_jpeg else {'compress_level': 3})
            with Image.fromarray(mapped) as image:
                image.save(temporary, format='JPEG' if is_jpeg else 'PNG', **options)
        mapped._mmap.close()
        mapped = None
        os.replace(temporary, path)
    finally:
        if mapped is not None:
            mapped._mmap.close()
        temporary.unlink(missing_ok=True)
        if scratch is not None:
            scratch.unlink(missing_ok=True)
    return {'format': 'tiff' if is_tiff else 'jpeg' if is_jpeg else 'png',
        'bit_depth': 16 if is_tiff else 8, 'color_space': 'sRGB',
        'icc_embedded': True, 'bytes': path.stat().st_size}
