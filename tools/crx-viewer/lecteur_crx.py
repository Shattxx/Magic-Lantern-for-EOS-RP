#!/usr/bin/env python3
"""PySide6 viewer and colour-grading exporter for EOS RP CRX MLV clips."""

import ctypes
import glob
import mmap
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from collections import OrderedDict
from contextlib import contextmanager
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
    QColorDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)
import oidn_denoise
from i18n import LANGUAGES, language, save_language, tr
from lensfun_optics import (
    LensDatabase,
    OpticalCorrection,
    apply_optical_correction,
    download_lensfun_database,
    lensfun_data_directory,
    profile_correction_availability,
    split_camera_name,
)


CRXDEC = Path(__file__).with_name("crxdec.exe")
# Shown in the newly chosen language, not the current one.
TRANSLATIONS_NOTICE = {
    "fr": "La langue choisie s’appliquera au prochain démarrage du lecteur.",
    "en": "The chosen language will apply the next time the viewer starts.",
}
ALIGN64 = lambda value: (value + 63) & ~63
HSL_CHANNELS = ("Rouge", "Jaune", "Vert", "Cyan", "Bleu", "Magenta")
HSL_CENTRES = (0, 60, 120, 180, 240, 300)
DEFAULT_CURVE = ((0.0, 0.0), (1.0, 1.0))
PREVIEW_MAX_WORKERS = 4
PREVIEW_PREFETCH_FRAMES = 6


class ExportCancelled(Exception):
    """Raised when an export subprocess is cancelled by the user."""


def _terminate_process(process):
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        if process.poll() is None:
            raise
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _communicate_cancellable(process, cancel_event, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        if cancel_event.is_set():
            _terminate_process(process)
            process.communicate()
            raise ExportCancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_process(process)
            process.communicate()
            raise subprocess.TimeoutExpired(process.args, timeout)
        try:
            return process.communicate(timeout=min(0.1, remaining))
        except subprocess.TimeoutExpired:
            continue


@contextmanager
def _prefetch_export_frames(
    reader, cancel_event, lut, grade, optics, output_bits, width, height,
    max_workers=None,
):
    frame_count = len(reader.frames)
    worker_count = (
        max_workers
        if max_workers is not None
        else _export_decode_worker_count(reader.width, reader.height)
    )
    worker_count = max(1, min(worker_count, frame_count))
    executor = ThreadPoolExecutor(
        max_workers=worker_count,
        thread_name_prefix="crx-export-frame",
    )
    pending = {}
    try:
        for index in range(min(worker_count, frame_count)):
            pending[index] = executor.submit(
                _prepare_export_frame,
                reader, index, cancel_event, lut, grade, optics,
                output_bits, width, height,
            )

        def frames():
            for index in range(frame_count):
                if cancel_event.is_set():
                    raise ExportCancelled()
                decoded = pending.pop(index).result()
                if cancel_event.is_set():
                    raise ExportCancelled()
                next_index = index + worker_count
                if next_index < frame_count:
                    pending[next_index] = executor.submit(
                        _prepare_export_frame,
                        reader, next_index, cancel_event, lut, grade, optics,
                        output_bits, width, height,
                    )
                yield index, decoded

        yield frames()
    finally:
        for future in pending.values():
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)


def _prepare_export_frame(
    reader, index, cancel_event, lut, grade, optics, output_bits, width, height
):
    if cancel_event.is_set():
        raise ExportCancelled()
    raw, _, _ = reader.decode(index, cancel_event=cancel_event)
    if cancel_event.is_set():
        raise ExportCancelled()
    rgb = develop_raw(
        raw, reader.black, reader.white, lut,
        output_bits=output_bits, grade=grade, optics=optics,
    )
    if cancel_event.is_set():
        raise ExportCancelled()
    if rgb.shape[:2] != (height, width):
        raise RuntimeError(
            tr("Image {n} : taille décodée incompatible avec RAWI.", n=index + 1)
        )
    return rgb


