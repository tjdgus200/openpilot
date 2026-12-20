"""Check the optional display icon kernels with the existing ABI-3 loader."""
import ast
import ctypes as C
from functools import lru_cache
from pathlib import Path
import random
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from openpilot.common import pv5_fast


def bounds_reference(pixels, width, height):
    min_x, min_y, max_x, max_y = width, height, -1, -1
    for y in range(height):
        for x in range(width):
            if int(pixels[(y * width + x) * 4 + 3]) <= 8:
                continue
            min_x, min_y = min(min_x, x), min(min_y, y)
            max_x, max_y = max(max_x, x), max(max_y, y)
    return min_x, min_y, max_x, max_y


def recolor_reference(pixels, color):
    for i in range(0, len(pixels), 4):
        alpha = int(pixels[i + 3])
        if alpha == 0:
            continue
        red, green, blue = int(pixels[i]), int(pixels[i + 1]), int(pixels[i + 2])
        if red >= 220 and green >= 220 and blue >= 220:
            pixels[i], pixels[i + 1], pixels[i + 2] = color


def renderer_helpers():
    # Test the real FFI wrappers without starting Raylib or loading GPU dependencies.
    path = ROOT / 'openpilot/selfdrive/carrot/cluster/cluster_renderer.py'
    module = ast.parse(path.read_bytes())
    names = {'set_pv5_display_rust', '_pv5_display_kernels',
             '_pv5_display_alpha_bounds', '_pv5_display_recolor'}
    functions = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in names]
    ffi = SimpleNamespace(cast=lambda _kind, pointer: pointer)
    rl = SimpleNamespace(ffi=ffi, PixelFormat=SimpleNamespace(PIXELFORMAT_UNCOMPRESSED_R8G8B8A8=7))
    namespace = {'rl': rl, 'lru_cache': lru_cache, '_pv5_display_rust': None}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace


def rgba(width, height, pixels):
    return SimpleNamespace(data=C.addressof(pixels), width=width, height=height, format=7)


class DisplayIconTests(unittest.TestCase):
    def setUp(self):
        self.ops = renderer_helpers()

    def test_disabled_and_missing_symbols_fall_back_without_mutation(self):
        pixels = (C.c_uint8 * 4)(255, 255, 255, 255)
        image = rgba(1, 1, pixels)
        self.ops['set_pv5_display_rust'](False)
        with patch.object(pv5_fast, 'bind', side_effect=AssertionError('loaded while off')):
            self.assertIsNone(self.ops['_pv5_display_alpha_bounds'](image))
            self.assertFalse(self.ops['_pv5_display_recolor'](image, (1, 2, 3)))
        self.ops['set_pv5_display_rust'](True)
        with patch.object(pv5_fast, 'bind', return_value=None):
            self.assertIsNone(self.ops['_pv5_display_alpha_bounds'](image))
            self.assertFalse(self.ops['_pv5_display_recolor'](image, (1, 2, 3)))
        self.assertEqual(bytes(pixels), b'\xff' * 4)

    def enable_native(self):
        bounds, recolor = self.ops['_pv5_display_kernels'](False)
        if bounds is None or recolor is None:
            self.skipTest('new display symbols are unavailable')
        return bounds, recolor

    def test_host_session_loads_packaged_only_and_resets_on_disconnect(self):
        self.enable_native()
        library = pv5_fast._library()
        pixels = (C.c_uint8 * 4)(255, 255, 255, 255)
        image = rgba(1, 1, pixels)
        self.ops['set_pv5_display_rust'](True)
        with patch.object(pv5_fast, 'packaged', return_value=library) as packaged:
            self.assertEqual(self.ops['_pv5_display_alpha_bounds'](image), (0, 0, 0, 0))
            self.assertTrue(self.ops['_pv5_display_recolor'](image, (1, 2, 3)))
            self.assertEqual(packaged.call_count, 2)
        self.ops['set_pv5_display_rust'](False)
        self.assertIsNone(self.ops['_pv5_display_alpha_bounds'](image))
        self.assertFalse(self.ops['_pv5_display_recolor'](image, (4, 5, 6)))
        self.assertEqual(bytes(pixels), bytes((1, 2, 3, 255)))

    def test_bounds_including_empty_threshold_and_last_pixel(self):
        self.enable_native()
        rng = random.Random(1218)
        for w, h in ((1, 1), (1, 17), (17, 1), (33, 9), (256, 256)):
            for mode in range(4):
                pixels = (C.c_uint8 * (w*h*4))()
                if mode == 1:
                    pixels[-1] = 8
                elif mode == 2:
                    pixels[-1] = 9
                elif mode == 3:
                    for _ in range(30):
                        pixels[4*rng.randrange(w*h)+3] = rng.randint(1, 255)
                self.assertEqual(self.ops['_pv5_display_alpha_bounds'](rgba(w, h, pixels)),
                                 bounds_reference(pixels, w, h))

    def test_recolor_exact_bytes_near_white_and_alpha(self):
        self.enable_native()
        rng = random.Random(1218)
        raw = bytes(rng.randrange(216, 256) for _ in range(128*128*4 - 32))
        for alpha in (0, 1, 8, 255):
            raw += bytes((219, 255, 255, alpha, 220, 220, 220, alpha))
        ref = bytearray(raw)
        color = (20, 188, 104)
        recolor_reference(ref, color)
        pixels = (C.c_uint8 * len(raw)).from_buffer_copy(raw)
        self.assertTrue(self.ops['_pv5_display_recolor'](rgba(128, 128, pixels), color))
        self.assertEqual(bytes(pixels), bytes(ref))

    def test_native_rejects_invalid_spans_before_writing(self):
        bounds, recolor = self.enable_native()
        pixels = (C.c_uint8 * 4)(255, 255, 255, 255)
        out = (C.c_uint32 * 4)(99, 99, 99, 99)
        for pointer, size, w, h in ((None, 4, 1, 1), (pixels, 3, 1, 1),
                                    (pixels, 4, 0, 1), (pixels, 4, 2**32-1, 2**32-1)):
            self.assertEqual(bounds(pointer, size, w, h, out), -1)
        for pointer, size in ((None, 4), (pixels, 0), (pixels, 3), (pixels, 2**32)):
            self.assertEqual(recolor(pointer, size, 1, 2, 3), -1)
        self.assertEqual(tuple(out), (99, 99, 99, 99))
        self.assertEqual(bytes(pixels), b'\xff' * 4)


if __name__ == '__main__':
    unittest.main()
