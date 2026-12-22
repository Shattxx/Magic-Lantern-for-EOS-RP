import subprocess
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from types import SimpleNamespace
from unittest.mock import patch
import numpy as np

import gpu_preview
import i18n

i18n.set_language("fr")  # messages checked below are the French source strings

import hdr_merge
import lecteur_crx
from lecteur_crx import (
    CAMERA_GAINS,
    REC709_FROM_CAMERA,
    CrxMlv,
    ExportCancelled,
    Frame,
    GradeSettings,
    Lut3D,
    _communicate_cancellable,
    _prefetch_export_frames,
    apply_grade,
    CINEMA_GAMUT_FROM_CAMERA,
    CODEC_PRORES,
    _white_balance_gains,
    build_ffmpeg_command,
    canon_log3,
    develop_raw,
    estimate_white_balance,
    find_hot_pixels,
    repair_defects,
    _cache_frame_count,
    _export_decode_worker_count,
    _preview_worker_count,
    gpu_look,
    preview_bayer,
)
from lensfun_optics import LensDatabase, OpticalCorrection, apply_optical_correction


def identity_cube():
    rows = ["LUT_3D_SIZE 2"]
    for blue in (0, 1):
        for green in (0, 1):
            for red in (0, 1):
                rows.append(f"{red} {green} {blue}")
    return "\n".join(rows)


