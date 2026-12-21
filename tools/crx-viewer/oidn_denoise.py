"""Intel Open Image Denoise (OIDN 2.x) through ctypes, for the CRX viewer.

The library is looked up in an ``oidn-*`` folder next to this file (for example
``oidn-2.5.1.x64.windows``) or in the folder named by ``CRX_OIDN_DIR``. The device
is picked in this order: NVIDIA GPU (CUDA), Intel GPU (SYCL), CPU; set
``CRX_OIDN_DEVICE`` to ``cuda``, ``sycl`` or ``cpu`` to force one.
"""

import ctypes
import glob
import os
import threading
from pathlib import Path

import numpy as np

from i18n import tr

_DEVICE_TYPES = {"cpu": 1, "sycl": 2, "cuda": 3, "hip": 4}
_DEVICE_ORDER = ("cuda", "sycl", "cpu")
_DEVICE_NAMES = {"cpu": "CPU", "sycl": "GPU Intel", "cuda": "GPU NVIDIA", "hip": "GPU AMD"}
_FORMAT_FLOAT3 = 3
QUALITY_FAST = 4
QUALITY_BALANCED = 5
QUALITY_HIGH = 6
MAX_FILTERS = 4


class OidnError(RuntimeError):
    pass


def find_oidn_bin():
    """Folder holding OpenImageDenoise.dll, or None."""
    candidates = []
    override = os.environ.get("CRX_OIDN_DIR")
    if override:
        candidates += [Path(override), Path(override) / "bin"]
    here = Path(__file__).resolve().parent
    candidates += [Path(p) / "bin" for p in sorted(glob.glob(str(here / "oidn-*")), reverse=True)]
    for folder in candidates:
        if (folder / "OpenImageDenoise.dll").is_file():
            return folder
    return None


class OidnDenoiser:
    """One OIDN device and a filter per image size; calls are serialised."""

    def __init__(self, bin_dir=None):
        bin_dir = Path(bin_dir) if bin_dir else find_oidn_bin()
        if bin_dir is None:
            raise OidnError(
                tr("Open Image Denoise introuvable : place le dossier oidn-…windows "
                "dans outils/crx.")
            )
        self.bin_dir = bin_dir
        self._dll_dir = os.add_dll_directory(str(bin_dir))
        os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
        lib = ctypes.CDLL(str(bin_dir / "OpenImageDenoise.dll"))
        p, c, s, i, b = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_bool
        for name, args, result in (
            ("oidnNewDevice", [i], p),
            ("oidnCommitDevice", [p], None),
            ("oidnReleaseDevice", [p], None),
            ("oidnGetDeviceError", [p, ctypes.POINTER(c)], i),
            ("oidnNewFilter", [p, c], p),
            ("oidnReleaseFilter", [p], None),
            ("oidnSetFilterImage", [p, c, p, i, s, s, s, s, s], None),
            ("oidnSetFilterBool", [p, c, b], None),
            ("oidnSetFilterInt", [p, c, i], None),
            ("oidnCommitFilter", [p], None),
            ("oidnExecuteFilter", [p], None),
            ("oidnNewBuffer", [p, s], p),
            ("oidnWriteBuffer", [p, s, s, p], None),
            ("oidnReadBuffer", [p, s, s, p], None),
            ("oidnReleaseBuffer", [p], None),
        ):
            function = getattr(lib, name)
            function.argtypes = args
            function.restype = result
        self.lib = lib
        self.lock = threading.Lock()
        self.device = None
        self.device_kind = None
        self._filters = {}
        self._open_device()

    def _error(self, device=None):
        message = ctypes.c_char_p()
        code = self.lib.oidnGetDeviceError(device or self.device, ctypes.byref(message))
        if code:
            text = message.value.decode("utf-8", errors="replace") if message.value else ""
            return tr("OIDN erreur {code} : {text}", code=code, text=text)
        return None

    def _open_device(self):
        forced = os.environ.get("CRX_OIDN_DEVICE", "").strip().lower()
        order = (forced,) if forced in _DEVICE_TYPES else _DEVICE_ORDER
        problems = []
        for kind in order:
            device = self.lib.oidnNewDevice(_DEVICE_TYPES[kind])
            if not device:
                problems.append(tr("{kind} : indisponible", kind=kind))
                continue
            self.lib.oidnCommitDevice(device)
            error = self._error(device)
            if error:
                problems.append(f"{kind} : {error}")
                self.lib.oidnReleaseDevice(device)
                continue
            self.device, self.device_kind = device, kind
            return
        raise OidnError(tr("Aucun périphérique OIDN utilisable ({details}).",
                           details=" ; ".join(problems)))

    @property
    def device_name(self):
        return _DEVICE_NAMES.get(self.device_kind, self.device_kind or "?")

    def _filter(self, width, height, quality):
        key = (width, height, quality)
        entry = self._filters.pop(key, None)
        if entry is None:
            # Keep a few (preview and export alternate); free the oldest beyond that.
            while len(self._filters) >= MAX_FILTERS:
                oldest = next(iter(self._filters))
                self._release_entry(self._filters.pop(oldest))
            size = width * height * 12
            colour = self.lib.oidnNewBuffer(self.device, size)
            output = self.lib.oidnNewBuffer(self.device, size)
            flt = self.lib.oidnNewFilter(self.device, b"RT")
            if not (colour and output and flt):
                raise OidnError(self._error() or tr("OIDN : mémoire insuffisante."))
            for name, buffer in ((b"color", colour), (b"output", output)):
                self.lib.oidnSetFilterImage(
                    flt, name, buffer, _FORMAT_FLOAT3, width, height, 0, 12, width * 12
                )
            self.lib.oidnSetFilterBool(flt, b"hdr", True)
            self.lib.oidnSetFilterInt(flt, b"quality", int(quality))
            self.lib.oidnCommitFilter(flt)
            error = self._error()
            if error:
                raise OidnError(error)
            entry = (flt, colour, output, size)
        self._filters[key] = entry  # most recently used last
        return entry

    def _release_entry(self, entry):
        flt, colour, output, _ = entry
        self.lib.oidnReleaseFilter(flt)
        self.lib.oidnReleaseBuffer(colour)
        self.lib.oidnReleaseBuffer(output)

    def _release_filters(self):
        for entry in self._filters.values():
            self._release_entry(entry)
        self._filters.clear()

    def denoise(self, rgb, quality=QUALITY_HIGH):
        """Denoised copy of a linear float RGB image (height, width, 3)."""
        rgb = np.ascontiguousarray(rgb, dtype=np.float32)
        height, width = rgb.shape[:2]
        result = np.empty_like(rgb)
        with self.lock:
            flt, colour, output, size = self._filter(width, height, quality)
            self.lib.oidnWriteBuffer(colour, 0, size, rgb.ctypes.data)
            self.lib.oidnExecuteFilter(flt)
            self.lib.oidnReadBuffer(output, 0, size, result.ctypes.data)
            error = self._error()
        if error:
            raise OidnError(error)
        return result

    def close(self):
        with self.lock:
            self._release_filters()
            if self.device:
                self.lib.oidnReleaseDevice(self.device)
                self.device = None


_shared = None
_shared_error = None
_shared_lock = threading.Lock()


def shared_denoiser():
    """The process-wide denoiser, or None when OIDN cannot be loaded (see last_error)."""
    global _shared, _shared_error
    with _shared_lock:
        if _shared is None and _shared_error is None:
            try:
                _shared = OidnDenoiser()
            except (OSError, OidnError) as error:
                _shared_error = str(error)
        return _shared


def last_error():
    return _shared_error
