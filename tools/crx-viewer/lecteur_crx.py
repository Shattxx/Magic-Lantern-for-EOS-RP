#!/usr/bin/env python3
"""PySide6 viewer and colour-grading exporter for EOS RP CRX MLV clips."""

import ctypes
import glob
import mmap
import os
import multiprocessing
import pickle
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
from bisect import bisect_right
from contextlib import contextmanager
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction, QActionGroup, QColor, QImage, QPainter, QPen, QPixmap, QSurfaceFormat,
)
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
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
import gpu_preview
import oidn_denoise
import theme
from hdr_merge import HdrMlv, detect_hdr
from i18n import LANGUAGES, language, load_setting, save_language, save_setting, tr
from lensfun_optics import (
    LensDatabase,
    OpticalCorrection,
    apply_optical_correction,
    download_lensfun_database,
    lensfun_data_directory,
    profile_correction_availability,
    radial_table,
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
PREVIEW_MAX_WORKERS = 10
CACHE_MAX_BYTES = 3 * 1024 ** 3     # decoded frames kept in memory, at most
CACHE_MIN_FRAMES = 8
POLL_SECONDS = 0.005               # spent at a time on putting finished frames away
CACHE_IDLE_SECONDS = 0.6            # rest after a change before frames are prepared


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
        headroom=getattr(reader, "headroom", 1.0),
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


def _cache_frame_count(width, height, available_memory=None):
    """Frames kept in memory: decoded RAW (2 B/px) and half-size preview (0.75 B/px)."""
    if available_memory is None:
        available_memory = _available_memory_bytes() or 2 * 1024 ** 3
    budget = min(CACHE_MAX_BYTES, available_memory * 0.4)
    return max(CACHE_MIN_FRAMES, int(budget / max(1, width * height * 2.75)))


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
    output_profile: str = "rec709"   # one of OUTPUT_PROFILES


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
        self.headroom = 1.0         # light kept above `white` (merged HDR clips: more)
        self.repair_defects = True
        self.defect_frames = None   # frames searched for hot pixels (None: all)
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

    def __getstate__(self):
        """For another process: the clip is read there from its own file handles."""
        state = self.__dict__.copy()
        for name in ("files", "maps", "_defect_lock"):
            del state[name]
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._defect_lock = threading.Lock()
        self.files = [open(part, "rb") for part in self.paths]
        self.maps = [mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) for f in self.files]

    def close(self):
        for data in self.maps:
            data.close()
        for file_obj in self.files:
            file_obj.close()
        self.maps.clear()
        self.files.clear()

    @property
    def clip_white(self):
        return self.white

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
                usable = self.defect_frames or range(len(self.frames))
                count = len(usable)
                indices = sorted({
                    usable[int(i)] for i in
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

# Canon Log 3 output.
# XYZ (D65) -> camera RGB of the EOS RP, x 10000 (LibRaw / Adobe DNG colour data).
RP_XYZ_TO_CAMERA = (
    (8608, -2097, -1178),
    (-5425, 13265, 2383),
    (-1149, 2238, 5680),
)
# Canon Cinema Gamut primaries and white point (CIE xy, D65 white).
CINEMA_GAMUT_PRIMARIES = ((0.74, 0.27), (0.17, 1.14), (0.08, -0.10))
D65_WHITE = (0.3127, 0.3290)
# Linear light kept above sensor white in Canon Log 3 (the tone table covers 0..LOG_HEADROOM).
LOG_HEADROOM = 16.0
# rec709: camera colours as they are; rec709m: converted to Rec.709 with the RP's colour
# matrix; clog3: Canon Log 3 / Cinema Gamut.
OUTPUT_PROFILES = ("rec709", "rec709m", "clog3")
REC709_PRIMARIES = ((0.64, 0.33), (0.30, 0.60), (0.15, 0.06))
# Merged HDR clips in Rec.709: light above this level is compressed instead of clipped.
HDR_KNEE = 0.35
HDR_RIM_ROWS = 4   # rows around a pixel that decide whether it is on the rim of a lamp


def _rgb_to_xyz(primaries, white):
    """3x3 matrix from linear RGB with these primaries to CIE XYZ (white Y = 1)."""
    columns = np.array(
        [[x / y, 1.0, (1.0 - x - y) / y] for x, y in primaries], dtype=np.float64
    ).T
    wx, wy = white
    white_xyz = np.array((wx / wy, 1.0, (1.0 - wx - wy) / wy))
    return columns * np.linalg.solve(columns, white_xyz)


def gamut_from_camera(xyz_to_camera, primaries, white=D65_WHITE):
    """Camera RGB (white-balanced: neutral = equal values) -> linear RGB of a gamut.

    Same method as dcraw/LibRaw: rows normalised so that the gamut's white maps to
    camera (1, 1, 1), then inverted.
    """
    camera_from_gamut = (np.asarray(xyz_to_camera, dtype=np.float64) / 10000.0) @ _rgb_to_xyz(
        primaries, white
    )
    camera_from_gamut /= camera_from_gamut.sum(axis=1, keepdims=True)
    return np.linalg.inv(camera_from_gamut).astype(np.float32)


CINEMA_GAMUT_FROM_CAMERA = gamut_from_camera(RP_XYZ_TO_CAMERA, CINEMA_GAMUT_PRIMARIES)
REC709_FROM_CAMERA = gamut_from_camera(RP_XYZ_TO_CAMERA, REC709_PRIMARIES)


def canon_log3(linear):
    """Canon Log 3 encoding of scene-linear reflectance (0.18 = middle grey).

    Returns full-range signal values: fed to FFmpeg as RGB, they become the legal-range
    10-bit code values of Canon's specification (0.18 -> code 351, 34.3 % of 1023).
    """
    x = np.asarray(linear, dtype=np.float64) / 0.9
    encoded = np.where(
        x < -0.014,
        -0.42889912 * np.log10(np.maximum(-x * 14.98325 + 1, 1e-12)) + 0.07623209,
        np.where(
            x <= 0.014,
            2.3069815 * x + 0.073059361,
            0.42889912 * np.log10(np.maximum(x * 14.98325 + 1, 1e-12)) + 0.069886632,
        ),
    )
    return encoded.astype(np.float32)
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
    log: bool = False            # Canon Log 3 / Cinema Gamut output
    headroom: float = 1.0        # largest camera value (above 1 for a merged HDR clip)
    matrix: object = None        # camera -> Rec.709, or None for the camera's own colours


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


def _render_plan(grade, lut, output_bits, oidn_quality=None, headroom=1.0):
    """Precompute everything that does not depend on the pixels.

    The per-channel end of the chain (tone curve, Rec.709 gamma, 1D LUT, quantisation)
    is folded into one 65536-entry table per channel.
    """
    grade = grade or GradeSettings()
    gains = _white_balance_gains(grade.temperature, grade.tint) * np.float32(2 ** grade.exposure)
    x = np.linspace(0.0, 1.0, TONE_TABLE_SIZE, dtype=np.float32)
    detail = bool(grade.clarity or grade.sharpening)
    if grade.output_profile == "clog3":
        # Log footage is graded later (DaVinci...): only exposure, white balance, noise
        # reduction and detail apply; the tone curve, colour tools and LUT are skipped.
        table = canon_log3(x * np.float32(LOG_HEADROOM))[:, None].repeat(3, axis=1)
        table = np.ascontiguousarray(_quantize(table, output_bits))
        return _RenderPlan(
            grade=grade, gains=gains,
            halo=(1 if grade.noise_reduction > 0 and oidn_quality is None else 0)
            + (1 if detail else 0) + (HDR_RIM_ROWS if headroom > 1.0 else 0),
            tones=False, colour=False, toning=False, hsl=False, detail=detail,
            table=table, shared_table=True, lut3d=None, output_bits=output_bits,
            oidn_quality=oidn_quality, log=True, headroom=float(headroom),
        )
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
    return _RenderPlan(
        grade=grade,
        gains=gains,
        halo=(1 if grade.noise_reduction > 0 and oidn_quality is None else 0)
        + (1 if detail else 0) + (HDR_RIM_ROWS if headroom > 1.0 else 0),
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
        headroom=float(headroom),
        matrix=REC709_FROM_CAMERA if grade.output_profile == "rec709m" else None,
    )


def _compress_highlights(rgb, peak):
    """Bring light between HDR_KNEE and peak under 1, keeping hue; in place."""
    if peak <= 1.0:
        return rgb
    knee = np.float32(HDR_KNEE)
    room = np.float32(1.0 - HDR_KNEE)
    top = np.float32((peak - HDR_KNEE) / (1.0 - HDR_KNEE))

    def curve(values):
        over = np.maximum(values - knee, 0) / room
        return np.where(
            values > knee, knee + room * over * (1 + over / (top * top)) / (1 + over), values
        ).astype(np.float32)

    level = rgb.max(axis=-1)
    if level.max() <= knee:
        return rgb
    compressed = curve(level)
    # One factor for the three channels keeps the hue; a share of the per-channel curve
    # lets very bright colours fade towards white, as film does, instead of glowing.
    softened = curve(rgb)
    rgb *= (compressed / np.maximum(level, np.float32(1e-6)))[..., None]
    rgb += np.float32(0.4) * (softened - rgb)
    return rgb


def _grade_linear(rgb, plan):
    """Colour grading in linear light, in place where possible; returns float RGB in [0, 1]."""
    grade = plan.grade
    if plan.headroom > 1.0:
        return _grade_linear_hdr(rgb, plan)
    np.clip(rgb, 0, 1, out=rgb)
    if grade.noise_reduction > 0 and plan.oidn_quality is None:
        rgb = _spatial_denoise(rgb, grade.noise_reduction)
    rgb *= plan.gains
    if plan.log:
        return _grade_log(rgb, plan)
    if plan.matrix is not None:
        rgb = rgb @ plan.matrix.T
        np.maximum(rgb, 0, out=rgb)
    return _grade_display(rgb, plan)


def _window5(image, axis, combine):
    """Maximum or sum of 5 neighbours along an axis."""
    size = image.shape[axis]
    padded = np.pad(image, [(2, 2) if a == axis else (0, 0) for a in (0, 1)], mode="edge")
    views = [np.take(padded, range(k, k + size), axis) for k in range(5)]
    result = views[0]
    for view in views[1:]:
        result = combine(result, view)
    return result


def _grade_linear_hdr(rgb, plan):
    """Start of the chain for a merged HDR clip: nothing is clipped at sensor white."""
    np.maximum(rgb, 0, out=rgb)
    if plan.grade.noise_reduction > 0 and plan.oidn_quality is None:
        rgb = _spatial_denoise(rgb, plan.grade.noise_reduction)
    camera_gains = np.array(CAMERA_GAINS, dtype=np.float32)
    # Where even the under-exposed frame is saturated the colour is unknown: fade to white
    # after white balance, or the lamp would take the colour of the correction.
    filled = (rgb / camera_gains).max(axis=-1) / np.float32(plan.headroom)
    rgb *= plan.gains
    # The rim is included: demosaicing such a steep edge gives it false colours.
    white = _smoothstep(0.35, 0.65, filled)
    if white.max() > 0:
        for combine in (np.maximum, np.add):
            for axis in (0, 1):
                white = _window5(white, axis, combine)
        white = np.minimum(white * np.float32(1.5 / 25), 1)[..., None]
        rgb += white * ((rgb @ LUMA)[..., None] - rgb)
    if plan.log:
        return _grade_log(rgb, plan)
    if plan.matrix is not None:
        rgb = rgb @ plan.matrix.T
        np.maximum(rgb, 0, out=rgb)
    # Burnt areas are filled with neutral light, whose strongest raw channel is at headroom.
    peak = plan.headroom * float((camera_gains * plan.gains).min())
    return _grade_display(_compress_highlights(rgb, peak), plan)


def _grade_display(rgb, plan):
    """Tone, colour and detail tools of the Rec.709 profiles."""
    grade = plan.grade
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
        rgb = _add_detail(rgb, grade)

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


def _add_detail(rgb, grade):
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
    return rgb


def _grade_log(rgb, plan):
    """Canon Log 3 path: Cinema Gamut, no clipping at sensor white, scaled for the table."""
    if plan.detail:
        rgb = _add_detail(rgb, plan.grade)
    rgb = rgb @ CINEMA_GAMUT_FROM_CAMERA.T
    np.clip(rgb, 0, LOG_HEADROOM, out=rgb)
    rgb *= np.float32(1.0 / LOG_HEADROOM)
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
        # "reflect" keeps the RGGB order outside the image ("edge" gave a coloured border).
        padded = np.pad(block, 1, mode="reflect")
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


def _preview_pixels(raw, black, white, lut=None, grade=None, optics=None, headroom=1.0):
    """Create a quick half-resolution RGGB preview with the export grade."""
    raw = np.asarray(raw)
    plan = _render_plan(grade, lut, 8, _oidn_quality(grade, preview=True), headroom)
    raw = _oidn_mosaic(raw, black, white, plan, preview=True)
    height, width, source = _bayer_quarter(raw, black, white)
    source = _with_optics(height, width, source, optics)
    return _render(height, width, source, plan)


def preview_bayer(*args, **kwargs):
    return preview_image(_preview_pixels(*args, **kwargs))


def preview_image(rendered):
    height, width = rendered.shape[:2]
    return QImage(
        rendered.data, width, height, width * 3, QImage.Format.Format_RGB888,
    ).copy()


# Frames are prepared by other processes: Python runs one thread at a time, so threads
# would slow each other down and make the display stutter.
SMALL_FRAME_PIXELS = 4_000_000
_process_clip = (None, None)        # in a worker process: (key, clip)
_process_lut = (None, None)


def _process_start():
    """A worker process must not outlive a viewer that stopped abruptly."""
    def follow_viewer():
        multiprocessing.parent_process().join()
        os._exit(1)

    threading.Thread(target=follow_viewer, daemon=True).start()


def _process_ready():
    time.sleep(0.2)     # long enough for every process to be started


def _process_preview(key, clip, index, decoded, lut_path, grade, optics, render):
    """In a worker process: (RAW frame, bits, encoding time, preview pixels or None)."""
    global _process_clip, _process_lut
    if _process_clip[0] != key:
        if _process_clip[1] is not None:
            _process_clip[1].close()
        _process_clip = (None, None)
        _process_clip = (key, pickle.loads(clip))
    reader = _process_clip[1]
    raw, bits, encode_us = decoded or reader.decode(index)
    if not render:
        return raw, bits, encode_us, None
    if _process_lut[0] != lut_path:
        _process_lut = (lut_path, Lut3D(lut_path) if lut_path else None)
    # One thread per process is best for video; a large photo gets them all.
    _render_local.inside = raw.size <= SMALL_FRAME_PIXELS
    pixels = _preview_pixels(
        raw, reader.black, reader.white, _process_lut[1], grade, optics, reader.headroom
    )
    return (None if decoded else raw), bits, encode_us, pixels


class PreviewProcesses:
    """Worker processes of the preview, with a fallback to this process if they fail."""

    def __init__(self, count):
        self._lock = threading.Lock()
        self._clip = (None, None, None)
        self._serial = 0
        # Each process works on its own frame: no need for matrix threads on top.
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        try:
            self._pool = ProcessPoolExecutor(
                count, multiprocessing.get_context("spawn"), initializer=_process_start,
            )
            for _ in range(count):
                self._pool.submit(_process_ready)
        except (OSError, RuntimeError):
            self._pool = None

    def _packed(self, reader, revision):
        with self._lock:
            if self._clip[0] is not reader or self._clip[1][1] != revision:
                if reader.repair_defects:
                    reader.hot_pixels()     # searched once, for all the processes
                self._serial += 1
                self._clip = (reader, (self._serial, revision), pickle.dumps(reader))
            return self._clip[1:]

    def preview(self, reader, revision, index, lut, grade, optics, decoded=None, gpu=False):
        """(preview, bits, encoding time, width, height, RAW frame).

        With `gpu` the preview is the denoised mosaic, or None when it is the RAW frame.
        """
        # The AI noise filter runs here: it already uses the graphics card or every core.
        quality = _oidn_quality(grade, preview=True)
        render = quality is None and not gpu
        pixels = None
        if self._pool is not None and not (decoded and not render):
            try:
                key, clip = self._packed(reader, revision)
                raw, bits, encode_us, pixels = self._pool.submit(
                    _process_preview, key, clip, index, decoded,
                    str(lut.path) if lut else None, grade, optics, render,
                ).result()
                decoded = decoded or (raw, bits, encode_us)
            except (BrokenProcessPool, pickle.PicklingError):
                self._pool = None
        raw, bits, encode_us = decoded or reader.decode(index)
        if gpu:
            mosaic = None
            if quality is not None:
                plan = _render_plan(grade, None, 8, quality, reader.headroom)
                mosaic = _oidn_mosaic(raw, reader.black, reader.white, plan)
            return mosaic, bits, encode_us, raw.shape[1], raw.shape[0], raw
        if pixels is None:
            pixels = _preview_pixels(
                raw, reader.black, reader.white, lut, grade, optics, reader.headroom
            )
        return (preview_image(pixels), bits, encode_us, raw.shape[1], raw.shape[0], raw)

    def close(self):
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)


def develop_raw(
    raw, black, white, lut=None, output_bits=8, grade=None, optics=None, headroom=1.0
):
    """Bilinear RGGB demosaic and colour rendering for video export."""
    raw = np.asarray(raw)
    plan = _render_plan(grade, lut, output_bits, _oidn_quality(grade, preview=False), headroom)
    raw = _oidn_mosaic(raw, black, white, plan)
    height, width, source = _bilinear_source(raw, black, white)
    source = _with_optics(height, width, source, optics)
    return _render(height, width, source, plan)


def gpu_look(reader, lut, grade, optics):
    """Settings of develop_raw for the graphics card: same plan, same tables, 8 bits."""
    return gpu_preview.Look(
        plan=_render_plan(grade, lut, 8, _oidn_quality(grade, preview=True), reader.headroom),
        black=reader.black, white=reader.white, camera_gains=CAMERA_GAINS,
        log_matrix=CINEMA_GAMUT_FROM_CAMERA, log_headroom=LOG_HEADROOM, knee=HDR_KNEE,
        radial=radial_table(reader.width & ~1, reader.height & ~1, optics),
    )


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


CODEC_H264 = "H.264 · 8-bit"
CODEC_H265 = "H.265 · 10-bit"
CODEC_PRORES = "ProRes 422 HQ · 10-bit"
CODECS = (CODEC_H264, CODEC_H265, CODEC_PRORES)


def codec_bits(codec):
    return 8 if codec == CODEC_H264 else 10


def codec_suffix(codec):
    return {CODEC_H264: "_H264.mp4", CODEC_H265: "_H265.mp4", CODEC_PRORES: "_ProRes.mov"}[codec]


def encoder_name(codec, backend):
    """FFmpeg encoder for a codec and backend (ProRes is always encoded on the CPU)."""
    if codec == CODEC_PRORES:
        return "prores_ks"
    hevc = codec == CODEC_H265
    return {
        ("CPU (libx264/libx265)", False): "libx264",
        ("CPU (libx264/libx265)", True): "libx265",
        ("NVIDIA NVENC", False): "h264_nvenc",
        ("NVIDIA NVENC", True): "hevc_nvenc",
        ("Intel Quick Sync", False): "h264_qsv",
        ("Intel Quick Sync", True): "hevc_qsv",
    }[(backend, hevc)]


UHD_WIDTH = 3840
UPSCALE_SHARPNESS = 25     # default, in % of the strongest setting


def upscaled_size(width, height):
    """Size of a 4K export: 3840 wide, height following the clip; never smaller than the clip."""
    if width >= UHD_WIDTH:
        return width, height
    return UHD_WIDTH, 2 * round(height * UHD_WIDTH / width / 2)


def upscale_filter(width, height, pix_fmt, sharpness):
    """FFmpeg filters enlarging RGB frames to width x height; sharpness 0-100, luma only."""
    planar = {"nv12": "yuv420p", "p010le": "yuv420p10le"}.get(pix_fmt, pix_fmt)
    filters = [
        f"scale={width}:{height}:flags=lanczos+accurate_rnd+full_chroma_int+full_chroma_inp"
        ":out_color_matrix=bt709:out_range=tv",
        f"format={planar}",
    ]
    if sharpness > 0:
        filters.append(f"unsharp=5:5:{sharpness * 0.015:.3f}:5:5:0")
    return ",".join(filters)


def build_ffmpeg_command(
    ffmpeg, output, width, height, fps, codec, backend, log=False, upscale=None
):
    """FFmpeg command line reading raw RGB frames on stdin.

    log: Canon Log 3 / Cinema Gamut footage. H.264/H.265/ProRes have no tag for
    them, so primaries and transfer are left unspecified; the editor is told what the
    clip is by the user (e.g. DaVinci: Canon Cinema Gamut / Canon Log 3).
    upscale: sharpness (0-100) of a 4K export, None to keep the size of the clip.
    """
    encoder = encoder_name(codec, backend)
    ten_bit = codec_bits(codec) == 10
    input_pix_fmt = "rgb48le" if ten_bit else "rgb24"
    if codec == CODEC_PRORES:
        output_pix_fmt = "yuv422p10le"
    elif backend == "Intel Quick Sync":
        output_pix_fmt = "p010le" if ten_bit else "nv12"
    else:
        output_pix_fmt = "yuv420p10le" if ten_bit else "yuv420p"
    command = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pixel_format", input_pix_fmt,
        "-video_size", f"{width}x{height}", "-framerate", f"{fps:.8f}",
        "-i", "pipe:0", "-an", "-c:v", encoder,
    ]
    if codec == CODEC_PRORES:
        command.extend(["-profile:v", "3", "-vendor", "apl0"])
    elif backend == "CPU (libx264/libx265)":
        command.extend(["-preset", "medium", "-crf", "20" if ten_bit else "18"])
    elif backend == "NVIDIA NVENC":
        command.extend(["-preset", "p1", "-rc", "vbr", "-cq", "20", "-b:v", "0"])
    else:
        command.extend(["-preset", "medium", "-global_quality", "23"])
    if codec == CODEC_H265:
        command.extend(["-profile:v", "main10"])
    if upscale is not None and upscaled_size(width, height) != (width, height):
        command.extend([
            "-vf", upscale_filter(*upscaled_size(width, height), output_pix_fmt, upscale)
        ])
    command.extend(["-pix_fmt", output_pix_fmt])
    if not log:
        command.extend(["-color_primaries", "bt709", "-color_trc", "bt709"])
    command.extend([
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
        self.default = value
        self.label = QLabel(label)
        self.label.setObjectName("hint")
        self.label.setFixedWidth(136)
        self.label.setToolTip(tr("Double-clic : revenir à la valeur d’origine"))
        self.label.installEventFilter(self)
        layout.addWidget(self.label)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("value")
        self.slider.setRange(round(minimum * self.scale), round(maximum * self.scale))
        layout.addWidget(self.slider, 1)
        self.spin = QDoubleSpinBox()
        self.spin.setRange(minimum, maximum)
        self.spin.setSingleStep(step)
        self.spin.setDecimals(max(0, len(str(step).partition(".")[2])))
        self.spin.setFixedWidth(74)
        layout.addWidget(self.spin)
        self.slider.valueChanged.connect(lambda number: self.spin.setValue(number / self.scale))
        self.spin.valueChanged.connect(self._spin_changed)
        self.spin.setValue(value)

    def eventFilter(self, watched, event):
        if watched is self.label and event.type() == QEvent.Type.MouseButtonDblClick:
            self.setValue(self.default)
            return True
        return super().eventFilter(watched, event)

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

        tabs.setObjectName("tools")

        def section(title, layout_type=QVBoxLayout):
            group = QGroupBox(title)
            return group, layout_type(group)

        base = QWidget()
        base_layout = QVBoxLayout(base)
        base_layout.setContentsMargins(0, 0, 0, 0)
        base_layout.setSpacing(8)
        group, self.output_form = section(tr("Rendu"), QFormLayout)
        self.profile_combo = QComboBox()
        self.profile_combo.addItem(tr("Rec.709 (image finie)"), "rec709")
        self.profile_combo.addItem(tr("Rec.709 (couleurs calibrées RP)"), "rec709m")
        self.profile_combo.addItem(tr("Canon Log 3 · Cinema Gamut"), "clog3")
        self.profile_combo.currentIndexChanged.connect(self._profile_changed)
        self.output_form.addRow(tr("Profil de sortie :"), self.profile_combo)
        self.profile_note = QLabel(
            tr("Canon Log 3 : image plate qui garde toute la dynamique du RAW, à étalonner "
               "ensuite (DaVinci Resolve : Canon Cinema Gamut / Canon Log 3, ou LUT Canon). "
               "Seuls l’exposition, la balance des blancs, la réduction du bruit, la netteté "
               "et la correction optique s’appliquent ; la LUT chargée est ignorée.")
        )
        self.profile_note.setObjectName("hint")
        self.profile_note.setWordWrap(True)
        self.profile_note.setVisible(False)
        self.output_form.addRow(self.profile_note)
        base_layout.addWidget(group)

        def add_controls(parent, rows):
            for key, label, low, high, value, step in rows:
                control = ValueControl(label, low, high, value, step)
                control.valueChanged.connect(
                    lambda number, name=key: self._set_value(name, number)
                )
                self.controls[key] = control
                parent.addWidget(control)

        group, rows = section(tr("Balance des blancs"))
        add_controls(rows, (
            ("temperature", tr("Température (K)"), WB_MIN_K, WB_MAX_K, 6500, 100),
            ("tint", tr("Teinte vert / magenta"), -100, 100, 0, 1),
        ))
        white_balance_picker = QPushButton(tr("Pipette balance des blancs"))
        white_balance_picker.clicked.connect(self.pickWhiteBalance.emit)
        rows.addWidget(white_balance_picker)
        base_layout.addWidget(group)

        group, rows = section(tr("Lumière"))
        add_controls(rows, (
            ("exposure", tr("Exposition (EV)"), -5, 5, 0, 0.1),
            ("contrast", tr("Contraste"), 0.25, 2.5, 1, 0.01),
            ("highlights", tr("Hautes lumières"), -100, 100, 0, 1),
            ("shadows", tr("Ombres"), -100, 100, 0, 1),
            ("whites", tr("Blancs"), -100, 100, 0, 1),
            ("blacks", tr("Noirs"), -100, 100, 0, 1),
        ))
        base_layout.addWidget(group)

        group, rows = section(tr("Intensité des couleurs"))
        add_controls(rows, (
            ("saturation", tr("Saturation"), 0, 2, 1, 0.01),
            ("vibrance", tr("Vibrance"), -1, 1, 0, 0.01),
        ))
        base_layout.addWidget(group)
        base_layout.addStretch(1)
        tabs.addTab(theme.scrolled(base), tr("Base"))

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(8)
        group, detail_form = section(tr("Réduction du bruit"), QFormLayout)
        detail_layout.addWidget(group)
        self.denoiser_combo = QComboBox()
        self.denoiser_combo.addItem(tr("Open Image Denoise (IA)"), "oidn")
        self.denoiser_combo.addItem(tr("Filtre simple"), "simple")
        self.denoiser_combo.currentIndexChanged.connect(
            lambda _i: self._set_value("denoiser", self.denoiser_combo.currentData())
        )
        detail_form.addRow(tr("Méthode :"), self.denoiser_combo)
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
        self.denoiser_status.setObjectName("hint")
        self.denoiser_status.setWordWrap(True)
        detail_form.addRow(self.denoiser_status)
        noise = QVBoxLayout()
        add_controls(noise, (("noise_reduction", tr("Intensité"), 0, 100, 0, 1),))
        detail_form.addRow(noise)
        group, rows = section(tr("Netteté et clarté"))
        add_controls(rows, (
            ("sharpening", tr("Netteté"), -100, 100, 0, 1),
            ("clarity", tr("Clarté"), -100, 100, 0, 1),
        ))
        detail_layout.addWidget(group)
        detail_layout.addStretch(1)

        curve_page = QWidget()
        curve_layout = QVBoxLayout(curve_page)
        curve_layout.setContentsMargins(0, 0, 0, 0)
        curve_help = QLabel(
            tr("Courbe de tonalité — cliquer pour ajouter, déplacer pour régler, "
            "double-cliquer un point pour le supprimer.")
        )
        curve_help.setObjectName("hint")
        curve_help.setWordWrap(True)
        curve_layout.addWidget(curve_help)
        self.curve_editor = CurveEditor()
        self.curve_editor.curveChanged.connect(
            lambda points: self._set_value("curve", points)
        )
        self.curve_editor.setMaximumHeight(420)
        curve_layout.addWidget(self.curve_editor, 1)
        reset_curve = QPushButton(tr("Réinitialiser la courbe"))
        reset_curve.clicked.connect(lambda: self._reset_curve())
        curve_layout.addWidget(reset_curve)
        curve_layout.addStretch(0)
        tabs.addTab(curve_page, tr("Courbe"))

        colour_page = QWidget()
        colour_layout = QVBoxLayout(colour_page)
        colour_layout.setContentsMargins(0, 0, 0, 0)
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
                spin.setMinimumWidth(64)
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
        tabs.addTab(theme.scrolled(colour_page), tr("HSL / Virage"))
        tabs.addTab(theme.scrolled(detail), tr("Détails"))

        self.curve_page = curve_page
        self.colour_page = colour_page

        reset = QPushButton(tr("Réinitialiser tous les réglages"))
        reset.clicked.connect(self.reset)
        layout.addWidget(reset)

    def _update_profile_controls(self):
        log = self.grade.output_profile == "clog3"
        self.profile_note.setVisible(log)
        for key in ("contrast", "highlights", "shadows", "whites", "blacks",
                    "saturation", "vibrance"):
            self.controls[key].setEnabled(not log)
        self.curve_page.setEnabled(not log)
        self.colour_page.setEnabled(not log)

    def _profile_changed(self, _index):
        self.grade = replace(self.grade, output_profile=self.profile_combo.currentData())
        self._update_profile_controls()
        self.gradeChanged.emit(self.grade)

    def set_profile(self, profile):
        self.profile_combo.setCurrentIndex(self.profile_combo.findData(profile))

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
                             (self.denoise_quality_combo, self.grade.denoise_quality),
                             (self.profile_combo, self.grade.output_profile)):
            combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(value))
            combo.blockSignals(False)
        self.shadow_toning.setValue(0)
        self.highlight_toning.setValue(0)
        self.shadow_colour_button.setStyleSheet("")
        self.highlight_colour_button.setStyleSheet("")
        self._update_profile_controls()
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
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        group = QGroupBox(tr("Appareil et objectif"))
        form = QFormLayout(group)
        self.clip_label = QLabel(tr("Aucun clip"))
        self.clip_label.setObjectName("hint")
        self.clip_label.setWordWrap(True)
        form.addRow(self.clip_label)
        self.camera_combo = QComboBox()
        self.camera_combo.currentIndexChanged.connect(self._camera_selection_changed)
        self.camera_combo.setEnabled(False)
        form.addRow(tr("Appareil :"), self.camera_combo)
        self.all_lenses_checkbox = QCheckBox(
            tr("Afficher aussi les objectifs non compatibles (adaptateurs)")
        )
        self.all_lenses_checkbox.toggled.connect(self._refresh_lens_profiles)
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
        for combo in (self.camera_combo, self.profile_combo):
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            combo.setMinimumContentsLength(12)
        form.addRow(tr("Profil objectif :"), self.profile_combo)
        form.addRow(self.all_lenses_checkbox)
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
        layout.addWidget(group)

        group = QGroupBox(tr("Correction optique"))
        form = QFormLayout(group)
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
        self.profile_status.setObjectName("hint")
        form.addRow(self.profile_status)
        layout.addWidget(group)

        group = QGroupBox(tr("Base de profils Lensfun"))
        form = QFormLayout(group)
        self.database_status = QLabel(tr("Base Lensfun non installée."))
        self.database_status.setObjectName("hint")
        self.database_status.setWordWrap(True)
        form.addRow(self.database_status)
        self.download_button = QPushButton(tr("Télécharger / remplacer la base Lensfun"))
        self.download_button.clicked.connect(self.downloadRequested.emit)
        form.addRow(self.download_button)
        layout.addWidget(group)
        layout.addStretch(1)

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
        self.profile_combo.lineEdit().setCursorPosition(0)      # show the start of the name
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
        self.hdr_reader = None      # merged view of the clip, when it alternates exposures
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
        self.processes = PreviewProcesses(_preview_worker_count())
        self.pending: dict[tuple[int, int], Future] = {}
        self.errors = {}
        self.cache = {}             # finished previews, by frame
        self.raws = {}              # decoded RAW frames, still good after a grade change
        self.raw_revision = 0
        self.cache_limit = CACHE_MIN_FRAMES
        self.cache_shown = None
        self.busy_until = 0.0
        self.frame_times = [0.0]
        self.play_origin = (0.0, 0)
        self.export_queue = queue.Queue()
        self.export_thread = None
        self.export_cancel_event = None
        self.export_process = None
        self.export_process_lock = threading.Lock()
        self.export_running = False
        self.export_outcome_ready = False
        self.photo = None
        self.gpu = None             # monitor drawn by the graphics card, once created
        self.gpu_active = False     # and once it works
        self.gpu_device = ""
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
        self.resize(1500, 880)
        self.setMinimumSize(900, 560)
        self._build()
        if load_setting("gpu", True):
            self._create_gpu_view()

        self.decode_timer = QTimer(self)
        self.decode_timer.setInterval(12)
        self.decode_timer.timeout.connect(self._poll)
        self.decode_timer.start()
        self.play_timer = QTimer(self)
        self.play_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.play_timer.setInterval(5)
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
        """Editing-program layout: menus, viewer over its timeline, inspector on the right."""
        self._build_menus()
        self.inspector = QTabWidget()
        self.inspector.setObjectName("pages")
        self.inspector.setMinimumWidth(400)
        self.inspector.tabBar().setExpanding(True)
        self.inspector.tabBar().setDrawBase(False)
        self.inspector.tabBar().setUsesScrollButtons(False)
        self.clip_page = self._build_clip_page()
        self.colour_page = self._build_colour_page()
        self.lens_page = self._build_lens_page()
        self.export_page = self._build_export_page()
        for page, name in (
            (self.clip_page, tr("Clip")), (self.colour_page, tr("Couleur")),
            (self.lens_page, tr("Objectif")), (self.export_page, tr("Export")),
        ):
            self.inspector.addTab(page, name)
        self.inspector.setCurrentWidget(self.colour_page)
        self.wheel_guard = theme.WheelGuard(self)
        self.wheel_guard.protect(self.inspector)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(3)
        splitter.addWidget(self._build_viewer())
        splitter.addWidget(self.inspector)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setSizes([1060, 440])
        self.setCentralWidget(splitter)
        self._show_ffmpeg_path()
        self._show_clip_details()
        self.statusBar().showMessage(
            tr("Prêt — raccourcis : ← / →, espace, Ctrl+O")
        )
        self.image_label.installEventFilter(self)

    def _build_menus(self):
        def add(menu, text, slot, shortcut=None, checkable=False):
            action = QAction(text, self)
            action.setCheckable(checkable)
            if shortcut:
                action.setShortcut(shortcut)
            action.triggered.connect(slot)
            menu.addAction(action)
            self.addAction(action)      # shortcuts keep working when the menu bar is hidden
            return action

        menu = self.menuBar().addMenu(tr("Fichier"))
        add(menu, tr("Ouvrir un clip…"), lambda: self.open_dialog(), "Ctrl+O")
        menu.addSeparator()
        self.save_action = add(
            menu, tr("Enregistrer l’image affichée…"), lambda: self.save_preview(), "Ctrl+S"
        )
        add(menu, tr("Exporter la vidéo…"), lambda: self.show_page(self.export_page), "Ctrl+E")
        menu.addSeparator()
        add(menu, tr("Quitter"), lambda: self.close(), "Ctrl+Q")

        menu = self.menuBar().addMenu(tr("Lecture"))
        add(menu, tr("Lecture / pause"), lambda: self.toggle_play(), "Space")
        menu.addSeparator()
        add(menu, tr("Image précédente"), lambda: self.previous(), "Left")
        add(menu, tr("Image suivante"), lambda: self.next(), "Right")
        add(menu, tr("Début du clip"), lambda: self.show_frame(0), "Home")
        add(menu, tr("Fin du clip"), lambda: self.show_last_frame(), "End")
        menu.addSeparator()
        self.background_action = add(
            menu, tr("Préparer les images en arrière-plan"), lambda: None, checkable=True
        )
        self.background_action.setChecked(True)

        menu = self.menuBar().addMenu(tr("Couleur"))
        add(menu, tr("Pipette balance des blancs"), lambda: self.enable_white_balance_picker(), "Ctrl+B")
        menu.addSeparator()
        add(menu, tr("Charger une LUT…"), lambda: self.choose_lut(), "Ctrl+L")
        add(menu, tr("Retirer la LUT"), lambda: self.clear_lut())
        menu.addSeparator()
        add(menu, tr("Réinitialiser tous les réglages"), lambda: self.grade_panel.reset())

        menu = self.menuBar().addMenu(tr("Affichage"))
        self.page_actions = [
            add(menu, tr("Page Clip"), lambda: self.show_page(self.clip_page), "Ctrl+1"),
            add(menu, tr("Page Couleur"), lambda: self.show_page(self.colour_page), "Ctrl+2"),
            add(menu, tr("Page Objectif"), lambda: self.show_page(self.lens_page), "Ctrl+3"),
            add(menu, tr("Page Export"), lambda: self.show_page(self.export_page), "Ctrl+4"),
        ]
        menu.addSeparator()
        self.fullscreen_action = add(
            menu, tr("Plein écran"), self.toggle_fullscreen, "F11", checkable=True
        )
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

        menu = self.menuBar().addMenu(tr("Préférences"))
        languages = menu.addMenu(tr("Langue"))
        group = QActionGroup(self)
        for code, name in LANGUAGES.items():
            action = QAction(name, self)
            action.setCheckable(True)
            action.setChecked(code == language())
            action.triggered.connect(lambda _checked, value=code: self._language_changed(value))
            group.addAction(action)
            languages.addAction(action)
        self.gpu_action = add(
            menu, tr("Aperçu calculé par la carte graphique"), self._gpu_toggled, checkable=True
        )
        self.gpu_action.setChecked(bool(load_setting("gpu", True)))
        add(menu, tr("Choisir ffmpeg.exe…"), lambda: self.choose_ffmpeg())
        add(menu, tr("Télécharger / remplacer la base Lensfun"), lambda: self.download_lensfun())

    @staticmethod
    def _page():
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        return page, layout

    def _build_clip_page(self):
        page, layout = self._page()
        group = QGroupBox(tr("Informations"))
        form = QFormLayout(group)
        self.clip_details = {}
        for key, label in (
            ("file", tr("Fichier :")), ("format", tr("Format :")), ("duration", tr("Durée :")),
            ("camera", tr("Appareil :")), ("lens", tr("Objectif :")),
            ("settings", tr("Prise de vue :")),
        ):
            value = QLabel("—")
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.clip_details[key] = value
            form.addRow(label, value)
        layout.addWidget(group)

        group = QGroupBox(tr("Traitement du RAW"))
        rows = QVBoxLayout(group)
        self.defects_checkbox = QCheckBox(tr("Corriger les pixels morts/chauds"))
        self.defects_checkbox.setChecked(True)
        self.defects_checkbox.setToolTip(
            tr("Remplace les photosites que le boîtier met à zéro (carte des pixels "
            "défectueux du capteur) et les pixels chauds fixes du clip.")
        )
        self.defects_checkbox.toggled.connect(self._defects_toggled)
        rows.addWidget(self.defects_checkbox)
        self.hdr_checkbox = QCheckBox(tr("Fusion HDR"))
        self.hdr_checkbox.setEnabled(False)
        self.hdr_checkbox.setToolTip(
            tr("Clip filmé en RAW pendant le mode HDR movie : assemble chaque image normale "
               "avec l’image sous-exposée qui la suit. La vidéo a deux fois moins d’images "
               "(25p pour un capteur à 50 images/s).")
        )
        self.hdr_checkbox.toggled.connect(self._hdr_toggled)
        rows.addWidget(self.hdr_checkbox)
        layout.addWidget(group)
        layout.addStretch(1)
        return theme.scrolled(page)

    def _build_colour_page(self):
        page, layout = self._page()
        layout.setContentsMargins(10, 4, 10, 10)
        self.grade_panel = GradePanel()
        self.grade_panel.gradeChanged.connect(self._grade_changed)
        self.grade_panel.pickWhiteBalance.connect(self.enable_white_balance_picker)
        self.lut_label = QLabel(tr("Aucune"))
        self.lut_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lut_button = QPushButton(tr("Charger…"))
        self.lut_button.clicked.connect(self.choose_lut)
        clear_lut = QPushButton(tr("Retirer"))
        clear_lut.clicked.connect(self.clear_lut)
        row = QHBoxLayout()
        row.addWidget(self.lut_label, 1)
        row.addWidget(self.lut_button)
        row.addWidget(clear_lut)
        self.grade_panel.output_form.addRow(tr("LUT : "), row)
        layout.addWidget(self.grade_panel)
        return page

    def _build_lens_page(self):
        page, layout = self._page()
        self.optics_panel = OpticalPanel()
        self.optics_panel.settingsChanged.connect(self._optics_changed)
        self.optics_panel.downloadRequested.connect(self.download_lensfun)
        layout.addWidget(self.optics_panel)
        return theme.scrolled(page)

    def _build_export_page(self):
        page, layout = self._page()
        group = QGroupBox(tr("Format vidéo"))
        form = QFormLayout(group)
        self.codec_combo = QComboBox()
        self.codec_combo.addItems(CODECS)
        self.codec_combo.setToolTip(
            tr("ProRes 422 HQ (.mov) est le plus confortable à étalonner dans DaVinci "
               "Resolve ; il est toujours encodé par le processeur.")
        )
        form.addRow(tr("Codec : "), self.codec_combo)
        self.encoder_combo = QComboBox()
        self.encoder_combo.addItems(
            ("CPU (libx264/libx265)", "NVIDIA NVENC", "Intel Quick Sync")
        )
        form.addRow(tr("Encodeur : "), self.encoder_combo)
        layout.addWidget(group)

        group = QGroupBox(tr("Taille de l’image"))
        form = QFormLayout(group)
        self.size_combo = QComboBox()
        self.size_combo.addItem(tr("Du clip"), False)
        self.size_combo.addItem("4K", True)
        self.size_combo.setToolTip(
            tr("4K : vidéo agrandie à 3840 pixels de large, la hauteur suit le format du clip "
               "(1920x800 donne 3840x1600). Utile pour YouTube ou un montage 4K ; "
               "l’agrandissement n’ajoute pas de détail réel.")
        )
        self.size_combo.currentIndexChanged.connect(self._size_changed)
        form.addRow(tr("Taille : "), self.size_combo)
        self.upscale_sharpness_spin = QSpinBox()
        self.upscale_sharpness_spin.setRange(0, 100)
        self.upscale_sharpness_spin.setValue(UPSCALE_SHARPNESS)
        self.upscale_sharpness_spin.setSuffix(" %")
        self.upscale_sharpness_spin.setToolTip(
            tr("Netteté ajoutée après l’agrandissement en 4K ; 0 pour aucune. "
               "Elle n’apparaît pas dans l’aperçu.")
        )
        self.upscale_sharpness_spin.setEnabled(False)
        form.addRow(tr("Netteté 4K : "), self.upscale_sharpness_spin)
        self.output_size_label = QLabel("—")
        self.output_size_label.setObjectName("hint")
        form.addRow(tr("Vidéo exportée :"), self.output_size_label)
        layout.addWidget(group)

        self.export_button = QPushButton(tr("Exporter la vidéo…"))
        self.export_button.setObjectName("primary")
        self.export_button.clicked.connect(self._export_button_clicked)
        layout.addWidget(self.export_button)
        self.export_progress = QProgressBar()
        self.export_progress.setVisible(False)
        layout.addWidget(self.export_progress)
        self.ffmpeg_label = QLabel()
        self.ffmpeg_label.setObjectName("hint")
        self.ffmpeg_label.setWordWrap(True)
        layout.addWidget(self.ffmpeg_label)
        layout.addStretch(1)
        return theme.scrolled(page)

    def _build_viewer(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 8, 10, 8)
        header = QHBoxLayout()
        self.path_label = QLabel(tr("Aucun clip ouvert"))
        self.path_label.setObjectName("clipName")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header.addWidget(self.path_label)
        self.frame_label = QLabel("—")
        self.frame_label.setObjectName("hint")
        self.frame_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.frame_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.frame_label, 1)
        layout.addLayout(header)
        self.image_label = QLabel(tr("Ouvre un clip MLV CRX pour afficher une image."))
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setMinimumSize(400, 260)
        self.image_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.image_label.setStyleSheet("background: #0d0e10; color: #9aa0a8;")
        self.monitor = QStackedWidget()
        self.monitor.addWidget(self.image_label)
        layout.addWidget(self.monitor, 1)

        transport = QGridLayout()
        self.timecode_label = QLabel("00:00:00:00")
        self.timecode_label.setObjectName("timecode")
        self.timecode_label.setToolTip(tr("Position (heures:minutes:secondes:images)"))
        transport.addWidget(self.timecode_label, 0, 0, Qt.AlignmentFlag.AlignLeft)
        buttons = QHBoxLayout()
        buttons.setSpacing(4)

        def button(icon, tip, slot, size=20):
            widget = QPushButton()
            widget.setObjectName("transport")
            widget.setIcon(theme.transport_icon(icon))
            widget.setIconSize(QSize(size, size))
            widget.setToolTip(tip)
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            widget.clicked.connect(lambda: slot())
            buttons.addWidget(widget)
            return widget

        button("first", tr("Début du clip"), lambda: self.show_frame(0))
        self.previous_button = button("previous", tr("Image précédente"), self.previous)
        self.play_button = button("play", tr("Lecture / pause"), self.toggle_play, 28)
        self.next_button = button("next", tr("Image suivante"), self.next)
        button("last", tr("Fin du clip"), self.show_last_frame)
        transport.addLayout(buttons, 0, 1)
        self.duration_label = QLabel("00:00:00:00")
        self.duration_label.setObjectName("duration")
        self.duration_label.setToolTip(tr("Durée du clip"))
        transport.addWidget(self.duration_label, 0, 2, Qt.AlignmentFlag.AlignRight)
        transport.setColumnStretch(0, 1)
        transport.setColumnStretch(2, 1)
        layout.addLayout(transport)
        self.slider = theme.Timeline()
        self.slider.setToolTip(
            tr("Trait vert : images déjà prêtes en mémoire, lues à pleine vitesse.")
        )
        self.slider.setRange(0, 0)
        self.slider.valueChanged.connect(self.slider_changed)
        layout.addWidget(self.slider)
        return panel

    def show_page(self, page):
        if self.isFullScreen():
            self.toggle_fullscreen(False)
        self.inspector.setCurrentWidget(page)

    def show_last_frame(self):
        if self.reader:
            self.show_frame(len(self.reader.frames) - 1)

    def _show_play_state(self):
        self.play_button.setIcon(theme.transport_icon("pause" if self.playing else "play"))

    def _show_ffmpeg_path(self):
        self.ffmpeg_label.setText(
            f"FFmpeg : {self.ffmpeg_path}" if self.ffmpeg_path else tr("FFmpeg non configuré")
        )

    def _size_changed(self, _index=0):
        self.upscale_sharpness_spin.setEnabled(bool(self.size_combo.currentData()))
        if not self.reader:
            self.output_size_label.setText("—")
            return
        width, height = self.reader.width & ~1, self.reader.height & ~1
        if self.size_combo.currentData():
            width, height = upscaled_size(width, height)
        self.output_size_label.setText(
            tr("{width}×{height} · {fps:g} images/s", width=width, height=height,
               fps=round(self.reader.fps, 3))
        )

    def _show_clip_details(self):
        """Clip page, timeline ruler and export size for the clip as it is read now."""
        reader = self.reader
        self._size_changed()
        if not reader:
            return
        self.slider.set_fps(reader.fps)
        self.cache_limit = _cache_frame_count(reader.width, reader.height)
        if self.gpu_active:
            self.gpu.set_look(self._gpu_look())
        self.frame_times = [0.0]
        for before, after in zip(reader.frames, reader.frames[1:]):
            gap = (after.timestamp - before.timestamp) / 1_000_000
            self.frame_times.append(self.frame_times[-1] + (gap if gap > 0 else 1 / reader.fps))
        duration = theme.timecode(len(reader.frames), reader.fps)
        self.duration_label.setText(duration)
        settings = [f"{reader.focal_length:g} mm"] if reader.focal_length else []
        if reader.aperture:
            settings.append(f"f/{reader.aperture:g}")
        if reader.focus_distance:
            settings.append(f"{reader.focus_distance / 1000:.2f} m")
        for key, text in (
            ("file", reader.path.name),
            ("format", tr("{width}×{height} · {fps:g} images/s", width=reader.width,
                          height=reader.height, fps=round(reader.fps, 3))
             + f" · RAW {reader.bpp} bits"),
            ("duration", tr("{duration} ({count} images)", duration=duration,
                            count=len(reader.frames))),
            ("camera", reader.camera_name), ("lens", reader.lens_name),
            ("settings", " · ".join(settings)),
        ):
            self.clip_details[key].setText(text or "—")

    def eventFilter(self, watched, event):
        if watched is self.image_label and event.type() == QEvent.Type.Resize:
            self._display_image()
        elif (
            watched in (self.image_label, self.gpu)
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
        for widget in (self.menuBar(), self.inspector, self.path_label, self.frame_label):
            widget.setVisible(not enabled)
        self.statusBar().setVisible(not enabled)
        self.fullscreen_action.setChecked(enabled)
        self.exit_fullscreen_action.setEnabled(enabled)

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
        hdr = detect_hdr(new_reader)
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.pending.clear()
        self._drop_frames(raws=True)
        if self.reader:
            self.reader.close()
        self.hdr_reader = HdrMlv(new_reader, *hdr, CAMERA_GAINS) if hdr else None
        self.reader = self.hdr_reader or new_reader
        self.reader.repair_defects = self.defects_checkbox.isChecked()
        self.hdr_checkbox.blockSignals(True)
        self.hdr_checkbox.setEnabled(hdr is not None)
        self.hdr_checkbox.setChecked(hdr is not None)
        self.hdr_checkbox.blockSignals(False)
        if hdr and self.grade.output_profile == "rec709":
            self.grade_panel.set_profile("rec709m")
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
        self._show_clip_details()
        self.show_frame(0)

    def show_frame(self, index):
        if not self.reader:
            return
        index = max(0, min(int(index), len(self.reader.frames) - 1))
        self.current_index = index
        self.play_origin = (time.perf_counter(), index)
        if not self.playing:
            self.busy_until = time.monotonic() + CACHE_IDLE_SECONDS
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

    def _create_gpu_view(self):
        self.gpu_device = gpu_preview.probe()
        if not self.gpu_device:
            self.gpu_action.setChecked(False)
            self.statusBar().showMessage(
                tr("OpenGL 3.3 indisponible : l’aperçu reste calculé par le processeur.")
            )
            return
        self.gpu = gpu_preview.GpuView()
        self.gpu.setMinimumSize(self.image_label.minimumSize())
        self.gpu.ready.connect(lambda: self._use_gpu(True))
        self.gpu.failed.connect(self._gpu_failed, Qt.ConnectionType.QueuedConnection)
        self.gpu.installEventFilter(self)
        self.gpu_hint = QLabel(self.image_label.text(), self.gpu)
        self.gpu_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.gpu_hint.setStyleSheet("background: transparent; color: #9aa0a8;")
        self.gpu_hint.setVisible(self.reader is None)
        QVBoxLayout(self.gpu).addWidget(self.gpu_hint)
        self.monitor.addWidget(self.gpu)
        self.monitor.setCurrentWidget(self.gpu)     # shown: the card is then set up

    def _remove_gpu_view(self):
        view, self.gpu = self.gpu, None
        self._use_gpu(False)
        if view:
            view.release()
            self.monitor.removeWidget(view)
            view.deleteLater()

    def _gpu_toggled(self, enabled):
        try:
            save_setting("gpu", bool(enabled))
        except OSError:
            pass                    # the choice still holds for this session
        self.stop()
        if enabled and self.gpu is None:
            self._create_gpu_view()
        elif not enabled:
            self._remove_gpu_view()

    def _gpu_failed(self, error):
        self._remove_gpu_view()
        self.gpu_action.setChecked(False)
        self.statusBar().showMessage(tr(
            "La carte graphique ne répond plus : l’aperçu repasse sur le processeur. {error}",
            error=error,
        ))

    def _use_gpu(self, active):
        self.gpu_active = active
        self.monitor.setCurrentWidget(self.gpu if active else self.image_label)
        self._drop_frames(raws=True)
        self.current_raw = None
        self.current_raw_index = None
        if self.reader:
            if active:
                self.gpu.set_look(self._gpu_look())
            self.show_frame(self.current_index)

    def _gpu_look(self):
        return gpu_look(self.reader, self.lut, self.grade, self.optics)

    def _mosaic_key(self, grade):
        """What the mosaics on the card depend on: the AI noise filter sees exposed light."""
        if _oidn_quality(grade, preview=True) is None:
            return None
        return grade.noise_reduction, grade.exposure, grade.temperature, grade.tint

    def _look_changed(self, same_mosaics):
        """A picture setting changed: the card only draws again, the processor starts over."""
        if self.gpu_active and self.reader:
            self.gpu.set_look(self._gpu_look())
            if same_mosaics:
                self.busy_until = time.monotonic() + CACHE_IDLE_SECONDS
                return
        self._drop_frames()
        self.grade_timer.start()

    def _capacity(self):
        """Number of frames that can be ready at the same time."""
        if not self.gpu_active:
            return self.cache_limit
        pixels = self.reader.width * self.reader.height
        if self._mosaic_key(self.grade) is not None:
            return max(1, min(self.cache_limit, gpu_preview.VRAM_CACHE_BYTES // (4 * pixels)))
        return self.cache_limit + gpu_preview.VRAM_CACHE_BYTES // (2 * pixels)

    def _forget_frame(self, index):
        self.raws.pop(index, None)
        self.cache.pop(index, None)
        if self.gpu_active:
            self.gpu.drop(index)

    def _farthest(self, frames):
        """The frame that will be played last from here."""
        count = len(self.reader.frames)
        return max(frames, key=lambda i: (i - self.current_index) % count)

    def _keep_on_card(self, index, result):
        """Keep a frame on the graphics card, or in memory once the card is full."""
        mosaic, bits, encode_us, width, height, raw = result
        if mosaic is not None:
            self._keep_frame(index, (raw, bits, encode_us))     # to denoise it again
        while not self.gpu.keep(index, raw if mosaic is None else mosaic):
            if mosaic is None and len(self.raws) < self.cache_limit:
                self.raws[index] = (raw, bits, encode_us)
                self.cache[index] = (raw, bits, encode_us, width, height, raw)
                return
            others = [i for i in self.cache if i != index]
            if not others or self._farthest([*others, index]) == index:
                if index == self.current_index:
                    self.cache[index] = (
                        raw if mosaic is None else mosaic, bits, encode_us, width, height, raw)
                return
            self._forget_frame(self._farthest(others))
        if mosaic is None:
            self.raws.pop(index, None)
        self.cache[index] = (None, bits, encode_us, width, height, None)

    def _queue_decode(self, index):
        key = (index, self.render_revision)
        if key not in self.pending and index not in self.cache:
            self.pending[key] = self.executor.submit(
                self.processes.preview, self.reader, self.raw_revision, index, self.lut,
                self.grade, self.optics, self.raws.get(index), self.gpu_active,
            )
            self.pending[key].raw_revision = self.raw_revision

    def _drop_frames(self, raws=False):
        """Forget the previews (a setting changed), and the RAW frames if they changed too."""
        self.render_revision += 1
        self.cache.clear()
        self.errors.clear()
        if self.gpu_active:
            self.gpu.clear()
        if raws:
            self.raw_revision += 1
            self.raws.clear()
        for key, future in list(self.pending.items()):
            if future.cancel():
                del self.pending[key]
        self.busy_until = time.monotonic() + CACHE_IDLE_SECONDS

    def _keep_frame(self, index, decoded):
        """Keep a decoded frame; without room, the one played last from here goes away."""
        self.raws[index] = decoded
        while len(self.raws) > self.cache_limit:
            self._forget_frame(self._farthest(self.raws))

    def _prepare_frames(self):
        """Decode the frames to come: always while playing, else when the viewer is idle."""
        if not self.reader:
            return
        workers = _preview_worker_count()
        if self.playing:
            # With a second ready ahead, leave most of the processor to a smooth display.
            ahead = min(self.current_index + max(2, round(self.reader.fps)),
                        len(self.reader.frames) - 1)
            calm = all(i in self.cache for i in range(self.current_index, ahead + 1))
            room = (max(1, workers // 4) if calm else 2 * workers) - len(self.pending)
        elif (self.background_action.isChecked() and not self.export_running
                and time.monotonic() > self.busy_until):
            room = max(1, workers // 2) - len(self.pending)
        else:
            return
        count = len(self.reader.frames)
        # What fits in memory, from the playhead on, going round to the start of the clip.
        for step in range(min(count, self._capacity())):
            if room <= 0:
                return
            index = (self.current_index + step) % count
            if (index in self.cache or index in self.errors
                    or (index, self.render_revision) in self.pending):
                continue
            self._queue_decode(index)
            room -= 1

    def _poll(self):
        deadline = time.perf_counter() + POLL_SECONDS
        for key, future in list(self.pending.items()):
            if not future.done():
                continue
            if time.perf_counter() > deadline:
                break               # the other frames wait: the display comes first
            del self.pending[key]
            index, revision = key
            if future.cancelled():
                continue
            try:
                result = future.result()
                if future.raw_revision != self.raw_revision or self.reader is None:
                    continue
                _, bits, encode_us, _, _, raw = result
                if self.gpu_active and revision == self.render_revision:
                    self._keep_on_card(index, result)
                else:
                    self._keep_frame(index, (raw, bits, encode_us))
                    if revision != self.render_revision:
                        continue
                    if index in self.raws:
                        self.cache[index] = result
                result = self.cache.get(index, result)
                if index == self.current_index:
                    self._show_result(index, result)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                if revision == self.render_revision:
                    self.errors[index] = error
                    if index == self.current_index:
                        self._show_error(index, error)
        self._prepare_frames()
        self._show_cached_range()
        self._poll_export()
        self._poll_lensfun()
        try:
            self.grade_panel.denoiser_status.setText(self.oidn_queue.get_nowait())
        except queue.Empty:
            pass

    def _grade_changed(self, grade):
        if (grade.output_profile == "clog3" and self.grade.output_profile != "clog3"
                and codec_bits(self.codec_combo.currentText()) < 10):
            self.codec_combo.setCurrentText(CODEC_H265)  # log needs 10-bit
        same_mosaics = self._mosaic_key(self.grade) == self._mosaic_key(grade)
        self.grade = grade
        self._look_changed(same_mosaics)

    def _optics_changed(self, optics):
        self.optics = optics
        self._look_changed(True)

    def _language_changed(self, code):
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
        self._drop_frames(raws=True)
        self.current_raw = None
        self.current_raw_index = None
        self.show_frame(self.current_index)

    def _hdr_toggled(self, enabled):
        if not self.hdr_reader:
            return
        if self.export_thread and self.export_thread.is_alive():
            self.hdr_checkbox.blockSignals(True)
            self.hdr_checkbox.setChecked(self.reader is self.hdr_reader)
            self.hdr_checkbox.blockSignals(False)
            return
        self.stop()
        number = self.reader.frames[self.current_index].number
        self.reader = self.hdr_reader if enabled else self.hdr_reader.source
        index = min(
            range(len(self.reader.frames)),
            key=lambda i: abs(self.reader.frames[i].number - number),
        )
        self._drop_frames(raws=True)
        self.current_raw = None
        self.current_raw_index = None
        self.current_index = index
        self.slider.blockSignals(True)
        self.slider.setRange(0, max(0, len(self.reader.frames) - 1))
        self.slider.setValue(index)
        self.slider.blockSignals(False)
        self._show_clip_details()
        self.show_frame(index)

    def _apply_current_grade(self):
        if not self.reader:
            return
        if (not self.gpu_active and self.current_raw is not None
                and self.current_raw_index == self.current_index):
            bits, encode_us, width, height = self.current_meta
            preview = preview_bayer(
                self.current_raw, self.reader.black, self.reader.white, self.lut,
                self.grade, self.optics, self.reader.headroom,
            )
            result = (preview, bits, encode_us, width, height, self.current_raw)
            self._keep_frame(self.current_index, (self.current_raw, bits, encode_us))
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

    def _current_mosaic(self):
        """The RAW frame on display, from memory or back from the graphics card."""
        if self.current_raw_index != self.current_index:
            return None
        if self.current_raw is None and self.gpu_active and self.current_index in self.cache:
            source = self.cache[self.current_index][0]
            return self.gpu.read(self.current_index) if source is None else source
        return self.current_raw

    def _picture_rectangle(self):
        """Where the frame is on the monitor: x, y, width, height."""
        if self.gpu_active:
            return self.gpu.picture_rectangle()
        pixmap = self.image_label.pixmap()
        if pixmap is None or pixmap.width() == 0 or pixmap.height() == 0:
            return None
        area = self.image_label.contentsRect()
        return (
            area.left() + (area.width() - pixmap.width()) / 2,
            area.top() + (area.height() - pixmap.height()) / 2,
            pixmap.width(), pixmap.height(),
        )

    def enable_white_balance_picker(self):
        if not self.reader or self.current_raw_index != self.current_index:
            self.statusBar().showMessage(tr("Décoder une image avant d’utiliser la pipette WB."))
            return
        self.wb_picking = True
        self.monitor.setCursor(Qt.CursorShape.CrossCursor)
        self.statusBar().showMessage(tr("Clique sur une zone neutre de l’image pour régler la balance des blancs."))

    def _pick_white_balance(self, position):
        self.wb_picking = False
        self.monitor.unsetCursor()
        raw = self._current_mosaic()
        if raw is None:
            self.statusBar().showMessage(tr("Image RAW indisponible pour la pipette WB."))
            return
        rectangle = self._picture_rectangle()
        if rectangle is None:
            return
        left, top, width, height = rectangle
        x = (position.x() - left) / width
        y = (position.y() - top) / height
        if not 0 <= x <= 1 or not 0 <= y <= 1:
            self.statusBar().showMessage(tr("Clique dans l’image affichée."))
            return
        try:
            temperature, tint = estimate_white_balance(
                raw, self.reader.black, x, y,
                white=self.reader.clip_white,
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
            self._show_ffmpeg_path()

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
        log = self.grade.output_profile == "clog3"
        if log and codec_bits(codec) < 10:
            QMessageBox.warning(
                self, tr("Canon Log 3"),
                tr("Une courbe log en 8 bits fait apparaître des cassures dans les dégradés "
                   "à l’étalonnage. Choisis H.265 10 bits ou ProRes 422 HQ."),
            )
            return
        suffix = codec_suffix(codec)
        extension = Path(suffix).suffix
        if log:
            suffix = "_CLog3" + suffix
        if self.reader.headroom > 1.0:
            suffix = "_HDR" + suffix
        upscale = None
        if self.size_combo.currentData():
            upscale = self.upscale_sharpness_spin.value()
            suffix = "_4K" + suffix
        initial = self.reader.path.with_name(self.reader.path.stem + suffix)
        file_filter = (
            tr("Vidéo QuickTime (*.mov)") if extension == ".mov" else tr("Vidéo MP4 (*.mp4)")
        )
        output, _ = QFileDialog.getSaveFileName(
            self, tr("Exporter la vidéo"), str(initial), file_filter
        )
        if not output:
            return
        if not Path(output).suffix:
            output += extension
        backend = self.encoder_combo.currentText()
        self.export_cancel_event = threading.Event()
        self.export_running = True
        self.export_outcome_ready = False
        args = (
            self.reader, self.ffmpeg_path, Path(output), codec, backend, self.lut,
            self.grade, self.optics, self.export_cancel_event, upscale,
        )
        self.export_button.setText(tr("Annuler l’export"))
        self.export_progress.setRange(0, 0)
        self.export_progress.setVisible(True)
        self.show_page(self.export_page)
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
        self, reader, ffmpeg, output, codec, backend, lut, grade, optics, cancel_event,
        upscale=None,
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
            encoder = encoder_name(codec, backend)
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
                ffmpeg, temporary_output, width, height, reader.fps, codec, backend,
                log=grade is not None and grade.output_profile == "clog3", upscale=upscale,
            )
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log
            )
            with self.export_process_lock:
                self.export_process = process
            if cancel_event.is_set():
                raise ExportCancelled()
            frame_count = len(reader.frames)
            output_bits = codec_bits(codec)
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
                self.export_progress.setRange(0, event[2])
                self.export_progress.setValue(event[1])
            elif event[0] == "done":
                self.export_running = False
                self.export_cancel_event = None
                self.export_outcome_ready = False
                self.export_button.setEnabled(True)
                self.export_button.setText(tr("Exporter la vidéo…"))
                self.export_progress.setVisible(False)
                self.statusBar().showMessage(tr("Export terminé : {path}", path=event[1]))
            elif event[0] == "cancelled":
                self.export_running = False
                self.export_cancel_event = None
                self.export_outcome_ready = False
                self.export_button.setEnabled(True)
                self.export_button.setText(tr("Exporter la vidéo…"))
                self.export_progress.setVisible(False)
                self.statusBar().showMessage(tr("Export annulé ; fichier partiel supprimé."))
            elif event[0] == "error":
                self.export_running = False
                self.export_cancel_event = None
                self.export_outcome_ready = False
                self.export_button.setEnabled(True)
                self.export_button.setText(tr("Exporter la vidéo…"))
                self.export_progress.setVisible(False)
                self.statusBar().showMessage(tr("Échec de l’export."))
                QMessageBox.critical(self, tr("Export vidéo impossible"), event[1])

    def _show_result(self, index, result):
        preview, bits, encode_us, width, height, raw = result
        self.current_raw = raw
        self.current_raw_index = index
        self.current_meta = (bits, encode_us, width, height)
        if self.gpu_active:
            self.gpu_hint.hide()
            self.gpu.show_frame(index if preview is None else preview, width, height)
        else:
            self._display_image(preview)
        frame = self.reader.frames[index]
        seconds = (frame.timestamp - self.reader.frames[0].timestamp) / 1_000_000
        self.frame_label.setText(
            tr("Image {n}/{total} · n° {number} · {seconds:.3f} s · {width}×{height} · {bits} bits · CRX {crx_ms:.1f} ms", n=index + 1, total=len(self.reader.frames), number=frame.number, seconds=seconds, width=width, height=height, bits=bits, crx_ms=encode_us / 1000)
        )
        self.statusBar().showMessage(
            tr("Aperçu en pleine résolution ({device}) — le clip original n’est pas modifié.",
               device=self.gpu_device)
            if self.gpu_active and not self.gpu.draft else
            tr("Aperçu rapide demi-résolution — le clip original n’est pas modifié.")
        )
        self._set_slider(index)
        self.timecode_label.setText(theme.timecode(index, self.reader.fps))

    def _show_cached_range(self):
        shown = (self.render_revision, len(self.cache), min(self.cache, default=0))
        if shown != self.cache_shown:
            self.cache_shown = shown
            self.slider.set_cached(self.cache)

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
        self.slider_timer.start(90)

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
        self._show_play_state()
        if self.current_index >= len(self.reader.frames) - 1:
            self.show_frame(0)
        self.play_origin = (time.perf_counter(), self.current_index)
        self._prepare_frames()
        if self.gpu_active:
            self.gpu.set_playing(1.0 / self.reader.fps)
        self.play_timer.start()

    def play_step(self):
        """Show the frame due now. Without it in memory, playback waits instead of skipping."""
        if not self.reader or not self.playing:
            self.stop()
            return
        last = len(self.reader.frames) - 1
        if self.current_index >= last:
            self.stop()
            return
        now = time.perf_counter()
        started, origin = self.play_origin
        due = bisect_right(self.frame_times, self.frame_times[origin] + now - started + 0.002) - 1
        if due <= self.current_index:
            return
        following = self.current_index + 1
        if following in self.errors:
            self.current_index = following
            self._show_error(following, self.errors[following])
            return
        # A late screen refresh may skip a frame that is ready; a missing frame is waited for.
        ready = self.current_index
        while ready < due and ready + 1 in self.cache:
            ready += 1
        if ready == self.current_index or ready < due:
            self.play_origin = (now, max(ready, self.current_index))
            if ready == self.current_index:
                # Due as soon as it is decoded.
                gap = self.frame_times[following] - self.frame_times[self.current_index]
                self.play_origin = (now - gap, self.current_index)
                return
        self.current_index = ready
        self._show_result(ready, self.cache[ready])

    def stop(self):
        self.playing = False
        self.play_timer.stop()
        if self.gpu_active:
            self.gpu.set_playing(0.0)
        self._show_play_state()

    def save_preview(self):
        photo = self.gpu.image() if self.gpu_active else self.photo
        if photo is None:
            QMessageBox.information(self, tr("Aperçu"), tr("Aucune image à enregistrer."))
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("Enregistrer l’aperçu"), "", tr("Image PNG (*.png)")
        )
        if path:
            if not path.lower().endswith(".png"):
                path += ".png"
            if not photo.save(path, "PNG"):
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
        self.processes.close()
        if self.gpu:
            self.gpu_active = False
            self.gpu.release()
        self.pending.clear()
        if self.reader:
            self.reader.close()
        event.accept()


def main():
    # Must come before the application: it decides how the whole window is refreshed.
    QSurfaceFormat.setDefaultFormat(gpu_preview.surface_format())
    app = QApplication(sys.argv)
    theme.apply_theme(app)
    initial_path = sys.argv[1] if len(sys.argv) > 1 else None
    viewer = CrxViewer(initial_path)
    viewer.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