def _available_memory_bytes():
    if os.name != "nt":
        return None

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    global_memory_status = kernel32.GlobalMemoryStatusEx
    global_memory_status.argtypes = [ctypes.POINTER(MemoryStatus)]
    global_memory_status.restype = ctypes.c_int
    if not global_memory_status(ctypes.byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(status.ullAvailPhys)


def _export_decode_worker_count(
    width, height, limit=30, logical_processors=None, available_memory=None
):
    logical_processors = logical_processors or os.cpu_count() or 2
    available_memory = (
        _available_memory_bytes()
        if available_memory is None
        else available_memory
    )
    cpu_workers = max(1, logical_processors - 2)
    if available_memory is None:
        memory_workers = limit
    else:
        memory_budget = max(1, available_memory - 2 * 1024 ** 3)
        # Per frame in flight: decoded RAW (2 B/px), 8/16-bit RGB output (up to 6 B/px) and,
        # with a Lensfun correction, two float RGB images (24 B/px). Grading itself works on
        # row bands whose temporaries do not grow with the number of frames.
        estimated_bytes_per_frame = max(64 * 1024 ** 2, width * height * 40)
        # Reserve one more frame for the ordered writer.
        memory_workers = max(1, memory_budget // estimated_bytes_per_frame - 1)
    return max(1, min(limit, cpu_workers, memory_workers))


def _preview_worker_count(logical_processors=None):
    logical_processors = logical_processors or os.cpu_count() or 2
    return max(1, min(PREVIEW_MAX_WORKERS, logical_processors - 2))


@dataclass(frozen=True)
class Frame:
    part: int
    offset: int
    length: int
    number: int
    timestamp: int


@dataclass(frozen=True)
class GradeSettings:
    exposure: float = 0.0
    contrast: float = 1.0
    temperature: float = 6500.0
    tint: float = 0.0
    highlights: float = 0.0
    shadows: float = 0.0
    whites: float = 0.0
    blacks: float = 0.0
    saturation: float = 1.0
    vibrance: float = 0.0
    noise_reduction: float = 0.0
    denoiser: str = "oidn"           # "oidn" (Open Image Denoise) or "simple"
    denoise_quality: str = "balanced"  # OIDN quality at export: fast, balanced, high
    clarity: float = 0.0
    sharpening: float = 0.0
    curve: tuple = DEFAULT_CURVE
    hsl: tuple = ((0.0, 0.0, 0.0),) * 6
    shadow_color: tuple = (1.0, 0.34, 0.12)
    shadow_toning: float = 0.0
    highlight_color: tuple = (1.0, 0.88, 0.65)
    highlight_toning: float = 0.0


class Lut3D:
    """Read and apply a .cube 1D or 3D LUT."""

    def __init__(self, path):
        self.path = Path(path)
        size_1d = None
        size_3d = None
        domain_min = np.zeros(3, dtype=np.float32)
        domain_max = np.ones(3, dtype=np.float32)
        values = []
        for line_number, line in enumerate(
            self.path.read_text(encoding="utf-8-sig").splitlines(), 1
        ):
            line = line.partition("#")[0].strip()
            if not line:
                continue
            fields = line.split()
            keyword = fields[0].upper()
            if keyword == "TITLE":
                continue
            if keyword in ("LUT_1D_SIZE", "LUT_3D_SIZE"):
                if len(fields) != 2:
                    raise ValueError(tr("{keyword} invalide à la ligne {line}.", keyword=keyword, line=line_number))
                size = int(fields[1])
                if keyword == "LUT_1D_SIZE":
                    if not 2 <= size <= 65536:
                        raise ValueError(tr("La taille de LUT 1D doit être comprise entre 2 et 65536."))
                    size_1d = size
                else:
                    if not 2 <= size <= 129:
                        raise ValueError(tr("La taille de la LUT 3D doit être comprise entre 2 et 129."))
                    size_3d = size
                continue
            if keyword in ("DOMAIN_MIN", "DOMAIN_MAX"):
                if len(fields) != 4:
                    raise ValueError(tr("{keyword} invalide à la ligne {line}.", keyword=keyword, line=line_number))
                vector = np.array([float(value) for value in fields[1:]], dtype=np.float32)
                if keyword == "DOMAIN_MIN":
                    domain_min = vector
                else:
                    domain_max = vector
                continue
            if len(fields) != 3:
                raise ValueError(tr("Valeurs LUT invalides à la ligne {line}.", line=line_number))
            try:
                values.append([float(value) for value in fields])
            except ValueError as error:
                raise ValueError(tr("Valeur non numérique à la ligne {line}.", line=line_number)) from error

        if (size_1d is None) == (size_3d is None):
            raise ValueError(tr("Le fichier doit contenir exactement une directive LUT_1D_SIZE ou LUT_3D_SIZE."))
        expected = size_1d if size_1d is not None else size_3d ** 3
        if len(values) != expected:
            raise ValueError(tr("La LUT annonce {expected} couleurs mais en contient {count}.", expected=expected, count=len(values)))
        if np.any(domain_max <= domain_min):
            raise ValueError(tr("DOMAIN_MAX doit être supérieur à DOMAIN_MIN."))
        self.size_1d = size_1d
        self.size_3d = size_3d
        self.domain_min = domain_min
        self.domain_max = domain_max
        self.table = np.asarray(values, dtype=np.float32)
        if size_3d is not None:
            self.table = self.table.reshape(size_3d, size_3d, size_3d, 3)

    def apply(self, rgb):
        span = self.domain_max - self.domain_min
        source = np.clip((rgb - self.domain_min) / span, 0, 1).astype(np.float32, copy=False)
        if self.size_1d is not None:
            x = np.linspace(0.0, 1.0, self.size_1d, dtype=np.float32)
            output = np.empty_like(source, dtype=np.float32)
            for channel in range(3):
                output[..., channel] = np.interp(
                    source[..., channel], x, self.table[:, channel]
                )
            return output

        # Trilinear interpolation on the flattened table (index = (b * n + g) * n + r).
        size = self.size_3d
        flat = self.table.reshape(-1, 3)
        output = np.empty_like(source, dtype=np.float32)
        scale = np.float32(size - 1)
        steps = (1, size, size * size)
        for y in range(0, source.shape[0], 48):
            coord = source[y:y + 48] * scale
            # lo stops at n - 2 so that lo + 1 is always valid; frac is then 1 at the top.
            lo = np.minimum(coord.astype(np.int32), size - 2)
            frac = coord - lo
            base = lo[..., 0] + lo[..., 1] * steps[1] + lo[..., 2] * steps[2]
            fr, fg, fb = frac[..., 0:1], frac[..., 1:2], frac[..., 2:3]
            corner = {}
            for db in (0, 1):
                for dg in (0, 1):
                    low = flat[base + (dg * steps[1] + db * steps[2])]
                    high = flat[base + (1 + dg * steps[1] + db * steps[2])]
                    high -= low
                    high *= fr
                    low += high
                    corner[dg, db] = low
            for db in (0, 1):
                upper = corner[1, db]
                upper -= corner[0, db]
                upper *= fg
                corner[0, db] += upper
            top = corner[0, 1]
            top -= corner[0, 0]
            top *= fb
            corner[0, 0] += top
            output[y:y + 48] = corner[0, 0]
        return output


# Same-colour neighbours of a photosite in any 2x2 colour filter (RGGB, BGGR, GRBG,
# GBRG): the pattern repeats every two pixels, so the same colour is two pixels away.
_SAME_COLOUR_OFFSETS = (
    (-2, -2), (-2, 0), (-2, 2), (0, -2), (0, 2), (2, -2), (2, 0), (2, 2),
)
# Map at most 0.1 % of the sensor: beyond that the "defects" are scene detail.
HOT_PIXEL_FRACTION = 0.001
HOT_PIXEL_SAMPLE_FRAMES = 8


def dead_pixel_level(black):
    """Values below this are not light: cameras write 0 (or nearly) for mapped defects.

    With no black offset (black = 0) a zero is ordinary shadow noise, so nothing is
    treated as dead from its value alone; the frame-to-frame search still applies.
    """
    return int(black) // 2 if black > 1 else 0


def _top_two(views, pick):
    """Largest (pick=np.maximum) or smallest value of the views, and the runner-up."""
    first = views[0].copy()
    second = views[1].copy()
    other = np.minimum if pick is np.maximum else np.maximum
    first, second = pick(first, second), other(first, second)
    for view in views[2:]:
        np.copyto(second, pick(second, other(first, view)))
        pick(first, view, out=first)
    return first, second


def _hot_pixels_in_plane(planes, dead_level, clip_level, span, strict):
    """Outliers of one colour plane: (rows, columns, scores) in plane coordinates.

    In each frame a photosite is compared with the runner-up of its 8 same-colour
    neighbours (the extreme one is skipped, since defects often come in pairs): by
    how much does it beat it? Noise or a moving subject only does that by chance in
    a few frames; a hot pixel does it in nearly all of them, so a modest margin is
    enough once it repeats.
    """
    count = len(planes)
    height, width = planes[0].shape
    above = np.zeros((height, width), dtype=np.uint8)
    below = np.zeros((height, width), dtype=np.uint8)
    rise_sum = np.zeros((height, width), dtype=np.float32)
    drop_sum = np.zeros((height, width), dtype=np.float32)
    rise = np.empty((height, width), dtype=np.float32)
    drop = np.empty((height, width), dtype=np.float32)
    threshold = None
    for plane in planes:
        padded = np.pad(plane, 1, mode="edge")
        views = [
            padded[1 + oy // 2:1 + oy // 2 + height, 1 + ox // 2:1 + ox // 2 + width]
            for oy, ox in _SAME_COLOUR_OFFSETS
        ]
        high, second_high = _top_two(views, np.maximum)
        low, second_low = _top_two(views, np.minimum)
        if threshold is None:  # noise level, from the first frame
            reference = (sum(views) - high - low) / np.float32(len(views) - 2)
            sample = (plane - reference)[::7, ::5]
            deviation = 1.4826 * float(np.median(np.abs(sample - np.median(sample))))
            if strict:  # one or two frames: a fixed defect and a sharp point look alike
                threshold = max(0.08 * span, 15.0 * deviation)
            else:
                threshold = max(0.015 * span, 3.0 * deviation)
        # Margin over the runner-up neighbour: at an edge between a dark and a bright
        # area the pixel sits next to similar ones, so the margin stays small.
        np.subtract(plane, second_high, out=rise)
        np.subtract(second_low, plane, out=drop)
        above += rise > threshold
        below += drop > threshold
        rise_sum += rise
        drop_sum += drop
    needed = count if strict else int(np.ceil(0.6 * count))
    lowest = np.minimum.reduce(planes)
    highest = np.maximum.reduce(planes)
    # Dead (zeroed) photosites are found in every frame anyway; keep them out of the map.
    alive = lowest >= dead_level
    defective = (above >= needed) | (below >= needed)
    stand_out = np.maximum(rise_sum, drop_sum) / np.float32(count)
    # A photosite that never changes while real ones carry noise is stuck at any level,
    # even in shadows where it does not stand out much (saturated ones excluded).
    if count >= 4:
        constant = (highest == lowest) & (highest < clip_level)
        defective |= constant & (stand_out > max(2.0 * deviation, 0.005 * span))
    ys, xs = np.nonzero(defective & alive)
    return ys, xs, stand_out[ys, xs]


def find_hot_pixels(raws, black, white):
    """(rows, columns) of photosites that are defective in most sampled frames.

    Works from the clip itself, with no per-camera map: any sensor size, bit depth,
    black level and 2x2 colour filter. A pixel is kept when, in at least 3 frames out
    of 5, it beats its same-colour neighbours (all but one, so pairs are found too)
    by more than 1.5 % of the range and 3 noise deviations,
    or when it never changes from frame to frame. With fewer than 3 frames it must
    stand out by 8 % and 15 deviations, since a sharp point of light looks the same.
    """
    raws = [np.asarray(raw) for raw in raws if raw is not None]
    empty = np.empty(0, np.intp), np.empty(0, np.intp)
    if not raws or raws[0].ndim != 2 or min(raws[0].shape) < 6:
        return empty
    height, width = raws[0].shape[0] & ~1, raws[0].shape[1] & ~1
    span = float(max(1, white - black))
    dead_level = dead_pixel_level(black)
    clip_level = black + 0.97 * span
    strict = len(raws) < 3
    phases = ((0, 0), (0, 1), (1, 0), (1, 1))

    def search(phase):
        dy, dx = phase
        planes = [raw[dy:height:2, dx:width:2].astype(np.float32) for raw in raws]
        ys, xs, scores = _hot_pixels_in_plane(planes, dead_level, clip_level, span, strict)
        return ys * 2 + dy, xs * 2 + dx, scores

    with ThreadPoolExecutor(max_workers=len(phases)) as pool:
        results = list(pool.map(search, phases))
    ys = np.concatenate([result[0] for result in results])
    if not len(ys):
        return empty
    xs = np.concatenate([result[1] for result in results])
    limit = max(16, int(height * width * HOT_PIXEL_FRACTION))
    order = np.argsort(np.concatenate([result[2] for result in results]))[::-1][:limit]
    return ys[order].astype(np.intp), xs[order].astype(np.intp)


def repair_defects(raw, black, hot_pixels=None):
    """Replace dead (zeroed by the camera) and hot photosites, in place.

    Canon zeroes the sensor's mapped defective pixels in the RAW stream; left as is
    they show up as fixed coloured specks. Each one takes the median of its valid
    same-colour neighbours, two pixels away, then four or eight pixels away for a
    cluster of defects.
    """
    defective = raw < dead_pixel_level(black)
    if hot_pixels is not None and len(hot_pixels[0]):
        inside = (hot_pixels[0] < raw.shape[0]) & (hot_pixels[1] < raw.shape[1])
        defective[hot_pixels[0][inside], hot_pixels[1][inside]] = True
    ys, xs = np.nonzero(defective)
    if not len(ys):
        return raw
    height, width = raw.shape
    replacement = np.full(len(ys), np.nan, dtype=np.float32)
    for reach in (1, 2, 4):
        todo = np.nonzero(np.isnan(replacement))[0]
        if not len(todo):
            break
        ty, tx = ys[todo], xs[todo]
        values = np.full((len(_SAME_COLOUR_OFFSETS), len(todo)), np.nan, dtype=np.float32)
        for slot, (oy, ox) in enumerate(_SAME_COLOUR_OFFSETS):
            ny, nx = ty + oy * reach, tx + ox * reach
            inside = (ny >= 0) & (ny < height) & (nx >= 0) & (nx < width)
            cy, cx = ny[inside], nx[inside]
            good = ~defective[cy, cx]
            values[slot, np.nonzero(inside)[0][good]] = raw[cy[good], cx[good]]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # all neighbours defective
            replacement[todo] = np.nanmedian(values, axis=0)
    replacement = np.where(np.isnan(replacement), black, replacement)
    raw[ys, xs] = np.rint(replacement).astype(raw.dtype)
    return raw


def mlv_blocks(data):
    offset = 0
    while offset + 16 <= len(data):
        block_type = data[offset:offset + 4]
        size = struct.unpack_from("<I", data, offset + 4)[0]
        if size < 16 or offset + size > len(data):
            raise ValueError(tr("Bloc MLV invalide à l’octet {offset} (taille {size}).", offset=offset, size=size))
        yield offset, block_type, size
        offset += size


class CrxMlv:
    def __init__(self, path):
        self.path = Path(path)
        if self.path.suffix.lower() != ".mlv":
            raise ValueError(tr("Ouvre le fichier principal .MLV, pas une partie .M00."))

        base = self.path.with_suffix("")
        extra_parts = sorted(glob.glob(str(base) + ".M[0-9][0-9]"))
        self.paths = [self.path] + [Path(part) for part in extra_parts]
        self.files = []
        self.maps = []
        self.frames = []
        self.width = self.height = self.bpp = 0
        self.black = 0
        self.white = 16383
        self.fps = 25.0
        self.video_class = 0
        self.camera_name = ""
        self.lens_name = ""
        self.focal_length = 0.0
        self.aperture = 0.0
        self.focus_distance = 0.0
        self.repair_defects = True
        self._hot_pixels = None
        self._defect_lock = threading.Lock()
        try:
            for part in self.paths:
                file_obj = open(part, "rb")
                if os.path.getsize(part) == 0:
                    file_obj.close()
                    raise ValueError(tr("Le fichier est vide : {path}", path=part))
                self.files.append(file_obj)
                self.maps.append(mmap.mmap(file_obj.fileno(), 0, access=mmap.ACCESS_READ))
            self._scan()
        except Exception:
            self.close()
            raise

    def close(self):
        for data in self.maps:
            data.close()
        for file_obj in self.files:
            file_obj.close()
        self.maps.clear()
        self.files.clear()

    def _scan(self):
        for part_index, data in enumerate(self.maps):
            for offset, kind, size in mlv_blocks(data):
                if kind == b"MLVI":
                    if size < 52:
                        raise ValueError(tr("En-tête MLVI trop court."))
                    self.video_class = struct.unpack_from("<H", data, offset + 32)[0]
                    numerator, denominator = struct.unpack_from("<II", data, offset + 44)
                    if numerator and denominator:
                        self.fps = numerator / denominator
                elif kind == b"IDNT":
                    if size >= 48:
                        self.camera_name = (
                            data[offset + 16:offset + 48]
                            .split(b"\0", 1)[0]
                            .decode("utf-8", errors="replace")
                            .strip()
                        )
                elif kind == b"LENS":
                    if size >= 22:
                        focal_length, focus_distance, aperture = struct.unpack_from(
                            "<HHH", data, offset + 16
                        )
                        if focal_length:
                            self.focal_length = float(focal_length)
                        if aperture:
                            self.aperture = aperture / 100.0
                        if focus_distance != 65535:
                            self.focus_distance = float(focus_distance)
                    if size >= 64:
                        self.lens_name = (
                            data[offset + 32:offset + 64]
                            .split(b"\0", 1)[0]
                            .decode("utf-8", errors="replace")
                            .strip()
                        )
                elif kind == b"ELNS":
                    if size > 31:
                        extended_name = (
                            data[offset + 31:offset + size]
                            .split(b"\0", 1)[0]
                            .decode("utf-8", errors="replace")
                            .strip()
                        )
                        if extended_name:
                            self.lens_name = extended_name
                elif kind == b"RAWI":
                    if size < 56:
                        raise ValueError(tr("Bloc RAWI trop court."))
                    self.width, self.height = struct.unpack_from("<HH", data, offset + 16)
                    self.bpp, self.black, self.white = struct.unpack_from(
                        "<iii", data, offset + 44
                    )
                elif kind == b"VIDF":
                    if size < 32:
                        raise ValueError(tr("Bloc VIDF trop court."))
                    timestamp = struct.unpack_from("<Q", data, offset + 8)[0]
                    number = struct.unpack_from("<I", data, offset + 16)[0]
                    frame_space = struct.unpack_from("<I", data, offset + 28)[0]
                    record_offset = offset + 32 + frame_space
                    if record_offset > offset + size:
                        raise ValueError(tr("VIDF {number} : espace d’image invalide.", number=number))
                    self.frames.append(
                        Frame(part_index, record_offset, offset + size - record_offset,
                              number, timestamp)
                    )
        if not self.video_class & 0x1000:
            raise ValueError(tr("Ce MLV n’est pas marqué CRX lossless (classe vidéo 0x1000 absente)."))
        if not self.width or not self.height or not self.bpp:
            raise ValueError(tr("Métadonnées RAWI manquantes ou invalides."))
        if not self.frames:
            raise ValueError(tr("Aucune image VIDF trouvée dans le clip."))

    def crx_data(self, index):
        frame = self.frames[index]
        data = self.maps[frame.part]
        start, end = frame.offset, frame.offset + frame.length
        if end - start < 192:
            raise ValueError(tr("Image {number} : enregistrement CRXV tronqué.", number=frame.number))
        magic, version, count, header_size, encode_us = struct.unpack_from(
            "<4sIIII", data, start
        )
        if magic != b"CRXV" or version != 1 or not 0 < count <= 32 or not 0 < header_size <= 1024:
            raise ValueError(tr("Image {number} : en-tête CRXV invalide.", number=frame.number))
        sizes = struct.unpack_from(f"<{count}I", data, start + 32)
        header_start = start + 192
        header_end = header_start + header_size
        if header_end > end:
            raise ValueError(tr("Image {number} : en-tête CMP1 tronqué.", number=frame.number))
        cmp1 = data[header_start:header_end]
        cursor = header_start + ALIGN64(header_size)
        samples = []
        for size in sizes:
            if not size:
                continue
            if cursor + size > end:
                raise ValueError(tr("Image {number} : données CRX tronquées.", number=frame.number))
            samples.append(data[cursor:cursor + size])
            cursor += ALIGN64(size)
        if not samples:
            raise ValueError(tr("Image {number} : données CRX absentes.", number=frame.number))
        return cmp1, b"".join(samples), encode_us

    def decode(self, index, cancel_event=None):
        raw, bits, encode_us = self._decode_raw(index, cancel_event)
        if self.repair_defects:
            repair_defects(raw, self.black, self.hot_pixels(cancel_event))
        return raw, bits, encode_us

    def hot_pixels(self, cancel_event=None):
        """Photosites stuck far from their neighbours in several frames of the clip."""
        with self._defect_lock:
            if self._hot_pixels is None:
                count = len(self.frames)
                indices = sorted({
                    int(i) for i in
                    np.linspace(0, count - 1, min(HOT_PIXEL_SAMPLE_FRAMES, count))
                })

                def sample(i):
                    try:
                        return self._decode_raw(i, cancel_event)[0]
                    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                        return None  # a damaged frame only leaves the map less sure

                with ThreadPoolExecutor(max_workers=len(indices)) as pool:
                    raws = list(pool.map(sample, indices))
                if cancel_event is not None and cancel_event.is_set():
                    raise ExportCancelled()
                self._hot_pixels = find_hot_pixels(raws, self.black, self.white)
            return self._hot_pixels

    def _decode_raw(self, index, cancel_event=None):
        if not CRXDEC.is_file():
            raise FileNotFoundError(tr("Décodeur introuvable : {path}", path=CRXDEC))
        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelled()
        cmp1, sample, encode_us = self.crx_data(index)
        with tempfile.TemporaryDirectory(prefix="ml_crx_") as folder:
            cmp_path = Path(folder) / "frame.cmp1"
            sample_path = Path(folder) / "frame.crx"
            raw_path = Path(folder) / "frame.u16"
            cmp_path.write_bytes(cmp1)
            sample_path.write_bytes(sample)
            command = [str(CRXDEC), str(cmp_path), str(sample_path), str(raw_path)]
            if cancel_event is None:
                result = subprocess.run(
                    command, capture_output=True, text=True, timeout=30, check=False,
                )
                stdout, stderr, returncode = (
                    result.stdout, result.stderr, result.returncode
                )
            else:
                process = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                )
                stdout, stderr = _communicate_cancellable(
                    process, cancel_event, timeout=30
                )
                returncode = process.returncode
            if returncode:
                detail = (stderr or stdout).strip()
                raise RuntimeError(
                    tr("CRX n’a pas décodé l’image {number} : {detail}", number=self.frames[index].number, detail=detail or f"code {returncode}")
                )
            match = re.search(
                r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)", stdout, re.MULTILINE
            )
            if not match:
                raise RuntimeError(tr("Réponse inattendue du décodeur CRX : {output}", output=stdout.strip()))
            width, height, bits = map(int, match.groups()[:3])
            expected_bytes = width * height * 2
            if raw_path.stat().st_size != expected_bytes:
                raise RuntimeError(
                    tr("Image décodée incomplète : {size} octets, {expected} attendus ({width}x{height}).", size=raw_path.stat().st_size, expected=expected_bytes, width=width, height=height)
                )
            raw = np.fromfile(raw_path, dtype="<u2").reshape(height, width)
        return raw, bits, encode_us


def _smoothstep(edge0, edge1, value):
    amount = np.clip((value - edge0) / (edge1 - edge0), 0, 1)
    return amount * amount * (3 - 2 * amount)


def _hsv_to_rgb(hue, saturation, value):
    hue6 = np.mod(hue, 360) / 60
    chroma = value * saturation
    x = chroma * (1 - np.abs(np.mod(hue6, 2) - 1))
    zero = np.zeros_like(chroma)
    sector = np.floor(hue6).astype(np.int8) % 6
    red = np.select(
        (sector == 0, sector == 1, sector == 2, sector == 3, sector == 4, sector == 5),
        (chroma, x, zero, zero, x, chroma),
    )
    green = np.select(
        (sector == 0, sector == 1, sector == 2, sector == 3, sector == 4, sector == 5),
        (x, chroma, chroma, x, zero, zero),
    )
    blue = np.select(
        (sector == 0, sector == 1, sector == 2, sector == 3, sector == 4, sector == 5),
        (zero, zero, x, chroma, chroma, x),
    )
    minimum = value - chroma
    return np.stack((red + minimum, green + minimum, blue + minimum), axis=-1)


def _apply_hsl(rgb, adjustments):
    maximum = np.max(rgb, axis=-1)
    minimum = np.min(rgb, axis=-1)
    delta = maximum - minimum
    hue = np.zeros_like(maximum)
    nonzero = delta > 1e-8
    red_max = nonzero & (maximum == rgb[..., 0])
    green_max = nonzero & (maximum == rgb[..., 1])
    blue_max = nonzero & (maximum == rgb[..., 2])
    hue[red_max] = np.mod(
        (rgb[..., 1][red_max] - rgb[..., 2][red_max]) / delta[red_max], 6
    )
    hue[green_max] = (rgb[..., 2][green_max] - rgb[..., 0][green_max]) / delta[green_max] + 2
    hue[blue_max] = (rgb[..., 0][blue_max] - rgb[..., 1][blue_max]) / delta[blue_max] + 4
    hue *= 60
    saturation = np.divide(delta, maximum, out=np.zeros_like(delta), where=maximum > 1e-8)
    value = maximum

    hue_shift = np.zeros_like(hue)
    saturation_shift = np.zeros_like(hue)
    luminance_shift = np.zeros_like(hue)
    for centre, (hue_value, saturation_value, luminance_value) in zip(HSL_CENTRES, adjustments):
        distance = np.mod(hue - centre + 180, 360) - 180
        weight = np.exp(-0.5 * (distance / 30.0) ** 2) * (saturation > 0.015)
        hue_shift += weight * hue_value
        saturation_shift += weight * saturation_value / 100
        luminance_shift += weight * luminance_value / 100
    hue += hue_shift
    saturation = np.clip(saturation * (1 + saturation_shift), 0, 1)
    value = np.clip(value * (1 + luminance_shift * 0.5), 0, 1)
    return _hsv_to_rgb(hue, saturation, value)


def _spatial_denoise(rgb, strength):
    amount = float(np.clip(strength / 100.0, 0.0, 1.0))
    sigma = 0.01 + amount * 0.12
    padded = np.pad(rgb, ((1, 1), (1, 1), (0, 0)), mode="edge")
    center = padded[1:-1, 1:-1]
    weighted = center.copy()
    total_weight = np.ones(center.shape[:2], dtype=np.float32)
    for dy, dx, spatial_weight in (
        (-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
        (-1, -1, 0.707), (-1, 1, 0.707), (1, -1, 0.707), (1, 1, 0.707),
    ):
        neighbor = padded[1 + dy:1 + dy + rgb.shape[0],
                          1 + dx:1 + dx + rgb.shape[1]]
        difference = neighbor - center
        range_weight = np.exp(
            -np.sum(difference * difference, axis=-1) / (2 * sigma * sigma)
        )
        weight = range_weight * spatial_weight
        weighted += neighbor * weight[..., None]
        total_weight += weight
    filtered = weighted / total_weight[..., None]
    return np.clip(rgb + amount * (filtered - rgb), 0, 1)


# Fixed camera-to-display gains applied before grading (daylight-ish RGGB balance of the EOS RP).
CAMERA_GAINS = (2.0, 1.0, 1.6)
LUMA = np.array((0.2126, 0.7152, 0.0722), dtype=np.float32)
TONE_TABLE_SIZE = 65536
RENDER_CHUNK_ROWS = 64
_render_pool = None
_render_pool_lock = threading.Lock()
_render_local = threading.local()


WB_REFERENCE_K = 6500.0
WB_MIN_K = 1500.0
WB_MAX_K = 15000.0
# Red/blue correction per mired of light colour (Canon daylight vs tungsten multipliers).
WB_STOPS_PER_MIRED = 0.008
WB_TINT_STOPS = 0.006


def _white_balance_shift(temperature):
    """Red/blue correction in stops for a light of this colour temperature.

    Like Lightroom or MLV App, the setting is the colour of the light: a low value
    (tungsten) adds blue and removes red, a high value (shade) does the opposite.
    """
    temperature = float(np.clip(temperature, WB_MIN_K, WB_MAX_K))
    return WB_STOPS_PER_MIRED * (1e6 / temperature - 1e6 / WB_REFERENCE_K)


def _white_balance_gains(temperature, tint):
    shift = _white_balance_shift(temperature)
    return np.array(
        (
            2 ** (-shift / 2),
            2 ** (-tint * WB_TINT_STOPS),
            2 ** (shift / 2),
        ),
        dtype=np.float32,
    )


def estimate_white_balance(raw, black, x, y, patch_size=32, white=None):
    """Temperature/tint that render the RGGB patch around (x, y) as neutral grey.

    x and y are relative positions (0..1) in the image. The patch is aligned on the
    RGGB grid, saturated 2x2 cells are ignored, and the fixed camera gains applied by
    the preview and the export are taken into account, so the picked area comes out
    grey with the returned settings (within the slider ranges).
    """
    raw = np.asarray(raw)
    if raw.ndim != 2 or raw.size == 0:
        raise ValueError(tr("Image RAW invalide pour la pipette WB."))
    height, width = raw.shape[0] & ~1, raw.shape[1] & ~1
    patch_size = min(patch_size, height, width) & ~1
    if patch_size < 2:
        raise ValueError(tr("Image trop petite pour échantillonner la balance des blancs."))
    raw_x = round(float(x) * width)
    raw_y = round(float(y) * height)
    # Even offsets keep patch[0::2, 0::2] on red pixels.
    left = max(0, min(width - patch_size, raw_x - patch_size // 2)) & ~1
    top = max(0, min(height - patch_size, raw_y - patch_size // 2)) & ~1
    patch = raw[top:top + patch_size, left:left + patch_size].astype(np.float32)
    cells = np.stack(
        (patch[0::2, 0::2], patch[0::2, 1::2], patch[1::2, 0::2], patch[1::2, 1::2]),
        axis=-1,
    ).reshape(-1, 4)
    if white is not None and white > black:
        usable = cells.max(axis=1) < black + 0.97 * (white - black)
        if not np.any(usable):
            raise ValueError(tr("Zone saturée : choisis une zone neutre moins claire."))
        cells = cells[usable]
    cells = np.maximum(cells - black, 0)
    red = float(np.mean(cells[:, 0])) * CAMERA_GAINS[0]
    green = float(np.mean(cells[:, 1:3])) * CAMERA_GAINS[1]
    blue = float(np.mean(cells[:, 3])) * CAMERA_GAINS[2]
    if min(red / CAMERA_GAINS[0], green, blue / CAMERA_GAINS[2]) <= 1:
        raise ValueError(tr("Échantillon trop sombre pour calculer la balance des blancs."))
    # Gains are (2^(-s/2), 2^(-0.006 t), 2^(s/2)) with s the red/blue shift of the
    # temperature: solve red = blue for s, then green = red for t.
    mired = 1e6 / WB_REFERENCE_K + float(np.log2(red / blue)) / WB_STOPS_PER_MIRED
    temperature = WB_MAX_K if mired <= 1e6 / WB_MAX_K else 1e6 / mired
    temperature = float(np.clip(temperature, WB_MIN_K, WB_MAX_K))
    shift = _white_balance_shift(temperature)
    tint = float(np.clip(
        (shift / 2 - np.log2(red / green)) / WB_TINT_STOPS, -100, 100
    ))
    return temperature, tint


@dataclass(frozen=True)
class _RenderPlan:
    grade: GradeSettings
    gains: np.ndarray
    halo: int
    tones: bool
    colour: bool
    toning: bool
    hsl: bool
    detail: bool
    table: np.ndarray
    shared_table: bool
    lut3d: object
    output_bits: int
    oidn_quality: object = None  # OIDN quality level, or None for the simple filter


def _tone_curve(values, grade):
    curve_x, curve_y = zip(*grade.curve)
    if len(curve_x) > 2:
        values = np.interp(
            values, np.asarray(curve_x, dtype=np.float32), np.asarray(curve_y, dtype=np.float32)
        ).astype(np.float32)
    return values


def _rec709(values):
    values = np.asarray(values, dtype=np.float32)
    return np.where(
        values < 0.018,
        values * 4.5,
        1.099 * np.power(np.maximum(values, 0), 0.45) - 0.099,
    ).astype(np.float32)


def _quantize(values, output_bits):
    if output_bits is None:
        return np.clip(values, 0, 1).astype(np.float32)
    max_value = 255 if output_bits == 8 else 65535
    dtype = np.uint8 if output_bits == 8 else np.uint16
    return (np.clip(values, 0, 1) * max_value + 0.5).astype(dtype)


_OIDN_QUALITY = {
    "fast": oidn_denoise.QUALITY_FAST,
    "balanced": oidn_denoise.QUALITY_BALANCED,
    "high": oidn_denoise.QUALITY_HIGH,
}


def _oidn_quality(grade, preview):
    """OIDN quality for this render, or None when the simple filter is used."""
    if grade is None or grade.noise_reduction <= 0 or grade.denoiser != "oidn":
        return None
    if oidn_denoise.shared_denoiser() is None:
        return None
    if preview:
        return oidn_denoise.QUALITY_FAST
    return _OIDN_QUALITY.get(grade.denoise_quality, oidn_denoise.QUALITY_BALANCED)


def _render_plan(grade, lut, output_bits, oidn_quality=None):
    """Precompute everything that does not depend on the pixels.

    The per-channel end of the chain (tone curve, Rec.709 gamma, 1D LUT, quantisation)
    is folded into one 65536-entry table per channel.
    """
    grade = grade or GradeSettings()
    gains = _white_balance_gains(grade.temperature, grade.tint) * np.float32(2 ** grade.exposure)
    x = np.linspace(0.0, 1.0, TONE_TABLE_SIZE, dtype=np.float32)
    toned = _rec709(_tone_curve(x, grade))
    lut3d = None
    if lut is not None and lut.size_3d is not None:
        lut3d = lut
        table = toned[:, None].repeat(3, axis=1)
    else:
        table = toned[:, None].repeat(3, axis=1)
        if lut is not None:
            table = lut.apply(table)
        table = _quantize(table, output_bits)
    detail = bool(grade.clarity or grade.sharpening)
    return _RenderPlan(
        grade=grade,
        gains=gains,
        halo=(1 if grade.noise_reduction > 0 and oidn_quality is None else 0)
        + (1 if detail else 0),
        tones=bool(grade.shadows or grade.highlights or grade.blacks or grade.whites),
        colour=bool(grade.saturation != 1.0 or grade.vibrance),
        toning=bool(grade.shadow_toning or grade.highlight_toning),
        hsl=any(any(value for value in row) for row in grade.hsl),
        detail=detail,
        table=np.ascontiguousarray(table),
        shared_table=bool(np.array_equal(table[:, 0], table[:, 1])
                          and np.array_equal(table[:, 1], table[:, 2])),
        lut3d=lut3d,
        output_bits=output_bits,
        oidn_quality=oidn_quality,
    )


def _grade_linear(rgb, plan):
    """Colour grading in linear light, in place where possible; returns float RGB in [0, 1]."""
    grade = plan.grade
    np.clip(rgb, 0, 1, out=rgb)
    if grade.noise_reduction > 0 and plan.oidn_quality is None:
        rgb = _spatial_denoise(rgb, grade.noise_reduction)
    rgb *= plan.gains
    if grade.contrast != 1.0:
        rgb -= np.float32(0.18)
        rgb *= np.float32(grade.contrast)
        rgb += np.float32(0.18)
    np.clip(rgb, 0, 1, out=rgb)

    if plan.tones:
        luminance = rgb @ LUMA
        shadow_mask = 1 - _smoothstep(0.05, 0.7, luminance)
        highlight_mask = _smoothstep(0.3, 0.95, luminance)
        rgb += (
            np.float32(grade.shadows * 0.0025) * shadow_mask
            + np.float32(grade.highlights * 0.0025) * highlight_mask
            + np.float32(grade.blacks * 0.0015) * shadow_mask ** 2
            + np.float32(grade.whites * 0.0015) * highlight_mask ** 2
        )[..., None]
        np.clip(rgb, 0, 1, out=rgb)

    if plan.colour:
        luminance = (rgb @ LUMA)[..., None]
        factor = np.float32(grade.saturation)
        if grade.vibrance:
            chroma_range = rgb.max(axis=-1, keepdims=True) - rgb.min(axis=-1, keepdims=True)
            factor = factor * (1 + np.float32(grade.vibrance) * (1 - chroma_range))
        rgb -= luminance
        rgb *= factor
        rgb += luminance

    if plan.detail:
        luminance = rgb @ LUMA
        padded = np.pad(luminance, 1, mode="edge")
        blurred = (
            padded[1:-1, 1:-1] * 4
            + padded[:-2, 1:-1]
            + padded[2:, 1:-1]
            + padded[1:-1, :-2]
            + padded[1:-1, 2:]
        ) / 8
        detail = (luminance - blurred)[..., None]
        rgb += detail * np.float32(grade.clarity * 0.04 + grade.sharpening * 0.025)

    if plan.hsl:
        rgb = _apply_hsl(np.clip(rgb, 0, 1), grade.hsl).astype(np.float32)

    if plan.toning:
        luminance = rgb @ LUMA
        for colour, strength, mask in (
            (grade.shadow_color, grade.shadow_toning, 1 - _smoothstep(0.1, 0.7, luminance)),
            (grade.highlight_color, grade.highlight_toning, _smoothstep(0.3, 0.9, luminance)),
        ):
            if strength:
                tint = np.asarray(colour, dtype=np.float32) - 0.5
                rgb += mask[..., None] * np.float32(strength * 0.01) * tint
    np.clip(rgb, 0, 1, out=rgb)
    return rgb


def _finish(rgb, plan):
    """Tone curve, gamma, LUT and quantisation through the precomputed table."""
    index = np.multiply(rgb, TONE_TABLE_SIZE - 1, out=rgb)
    index += np.float32(0.5)
    index = index.astype(np.uint16)
    table = plan.table
    if plan.shared_table:
        output = table[:, 0][index]
    else:
        output = np.empty(index.shape, dtype=table.dtype)
        for channel in range(3):
            output[..., channel] = table[:, channel][index[..., channel]]
    if plan.lut3d is not None:
        output = _quantize(plan.lut3d.apply(output), plan.output_bits)
    return output


def _get_render_pool():
    global _render_pool
    with _render_pool_lock:
        if _render_pool is None:
            _render_pool = ThreadPoolExecutor(
                max_workers=max(1, os.cpu_count() or 2),
                thread_name_prefix="crx-render",
            )
        return _render_pool


def _run_rows(height, task):
    """Run task(start, stop) over row bands, in parallel unless already inside a band."""
    bands = [
        (start, min(height, start + RENDER_CHUNK_ROWS))
        for start in range(0, height, RENDER_CHUNK_ROWS)
    ]
    if len(bands) <= 1 or getattr(_render_local, "inside", False):
        for band in bands:
            task(*band)
        return

    def run(band):
        _render_local.inside = True
        try:
            task(*band)
        finally:
            _render_local.inside = False

    for future in [_get_render_pool().submit(run, band) for band in bands]:
        future.result()


def _render(height, width, source, plan):
    """Grade rows produced by source(start, stop) -> float32 linear RGB, band by band."""
    if plan.output_bits is None:
        dtype = np.float32
    else:
        dtype = np.uint8 if plan.output_bits == 8 else np.uint16
    output = np.empty((height, width, 3), dtype=dtype)
    halo = plan.halo

    def task(start, stop):
        first = max(0, start - halo)
        last = min(height, stop + halo)
        block = _grade_linear(source(first, last), plan)
        block = block[start - first:start - first + (stop - start)]
        if plan.output_bits is None:
            output[start:stop] = block
        else:
            output[start:stop] = _finish(np.ascontiguousarray(block), plan)

    _run_rows(height, task)
    return output


def apply_grade(linear_rgb, grade=None, lut=None):
    """Grade linear RGB and return display-referred float RGB in [0, 1]."""
    linear_rgb = np.asarray(linear_rgb, dtype=np.float32)
    plan = _render_plan(grade, None, None)
    height, width = linear_rgb.shape[:2]
    graded = _render(
        height, width, lambda start, stop: linear_rgb[start:stop].copy(), plan
    )
    rgb = _rec709(_tone_curve(graded, plan.grade))
    if lut is not None:
        rgb = lut.apply(rgb)
    return np.clip(rgb, 0, 1)


def _camera_scale(black, white):
    span = max(1.0, float(white - black))
    return np.array(CAMERA_GAINS, dtype=np.float32) / np.float32(span)


def _bayer_quarter(raw, black, white):
    """Half-resolution linear RGB from the RGGB quads (preview)."""
    height, width = raw.shape[0] & ~1, raw.shape[1] & ~1
    scale = _camera_scale(black, white)
    black = np.float32(black)

    def source(start, stop):
        quads = raw[2 * start:2 * stop, :width]
        rgb = np.empty((stop - start, width // 2, 4), dtype=np.float32)
        rgb[..., 0] = quads[0::2, 0::2]
        rgb[..., 1] = quads[0::2, 1::2]
        rgb[..., 2] = quads[1::2, 1::2]
        rgb[..., 3] = quads[1::2, 0::2]
        rgb -= black
        np.maximum(rgb, 0, out=rgb)
        rgb[..., 1] += rgb[..., 3]
        rgb[..., 1] *= np.float32(0.5)
        rgb = rgb[..., :3]
        rgb *= scale
        return rgb

    return height // 2, width // 2, source


def _bilinear_source(raw, black, white):
    """Bilinear RGGB demosaic of any row range (rows outside the image are edge-padded)."""
    height, width = raw.shape[0] & ~1, raw.shape[1] & ~1
    scale = _camera_scale(black, white)
    black = np.float32(black)

    def source(start, stop):
        top = max(0, (start - 2) & ~1)
        bottom = min(height, stop + 2)
        block = raw[top:bottom, :width].astype(np.float32)
        padded = np.pad(block, 1, mode="edge")
        center = padded[1:-1, 1:-1]
        up, down = padded[:-2, 1:-1], padded[2:, 1:-1]
        left, right = padded[1:-1, :-2], padded[1:-1, 2:]
        rows, columns = block.shape
        rgb = np.empty((rows, columns, 3), dtype=np.float32)
        red, green, blue = rgb[..., 0], rgb[..., 1], rgb[..., 2]
        red[::2, ::2] = center[::2, ::2]
        red[::2, 1::2] = (left[::2, 1::2] + right[::2, 1::2]) * 0.5
        red[1::2, ::2] = (up[1::2, ::2] + down[1::2, ::2]) * 0.5
        red[1::2, 1::2] = (
            padded[:-2, :-2][1::2, 1::2] + padded[:-2, 2:][1::2, 1::2]
            + padded[2:, :-2][1::2, 1::2] + padded[2:, 2:][1::2, 1::2]
        ) * 0.25
        blue[1::2, 1::2] = center[1::2, 1::2]
        blue[::2, 1::2] = (up[::2, 1::2] + down[::2, 1::2]) * 0.5
        blue[1::2, ::2] = (left[1::2, ::2] + right[1::2, ::2]) * 0.5
        blue[::2, ::2] = (
            padded[:-2, :-2][::2, ::2] + padded[:-2, 2:][::2, ::2]
            + padded[2:, :-2][::2, ::2] + padded[2:, 2:][::2, ::2]
        ) * 0.25
        green[::2, 1::2] = center[::2, 1::2]
        green[1::2, ::2] = center[1::2, ::2]
        green[::2, ::2] = (
            up[::2, ::2] + down[::2, ::2] + left[::2, ::2] + right[::2, ::2]
        ) * 0.25
        green[1::2, 1::2] = (
            up[1::2, 1::2] + down[1::2, 1::2] + left[1::2, 1::2] + right[1::2, 1::2]
        ) * 0.25
        rgb -= black
        rgb *= scale
        return rgb[start - top:stop - top]

    return height, width, source


def _with_optics(height, width, source, optics):
    """Materialise the linear image when a geometric/optical correction needs all rows."""
    if not optics or not optics.enabled or optics.profile is None:
        return source
    linear = np.empty((height, width, 3), dtype=np.float32)

    def fill(start, stop):
        linear[start:stop] = source(start, stop)

    _run_rows(height, fill)
    corrected = apply_optical_correction(linear, optics)
    return lambda start, stop: np.array(corrected[start:stop], dtype=np.float32)


def _plane_noise(plane):
    """Robust noise deviation of one colour plane, from differences of neighbours."""
    difference = (plane[::3, 1::2][:, :-1] - plane[::3, 0::2][:, :plane[::3, 1::2].shape[1] - 1])
    sample = difference[:, ::3].ravel()
    if not sample.size:
        return 0.0
    return 1.4826 * float(np.median(np.abs(sample - np.median(sample)))) / np.sqrt(2.0)


def _oidn_mosaic(raw, black, white, plan, preview=False):
    """Denoise the RGGB mosaic with Open Image Denoise, before demosaicing.

    After demosaicing, the noise of one photosite is spread over its neighbours and
    OIDN takes it for detail. On the mosaic each sample is independent: the
    photosites are gathered into two half-resolution RGB images, (R, G1, B) and
    (R, G2, B), with white balance and exposure applied so OIDN sees the noise as it
    will be shown. Both are denoised and put back into the mosaic, blended with
    the original by the strength setting. Returns a float32 mosaic, or raw itself.
    The preview averages the two greens anyway, so it needs one pass on (R, G, B).
    """
    if plan.oidn_quality is None:
        return raw
    denoiser = oidn_denoise.shared_denoiser()
    height, width = raw.shape[0] & ~1, raw.shape[1] & ~1
    scale = _camera_scale(black, white) * plan.gains.astype(np.float32)
    black = np.float32(black)
    planes = {
        name: (raw[dy:height:2, dx:width:2].astype(np.float32) - black) * scale[channel]
        for name, dy, dx, channel in (
            ("r", 0, 0, 0), ("g1", 0, 1, 1), ("g2", 1, 0, 1), ("b", 1, 1, 2)
        )
    }
    # OIDN wants non-negative values; lift the shadows clear of the noise so that
    # clipping does not brighten them, and take the lift off afterwards.
    pedestal = np.float32(4.0 * max(_plane_noise(plane) for plane in planes.values()))
    results = {}
    if preview:
        planes["g1"] += planes["g2"]
        planes["g1"] *= np.float32(0.5)
        planes["g2"] = planes["g1"]
        passes = ("g1",)
    else:
        passes = ("g1", "g2")
    try:
        for green in passes:
            image = np.stack((planes["r"], planes[green], planes["b"]), axis=-1)
            image += pedestal
            np.maximum(image, 0, out=image)
            results[green] = denoiser.denoise(image, plan.oidn_quality) - pedestal
    except oidn_denoise.OidnError:
        return raw  # keep the frame usable without noise reduction
    results.setdefault("g2", results["g1"])
    denoised = {
        "r": (results["g1"][..., 0] + results["g2"][..., 0]) * np.float32(0.5),
        "g1": results["g1"][..., 1],
        "g2": results["g2"][..., 1],
        "b": (results["g1"][..., 2] + results["g2"][..., 2]) * np.float32(0.5),
    }
    amount = np.float32(min(1.0, plan.grade.noise_reduction / 100.0))
    mosaic = raw.astype(np.float32)
    for name, dy, dx, channel in (("r", 0, 0, 0), ("g1", 0, 1, 1), ("g2", 1, 0, 1), ("b", 1, 1, 2)):
        plane = planes[name]
        plane += amount * (denoised[name] - plane)
        mosaic[dy:height:2, dx:width:2] = plane / scale[channel] + black
    return mosaic


def preview_bayer(raw, black, white, lut=None, grade=None, optics=None):
    """Create a quick half-resolution RGGB preview with the export grade."""
    raw = np.asarray(raw)
    plan = _render_plan(grade, lut, 8, _oidn_quality(grade, preview=True))
    raw = _oidn_mosaic(raw, black, white, plan, preview=True)
    height, width, source = _bayer_quarter(raw, black, white)
    source = _with_optics(height, width, source, optics)
    rendered = _render(height, width, source, plan)
    return QImage(
        rendered.data, width, height, width * 3, QImage.Format.Format_RGB888,
    ).copy()


def develop_raw(raw, black, white, lut=None, output_bits=8, grade=None, optics=None):
    """Bilinear RGGB demosaic and colour rendering for video export."""
    raw = np.asarray(raw)
    plan = _render_plan(grade, lut, output_bits, _oidn_quality(grade, preview=False))
    raw = _oidn_mosaic(raw, black, white, plan)
    height, width, source = _bilinear_source(raw, black, white)
    source = _with_optics(height, width, source, optics)
    return _render(height, width, source, plan)


def _ffmpeg_hint(log_text):
    """Plain-language cause for FFmpeg failures the user can fix outside the viewer."""
    if "required nvenc API version" in log_text or "minimum required Nvidia driver" in log_text:
        driver = re.search(r"driver for nvenc is ([\d.]+)", log_text)
        needed = (
            tr("{driver} ou plus récent", driver=driver.group(1)) if driver else tr("plus récent")
        )
        return tr(
            "Le pilote NVIDIA installé est trop ancien pour l’encodeur NVENC de ce FFmpeg "
            "(pilote {needed} requis). Mettre à jour le pilote NVIDIA, utiliser une version "
            "plus ancienne de FFmpeg, ou choisir l’encodeur CPU ou Intel Quick Sync.\n\n",
            needed=needed,
        )
    return ""


def build_ffmpeg_command(ffmpeg, output, width, height, fps, codec, backend):
    hevc = codec == "H.265 · 10-bit"
    encoder_names = {
        ("CPU (libx264/libx265)", False): "libx264",
        ("CPU (libx264/libx265)", True): "libx265",
        ("NVIDIA NVENC", False): "h264_nvenc",
        ("NVIDIA NVENC", True): "hevc_nvenc",
        ("Intel Quick Sync", False): "h264_qsv",
        ("Intel Quick Sync", True): "hevc_qsv",
    }
    encoder = encoder_names[(backend, hevc)]
    input_pix_fmt = "rgb48le" if hevc else "rgb24"
    output_pix_fmt = "yuv420p10le" if hevc else "yuv420p"
    if backend == "Intel Quick Sync":
        output_pix_fmt = "p010le" if hevc else "nv12"
    command = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pixel_format", input_pix_fmt,
        "-video_size", f"{width}x{height}", "-framerate", f"{fps:.8f}",
        "-i", "pipe:0", "-an", "-c:v", encoder,
    ]
    if backend == "CPU (libx264/libx265)":
        command.extend(["-preset", "medium", "-crf", "20" if hevc else "18"])
    elif backend == "NVIDIA NVENC":
        command.extend(["-preset", "p1", "-rc", "vbr", "-cq", "20", "-b:v", "0"])
    else:
        command.extend(["-preset", "medium", "-global_quality", "23"])
    if hevc:
        command.extend(["-profile:v", "main10"])
    command.extend([
        "-pix_fmt", output_pix_fmt,
        "-color_primaries", "bt709", "-color_trc", "bt709",
        "-colorspace", "bt709", "-color_range", "tv",
        "-movflags", "+faststart", str(output),
    ])
    return command, encoder, input_pix_fmt


class ValueControl(QWidget):
    valueChanged = Signal(float)

    def __init__(self, label, minimum, maximum, value, step=0.1, parent=None):
        super().__init__(parent)
        self.scale = 1.0 / step
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel(label))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(round(minimum * self.scale), round(maximum * self.scale))
        layout.addWidget(self.slider, 1)
        self.spin = QDoubleSpinBox()
        self.spin.setRange(minimum, maximum)
        self.spin.setSingleStep(step)
        self.spin.setDecimals(max(0, len(str(step).partition(".")[2])))
        self.spin.setFixedWidth(82)
        layout.addWidget(self.spin)
        self.slider.valueChanged.connect(lambda number: self.spin.setValue(number / self.scale))
        self.spin.valueChanged.connect(self._spin_changed)
        self.spin.setValue(value)

    def _spin_changed(self, value):
        self.slider.blockSignals(True)
        self.slider.setValue(round(value * self.scale))
        self.slider.blockSignals(False)
        self.valueChanged.emit(value)

    def value(self):
        return self.spin.value()

    def setValue(self, value):
        self.spin.setValue(value)


class CurveEditor(QWidget):
    curveChanged = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(250, 220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.points = list(DEFAULT_CURVE)
        self.drag_index = None

    def set_curve(self, points):
        self.points = list(points)
        self.update()

    def _canvas(self):
        return self.rect().adjusted(24, 12, -12, -24)

    def paintEvent(self, event):
        event.accept()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        canvas = self._canvas()
        painter.fillRect(canvas, QColor("#202329"))
        painter.setPen(QPen(QColor("#49515b"), 1, Qt.PenStyle.DashLine))
        painter.drawLine(canvas.left(), canvas.bottom(), canvas.right(), canvas.top())
        painter.setPen(QPen(QColor("#727b86"), 1))
        for fraction in (0.25, 0.5, 0.75):
            x = canvas.left() + fraction * canvas.width()
            y = canvas.bottom() - fraction * canvas.height()
            painter.drawLine(round(x), canvas.top(), round(x), canvas.bottom())
            painter.drawLine(canvas.left(), round(y), canvas.right(), round(y))
        painter.setPen(QPen(QColor("#65c6d9"), 2))
        path_points = [
            (canvas.left() + x * canvas.width(), canvas.bottom() - y * canvas.height())
            for x, y in self.points
        ]
        for first, second in zip(path_points, path_points[1:]):
            painter.drawLine(round(first[0]), round(first[1]), round(second[0]), round(second[1]))
        painter.setBrush(QColor("#f4f6f8"))
        for x, y in path_points:
            painter.drawEllipse(round(x) - 4, round(y) - 4, 8, 8)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        canvas = self._canvas()
        if not canvas.contains(event.position().toPoint()):
            return
        x = np.clip((event.position().x() - canvas.left()) / canvas.width(), 0, 1)
        y = np.clip(1 - (event.position().y() - canvas.top()) / canvas.height(), 0, 1)
        distances = [
            ((px * canvas.width() + canvas.left() - event.position().x()) ** 2
             + ((1 - py) * canvas.height() + canvas.top() - event.position().y()) ** 2)
            for px, py in self.points
        ]
        nearest = int(np.argmin(distances))
        if distances[nearest] < 14 ** 2:
            self.drag_index = nearest
        elif len(self.points) < 12:
            self.points.append((float(x), float(y)))
            self.points.sort()
            self.drag_index = self.points.index(min(self.points, key=lambda point: abs(point[0] - x)))
            self._changed()

    def mouseMoveEvent(self, event):
        if self.drag_index is None:
            return
        canvas = self._canvas()
        x = float(np.clip((event.position().x() - canvas.left()) / canvas.width(), 0, 1))
        y = float(np.clip(1 - (event.position().y() - canvas.top()) / canvas.height(), 0, 1))
        if self.drag_index == 0:
            x = 0.0
        elif self.drag_index == len(self.points) - 1:
            x = 1.0
        else:
            low = self.points[self.drag_index - 1][0] + 0.01
            high = self.points[self.drag_index + 1][0] - 0.01
            x = float(np.clip(x, low, high))
        self.points[self.drag_index] = (x, y)
        self._changed()

    def mouseReleaseEvent(self, event):
        self.drag_index = None
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        canvas = self._canvas()
        if not canvas.contains(event.position().toPoint()):
            return
        x = (event.position().x() - canvas.left()) / canvas.width()
        if len(self.points) > 2:
            nearest = min(range(1, len(self.points) - 1),
                          key=lambda index: abs(self.points[index][0] - x))
            self.points.pop(nearest)
            self._changed()

    def _changed(self):
        self.points.sort()
        self.update()
        self.curveChanged.emit(tuple(self.points))


class GradePanel(QWidget):
    gradeChanged = Signal(object)
    pickWhiteBalance = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.grade = GradeSettings()
        self.controls = {}
        self.hsl_controls = {}
        self._build()

    def _build(self):
        tabs = QTabWidget(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(tabs)

        base = QWidget()
        base_form = QFormLayout(base)
        for key, label, low, high, value, step in (
            ("exposure", tr("Exposition (EV)"), -5, 5, 0, 0.1),
            ("temperature", tr("Température de la lumière (K)"), WB_MIN_K, WB_MAX_K, 6500, 100),
            ("tint", tr("Teinte vert ↔ magenta"), -100, 100, 0, 1),
            ("contrast", tr("Contraste"), 0.25, 2.5, 1, 0.01),
            ("highlights", tr("Hautes lumières"), -100, 100, 0, 1),
            ("shadows", tr("Ombres"), -100, 100, 0, 1),
            ("whites", tr("Blancs"), -100, 100, 0, 1),
            ("blacks", tr("Noirs"), -100, 100, 0, 1),
            ("saturation", tr("Saturation"), 0, 2, 1, 0.01),
            ("vibrance", tr("Vibrance"), -1, 1, 0, 0.01),
        ):
            control = ValueControl(label, low, high, value, step)
            control.valueChanged.connect(
                lambda number, name=key: self._set_value(name, number)
            )
            self.controls[key] = control
            base_form.addRow(control)
        white_balance_picker = QPushButton(tr("Pipette balance des blancs"))
        white_balance_picker.clicked.connect(self.pickWhiteBalance.emit)
        base_form.addRow(white_balance_picker)
        tabs.addTab(base, tr("Base"))

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_form = QFormLayout()
        self.denoiser_combo = QComboBox()
        self.denoiser_combo.addItem(tr("Open Image Denoise (IA)"), "oidn")
        self.denoiser_combo.addItem(tr("Filtre simple"), "simple")
        self.denoiser_combo.currentIndexChanged.connect(
            lambda _i: self._set_value("denoiser", self.denoiser_combo.currentData())
        )
        detail_form.addRow(tr("Réduction du bruit :"), self.denoiser_combo)
        self.denoise_quality_combo = QComboBox()
        for text, value in ((tr("Rapide"), "fast"), (tr("Équilibrée"), "balanced"), (tr("Haute"), "high")):
            self.denoise_quality_combo.addItem(text, value)
        self.denoise_quality_combo.setCurrentIndex(1)
        self.denoise_quality_combo.setToolTip(
            tr("Qualité Open Image Denoise à l'export (l'aperçu utilise toujours Rapide). "
            "Sur GPU NVIDIA, une image 4K prend environ 0,1 s en Rapide, 0,13 s en "
            "Équilibrée et 0,7 s en Haute.")
        )
        self.denoise_quality_combo.currentIndexChanged.connect(
            lambda _i: self._set_value(
                "denoise_quality", self.denoise_quality_combo.currentData()
            )
        )
        detail_form.addRow(tr("Qualité à l'export :"), self.denoise_quality_combo)
        self.denoiser_status = QLabel("")
        self.denoiser_status.setWordWrap(True)
        detail_form.addRow(self.denoiser_status)
        for key, label, minimum in (("noise_reduction", tr("Intensité de la réduction du bruit"), 0),
                                    ("clarity", tr("Clarté / microcontraste"), -100),
                                    ("sharpening", tr("Netteté"), -100)):
            control = ValueControl(label, minimum, 100, 0, 1)
            control.valueChanged.connect(
                lambda number, name=key: self._set_value(name, number)
            )
            self.controls[key] = control
            detail_form.addRow(control)
        detail_layout.addLayout(detail_form)
        detail_layout.addStretch(1)
        tabs.addTab(detail, tr("Détails"))

        curve_page = QWidget()
        curve_layout = QVBoxLayout(curve_page)
        curve_layout.addWidget(QLabel(
            tr("Courbe de tonalité — cliquer pour ajouter, déplacer pour régler, "
            "double-cliquer un point pour le supprimer.")
        ))
        self.curve_editor = CurveEditor()
        self.curve_editor.curveChanged.connect(
            lambda points: self._set_value("curve", points)
        )
        curve_layout.addWidget(self.curve_editor, 1)
        reset_curve = QPushButton(tr("Réinitialiser la courbe"))
        reset_curve.clicked.connect(lambda: self._reset_curve())
        curve_layout.addWidget(reset_curve)
        tabs.addTab(curve_page, tr("Courbe"))

        colour_page = QWidget()
        colour_layout = QVBoxLayout(colour_page)
        colour_group = QGroupBox(tr("HSL ciblé — teinte, saturation et luminance"))
        colour_grid = QGridLayout(colour_group)
        colour_grid.addWidget(QLabel(tr("Couleur")), 0, 0)
        colour_grid.addWidget(QLabel(tr("Teinte °")), 0, 1)
        colour_grid.addWidget(QLabel(tr("Saturation %")), 0, 2)
        colour_grid.addWidget(QLabel(tr("Luminance %")), 0, 3)
        for row, name in enumerate(HSL_CHANNELS, 1):
            colour_grid.addWidget(QLabel(tr(name)), row, 0)
            row_controls = []
            for column, (low, high, step) in enumerate(
                ((-180, 180, 1), (-100, 100, 1), (-100, 100, 1)), 1
            ):
                spin = QDoubleSpinBox()
                spin.setRange(low, high)
                spin.setSingleStep(step)
                spin.setDecimals(0)
                spin.setFixedWidth(80)
                colour_grid.addWidget(spin, row, column)
                spin.valueChanged.connect(
                    lambda value, index=row - 1: self._hsl_changed(index, value)
                )
                row_controls.append(spin)
            self.hsl_controls[name] = row_controls
        colour_layout.addWidget(colour_group)

        tone_group = QGroupBox(tr("Virage couleur"))
        tone_form = QFormLayout(tone_group)
        self.shadow_colour_button = QPushButton(tr("Choisir la teinte des ombres…"))
        self.shadow_colour_button.clicked.connect(
            lambda: self._choose_tone_colour("shadow")
        )
        self.shadow_toning = ValueControl(tr("Intensité ombres"), 0, 100, 0, 1)
        self.shadow_toning.valueChanged.connect(
            lambda value: self._set_value("shadow_toning", value)
        )
        self.highlight_colour_button = QPushButton(tr("Choisir la teinte des lumières…"))
        self.highlight_colour_button.clicked.connect(
            lambda: self._choose_tone_colour("highlight")
        )
        self.highlight_toning = ValueControl(tr("Intensité lumières"), 0, 100, 0, 1)
        self.highlight_toning.valueChanged.connect(
            lambda value: self._set_value("highlight_toning", value)
        )
        tone_form.addRow(self.shadow_colour_button)
        tone_form.addRow(self.shadow_toning)
        tone_form.addRow(self.highlight_colour_button)
        tone_form.addRow(self.highlight_toning)
        colour_layout.addWidget(tone_group)
        colour_layout.addStretch(1)
        tabs.addTab(colour_page, tr("HSL / Virage"))

        reset = QPushButton(tr("Réinitialiser tous les réglages"))
        reset.clicked.connect(self.reset)
        layout.addWidget(reset)

    def _set_value(self, key, value):
        self.grade = replace(self.grade, **{key: value})
        self.gradeChanged.emit(self.grade)

    def _update_hsl(self, index):
        name = HSL_CHANNELS[index]
        values = tuple(control.value() for control in self.hsl_controls[name])
        hsl = list(self.grade.hsl)
        hsl[index] = values
        self._set_value("hsl", tuple(hsl))

    def _hsl_changed(self, index, value):
        if np.isfinite(value):
            self._update_hsl(index)

    def _choose_tone_colour(self, which):
        current = getattr(self.grade, f"{which}_color")
        colour = QColorDialog.getColor(QColor.fromRgbF(*current), self)
        if not colour.isValid():
            return
        value = (colour.redF(), colour.greenF(), colour.blueF())
        self._set_value(f"{which}_color", value)
        button = getattr(self, f"{which}_colour_button")
        button.setStyleSheet(f"background-color: {colour.name()};")

    def _reset_curve(self):
        self.curve_editor.set_curve(DEFAULT_CURVE)
        self._set_value("curve", DEFAULT_CURVE)

    def set_white_balance(self, temperature, tint):
        self.controls["temperature"].setValue(temperature)
        self.controls["tint"].setValue(tint)

    def reset(self):
        self.grade = GradeSettings()
        for key, control in self.controls.items():
            control.setValue(getattr(self.grade, key))
        for name, row in self.hsl_controls.items():
            for spin, value in zip(row, self.grade.hsl[HSL_CHANNELS.index(name)]):
                spin.setValue(value)
        self.curve_editor.set_curve(self.grade.curve)
        for combo, value in ((self.denoiser_combo, self.grade.denoiser),
                             (self.denoise_quality_combo, self.grade.denoise_quality)):
            combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(value))
            combo.blockSignals(False)
        self.shadow_toning.setValue(0)
        self.highlight_toning.setValue(0)
        self.shadow_colour_button.setStyleSheet("")
        self.highlight_colour_button.setStyleSheet("")
        self.gradeChanged.emit(self.grade)


class OpticalPanel(QWidget):
    settingsChanged = Signal(object)
    downloadRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.database = None
        self.profiles = []
        self.camera_profile = None
        self.camera_maker = ""
        self.camera_model = ""
        self.lens_name = ""
        self._updating_profiles = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 8)
        group = QGroupBox(tr("Correction optique — profils Lensfun"))
        form = QFormLayout(group)
        self.clip_label = QLabel(tr("Aucun clip"))
        self.clip_label.setWordWrap(True)
        form.addRow(tr("Métadonnées :"), self.clip_label)
        self.camera_combo = QComboBox()
        self.camera_combo.currentIndexChanged.connect(self._camera_selection_changed)
        self.camera_combo.setEnabled(False)
        form.addRow(tr("Appareil :"), self.camera_combo)
        self.all_lenses_checkbox = QCheckBox(
            tr("Afficher aussi les objectifs non compatibles (adaptateurs)")
        )
        self.all_lenses_checkbox.toggled.connect(self._refresh_lens_profiles)
        form.addRow(self.all_lenses_checkbox)
        self.profile_combo = QComboBox()
        self.profile_combo.setEditable(True)
        self.profile_combo.setEnabled(False)
        self.profile_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        completer = QCompleter(self.profile_combo.model(), self.profile_combo)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.profile_combo.setCompleter(completer)
        self.profile_combo.currentIndexChanged.connect(self._selection_changed)
        self.profile_combo.activated.connect(lambda _index: self._emit_settings())
        self.profile_combo.lineEdit().editingFinished.connect(self._commit_profile_text)
        form.addRow(tr("Profil objectif :"), self.profile_combo)
        self.focal_spin = QDoubleSpinBox()
        self.focal_spin.setRange(1, 2000)
        self.focal_spin.setDecimals(1)
        self.focal_spin.setSuffix(" mm")
        self.focal_spin.setValue(50)
        self.focal_spin.valueChanged.connect(self._emit_settings)
        form.addRow(tr("Focale :"), self.focal_spin)
        self.aperture_spin = QDoubleSpinBox()
        self.aperture_spin.setRange(0.7, 64)
        self.aperture_spin.setDecimals(1)
        self.aperture_spin.setPrefix("f/")
        self.aperture_spin.setValue(8)
        self.aperture_spin.valueChanged.connect(self._emit_settings)
        form.addRow(tr("Ouverture :"), self.aperture_spin)
        self.distance_spin = QDoubleSpinBox()
        self.distance_spin.setRange(0, 10000)
        self.distance_spin.setDecimals(2)
        self.distance_spin.setSuffix(" m")
        self.distance_spin.setSpecialValueText(tr("∞ / inconnue"))
        self.distance_spin.setValue(0)
        self.distance_spin.valueChanged.connect(self._emit_settings)
        form.addRow(tr("Mise au point :"), self.distance_spin)
        self.enable_checkbox = QCheckBox(tr("Activer la correction optique"))
        self.enable_checkbox.setEnabled(False)
        self.enable_checkbox.toggled.connect(self._emit_settings)
        form.addRow(self.enable_checkbox)

        self.distortion_checkbox = QCheckBox(tr("Distorsion géométrique"))
        self.vignetting_checkbox = QCheckBox(tr("Vignettage"))
        self.tca_checkbox = QCheckBox(tr("Aberration chromatique latérale"))
        for checkbox in (
            self.distortion_checkbox,
            self.vignetting_checkbox,
            self.tca_checkbox,
        ):
            checkbox.setChecked(True)
            checkbox.setEnabled(False)
            checkbox.toggled.connect(self._emit_settings)
            form.addRow(checkbox)

        self.profile_status = QLabel(tr("Choisis un profil pour voir les corrections disponibles."))
        self.profile_status.setWordWrap(True)
        form.addRow(self.profile_status)
        self.database_status = QLabel(tr("Base Lensfun non installée."))
        self.database_status.setWordWrap(True)
        form.addRow(self.database_status)
        self.download_button = QPushButton(tr("Télécharger / remplacer la base Lensfun"))
        self.download_button.clicked.connect(self.downloadRequested.emit)
        form.addRow(self.download_button)
        layout.addWidget(group)

    def set_database(self, database):
        self.database = database
        self.database_status.setText(
            tr("Base Lensfun prête : {count} profils d’objectifs.", count=len(database.lenses))
        )
        self._populate_cameras(auto_detect=True)

    def set_database_error(self, message):
        self.database_status.setText(tr("Base Lensfun inutilisable : {message}", message=message))

    def set_download_state(self, downloading):
        self.download_button.setEnabled(not downloading)
        if downloading:
            self.database_status.setText(
                tr("Téléchargement et vérification de la base Lensfun…")
            )

    def set_clip_metadata(self, camera_name, lens_name, focal_length, aperture,
                          focus_distance):
        self.focal_spin.setValue(focal_length if focal_length else 50)
        self.aperture_spin.setValue(aperture if aperture else 8)
        self.distance_spin.setValue(focus_distance / 1000 if focus_distance else 0)
        self.camera_maker, self.camera_model = split_camera_name(camera_name)
        self.lens_name = lens_name
        details = [value for value in (camera_name, lens_name) if value]
        if focal_length:
            details.append(f"{focal_length:g} mm")
        if aperture:
            details.append(f"f/{aperture:g}")
        if focus_distance:
            details.append(tr("mise au point {distance:g} mm", distance=focus_distance))
        self.clip_label.setText(" · ".join(details) if details else tr("Métadonnées objectif absentes"))

        self._populate_cameras(auto_detect=True)

    def _populate_cameras(self, auto_detect=False):
        if not self.database:
            return
        self.camera_combo.blockSignals(True)
        self.camera_combo.clear()
        self.camera_combo.addItem(tr("Choisir / détecter l’appareil…"), None)
        seen = set()
        for camera in sorted(
            self.database.cameras,
            key=lambda item: (item.maker.casefold(), item.model.casefold()),
        ):
            key = (camera.maker, camera.model, camera.mount)
            if key in seen:
                continue
            seen.add(key)
            self.camera_combo.addItem(
                f"{camera.maker} — {camera.model} [{camera.mount}]",
                camera,
            )
        selected = (
            self.database.find_camera(self.camera_maker, self.camera_model)
            if auto_detect else None
        )
        index = 0
        if selected is not None:
            for candidate_index in range(1, self.camera_combo.count()):
                if self.camera_combo.itemData(candidate_index) == selected:
                    index = candidate_index
                    break
        self.camera_combo.setCurrentIndex(index)
        self.camera_combo.setEnabled(bool(seen))
        self.camera_combo.blockSignals(False)
        self.camera_profile = selected
        self._refresh_lens_profiles()

    def _camera_selection_changed(self, index):
        if not self.database:
            return
        self.camera_profile = self.camera_combo.itemData(index)
        self._refresh_lens_profiles()

    def _refresh_lens_profiles(self, *_args):
        if not self.database:
            return
        camera = None if self.all_lenses_checkbox.isChecked() else self.camera_profile
        self.profiles = self.database.compatible_lenses(camera)
        self._populate_profiles(auto_match=self.lens_name)

    def _populate_profiles(self, auto_match=""):
        if not self.database:
            return
        self._updating_profiles = True
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        self.profile_combo.addItem(tr("Choisir un profil Lensfun…"), None)
        seen = set()
        unique_profiles = []
        for profile in sorted(self.profiles, key=lambda item: item.label.casefold()):
            key = (profile.maker, profile.model, profile.mount)
            if key not in seen:
                seen.add(key)
                unique_profiles.append(profile)
        self.profiles = unique_profiles
        for profile in self.profiles:
            self.profile_combo.addItem(profile.label, profile)
        matched = self.database.match_lens(auto_match, self.profiles) if auto_match else None
        index = 0
        if matched is not None:
            for candidate_index in range(1, self.profile_combo.count()):
                if self.profile_combo.itemData(candidate_index) == matched:
                    index = candidate_index
                    break
        self.profile_combo.setCurrentIndex(index)
        self.profile_combo.setEnabled(bool(self.profiles))
        self.profile_combo.blockSignals(False)
        self._updating_profiles = False
        profile = self._selected_profile()
        available = self._update_correction_controls(profile)
        has_correction = any(available.values())
        self.enable_checkbox.setChecked(matched is not None and has_correction)
        self.enable_checkbox.setEnabled(profile is not None and has_correction)
        if matched is None and auto_match:
            self.database_status.setText(
                tr("Aucun profil automatique correspondant ; choisis-en un dans la liste.")
            )
        self._emit_settings()

    def _selected_profile(self):
        return self.profile_combo.currentData()

    def _selection_changed(self, _index):
        if self._updating_profiles:
            return
        profile = self._selected_profile()
        available = self._update_correction_controls(profile)
        has_correction = any(available.values())
        self.enable_checkbox.setChecked(profile is not None and has_correction)
        self.enable_checkbox.setEnabled(profile is not None and has_correction)
        self._emit_settings()

    def _update_correction_controls(self, profile):
        available = profile_correction_availability(profile)
        controls = {
            "distortion": self.distortion_checkbox,
            "vignetting": self.vignetting_checkbox,
            "tca": self.tca_checkbox,
        }
        for name, checkbox in controls.items():
            checkbox.blockSignals(True)
            checkbox.setEnabled(available[name])
            checkbox.setChecked(available[name])
            checkbox.blockSignals(False)
        names = [
            tr(label) for name, label in (
                ("distortion", tr("distorsion")),
                ("vignetting", tr("vignettage")),
                ("tca", tr("aberration chromatique")),
            )
            if available[name]
        ]
        self.profile_status.setText(
            tr("Corrections disponibles : {names}.", names=", ".join(names))
            if names else
            tr("Aucun modèle pris en charge dans ce profil "
            "(distorsion PTLens/Poly3/Poly5, vignettage PA, TCA linéaire/Poly3).")
        )
        return available

    def _commit_profile_text(self):
        index = self.profile_combo.findText(
            self.profile_combo.currentText(), Qt.MatchFlag.MatchFixedString
        )
        if index >= 0:
            self.profile_combo.setCurrentIndex(index)

    def _emit_settings(self, *_args):
        self.settingsChanged.emit(
            OpticalCorrection(
                enabled=self.enable_checkbox.isChecked(),
                profile=self._selected_profile(),
                camera=self.camera_profile,
                focal_length=self.focal_spin.value(),
                aperture=self.aperture_spin.value(),
                focus_distance=self.distance_spin.value() * 1000,
                distortion=self.distortion_checkbox.isChecked(),
                vignetting=self.vignetting_checkbox.isChecked(),
                tca=self.tca_checkbox.isChecked(),
            )
        )


class CrxViewer(QMainWindow):
    def __init__(self, initial_path=None):
        super().__init__()
        self.reader = None
        self.current_index = 0
        self.current_raw = None
        self.current_raw_index = None
        self.current_meta = None
        self.playing = False
        self.setting_slider = False
        self.render_revision = 0
        self.executor = ThreadPoolExecutor(
            max_workers=_preview_worker_count(), thread_name_prefix="crx-preview"
        )
        self.pending: dict[tuple[int, int], Future] = {}
        self.errors = {}
        self.cache = OrderedDict()
        self.export_queue = queue.Queue()
        self.export_thread = None
        self.export_cancel_event = None
        self.export_process = None
        self.export_process_lock = threading.Lock()
        self.export_running = False
        self.export_outcome_ready = False
        self.photo = None
        self.lut = None
        self.grade = GradeSettings()
        self.optics = OpticalCorrection()
        self.lensfun_database = None
        self.lensfun_queue = queue.Queue()
        self.lensfun_thread = None
        self.wb_picking = False
        self.ffmpeg_path = Path(r"C:\Program Files\FFmpeg For Audacity\bin\ffmpeg.exe")
        if not self.ffmpeg_path.is_file():
            found = shutil.which("ffmpeg")
            self.ffmpeg_path = Path(found) if found else None
        self.setWindowTitle(tr("Lecteur CRX MLV — EOS RP"))
        self.resize(1360, 850)
        self.setMinimumSize(800, 560)
        self._build()

        self.decode_timer = QTimer(self)
        self.decode_timer.setInterval(30)
        self.decode_timer.timeout.connect(self._poll)
        self.decode_timer.start()
        self.play_timer = QTimer(self)
        self.play_timer.setSingleShot(True)
        self.play_timer.timeout.connect(self.play_step)
        self.grade_timer = QTimer(self)
        self.grade_timer.setSingleShot(True)
        self.grade_timer.setInterval(100)
        self.grade_timer.timeout.connect(self._apply_current_grade)
        database_path = lensfun_data_directory()
        if database_path.exists():
            try:
                self.lensfun_database = LensDatabase(database_path).load()
            except (OSError, ValueError) as error:
                self.optics_panel.set_database_error(str(error))
            else:
                self.optics_panel.set_database(self.lensfun_database)
        self.oidn_queue = queue.Queue()
        threading.Thread(target=self._load_oidn, daemon=True).start()
        if initial_path:
            QTimer.singleShot(100, lambda: self.open_path(initial_path))

    def _load_oidn(self):
        denoiser = oidn_denoise.shared_denoiser()
        if denoiser is None:
            text = (tr("Open Image Denoise indisponible, le filtre simple le remplace. {error}", error=oidn_denoise.last_error() or ""))
        else:
            text = tr("Open Image Denoise prêt sur : {device}.", device=denoiser.device_name)
        self.oidn_queue.put(text)

    def _build(self):
        toolbar = QToolBar("Clip")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        open_action = QAction(tr("Ouvrir MLV…"), self)
        open_action.setShortcut("Ctrl+O")
        open_action.triggered.connect(self.open_dialog)
        toolbar.addAction(open_action)
        self.save_action = QAction(tr("Enregistrer l’aperçu…"), self)
        self.save_action.triggered.connect(self.save_preview)
        toolbar.addAction(self.save_action)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(tr("LUT : ")))
        self.lut_button = QPushButton(tr("Charger .cube…"))
        self.lut_button.clicked.connect(self.choose_lut)
        toolbar.addWidget(self.lut_button)
        self.lut_label = QLabel(tr("Aucune"))
        self.lut_label.setMinimumWidth(90)
        toolbar.addWidget(self.lut_label)
        clear_lut = QPushButton(tr("Retirer"))
        clear_lut.clicked.connect(self.clear_lut)
        toolbar.addWidget(clear_lut)
        toolbar.addSeparator()
        self.defects_checkbox = QCheckBox(tr("Corriger les pixels morts/chauds"))
        self.defects_checkbox.setChecked(True)
        self.defects_checkbox.setToolTip(
            tr("Remplace les photosites que le boîtier met à zéro (carte des pixels "
            "défectueux du capteur) et les pixels chauds fixes du clip.")
        )
        self.defects_checkbox.toggled.connect(self._defects_toggled)
        toolbar.addWidget(self.defects_checkbox)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(tr("Codec : ")))
        self.codec_combo = QComboBox()
        self.codec_combo.addItems(("H.264 · 8-bit", "H.265 · 10-bit"))
        toolbar.addWidget(self.codec_combo)
        toolbar.addWidget(QLabel(tr("Encodeur : ")))
        self.encoder_combo = QComboBox()
        self.encoder_combo.addItems(
            ("CPU (libx264/libx265)", "NVIDIA NVENC", "Intel Quick Sync")
        )
        toolbar.addWidget(self.encoder_combo)
        self.export_button = QPushButton(tr("Exporter MP4…"))
        self.export_button.clicked.connect(self._export_button_clicked)
        toolbar.addWidget(self.export_button)
        toolbar.addSeparator()
        self.fullscreen_action = QAction(tr("Plein écran (F11)"), self)
        self.fullscreen_action.setCheckable(True)
        self.fullscreen_action.setShortcut("F11")
        self.fullscreen_action.triggered.connect(self.toggle_fullscreen)
        toolbar.addAction(self.fullscreen_action)
        self.addAction(self.fullscreen_action)
        self.exit_fullscreen_action = QAction(tr("Quitter le plein écran"), self)
        self.exit_fullscreen_action.setShortcut("Esc")
        self.exit_fullscreen_action.setShortcutContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.exit_fullscreen_action.triggered.connect(
            lambda: self.toggle_fullscreen(False)
        )
        self.exit_fullscreen_action.setEnabled(False)
        self.addAction(self.exit_fullscreen_action)

        ffmpeg_bar = QToolBar("FFmpeg")
        ffmpeg_bar.setMovable(False)
        self.addToolBar(ffmpeg_bar)
        ffmpeg_action = QAction(tr("Choisir ffmpeg.exe…"), self)
        ffmpeg_action.triggered.connect(self.choose_ffmpeg)
        ffmpeg_bar.addAction(ffmpeg_action)
        self.ffmpeg_label = QLabel(
            str(self.ffmpeg_path) if self.ffmpeg_path else tr("FFmpeg non configuré")
        )
        ffmpeg_bar.addWidget(self.ffmpeg_label)
        ffmpeg_bar.addSeparator()
        ffmpeg_bar.addWidget(QLabel(tr("Langue : ")))
        self.language_combo = QComboBox()
        for code, name in LANGUAGES.items():
            self.language_combo.addItem(name, code)
        self.language_combo.setCurrentIndex(self.language_combo.findData(language()))
        self.language_combo.currentIndexChanged.connect(self._language_changed)
        ffmpeg_bar.addWidget(self.language_combo)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        preview_panel = QWidget()
        preview_layout = QVBoxLayout(preview_panel)
        preview_layout.setContentsMargins(8, 8, 8, 8)
        self.path_label = QLabel(tr("Aucun clip ouvert"))
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        preview_layout.addWidget(self.path_label)
        self.image_label = QLabel(tr("Ouvre un clip MLV CRX pour afficher une image."))
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setMinimumSize(400, 300)
        self.image_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.image_label.setStyleSheet("background: #15171a; color: #d7dce2;")
        preview_layout.addWidget(self.image_label, 1)

        navigation = QHBoxLayout()
        self.previous_button = QPushButton(tr("◀ Image précédente"))
        self.previous_button.clicked.connect(self.previous)
        navigation.addWidget(self.previous_button)
        self.play_button = QPushButton(tr("Lire ▶"))
        self.play_button.clicked.connect(self.toggle_play)
        navigation.addWidget(self.play_button)
        self.next_button = QPushButton(tr("Image suivante ▶"))
        self.next_button.clicked.connect(self.next)
        navigation.addWidget(self.next_button)
        self.frame_label = QLabel("—")
        self.frame_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        navigation.addWidget(self.frame_label, 1)
        preview_layout.addLayout(navigation)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.valueChanged.connect(self.slider_changed)
        preview_layout.addWidget(self.slider)

        self.grade_panel = GradePanel()
        self.grade_panel.setMinimumWidth(390)
        self.grade_panel.gradeChanged.connect(self._grade_changed)
        self.grade_panel.pickWhiteBalance.connect(self.enable_white_balance_picker)
        self.optics_panel = OpticalPanel()
        self.optics_panel.settingsChanged.connect(self._optics_changed)
        self.optics_panel.downloadRequested.connect(self.download_lensfun)
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(self.optics_panel)
        right_layout.addWidget(self.grade_panel, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(right_panel)
        splitter.addWidget(preview_panel)
        splitter.addWidget(scroll)
        self.settings_scroll = scroll
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        self.setCentralWidget(splitter)
        self.statusBar().showMessage(
            tr("Prêt — raccourcis : ← / →, espace, Ctrl+O")
        )
        self.image_label.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.image_label and event.type() == QEvent.Type.Resize:
            self._display_image()
        elif (
            watched is self.image_label
            and event.type() == QEvent.Type.MouseButtonPress
            and self.wb_picking
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self._pick_white_balance(event.position().toPoint())
            return True
        return super().eventFilter(watched, event)

    def toggle_fullscreen(self, enabled=None):
        enabled = not self.isFullScreen() if enabled is None else bool(enabled)
        if enabled == self.isFullScreen():
            return
        if enabled:
            self._was_maximized_before_fullscreen = self.isMaximized()
            self.showFullScreen()
        else:
            self.showNormal()
            if getattr(self, "_was_maximized_before_fullscreen", False):
                self.showMaximized()
        for toolbar in self.findChildren(QToolBar):
            toolbar.setVisible(not enabled)
        self.settings_scroll.setVisible(not enabled)
        self.path_label.setVisible(not enabled)
        self.statusBar().setVisible(not enabled)
        self.fullscreen_action.setChecked(enabled)
        self.exit_fullscreen_action.setEnabled(enabled)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Left:
            self.previous()
        elif event.key() == Qt.Key.Key_Right:
            self.next()
        elif event.key() == Qt.Key.Key_Space:
            self.toggle_play()
        elif event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.toggle_fullscreen(False)
        else:
            super().keyPressEvent(event)

    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Ouvrir un clip CRX MLV"), "",
            tr("Clips MLV (*.MLV);;Tous les fichiers (*)"),
        )
        if path:
            self.open_path(path)

    def open_path(self, path):
        if self.export_thread and self.export_thread.is_alive():
            QMessageBox.information(
                self, tr("Export en cours"),
                tr("Attends la fin de l’export avant d’ouvrir un autre clip."),
            )
            return
        self.stop()
        try:
            new_reader = CrxMlv(path)
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, tr("Impossible d’ouvrir le clip"), str(error))
            return
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.pending.clear()
        self.errors.clear()
        self.cache.clear()
        if self.reader:
            self.reader.close()
        self.reader = new_reader
        self.reader.repair_defects = self.defects_checkbox.isChecked()
        self.optics_panel.set_clip_metadata(
            self.reader.camera_name,
            self.reader.lens_name,
            self.reader.focal_length,
            self.reader.aperture,
            self.reader.focus_distance,
        )
        self.executor = ThreadPoolExecutor(
            max_workers=_preview_worker_count(), thread_name_prefix="crx-preview"
        )
        self.current_raw = None
        self.current_raw_index = None
        self.current_meta = None
        self.current_index = 0
        self.slider.blockSignals(True)
        self.slider.setRange(0, max(0, len(self.reader.frames) - 1))
        self.slider.setValue(0)
        self.slider.blockSignals(False)
        self.path_label.setText(self.reader.path.name)
        self.show_frame(0)

    def show_frame(self, index):
        if not self.reader:
            return
        index = max(0, min(int(index), len(self.reader.frames) - 1))
        self.current_index = index
        if self.current_raw_index != index:
            self.current_raw = None
        if index in self.cache:
            self._show_result(index, self.cache[index])
        elif index in self.errors:
            self._show_error(index, self.errors[index])
        else:
            self.statusBar().showMessage(
                tr("Décodage de l’image {n}/{total}…", n=index + 1, total=len(self.reader.frames))
            )
            self._queue_decode(index)

    @staticmethod
    def _decode_preview(reader, index, lut, grade, optics):
        raw, bits, encode_us = reader.decode(index)
        preview = preview_bayer(raw, reader.black, reader.white, lut, grade, optics)
        return (preview, bits, encode_us, raw.shape[1], raw.shape[0], raw)

    def _queue_decode(self, index):
        key = (index, self.render_revision)
        if key not in self.pending and index not in self.cache:
            self.pending[key] = self.executor.submit(
                self._decode_preview, self.reader, index, self.lut, self.grade,
                self.optics,
            )

    def _poll(self):
        for key, future in list(self.pending.items()):
            if not future.done():
                continue
            del self.pending[key]
            index, revision = key
            if future.cancelled():
                continue
            try:
                preview, bits, encode_us, width, height, raw = future.result()
                if revision != self.render_revision or self.reader is None:
                    continue
                # The RAW stays with the cached preview so the WB picker works on any shown frame.
                result = (preview, bits, encode_us, width, height, raw)
                self.cache[index] = result
                self.cache.move_to_end(index)
                while len(self.cache) > 8:
                    self.cache.popitem(last=False)
                if index == self.current_index:
                    self._show_result(index, result)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                if revision == self.render_revision:
                    self.errors[index] = error
                    if index == self.current_index:
                        self._show_error(index, error)
        self._poll_export()
        self._poll_lensfun()
        try:
            self.grade_panel.denoiser_status.setText(self.oidn_queue.get_nowait())
        except queue.Empty:
            pass

    def _grade_changed(self, grade):
        self.grade = grade
        self.render_revision += 1
        self.cache.clear()
        self.errors.clear()
        self.grade_timer.start()

    def _optics_changed(self, optics):
        self.optics = optics
        self.render_revision += 1
        self.cache.clear()
        self.errors.clear()
        self.grade_timer.start()

    def _language_changed(self, _index):
        code = self.language_combo.currentData()
        try:
            save_language(code)
        except OSError as error:
            QMessageBox.warning(self, tr("Langue"), str(error))
            return
        # Messages of the chosen language: the whole window is rebuilt at the next start.
        QMessageBox.information(
            self, LANGUAGES[code],
            TRANSLATIONS_NOTICE.get(code, TRANSLATIONS_NOTICE["en"]),
        )

    def _defects_toggled(self, enabled):
        if not self.reader:
            return
        if self.export_thread and self.export_thread.is_alive():
            self.defects_checkbox.blockSignals(True)
            self.defects_checkbox.setChecked(self.reader.repair_defects)
            self.defects_checkbox.blockSignals(False)
            return
        self.reader.repair_defects = enabled
        self.render_revision += 1
        self.cache.clear()
        self.errors.clear()
        self.current_raw = None
        self.current_raw_index = None
        self.show_frame(self.current_index)

    def _apply_current_grade(self):
        if not self.reader:
            return
        if self.current_raw is not None and self.current_raw_index == self.current_index:
            bits, encode_us, width, height = self.current_meta
            preview = preview_bayer(
                self.current_raw, self.reader.black, self.reader.white, self.lut,
                self.grade, self.optics,
            )
            result = (preview, bits, encode_us, width, height, self.current_raw)
            self.cache[self.current_index] = result
            self._show_result(self.current_index, result)
        else:
            self.show_frame(self.current_index)

    def download_lensfun(self):
        if self.lensfun_thread and self.lensfun_thread.is_alive():
            return
        self.optics_panel.set_download_state(True)

        def worker():
            try:
                database = download_lensfun_database()
            except (OSError, ValueError) as error:
                self.lensfun_queue.put(("error", str(error)))
            else:
                self.lensfun_queue.put(("done", database))

        self.lensfun_thread = threading.Thread(
            target=worker, name="lensfun-download", daemon=True
        )
        self.lensfun_thread.start()

    def _poll_lensfun(self):
        while True:
            try:
                event = self.lensfun_queue.get_nowait()
            except queue.Empty:
                return
            self.optics_panel.set_download_state(False)
            if event[0] == "done":
                self.lensfun_database = event[1]
                self.optics_panel.set_database(self.lensfun_database)
                if self.reader:
                    self.optics_panel.set_clip_metadata(
                        self.reader.camera_name,
                        self.reader.lens_name,
                        self.reader.focal_length,
                        self.reader.aperture,
                        self.reader.focus_distance,
                    )
                self.statusBar().showMessage(
                    tr("Base Lensfun installée : {count} profils.", count=len(self.lensfun_database.lenses))
                )
            else:
                self.optics_panel.set_database_error(event[1])
                QMessageBox.critical(
                    self, tr("Téléchargement Lensfun impossible"), event[1]
                )

    def choose_lut(self):
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Charger une LUT"), "",
            tr("LUT .cube (*.cube);;Tous les fichiers (*)"),
        )
        if not path:
            return
        try:
            lut = Lut3D(path)
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, tr("LUT invalide"), str(error))
            return
        self.lut = lut
        self.lut_label.setText(lut.path.name)
        self._grade_changed(self.grade)
        self.statusBar().showMessage(tr("LUT chargée : {name}", name=lut.path.name))

    def clear_lut(self):
        self.lut = None
        self.lut_label.setText(tr("Aucune"))
        self._grade_changed(self.grade)
        self.statusBar().showMessage(tr("LUT retirée."))

    def enable_white_balance_picker(self):
        if not self.reader or self.current_raw is None:
            self.statusBar().showMessage(tr("Décoder une image avant d’utiliser la pipette WB."))
            return
        self.wb_picking = True
        self.image_label.setCursor(Qt.CursorShape.CrossCursor)
        self.statusBar().showMessage(tr("Clique sur une zone neutre de l’image pour régler la balance des blancs."))

    def _pick_white_balance(self, position):
        self.wb_picking = False
        self.image_label.unsetCursor()
        if self.current_raw is None or self.current_raw_index != self.current_index:
            self.statusBar().showMessage(tr("Image RAW indisponible pour la pipette WB."))
            return
        pixmap = self.image_label.pixmap()
        if pixmap is None or pixmap.width() == 0 or pixmap.height() == 0:
            return
        area = self.image_label.contentsRect()
        display_left = area.left() + (area.width() - pixmap.width()) / 2
        display_top = area.top() + (area.height() - pixmap.height()) / 2
        x = (position.x() - display_left) / pixmap.width()
        y = (position.y() - display_top) / pixmap.height()
        if not 0 <= x <= 1 or not 0 <= y <= 1:
            self.statusBar().showMessage(tr("Clique dans l’image affichée."))
            return
        try:
            temperature, tint = estimate_white_balance(
                self.current_raw, self.reader.black, x, y, white=self.reader.white
            )
        except ValueError as error:
            self.statusBar().showMessage(str(error))
            return
        self.grade_panel.set_white_balance(temperature, tint)
        limited = temperature in (WB_MIN_K, WB_MAX_K) or abs(tint) >= 100
        self.statusBar().showMessage(
            tr("Balance des blancs estimée : {temperature:.0f} K, teinte {tint:.0f}.", temperature=temperature, tint=tint)
            + (tr(" Limite du réglage atteinte : correction partielle.") if limited else "")
        )

    def choose_ffmpeg(self):
        start = str(self.ffmpeg_path.parent) if self.ffmpeg_path else ""
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Sélectionner ffmpeg.exe"), start, tr("FFmpeg (ffmpeg.exe);;Programmes (*.exe)")
        )
        if path:
            self.ffmpeg_path = Path(path)
            self.ffmpeg_label.setText(str(self.ffmpeg_path))

    def export_dialog(self):
        if not self.reader:
            QMessageBox.information(self, tr("Aucun clip"), tr("Ouvre d’abord un clip MLV CRX."))
            return
        if self.export_running or (
            self.export_thread and self.export_thread.is_alive()
        ):
            return
        if not self.ffmpeg_path or not self.ffmpeg_path.is_file():
            QMessageBox.critical(
                self, tr("FFmpeg introuvable"),
                tr("Sélectionne le fichier ffmpeg.exe pour continuer."),
            )
            self.choose_ffmpeg()
            if not self.ffmpeg_path or not self.ffmpeg_path.is_file():
                return
        codec = self.codec_combo.currentText()
        suffix = "_H265.mp4" if codec.startswith("H.265") else "_H264.mp4"
        initial = self.reader.path.with_name(self.reader.path.stem + suffix)
        output, _ = QFileDialog.getSaveFileName(
            self, tr("Exporter la vidéo"), str(initial), tr("Vidéo MP4 (*.mp4)")
        )
        if not output:
            return
        if not Path(output).suffix:
            output += ".mp4"
        backend = self.encoder_combo.currentText()
        self.export_cancel_event = threading.Event()
        self.export_running = True
        self.export_outcome_ready = False
        args = (
            self.reader, self.ffmpeg_path, Path(output), codec, backend, self.lut,
            self.grade, self.optics, self.export_cancel_event,
        )
        self.export_button.setText(tr("Annuler l’export"))
        self.export_button.setEnabled(True)
        self.statusBar().showMessage(tr("Préparation de l’export…"))
        self.export_thread = threading.Thread(
            target=self._export_worker, args=args, daemon=True
        )
        self.export_thread.start()

    def _export_button_clicked(self):
        if self.export_running:
            if not self.export_outcome_ready:
                self.cancel_export()
            return
        self.export_dialog()

    def cancel_export(self):
        cancel_event = self.export_cancel_event
        if not self.export_running or cancel_event is None or cancel_event.is_set():
            return
        cancel_event.set()
        with self.export_process_lock:
            process = self.export_process
        if process and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        self.export_button.setText(tr("Annulation…"))
        self.export_button.setEnabled(False)
        self.statusBar().showMessage(tr("Annulation de l’export…"))

    def _export_worker(
        self, reader, ffmpeg, output, codec, backend, lut, grade, optics, cancel_event
    ):
        process = None
        log = tempfile.TemporaryFile()
        temporary_output = None
        outcome = None
        try:
            if cancel_event.is_set():
                raise ExportCancelled()
            listed_process = subprocess.Popen(
                [str(ffmpeg), "-hide_banner", "-encoders"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            listed_stdout, listed_stderr = _communicate_cancellable(
                listed_process, cancel_event, timeout=30
            )
            if listed_process.returncode:
                raise RuntimeError(
                    tr("Impossible d’interroger FFmpeg : {error}", error=listed_stderr.strip())
                )
            encoder_list = listed_stdout + listed_stderr
            hevc = codec == "H.265 · 10-bit"
            encoder = {
                ("CPU (libx264/libx265)", False): "libx264",
                ("CPU (libx264/libx265)", True): "libx265",
                ("NVIDIA NVENC", False): "h264_nvenc",
                ("NVIDIA NVENC", True): "hevc_nvenc",
                ("Intel Quick Sync", False): "h264_qsv",
                ("Intel Quick Sync", True): "hevc_qsv",
            }[(backend, hevc)]
            if not re.search(r"\b" + re.escape(encoder) + r"\b", encoder_list):
                raise RuntimeError(tr("Cette version de FFmpeg ne contient pas l’encodeur {encoder}.", encoder=encoder))
            width, height = reader.width & ~1, reader.height & ~1
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{output.stem}.",
                suffix=f".partial{output.suffix}",
                dir=output.parent,
            )
            temporary_output = Path(temporary_name)
            os.close(descriptor)
            command, encoder, _ = build_ffmpeg_command(
                ffmpeg, temporary_output, width, height, reader.fps, codec, backend
            )
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log
            )
            with self.export_process_lock:
                self.export_process = process
            if cancel_event.is_set():
                raise ExportCancelled()
            frame_count = len(reader.frames)
            output_bits = 10 if hevc else 8
            with _prefetch_export_frames(
                reader, cancel_event, lut, grade, optics, output_bits,
                width, height,
            ) as prepared_frames:
                for index, rgb in prepared_frames:
                    if cancel_event.is_set():
                        raise ExportCancelled()
                    process.stdin.write(memoryview(np.ascontiguousarray(rgb)).cast("B"))
                    if index % 5 == 0 or index + 1 == frame_count:
                        self.export_queue.put(("progress", index + 1, frame_count))
            process.stdin.close()
            return_code = process.wait()
            if cancel_event.is_set():
                raise ExportCancelled()
            if return_code:
                log.seek(0)
                detail = log.read().decode("utf-8", errors="replace").strip()
                raise RuntimeError(
                    _ffmpeg_hint(detail) + tr("FFmpeg a échoué ({code}) : {detail}", code=return_code, detail=detail[-3000:])
                )
            os.replace(temporary_output, output)
            temporary_output = None
            outcome = ("done", str(output))
        except ExportCancelled:
            outcome = ("cancelled",)
        except Exception as error:
            if cancel_event.is_set():
                outcome = ("cancelled",)
            else:
                if process and isinstance(error, OSError) and process.poll() is None:
                    # A broken pipe usually means FFmpeg stopped: let it exit to read why.
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                if process and process.poll() not in (None, 0):
                    log.seek(0)
                    detail = log.read().decode("utf-8", errors="replace").strip()
                    if detail:
                        error = RuntimeError(
                            f"{_ffmpeg_hint(detail)}{error}\n{detail[-3000:]}"
                        )
                outcome = ("error", str(error))
        finally:
            if process and process.poll() is None:
                try:
                    _terminate_process(process)
                except OSError:
                    pass
            with self.export_process_lock:
                if self.export_process is process:
                    self.export_process = None
            log.close()
            if temporary_output is not None:
                try:
                    temporary_output.unlink()
                except FileNotFoundError:
                    pass
                except OSError as error:
                    if outcome and outcome[0] == "cancelled":
                        outcome = (
                            "error",
                            tr("Export annulé, mais impossible de supprimer le fichier temporaire {path} : {error}", path=temporary_output, error=error),
                        )
                    elif outcome and outcome[0] == "error":
                        outcome = ("error", tr("{message}\nNettoyage du fichier temporaire : {error}", message=outcome[1], error=error))
                    else:
                        outcome = ("error", tr("Export terminé, mais nettoyage impossible : {error}", error=error))
            if outcome is None:
                outcome = ("error", tr("L’export s’est interrompu sans résultat."))
            self.export_outcome_ready = True
            self.export_queue.put(outcome)

    def _poll_export(self):
        while True:
            try:
                event = self.export_queue.get_nowait()
            except queue.Empty:
                break
            if event[0] == "progress":
                self.statusBar().showMessage(
                    tr("Export : image {n}/{total} décodée et encodée…", n=event[1], total=event[2])
                )
            elif event[0] == "done":
                self.export_running = False
                self.export_cancel_event = None
                self.export_outcome_ready = False
                self.export_button.setEnabled(True)
                self.export_button.setText(tr("Exporter MP4…"))
                self.statusBar().showMessage(tr("Export terminé : {path}", path=event[1]))
            elif event[0] == "cancelled":
                self.export_running = False
                self.export_cancel_event = None
                self.export_outcome_ready = False
                self.export_button.setEnabled(True)
                self.export_button.setText(tr("Exporter MP4…"))
                self.statusBar().showMessage(tr("Export annulé ; fichier partiel supprimé."))
            elif event[0] == "error":
                self.export_running = False
                self.export_cancel_event = None
                self.export_outcome_ready = False
                self.export_button.setEnabled(True)
                self.export_button.setText(tr("Exporter MP4…"))
                self.statusBar().showMessage(tr("Échec de l’export."))
                QMessageBox.critical(self, tr("Export vidéo impossible"), event[1])

    def _show_result(self, index, result):
        preview, bits, encode_us, width, height, raw = result
        self.current_raw = raw
        self.current_raw_index = index
        self.current_meta = (bits, encode_us, width, height)
        self._display_image(preview)
        frame = self.reader.frames[index]
        seconds = (frame.timestamp - self.reader.frames[0].timestamp) / 1_000_000
        self.frame_label.setText(
            tr("Image {n}/{total} · n° {number} · {seconds:.3f} s · {width}×{height} · {bits} bits · CRX {crx_ms:.1f} ms", n=index + 1, total=len(self.reader.frames), number=frame.number, seconds=seconds, width=width, height=height, bits=bits, crx_ms=encode_us / 1000)
        )
        self.statusBar().showMessage(
            tr("Aperçu rapide demi-résolution — le clip original n’est pas modifié.")
        )
        self._set_slider(index)
        if self.playing:
            self._prefetch()
            self._schedule_play_step()

    def _display_image(self, image=None):
        if image is not None:
            self.photo = QPixmap.fromImage(image)
        if self.photo is None:
            return
        size = self.image_label.contentsRect().size()
        self.image_label.setPixmap(
            self.photo.scaled(
                size, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _show_error(self, index, error):
        self.statusBar().showMessage(tr("Erreur de décodage à l’image {n}.", n=index + 1))
        self.stop()
        QMessageBox.critical(self, tr("Erreur CRX"), str(error))

    def _prefetch(self):
        if not self.reader or not self.playing:
            return
        for index in range(
            self.current_index + 1,
            min(
                self.current_index + 1 + PREVIEW_PREFETCH_FRAMES,
                len(self.reader.frames),
            ),
        ):
            self._queue_decode(index)

    def _schedule_play_step(self):
        if not self.reader or self.current_index >= len(self.reader.frames) - 1:
            self.stop()
            return
        current = self.reader.frames[self.current_index]
        following = self.reader.frames[self.current_index + 1]
        elapsed = following.timestamp - current.timestamp
        delay = (
            max(1, round(elapsed / 1000))
            if elapsed > 0 else max(1, round(1000 / self.reader.fps))
        )
        self.play_timer.start(delay)

    def slider_changed(self, value):
        if not self.reader or self.setting_slider:
            return
        self.pending_slider_value = value
        if hasattr(self, "slider_timer"):
            self.slider_timer.stop()
        else:
            self.slider_timer = QTimer(self)
            self.slider_timer.setSingleShot(True)
            self.slider_timer.timeout.connect(self._show_pending_slider_frame)
        self.slider_timer.start(180)

    def _show_pending_slider_frame(self):
        self.show_frame(int(self.pending_slider_value))

    def _set_slider(self, value):
        self.setting_slider = True
        self.slider.setValue(value)
        self.setting_slider = False

    def previous(self):
        self.show_frame(self.current_index - 1)

    def next(self):
        self.show_frame(self.current_index + 1)

    def toggle_play(self):
        if not self.reader:
            self.open_dialog()
            if not self.reader:
                return
        if self.playing:
            self.stop()
            return
        self.playing = True
        self.play_button.setText(tr("Pause ⏸"))
        if self.current_index >= len(self.reader.frames) - 1:
            self.current_index = 0
            self.show_frame(self.current_index)
        else:
            self._prefetch()
            self._schedule_play_step()

    def play_step(self):
        if not self.reader or not self.playing:
            self.stop()
            return
        if self.current_index >= len(self.reader.frames) - 1:
            self.stop()
            return
        self.show_frame(self.current_index + 1)

    def stop(self):
        self.playing = False
        self.play_timer.stop()
        self.play_button.setText(tr("Lire ▶"))

    def save_preview(self):
        if self.photo is None:
            QMessageBox.information(self, tr("Aperçu"), tr("Aucune image à enregistrer."))
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("Enregistrer l’aperçu"), "", tr("Image PNG (*.png)")
        )
        if path:
            if not path.lower().endswith(".png"):
                path += ".png"
            if not self.photo.save(path, "PNG"):
                QMessageBox.critical(self, tr("Enregistrement impossible"), path)
                return
            self.statusBar().showMessage(tr("Aperçu PNG enregistré : {path}", path=path))

    def closeEvent(self, event):
        if self.export_thread and self.export_thread.is_alive():
            QMessageBox.information(
                self, tr("Export en cours"),
                tr("Attends la fin de l’export avant de fermer l’application."),
            )
            event.ignore()
            return
        self.stop()
        self.decode_timer.stop()
        self.grade_timer.stop()
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.pending.clear()
        if self.reader:
            self.reader.close()
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    initial_path = sys.argv[1] if len(sys.argv) > 1 else None
    viewer = CrxViewer(initial_path)
    viewer.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