class LutTests(unittest.TestCase):
    def test_identity_cube_preserves_rgb_grid(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "identity.cube"
            path.write_text(identity_cube(), encoding="utf-8")
            lut = Lut3D(path)
        grid = np.array(
            [[[0, 0, 0], [1, 0, 0]], [[0, 1, 0], [1, 1, 1]]],
            dtype=np.float32,
        )
        np.testing.assert_allclose(lut.apply(grid), grid)

    def test_cube_rejects_wrong_number_of_entries(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "broken.cube"
            path.write_text("LUT_3D_SIZE 2\n0 0 0\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "annonce 8 couleurs"):
                Lut3D(path)

    def test_identity_1d_cube_preserves_rgb(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "identity-1d.cube"
            path.write_text(
                "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n",
                encoding="utf-8",
            )
            lut = Lut3D(path)
        grid = np.array([[[0.0, 0.25, 1.0]]], dtype=np.float32)
        np.testing.assert_allclose(lut.apply(grid), grid)


class ExportTests(unittest.TestCase):
    def test_preview_worker_count_is_bounded_for_playback(self):
        self.assertEqual(_preview_worker_count(24), 10)
        self.assertEqual(_preview_worker_count(4), 2)
        self.assertEqual(_preview_worker_count(2), 1)

    def test_cache_size_follows_free_memory(self):
        gib = 1024 ** 3
        self.assertEqual(_cache_frame_count(1920, 800, 64 * gib), 762)
        self.assertLess(_cache_frame_count(1920, 800, 2 * gib), 210)
        self.assertEqual(_cache_frame_count(6240, 4160, gib // 4), 8)

    def test_export_worker_count_respects_cpu_memory_and_limit(self):
        gib = 1024 ** 3
        self.assertEqual(
            _export_decode_worker_count(1920, 1080, 30, 24, 13 * gib), 22
        )
        self.assertEqual(
            _export_decode_worker_count(6240, 4160, 30, 24, 13 * gib), 10
        )
        self.assertEqual(
            _export_decode_worker_count(6240, 4160, 30, 24, 3 * gib), 1
        )
        self.assertEqual(
            _export_decode_worker_count(1920, 1080, 30, 64, 64 * gib), 30
        )

    def test_export_frame_prefetch_develops_concurrently_in_order(self):
        class Reader:
            frames = range(5)
            width = 8
            height = 8
            black = 0
            white = 1023

            def __init__(self):
                self.active = 0
                self.maximum_active = 0
                self.lock = threading.Lock()
                self.initial_workers = 4
                self.first_batch = threading.Barrier(self.initial_workers)

            def decode(self, index, cancel_event=None):
                with self.lock:
                    self.active += 1
                    self.maximum_active = max(self.maximum_active, self.active)
                try:
                    if index < self.initial_workers:
                        self.first_batch.wait(timeout=3)
                    raw = np.full((8, 8), 128 + index * 64, dtype=np.uint16)
                    return raw, 14, index
                finally:
                    with self.lock:
                        self.active -= 1

        reader = Reader()
        with _prefetch_export_frames(
            reader, threading.Event(), None, GradeSettings(), None, 8, 8, 8,
            max_workers=reader.initial_workers,
        ) as decoded:
            frames = list(decoded)
        self.assertEqual([index for index, _ in frames], list(range(5)))
        self.assertTrue(all(rgb.shape == (8, 8, 3) for _, rgb in frames))
        self.assertEqual([int(rgb.mean()) for _, rgb in frames], sorted(
            int(rgb.mean()) for _, rgb in frames
        ))
        self.assertEqual(reader.maximum_active, reader.initial_workers)

    def test_long_subprocess_stops_when_cancelled(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        cancel_event = threading.Event()
        timer = threading.Timer(0.1, cancel_event.set)
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaises(ExportCancelled):
                _communicate_cancellable(process, cancel_event, timeout=5)
        finally:
            timer.cancel()
            timer.join()
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertLess(time.monotonic() - started, 3)
        self.assertIsNotNone(process.returncode)

    def test_development_supports_h264_and_h265_pixel_depths(self):
        raw = np.full((8, 8), 500, dtype=np.uint16)
        rgb8 = develop_raw(raw, 64, 1023, output_bits=8)
        rgb10 = develop_raw(raw, 64, 1023, output_bits=10)
        self.assertEqual(rgb8.shape, (8, 8, 3))
        self.assertEqual(rgb8.dtype, np.uint8)
        self.assertEqual(rgb10.shape, (8, 8, 3))
        self.assertEqual(rgb10.dtype, np.uint16)
        self.assertGreater(int(rgb10.max()), 1023)

    def test_grade_changes_pixels_and_hsl_is_selective(self):
        source = np.array([[[0.8, 0.15, 0.1]]], dtype=np.float32)
        baseline = apply_grade(source)
        hsl = ((0, 0, 0), (0, 0, 0), (0, 0, 0),
               (0, 0, 0), (90, 0, 0), (0, 0, 0))
        adjusted = apply_grade(source, GradeSettings(exposure=1, hsl=hsl))
        self.assertFalse(np.allclose(adjusted, baseline))
        self.assertGreater(float(adjusted.max()), float(baseline.max()))

    def test_spatial_noise_reduction_smooths_noise_and_preserves_edges(self):
        rng = np.random.default_rng(42)
        flat = np.full((64, 64, 3), 0.25, dtype=np.float32)
        noisy = np.clip(
            flat + rng.normal(0, 0.04, flat.shape).astype(np.float32), 0, 1
        )
        baseline = apply_grade(noisy)
        denoised = apply_grade(
            noisy, GradeSettings(noise_reduction=100)
        )
        self.assertLess(float(denoised.std()), float(baseline.std()))

        edge = np.zeros((32, 32, 3), dtype=np.float32)
        edge[:, 16:] = 0.8
        edge_result = apply_grade(
            edge, GradeSettings(noise_reduction=100)
        )
        self.assertGreater(
            float(edge_result[16, 16, 0] - edge_result[16, 15, 0]), 0.4
        )

        noisy_raw = np.clip(
            512 + rng.normal(0, 80, (32, 32)), 64, 1023
        ).astype(np.uint16)
        grade = GradeSettings(noise_reduction=100)
        self.assertFalse(np.array_equal(
            develop_raw(noisy_raw, 64, 1023),
            develop_raw(noisy_raw, 64, 1023, grade=grade),
        ))
        preview_before = preview_bayer(noisy_raw, 64, 1023)
        preview_after = preview_bayer(noisy_raw, 64, 1023, grade=grade)
        self.assertNotEqual(
            [preview_before.pixel(x, y) for y in range(16) for x in range(16)],
            [preview_after.pixel(x, y) for y in range(16) for x in range(16)],
        )

    @staticmethod
    def bayer(red, green, blue, size=64, black=0):
        raw = np.empty((size, size), dtype=np.uint16)
        raw[0::2, 0::2] = red + black
        raw[0::2, 1::2] = green + black
        raw[1::2, 0::2] = green + black
        raw[1::2, 1::2] = blue + black
        return raw

    def test_white_balance_picker_keeps_daylight_patch_at_6500(self):
        # The fixed camera gains (R x2, B x1.6) already render this patch grey.
        raw = self.bayer(200, 400, 250)
        temperature, tint = estimate_white_balance(raw, 0, 0.5, 0.5)
        self.assertAlmostEqual(temperature, 6500, delta=1)
        self.assertAlmostEqual(tint, 0, delta=0.5)
        with self.assertRaisesRegex(ValueError, "trop sombre"):
            estimate_white_balance(np.zeros((32, 32), dtype=np.uint16), 0, 0.5, 0.5)

    def test_white_balance_picker_renders_picked_patch_grey(self):
        black, white = 64, 1023
        # Daylight-ish, shade (bluish) and warm tungsten-like patches.
        for red, green, blue in ((300, 400, 120), (180, 400, 300), (260, 330, 200),
                                 (260, 282, 70)):
            raw = self.bayer(red, green, blue, black=black)
            # Odd click positions must not swap the Bayer channels.
            for x, y in ((0.5, 0.5), (0.27, 0.61), (0.01, 0.99)):
                temperature, tint = estimate_white_balance(raw, black, x, y, white=white)
                grade = GradeSettings(temperature=temperature, tint=tint)
                rgb = develop_raw(raw, black, white, output_bits=16, grade=grade)
                pixel = rgb[32, 32].astype(float)
                self.assertLess(
                    float(pixel.max() - pixel.min()), 0.01 * 65535,
                    f"{(red, green, blue)} at {(x, y)} -> {pixel}",
                )

    def test_white_balance_temperature_is_the_light_colour(self):
        # Like Lightroom / MLV App: warm light needs a low setting, which adds blue.
        warm = self.bayer(300, 330, 80)
        temperature, _ = estimate_white_balance(warm, 0, 0.5, 0.5)
        self.assertLess(temperature, 4000)
        tungsten = develop_raw(warm, 0, 1023, output_bits=16,
                               grade=GradeSettings(temperature=3000))
        daylight = develop_raw(warm, 0, 1023, output_bits=16, grade=GradeSettings())
        self.assertGreater(int(tungsten[4, 4, 2]), int(daylight[4, 4, 2]))
        self.assertLess(int(tungsten[4, 4, 0]), int(daylight[4, 4, 0]))

    def test_white_balance_picker_ignores_clipped_pixels(self):
        raw = self.bayer(200, 400, 250)
        raw[0:8, :] = 1023
        temperature, tint = estimate_white_balance(raw, 0, 0.5, 0.0, white=1023)
        self.assertAlmostEqual(temperature, 6500, delta=1)
        self.assertAlmostEqual(tint, 0, delta=0.5)
        with self.assertRaisesRegex(ValueError, "saturée"):
            estimate_white_balance(
                np.full((32, 32), 1023, dtype=np.uint16), 0, 0.5, 0.5, white=1023
            )

    def test_fast_rendering_matches_reference_grade(self):
        rng = np.random.default_rng(7)
        raw = rng.integers(64, 1023, (130, 96)).astype(np.uint16)
        grade = GradeSettings(
            exposure=0.3, temperature=5600, tint=8, contrast=1.15, shadows=15,
            highlights=-20, saturation=1.2, vibrance=0.2, clarity=10,
            sharpening=10, noise_reduction=20, curve=((0, 0), (0.5, 0.55), (1, 1)),
            denoiser="simple",  # the band filter; OIDN is checked in OidnTests
        )
        module = sys.modules[develop_raw.__module__]
        saved = module.RENDER_CHUNK_ROWS
        try:
            module.RENDER_CHUNK_ROWS = 8          # many bands: checks the seams
            fast = develop_raw(raw, 64, 1023, output_bits=8, grade=grade)
            module.RENDER_CHUNK_ROWS = 10_000     # one band, float gamma: reference
            linear = module._bilinear_source(raw, 64, 1023)[2](0, 130)
            reference = np.round(apply_grade(linear, grade) * 255).astype(np.int32)
        finally:
            module.RENDER_CHUNK_ROWS = saved
        self.assertLessEqual(int(np.abs(fast.astype(np.int32) - reference).max()), 1)

    def test_ffmpeg_commands_select_codec_backend_and_depth(self):
        for codec, backend, encoder, pix_fmt in (
            ("H.264 · 8-bit", "CPU (libx264/libx265)", "libx264", "yuv420p"),
            ("H.265 · 10-bit", "CPU (libx264/libx265)", "libx265", "yuv420p10le"),
            ("H.264 · 8-bit", "NVIDIA NVENC", "h264_nvenc", "yuv420p"),
            ("H.265 · 10-bit", "NVIDIA NVENC", "hevc_nvenc", "yuv420p10le"),
            ("H.264 · 8-bit", "Intel Quick Sync", "h264_qsv", "nv12"),
            ("H.265 · 10-bit", "Intel Quick Sync", "hevc_qsv", "p010le"),
        ):
            command, actual_encoder, input_pix_fmt = build_ffmpeg_command(
                "ffmpeg.exe", "output.mp4", 1920, 1080, 25.0, codec, backend,
            )
            self.assertEqual(actual_encoder, encoder)
            self.assertEqual(command[command.index("-pix_fmt") + 1], pix_fmt)
            self.assertEqual(input_pix_fmt, "rgb48le" if "H.265" in codec else "rgb24")
            if backend == "NVIDIA NVENC":
                self.assertEqual(command[command.index("-preset") + 1], "p1")


class CanonLog3Tests(unittest.TestCase):
    def test_curve_matches_canon_reference_points(self):
        # colour-science: log_encoding_CanonLog3(0.18) * 100 = 34.34 (legal 10-bit code / 1023)
        grey = float(canon_log3(0.18))
        self.assertAlmostEqual((grey * 876 + 64) / 1023 * 100, 34.34, places=2)
        self.assertAlmostEqual(float(canon_log3(0.0)) * 876 + 64, 128.0, places=3)
        edge = 0.014 * 0.9
        self.assertAlmostEqual(float(canon_log3(edge - 1e-7)), float(canon_log3(edge + 1e-7)), places=5)
        self.assertAlmostEqual(float(canon_log3(-edge - 1e-7)), float(canon_log3(-edge + 1e-7)), places=5)
        values = canon_log3(np.linspace(0, 16, 1000))
        self.assertTrue(np.all(np.diff(values) > 0))

    def test_cinema_gamut_matrix_keeps_neutral(self):
        np.testing.assert_allclose(CINEMA_GAMUT_FROM_CAMERA @ np.ones(3), np.ones(3), atol=1e-5)

    def grey_raw(self, level, black=64, white=1023):
        span = white - black
        gains = np.array((2.0, 1.0, 1.6)) * _white_balance_gains(6500.0, 0.0)
        r, g, b = (level / gains) * span + black
        raw = np.empty((16, 16), np.float32)
        raw[0::2, 0::2], raw[0::2, 1::2], raw[1::2, 0::2], raw[1::2, 1::2] = r, g, g, b
        return np.round(raw).astype(np.uint16)

    def test_middle_grey_lands_on_the_canon_log3_grey(self):
        grade = GradeSettings(output_profile="clog3")
        rgb = develop_raw(self.grey_raw(0.18, 0, 16383), 0, 16383, output_bits=16, grade=grade)
        expected = float(canon_log3(0.18)) * 65535
        self.assertLess(np.abs(rgb[4:-4, 4:-4].astype(np.float64) - expected).max(), 0.002 * 65535)

    def test_log_keeps_highlights_that_rec709_clips(self):
        raw = self.grey_raw(0.9)
        log2 = develop_raw(raw, 64, 1023, output_bits=16,
                           grade=GradeSettings(output_profile="clog3", exposure=2))
        log3 = develop_raw(raw, 64, 1023, output_bits=16,
                           grade=GradeSettings(output_profile="clog3", exposure=3))
        rec = develop_raw(raw, 64, 1023, output_bits=16, grade=GradeSettings(exposure=2))
        self.assertEqual(int(rec[8, 8, 1]), 65535)
        self.assertLess(int(log2[8, 8, 1]), int(log3[8, 8, 1]))
        self.assertLess(int(log3[8, 8, 1]), 65535)

    def test_log_ignores_colour_tools_and_lut(self):
        raw = self.grey_raw(0.3)
        plain = develop_raw(raw, 64, 1023, output_bits=16, grade=GradeSettings(output_profile="clog3"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "invert.cube"
            path.write_text("LUT_1D_SIZE 2\n1 1 1\n0 0 0\n", encoding="ascii")
            graded = develop_raw(
                raw, 64, 1023, lut=Lut3D(path), output_bits=16,
                grade=GradeSettings(output_profile="clog3", saturation=0, contrast=2,
                                    curve=((0, 0), (0.5, 0.8), (1, 1))),
            )
        np.testing.assert_array_equal(plain, graded)

    def test_4k_export_follows_the_shape_of_the_clip(self):
        self.assertEqual(lecteur_crx.upscaled_size(1920, 800), (3840, 1600))
        self.assertEqual(lecteur_crx.upscaled_size(1920, 1080), (3840, 2160))
        self.assertEqual(lecteur_crx.upscaled_size(5120, 2160), (5120, 2160))
        width, height = lecteur_crx.upscaled_size(1504, 846)
        self.assertEqual((width, height % 2), (3840, 0))
        self.assertAlmostEqual(width / height, 1504 / 846, delta=0.003)

        def filters(codec, backend, upscale, width=1920):
            command, _, _ = build_ffmpeg_command(
                "ffmpeg.exe", "output.mp4", width, 800, 25.0, codec, backend, upscale=upscale,
            )
            return command[command.index("-vf") + 1] if "-vf" in command else None

        cpu = "CPU (libx264/libx265)"
        self.assertIsNone(filters("H.265 · 10-bit", cpu, None))
        self.assertIsNone(filters("H.265 · 10-bit", cpu, 25, width=3840))
        self.assertNotIn("unsharp", filters("H.265 · 10-bit", cpu, 0))
        full = filters("H.265 · 10-bit", "Intel Quick Sync", 40)
        for part in ("scale=3840:1600", "lanczos", "bt709", "format=yuv420p10le", "unsharp=5:5:0.600"):
            self.assertIn(part, full)
        self.assertIn("format=yuv422p10le", filters(CODEC_PRORES, cpu, 25))

    def test_ffmpeg_command_for_prores_and_log(self):
        command, encoder, input_pix_fmt = build_ffmpeg_command(
            "ffmpeg.exe", "output.mov", 1920, 1080, 25.0, CODEC_PRORES, "NVIDIA NVENC", log=True,
        )
        self.assertEqual(encoder, "prores_ks")
        self.assertEqual(input_pix_fmt, "rgb48le")
        self.assertEqual(command[command.index("-pix_fmt") + 1], "yuv422p10le")
        self.assertEqual(command[command.index("-profile:v") + 1], "3")
        self.assertNotIn("-color_trc", command)
        self.assertNotIn("-color_primaries", command)
        command, _, _ = build_ffmpeg_command(
            "ffmpeg.exe", "output.mp4", 1920, 1080, 25.0, "H.265 · 10-bit", "CPU (libx264/libx265)",
        )
        self.assertEqual(command[command.index("-color_trc") + 1], "bt709")


class HdrMergeTests(unittest.TestCase):
    BLACK, WHITE, RATIO = 128, 1018, 4.0

    class Reader:
        """Alternating clip made of a synthetic scene; numbers can miss some frames."""

        def __init__(self, scene, ratio, numbers, fps=50.0, first_normal=0, gain_from=10**6):
            self.black, self.white, self.fps, self.headroom = 128, 1018, fps, 1.0
            self.scene, self.ratio, self.first = scene, ratio, first_normal
            self.gain_from = gain_from      # sensor gain halved from this frame number on
            self.height, self.width = scene.shape
            size = scene.size // 8
            self.frames = [
                Frame(0, 0, 3 * size if n < gain_from else 2 * size, n, n * 20000) for n in numbers
            ]
            self.repair_defects = False
            self.defect_frames = None

        def _decode_raw(self, index, cancel_event=None):
            number = self.frames[index].number
            light = self.scene if number % 2 == self.first else self.scene / self.ratio
            light = light / 2 if number >= self.gain_from else light
            noise = np.random.default_rng(number).normal(0, 1, self.scene.shape)
            raw = np.clip(np.rint(self.black + light + noise), 0, 1023)
            return raw.astype(np.uint16), 10, 0

        decode = _decode_raw

    def scene(self, height=160, width=240):
        rng = np.random.default_rng(1)
        cells = np.kron(rng.uniform(40, 700, (height // 16, width // 16)), np.ones((16, 16)))
        cells[32:80, 48:128] = 2400.0     # a window: beyond the normal exposure
        return cells.astype(np.float32)

    def test_detects_only_alternating_clips(self):
        scene = self.scene()
        ratio, parity = hdr_merge.detect_hdr(self.Reader(scene, 4.0, range(60)))
        self.assertAlmostEqual(ratio, 4.0, delta=0.12)
        self.assertEqual(parity, 0)
        self.assertEqual(hdr_merge.detect_hdr(self.Reader(scene, 4.0, range(60), first_normal=1))[1], 1)
        self.assertIsNone(hdr_merge.detect_hdr(self.Reader(scene, 1.0, range(60))))
        self.assertIsNone(hdr_merge.detect_hdr(self.Reader(scene, 4.0, range(60), fps=25.0)))

    def test_pairs_survive_dropped_frames(self):
        reader = self.Reader(self.scene(), 4.0, [0, 1, 2, 4, 5, 7, 8, 11, 12])
        merged = hdr_merge.HdrMlv(reader, 4.0, 0, CAMERA_GAINS)
        self.assertEqual(merged.fps, 25.0)
        numbers = [(reader.frames[a].number, None if b is None else reader.frames[b].number)
                   for a, b in merged._pairs]
        self.assertEqual(numbers, [(0, 1), (2, 1), (4, 5), (8, 7), (12, 11)])

    def test_smooths_the_steps_of_the_automatic_gain(self):
        scene = self.scene()
        reader = self.Reader(scene, 4.0, range(40), gain_from=21)   # 21: under-exposed frame
        merged = hdr_merge.HdrMlv(reader, 4.0, 0, CAMERA_GAINS)
        self.assertEqual([k for k, _ in merged.gain_steps], [10])
        self.assertAlmostEqual(merged.gain_steps[0][1], -1.0, delta=0.05)
        dark = scene < 400
        dark[24:90, 40:136] = False
        levels = [merged.decode(k)[0].astype(np.float32) / 8 - 128 for k in range(8, 14)]
        means = np.array([(level[dark].mean(), level[40:72, 56:120].mean()) for level in levels])
        # Neither the room nor the window jumps, even in the pair recorded across the step.
        self.assertLess((means.max(0) / means.min(0)).max(), 1.03)

    def test_black_level_of_truncated_values(self):
        reader = self.Reader(self.scene(), 4.0, range(4))
        self.assertEqual(hdr_merge.true_black(reader), 128)
        reader.bpp = 10
        rng = np.random.default_rng(3)
        deep = 2048 + rng.uniform(0, 200, 200000)     # 14-bit values, cut to 10 bits
        light = np.floor(deep.astype(int) / 16) - hdr_merge.true_black(reader)
        self.assertAlmostEqual(float(light.mean()), 100 / 16, delta=0.05)

    def test_plain_clip_has_no_gain_step(self):
        reader = self.Reader(self.scene(), 4.0, range(40))
        self.assertEqual(hdr_merge.HdrMlv(reader, 4.0, 0, CAMERA_GAINS).gain_steps, [])

    def test_recovers_highlights_and_keeps_the_rest(self):
        scene = self.scene()
        reader = self.Reader(scene, 4.0, range(4))
        merged = hdr_merge.HdrMlv(reader, 4.0, 0, CAMERA_GAINS).decode(0)[0].astype(np.float32) / 8 - 128
        window = merged[40:72, 56:120]
        self.assertAlmostEqual(float(window.mean()), 2400.0, delta=25.0)
        dark = scene < 450
        dark[24:90, 40:136] = False
        normal = reader._decode_raw(0)[0].astype(np.float32) - 128
        self.assertLess(np.abs(merged - normal)[dark].max(), 60)
        self.assertAlmostEqual(float(merged[dark].mean()), float(scene[dark].mean()), delta=4.0)

    def test_aligns_a_moving_camera(self):
        rng = np.random.default_rng(2)
        big = np.kron(rng.uniform(40, 700, (40, 50)), np.ones((8, 8))).astype(np.float32)
        normal, under = big[20:276, 20:372], big[24:280, 32:384]    # 2 cells down, 6 right
        dy, dx = hdr_merge.find_shift(normal, under, 890.0)
        self.assertAlmostEqual(dy, -2.0, delta=0.3)
        self.assertAlmostEqual(dx, -6.0, delta=0.3)
        back = hdr_merge.shift_mosaic(under, dy, dx)
        self.assertLess(np.abs(back - normal)[20:-20, 20:-20].mean(), 8.0)

    def test_moving_object_leaves_white_not_a_dark_ghost(self):
        normal = np.full((64, 64), 1018, np.uint16)
        under = np.full((64, 64), 138, np.uint16)
        merged = hdr_merge.merge(normal, under, 128, 1018, 4.0, CAMERA_GAINS)
        rgb = develop_raw(merged, 128, 1018, grade=GradeSettings(), headroom=4.0)
        self.assertGreater(int(rgb[20:-20, 20:-20].min()), 180)
        self.assertLess(int(np.ptp(rgb[32, 32])), 6)

    def test_saturated_light_is_white_whatever_the_white_balance(self):
        raw = np.full((32, 32), 128 + 4 * 890, np.uint16)
        for profile in ("rec709", "rec709m", "clog3"):
            rgb = develop_raw(raw, 128, 1018, headroom=4.0,
                              grade=GradeSettings(temperature=2600, output_profile=profile))
            self.assertLess(int(np.ptp(rgb[16, 16])), 3, profile)

    def test_lamp_has_no_coloured_rim_under_warm_light(self):
        # A lamp beyond both exposures on a wall lit by the same warm light.
        temperature = 2600.0
        gains = np.array(CAMERA_GAINS) * _white_balance_gains(temperature, 0.0)
        ys, xs = np.mgrid[0:120, 0:160]
        distance = np.hypot(ys - 60, xs - 80)
        light = 180.0 + 8000.0 / (1 + np.exp((distance - 20) / 1.5))
        mosaic = np.empty_like(light)
        for oy, ox, gain in ((0, 0, gains[0]), (0, 1, gains[1]), (1, 0, gains[1]), (1, 1, gains[2])):
            mosaic[oy::2, ox::2] = light[oy::2, ox::2] / gain
        normal, under = (
            np.clip(np.rint(128 + mosaic / step), 0, 1023).astype(np.uint16) for step in (1, 4)
        )
        merged = hdr_merge.merge(normal, under, 128, 1018, 4.0, CAMERA_GAINS)
        for profile in ("rec709", "rec709m"):
            rgb = develop_raw(
                merged, 128, 1018, headroom=4.0,
                grade=GradeSettings(temperature=temperature, output_profile=profile),
            ).astype(int)
            cells = (rgb[::2, ::2] + rgb[1::2, ::2] + rgb[::2, 1::2] + rgb[1::2, 1::2]) / 4
            violet = np.minimum(cells[..., 0], cells[..., 2]) - cells[..., 1]
            self.assertLess(float(violet.max()), 14, profile)
            self.assertGreater(int(rgb[60, 80].min()), 245, profile)

    def test_hdr_tone_curve_is_monotonic_and_keeps_shadows(self):
        levels = np.linspace(0, 4 * 890, 64).astype(np.float32)
        values = []
        for level in levels:
            raw = np.empty((8, 8), np.float32)
            raw[0::2, 0::2] = level / 2.0
            raw[0::2, 1::2] = raw[1::2, 0::2] = level
            raw[1::2, 1::2] = level / 1.6
            mosaic = np.rint(raw + 128).astype(np.uint16)
            values.append(int(develop_raw(mosaic, 128, 1018, output_bits=16, headroom=4.0)[4, 4, 1]))
            if level < 0.3 * 890:
                plain = int(develop_raw(mosaic, 128, 1018, output_bits=16)[4, 4, 1])
                self.assertLess(abs(plain - values[-1]), 200)
        self.assertTrue(np.all(np.diff(values) >= 0))
        self.assertGreater(values[-1], values[len(values) // 2] + 2000)

    def test_calibrated_matrix_keeps_neutral(self):
        np.testing.assert_allclose(REC709_FROM_CAMERA @ np.ones(3), np.ones(3), atol=1e-5)

    def test_flat_image_has_no_coloured_border(self):
        raw = np.empty((32, 32), np.uint16)
        raw[0::2, 0::2], raw[0::2, 1::2], raw[1::2, 0::2], raw[1::2, 1::2] = 200, 336, 336, 258
        rgb = develop_raw(raw, 64, 1023).astype(int)
        self.assertLessEqual(int(np.ptp(rgb.reshape(-1, 3), axis=0).max()), 1)


class DefectTests(unittest.TestCase):
    def noisy(self, seed, black=128):
        rng = np.random.default_rng(seed)
        raw = np.full((64, 96), black + 200, dtype=np.uint16)
        raw[0::2, 0::2] += 150  # red photosites brighter, like a real scene
        return (raw + rng.integers(0, 9, raw.shape)).astype(np.uint16)

    def test_zeroed_photosites_take_same_colour_neighbours(self):
        raw = self.noisy(1)
        expected = raw.copy()
        for y, x in ((10, 20), (11, 21), (0, 0), (63, 95)):
            raw[y, x] = 0
        repair_defects(raw, 128)
        self.assertFalse((raw == 0).any())
        self.assertTrue(np.all(np.abs(raw.astype(int) - expected) <= 8))

    def test_hot_pixel_found_only_when_stuck_in_every_frame(self):
        frames = [self.noisy(seed) for seed in range(5)]
        for frame in frames:
            frame[30, 40] = 1000  # stuck hot photosite
            frame[5, 7] = 0      # zeroed by the camera: handled per frame
        frames[2][50, 60] = 1000  # one-frame highlight, not a defect
        ys, xs = find_hot_pixels(frames, 128, 1018)
        self.assertEqual(list(zip(ys.tolist(), xs.tolist())), [(30, 40)])
        raw = frames[0].copy()
        repair_defects(raw, 128, (ys, xs))
        self.assertLess(abs(int(raw[30, 40]) - int(raw[30, 42])), 20)
        self.assertNotEqual(raw[5, 7], 0)
        self.assertEqual(raw[51, 60], frames[0][51, 60])


class GenericSensorDefectTests(unittest.TestCase):
    """Defect search must not depend on the RP: other bit depths, levels and sizes."""

    SENSORS = (
        # (black, white, height, width)
        (128, 1018, 96, 160),      # 10-bit, RP video
        (512, 4095, 120, 200),     # 12-bit
        (2048, 15000, 140, 220),   # 14-bit
        (0, 65535, 80, 160),       # 16-bit, no black offset
    )

    def frames(self, black, white, height, width, count, seed=0):
        rng = np.random.default_rng(seed)
        span = white - black
        level = np.full((height, width), black + 0.15 * span)
        level[:, : width // 3] = black + 0.01 * span  # deep shadow strip
        level[0::2, 1::2] *= 1.1                     # colour filter differences
        frames = []
        for _ in range(count):
            noise = rng.normal(0, 0.004 * span + 1.5, level.shape)
            frames.append(np.clip(level + noise, 0, 65535).astype(np.uint16))
        return frames

    def test_defects_found_on_any_sensor(self):
        for black, white, height, width in self.SENSORS:
            with self.subTest(black=black, white=white):
                span = white - black
                frames = self.frames(black, white, height, width, 8)
                for frame in frames:
                    frame[40, 100] = min(65535, black + int(0.9 * span))  # hot
                    frame[41, 101] = min(65535, black + int(0.9 * span))  # hot, diagonal
                    frame[50, 110] = min(65535, black + int(0.9 * span))  # hot pair:
                    frame[50, 112] = min(65535, black + int(0.9 * span))  # same colour
                    frame[21, 11] = black + int(0.06 * span)  # stuck, in the shadows
                frames[3][60, 130] = white  # one-frame highlight: not a defect
                ys, xs = find_hot_pixels(frames, black, white)
                found = set(zip(ys.tolist(), xs.tolist()))
                self.assertEqual(
                    found, {(40, 100), (41, 101), (50, 110), (50, 112), (21, 11)}
                )

    def test_faint_hot_pixel_found_when_it_repeats(self):
        for black, white, height, width in self.SENSORS:
            with self.subTest(black=black, white=white):
                span = white - black
                frames = self.frames(black, white, height, width, 8, seed=4)
                for frame in frames[:7]:  # 7 frames of 8: a passing subject hides it once
                    frame[70, 140] += int(0.04 * span)  # faint: about 6 noise deviations
                ys, xs = find_hot_pixels(frames, black, white)
                self.assertEqual(list(zip(ys.tolist(), xs.tolist())), [(70, 140)])

    def test_single_frame_still_finds_strong_hot_pixel(self):
        black, white, height, width = self.SENSORS[2]
        frame = self.frames(black, white, height, width, 1)[0]
        frame[70, 150] = white
        ys, xs = find_hot_pixels([frame], black, white)
        self.assertEqual(list(zip(ys.tolist(), xs.tolist())), [(70, 150)])

    def test_cluster_of_dead_photosites_is_filled(self):
        black, white, height, width = self.SENSORS[1]
        raw = self.frames(black, white, height, width, 1)[0]
        clean = raw.copy()
        raw[60:66, 120:126] = 0  # 6x6 block: every near neighbour is dead too
        repair_defects(raw, black)
        self.assertFalse((raw[60:66, 120:126] < black).any())
        error = np.abs(raw[60:66, 120:126].astype(int) - clean[60:66, 120:126])
        self.assertLess(error.max(), 0.05 * (white - black))


from dataclasses import replace

import oidn_denoise


@unittest.skipIf(oidn_denoise.shared_denoiser() is None, "Open Image Denoise absent")
class OidnTests(unittest.TestCase):
    def mosaic(self, seed=0, level=300, black=128):
        rng = np.random.default_rng(seed)
        raw = np.full((200, 320), float(level))
        raw[:, 160:] = black + 20  # deep shadow half: must not be lifted
        raw += rng.normal(0, 6, raw.shape)
        return np.clip(raw, 0, 1023).astype(np.uint16)

    def test_noise_removed_and_levels_kept(self):
        raw = self.mosaic()
        plain = develop_raw(raw, 128, 1018, output_bits=16,
                            grade=GradeSettings(exposure=2))
        clean = develop_raw(raw, 128, 1018, output_bits=16,
                            grade=GradeSettings(exposure=2, noise_reduction=100))
        for area in (np.s_[20:180, 20:140], np.s_[20:180, 180:300]):
            noisy, smooth = plain[area].astype(float), clean[area].astype(float)
            self.assertLess(smooth.std(axis=(0, 1)).max(), noisy.std(axis=(0, 1)).max() / 3)
            # Same brightness: no lift of the shadows by clipping, no darkening.
            self.assertLess(np.abs(smooth.mean() - noisy.mean()), 0.03 * noisy.mean() + 300)

    def test_strength_blends_and_zero_is_identical(self):
        raw = self.mosaic(1)
        grade = GradeSettings(exposure=2)
        plain = develop_raw(raw, 128, 1018, grade=grade)
        off = develop_raw(raw, 128, 1018, grade=replace(grade, noise_reduction=0))
        half = develop_raw(raw, 128, 1018, grade=replace(grade, noise_reduction=50))
        full = develop_raw(raw, 128, 1018, grade=replace(grade, noise_reduction=100))
        self.assertTrue(np.array_equal(plain, off))
        area = np.s_[20:180, 20:140]
        spread = [image[area].astype(float).std(axis=(0, 1)).max()
                  for image in (plain, half, full)]
        self.assertGreater(spread[0], spread[1])
        self.assertGreater(spread[1], spread[2])

    def test_preview_uses_oidn_too(self):
        raw = self.mosaic(2)
        def spread(image):
            pixels = np.frombuffer(image.constBits(), np.uint8).reshape(
                image.height(), image.bytesPerLine())[:, : image.width() * 3]
            pixels = pixels.reshape(image.height(), image.width(), 3)
            patch = pixels[10:90, 10:70].astype(float)
            return patch.std(axis=(0, 1)).max()
        plain = preview_bayer(raw, 128, 1018, grade=GradeSettings(exposure=2))
        clean = preview_bayer(raw, 128, 1018,
                              grade=GradeSettings(exposure=2, noise_reduction=100))
        self.assertLess(spread(clean), spread(plain) / 2)


class TranslationTests(unittest.TestCase):
    def source_keys(self):
        import ast
        keys = []
        for name in ("lecteur_crx.py", "lensfun_optics.py", "oidn_denoise.py"):
            tree = ast.parse(Path(__file__).with_name(name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "tr"
                        and node.args and isinstance(node.args[0], ast.Constant)):
                    keys.append((name, node.lineno, node.args[0].value))
        return keys

    def test_every_message_has_an_english_translation(self):
        table = i18n.TRANSLATIONS["en"]
        missing = [(name, line, key) for name, line, key in self.source_keys() if key not in table]
        self.assertEqual(missing, [])

    def test_placeholders_match(self):
        import string
        fields = lambda text: sorted(
            field for _, field, _, _ in string.Formatter().parse(text) if field
        )
        for key, english in i18n.TRANSLATIONS["en"].items():
            self.assertEqual(fields(key), fields(english), key)

    def test_switching_language(self):
        try:
            i18n.set_language("en")
            self.assertEqual(i18n.tr("Décodage de l’image {n}/{total}…", n=3, total=9),
                             "Decoding frame 3/9…")
            with self.assertRaisesRegex(ValueError, "Clipped area"):
                raw = np.full((64, 64), 16383, np.uint16)
                estimate_white_balance(raw, 0, 0.5, 0.5, white=16383)
        finally:
            i18n.set_language("fr")
        self.assertEqual(i18n.tr("Retirer"), "Retirer")


class GpuPreviewTests(unittest.TestCase):
    """The graphics card must show what the export writes (skipped without OpenGL 3.3)."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        try:
            cls.hidden = gpu_preview.HiddenRenderer()
        except (gpu_preview.GpuError, RuntimeError) as error:
            raise unittest.SkipTest(f"OpenGL : {error}")

    @classmethod
    def tearDownClass(cls):
        cls.hidden.close()

    @staticmethod
    def scene(height=96, width=128):
        noise = np.random.default_rng(3).integers(0, 60, (height, width))
        slope = np.linspace(0, 7000, width)[None, :] + np.linspace(0, 1100, height)[:, None]
        raw = (1024 + slope + noise).astype(np.uint16)
        raw[20:40, 30:60] = 1024 + 4 * 7120
        return raw

    def assert_same(self, grade, headroom=1.0, lut=None, optics=None, raw=None):
        raw = self.scene() if raw is None else raw
        reader = SimpleNamespace(
            black=1024, white=8144, headroom=headroom, height=raw.shape[0], width=raw.shape[1]
        )
        expected = develop_raw(raw, 1024, 8144, lut, 8, grade, optics, headroom)
        renderer = self.hidden.renderer
        renderer.set_look(gpu_look(reader, lut, grade, optics))
        renderer.render(raw)
        apart = np.abs(renderer.pixels().astype(int) - expected)
        self.assertLessEqual(apart.max(), 2)
        self.assertLess(apart.mean(), 0.05)

    def test_same_picture_as_the_export(self):
        everything = GradeSettings(
            exposure=0.4, contrast=1.2, temperature=3500, highlights=-30, shadows=20,
            whites=10, blacks=-10, saturation=1.3, vibrance=0.3, clarity=30, sharpening=40,
            noise_reduction=40, denoiser="simple", hsl=((10, 20, -10),) * 6,
            shadow_toning=30, highlight_toning=20, curve=((0, 0.02), (0.5, 0.6), (1, 1)),
        )
        for grade in (
            GradeSettings(), GradeSettings(output_profile="rec709m"),
            GradeSettings(output_profile="clog3", exposure=1, sharpening=30), everything,
        ):
            for headroom in (1.0, 4.0):
                with self.subTest(profile=grade.output_profile, headroom=headroom):
                    self.assert_same(grade, headroom)

    def test_frames_come_back_from_the_card(self):
        renderer = self.hidden.renderer
        for raw in (self.scene(), self.scene().astype(np.float32) + 0.25):
            self.assertTrue(renderer.keep(5, raw))
            np.testing.assert_array_equal(renderer.read(5), raw)
        renderer.clear()
        self.assertEqual(renderer.bytes, 0)

    def test_the_card_memory_is_bounded(self):
        renderer, raw = self.hidden.renderer, self.scene()
        with patch.object(gpu_preview, "VRAM_CACHE_BYTES", 2 * raw.nbytes):
            self.assertEqual([renderer.keep(i, raw) for i in range(3)], [True, True, False])
            renderer.drop(0)
            self.assertTrue(renderer.keep(2, raw))
        renderer.clear()


class LensfunTests(unittest.TestCase):
    def make_database(self, folder):
        path = Path(folder) / "sample.xml"
        path.write_text(
            """<?xml version="1.0"?>
<lensdatabase version="2">
  <mount><name>Canon RF</name><compat>Canon EF</compat></mount>
  <camera>
    <maker>Canon</maker><model>Canon EOS RP</model>
    <mount>Canon RF</mount><cropfactor>1</cropfactor>
  </camera>
  <lens>
    <maker>Canon</maker><model>Canon RF 50mm f/1.8 STM</model>
    <mount>Canon RF</mount><cropfactor>1</cropfactor>
    <calibration>
      <distortion model="ptlens" focal="50" a="0" b="0" c="0"/>
      <tca model="poly3" focal="50" vr="1" vb="1" cr="0" cb="0" br="0" bb="0"/>
      <vignetting model="pa" focal="50" aperture="1.8" distance="10"
                  k1="-0.5" k2="0" k3="0"/>
    </calibration>
  </lens>
</lensdatabase>
""",
            encoding="utf-8",
        )
        return LensDatabase(folder).load()

    def test_database_matches_camera_lens_and_mount(self):
        with tempfile.TemporaryDirectory() as folder:
            database = self.make_database(folder)
            camera = database.find_camera("Canon", "EOS RP")
            self.assertIsNotNone(camera)
            lenses = database.compatible_lenses(camera)
            profile = database.match_lens("RF 50mm f/1.8 STM", lenses)
        self.assertEqual(profile.model, "Canon RF 50mm f/1.8 STM")

    def test_vignetting_correction_brightens_image_corners(self):
        with tempfile.TemporaryDirectory() as folder:
            database = self.make_database(folder)
            profile = database.lenses[0]
        source = np.ones((16, 16, 3), dtype=np.float32)
        corrected = apply_optical_correction(
            source,
            OpticalCorrection(
                enabled=True,
                profile=profile,
                focal_length=50,
                aperture=1.8,
                focus_distance=10000,
                distortion=False,
                tca=False,
            ),
        )
        self.assertGreater(float(corrected[0, 0, 0]), float(corrected[8, 8, 0]))

    def test_optical_profile_is_used_by_preview_and_export(self):
        with tempfile.TemporaryDirectory() as folder:
            profile = self.make_database(folder).lenses[0]
        optics = OpticalCorrection(
            enabled=True,
            profile=profile,
            focal_length=50,
            aperture=1.8,
            focus_distance=10000,
            distortion=False,
            tca=False,
        )
        raw = np.full((16, 16), 100, dtype=np.uint16)
        preview_before = preview_bayer(raw, 0, 1023)
        preview_after = preview_bayer(raw, 0, 1023, optics=optics)
        export_before = develop_raw(raw, 0, 1023)
        export_after = develop_raw(raw, 0, 1023, optics=optics)
        self.assertFalse(np.array_equal(preview_before, preview_after))
        self.assertFalse(np.array_equal(export_before, export_after))

    def test_identity_geometry_remap_preserves_pixels_across_chunks(self):
        with tempfile.TemporaryDirectory() as folder:
            profile = self.make_database(folder).lenses[0]
        rows = np.linspace(0, 1, 260, dtype=np.float32)[:, None, None]
        source = np.broadcast_to(rows, (260, 16, 3)).copy()
        corrected = apply_optical_correction(
            source,
            OpticalCorrection(
                enabled=True,
                profile=profile,
                focal_length=50,
                distortion=True,
                vignetting=False,
                tca=False,
            ),
        )
        np.testing.assert_allclose(corrected, source, atol=1e-6)

    def test_mlv_scanner_reads_camera_and_lens_blocks(self):
        def block(name, size):
            result = bytearray(size)
            result[:4] = name
            struct.pack_into("<I", result, 4, size)
            return result

        mlvi = block(b"MLVI", 52)
        struct.pack_into("<H", mlvi, 32, 0x1000)
        struct.pack_into("<II", mlvi, 44, 25000, 1000)
        rawi = block(b"RAWI", 56)
        struct.pack_into("<HH", rawi, 16, 8, 8)
        struct.pack_into("<iii", rawi, 44, 14, 64, 16383)
        idnt = block(b"IDNT", 84)
        idnt[16:48] = b"Canon EOS RP\0".ljust(32, b"\0")
        lens = block(b"LENS", 96)
        struct.pack_into("<HHH", lens, 16, 50, 2500, 280)
        lens[32:64] = b"Canon RF 50mm f/1.8 STM\0".ljust(32, b"\0")
        data = bytes(mlvi + rawi + idnt + lens + block(b"VIDF", 32))
        reader = CrxMlv.__new__(CrxMlv)
        reader.maps = [data]
        reader.frames = []
        reader.width = reader.height = reader.bpp = 0
        reader.black = 0
        reader.white = 16383
        reader.fps = 25.0
        reader.video_class = 0
        reader.camera_name = reader.lens_name = ""
        reader.focal_length = reader.aperture = reader.focus_distance = 0.0
        reader._scan()
        self.assertEqual(reader.camera_name, "Canon EOS RP")
        self.assertEqual(reader.lens_name, "Canon RF 50mm f/1.8 STM")
        self.assertEqual(reader.focal_length, 50)
        self.assertEqual(reader.aperture, 2.8)
        self.assertEqual(reader.focus_distance, 2500)


if __name__ == "__main__":
    unittest.main()
