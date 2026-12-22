"""Lensfun database loading, downloading, profile matching, and optical corrections."""

import difflib
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import threading
import uuid
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

from i18n import tr


LENSFUN_COMMIT = "43f9e001ab66c4fcdd4f400463f13b72f94b2288"
LENSFUN_API = (
    "https://api.github.com/repos/lensfun/lensfun/contents/data/db"
    f"?ref={LENSFUN_COMMIT}"
)
LENSFUN_RAW = (
    "https://raw.githubusercontent.com/lensfun/lensfun/"
    f"{LENSFUN_COMMIT}/data/db"
)
MAX_DATABASE_FILES = 200
MAX_XML_SIZE = 4_000_000
MAX_DATABASE_SIZE = 32_000_000


@dataclass(frozen=True)
class CameraProfile:
    maker: str
    model: str
    mount: str
    crop_factor: float


@dataclass(frozen=True)
class Calibration:
    model: str
    focal: float
    values: tuple
    aperture: float = 0.0
    distance: float = 0.0

    def value_map(self):
        return dict(self.values)


@dataclass(frozen=True)
class LensProfile:
    maker: str
    model: str
    mount: str
    crop_factor: float
    aspect_ratio: float
    distortion: tuple
    tca: tuple
    vignetting: tuple

    @property
    def label(self):
        return f"{self.maker} — {self.model} [{self.mount}]"


@dataclass(frozen=True)
class OpticalCorrection:
    enabled: bool = False
    profile: Optional[LensProfile] = None
    camera: Optional[CameraProfile] = None
    focal_length: float = 0.0
    aperture: float = 0.0
    focus_distance: float = 0.0
    distortion: bool = True
    vignetting: bool = True
    tca: bool = True


def profile_correction_availability(profile):
    if profile is None:
        return {"distortion": False, "vignetting": False, "tca": False}
    return {
        "distortion": any(
            item.model in {"ptlens", "poly3", "poly5"}
            for item in profile.distortion
        ),
        "vignetting": any(item.model == "pa" for item in profile.vignetting),
        "tca": any(item.model in {"linear", "poly3"} for item in profile.tca),
    }


def _normalise(value):
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def split_camera_name(camera_name):
    words = (camera_name or "").strip().split(maxsplit=1)
    if len(words) == 2:
        return words[0], words[1]
    return "", camera_name or ""


def _child_text(element, name, default=""):
    child = element.find(name)
    return child.text.strip() if child is not None and child.text else default


def _number_attribute(element, name, default=0.0):
    try:
        value = float(element.attrib[name])
    except (KeyError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _calibration(element):
    model = element.attrib.get("model", "").lower()
    focal = _number_attribute(element, "focal")
    if not model or focal <= 0:
        return None
    values = []
    for key, value in element.attrib.items():
        if key in {"model", "focal", "aperture", "distance"}:
            continue
        if _is_finite_number(value):
            values.append((key, float(value)))
    return Calibration(
        model=model,
        focal=focal,
        values=tuple(sorted(values)),
        aperture=_number_attribute(element, "aperture"),
        distance=_number_attribute(element, "distance"),
    )


def _is_finite_number(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


class LensDatabase:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.cameras = []
        self.lenses = []
        self.mount_compatibility = {}

    def load(self):
        xml_files = sorted(self.directory.glob("*.xml"))
        if not xml_files:
            raise ValueError(tr("Aucun fichier XML Lensfun trouvé dans {folder}.", folder=self.directory))
        cameras = []
        lenses = []
        mount_compatibility = {}
        for path in xml_files:
            if path.stat().st_size > MAX_XML_SIZE:
                raise ValueError(tr("Fichier Lensfun trop volumineux : {name}.", name=path.name))
            try:
                root = ET.parse(path).getroot()
            except ET.ParseError as error:
                raise ValueError(tr("XML Lensfun invalide : {name}.", name=path.name)) from error
            if root.tag != "lensdatabase":
                raise ValueError(tr("Fichier Lensfun invalide : {name}.", name=path.name))
            for mount_element in root.findall("mount"):
                name = _child_text(mount_element, "name")
                if name:
                    mount_compatibility[name] = {
                        name,
                        *(
                            child.text.strip()
                            for child in mount_element.findall("compat")
                            if child.text and child.text.strip()
                        ),
                    }
            for element in root.findall("camera"):
                maker = _child_text(element, "maker")
                model = _child_text(element, "model")
                mount = _child_text(element, "mount")
                crop_factor = _number_attribute_from_child(element, "cropfactor", 1.0)
                if maker and model:
                    cameras.append(CameraProfile(maker, model, mount, crop_factor))
            for element in root.findall("lens"):
                maker = _child_text(element, "maker")
                model = _child_text(element, "model")
                mount = _child_text(element, "mount")
                if not maker or not model:
                    continue
                calibration_element = element.find("calibration")
                if calibration_element is None:
                    continue
                calibrations = {
                    kind: tuple(
                        calibration
                        for item in calibration_element.findall(kind)
                        if (calibration := _calibration(item)) is not None
                    )
                    for kind in ("distortion", "tca", "vignetting")
                }
                if any(calibrations.values()):
                    lenses.append(
                        LensProfile(
                            maker=maker,
                            model=model,
                            mount=mount,
                            crop_factor=_number_attribute_from_child(
                                element, "cropfactor", 1.0
                            ),
                            aspect_ratio=_number_attribute_from_child(
                                element, "aspect-ratio", 1.5
                            ),
                            distortion=calibrations["distortion"],
                            tca=calibrations["tca"],
                            vignetting=calibrations["vignetting"],
                        )
                    )
        if not cameras or not lenses:
            raise ValueError(tr("La base Lensfun ne contient aucun profil exploitable."))
        self.cameras = cameras
        self.lenses = lenses
        self.mount_compatibility = mount_compatibility
        return self

    def find_camera(self, maker, model):
        wanted_maker = _normalise(maker)
        wanted_model = _normalise(model)
        candidates = [
            camera for camera in self.cameras
            if _normalise(camera.maker) == wanted_maker
        ]
        exact = [camera for camera in candidates if _normalise(camera.model) == wanted_model]
        if exact:
            return exact[0]
        for camera in candidates:
            normalised = _normalise(camera.model)
            if wanted_model in normalised or normalised in wanted_model:
                return camera
        return None

    def compatible_lenses(self, camera=None):
        if camera is None or not camera.mount:
            return list(self.lenses)
        compatible_mounts = {camera.mount}
        compatible_mounts.update(self.mount_compatibility.get(camera.mount, ()))
        for mount, compatible in self.mount_compatibility.items():
            if camera.mount in compatible:
                compatible_mounts.add(mount)
        return [
            lens for lens in self.lenses
            if not lens.mount or lens.mount in compatible_mounts
        ]

    def match_lens(self, lens_name, candidates=None):
        normalised_name = _normalise(lens_name or "")
        if not normalised_name:
            return None
        candidates = candidates if candidates is not None else self.lenses
        best_profile = None
        best_score = 0.0
        for profile in candidates:
            name = _normalise(profile.model)
            if normalised_name in name or name in normalised_name:
                score = min(len(normalised_name), len(name)) / max(
                    len(normalised_name), len(name)
                )
                score = max(score, 0.82)
            else:
                score = difflib.SequenceMatcher(None, normalised_name, name).ratio()
            if score > best_score:
                best_profile, best_score = profile, score
        return best_profile if best_score >= 0.62 else None


def _number_attribute_from_child(element, name, default):
    child = element.find(name)
    if child is None or not child.text:
        return default
    try:
        value = float(child.text.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def lensfun_data_directory():
    root = os.environ.get("LOCALAPPDATA")
    base = Path(root) if root else Path.home() / "AppData" / "Local"
    return base / "CRX-Viewer" / "Lensfun"


def _fetch_bytes(url, limit, headers=None):
    request_headers = {"User-Agent": "CRX-Viewer/1.0"}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, headers=request_headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError(tr("Une ressource Lensfun dépasse la taille maximale autorisée."))
    return payload


def _matches_git_blob(data, expected_sha):
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest() == expected_sha


def download_lensfun_database(destination=None):
    """Download and validate the pinned Lensfun XML database before installing it."""
    destination = Path(destination or lensfun_data_directory())
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".lensfun-download-", dir=destination.parent))
    backup = None
    try:
        listing = json.loads(_fetch_bytes(LENSFUN_API, 2_000_000))
        files = [
            item for item in listing
            if item.get("type") == "file"
            and re.fullmatch(r"[A-Za-z0-9._-]+\.xml", item.get("name", ""))
        ]
        if not files or len(files) > MAX_DATABASE_FILES:
            raise ValueError(tr("La liste distante de la base Lensfun est invalide."))
        total_size = sum(int(item.get("size", 0)) for item in files)
        if total_size <= 0 or total_size > MAX_DATABASE_SIZE:
            raise ValueError(tr("Taille totale de la base Lensfun inattendue."))
        for item in files:
            name = item["name"]
            expected_size = int(item["size"])
            if not 0 < expected_size <= MAX_XML_SIZE:
                raise ValueError(tr("Taille invalide pour le fichier Lensfun {name}.", name=name))
            expected_url = f"{LENSFUN_RAW}/{name}"
            if item.get("download_url") != expected_url:
                raise ValueError(tr("URL inattendue pour le fichier Lensfun {name}.", name=name))
            data = _fetch_bytes(expected_url, MAX_XML_SIZE)
            if len(data) != expected_size or not _matches_git_blob(data, item.get("sha", "")):
                raise ValueError(tr("Vérification d’intégrité échouée pour {name}.", name=name))
            (staging / name).write_bytes(data)
        attribution = (
            "Lensfun database\n"
            f"Source: https://github.com/lensfun/lensfun/tree/{LENSFUN_COMMIT}/data/db\n"
            "License: Creative Commons Attribution-ShareAlike 3.0 Unported (CC BY-SA 3.0)\n"
            "https://creativecommons.org/licenses/by-sa/3.0/\n"
            "The database files are downloaded unmodified from the pinned upstream commit.\n"
        )
        (staging / "ATTRIBUTION.txt").write_text(attribution, encoding="utf-8")
        LensDatabase(staging).load()
        if destination.exists():
            backup = destination.with_name(
                f"{destination.name}.backup-{uuid.uuid4().hex[:12]}"
            )
            destination.rename(backup)
        try:
            staging.rename(destination)
        except Exception:
            if backup is not None:
                backup.rename(destination)
                backup = None
            raise
        return LensDatabase(destination).load()
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _interpolate(calibrations, attribute, target):
    if not calibrations:
        return None
    ordered = sorted(calibrations, key=lambda item: getattr(item, attribute))
    values = [getattr(item, attribute) for item in ordered]
    if target <= values[0]:
        return ordered[0]
    if target >= values[-1]:
        return ordered[-1]
    for lower, upper in zip(ordered, ordered[1:]):
        lo = getattr(lower, attribute)
        hi = getattr(upper, attribute)
        if hi > lo and lo <= target <= hi:
            if lower.model != upper.model:
                return lower if target - lo <= hi - target else upper
            low_values, high_values = lower.value_map(), upper.value_map()
            if low_values.keys() != high_values.keys():
                return lower if target - lo <= hi - target else upper
            amount = (target - lo) / (hi - lo)
            values = tuple(
                (key, low_values[key] + amount * (high_values[key] - low_values[key]))
                for key in low_values
            )
            return Calibration(
                lower.model,
                lower.focal + amount * (upper.focal - lower.focal),
                values,
                lower.aperture + amount * (upper.aperture - lower.aperture),
                lower.distance + amount * (upper.distance - lower.distance),
            )
    return ordered[-1]


def _select_vignetting(calibrations, focal, aperture, distance):
    if not calibrations:
        return None
    distance = max(distance, 0.1)
    by_focal = {}
    focal_values = sorted({item.focal for item in calibrations})
    for focal_value in focal_values:
        focal_group = [item for item in calibrations if item.focal == focal_value]
        by_aperture = {}
        for aperture_value in sorted({item.aperture for item in focal_group}):
            aperture_group = [
                item for item in focal_group if item.aperture == aperture_value
            ]
            selected = _interpolate(
                aperture_group,
                "distance",
                distance,
            )
            if selected is not None:
                by_aperture[aperture_value] = selected
        aperture_records = list(by_aperture.values())
        selected = _interpolate(aperture_records, "aperture", aperture)
        if selected is not None:
            by_focal[focal_value] = selected
    return _interpolate(list(by_focal.values()), "focal", focal)


def _distortion_ratio(calibration, radius):
    values = calibration.value_map()
    if calibration.model == "poly3":
        k1 = values.get("k1", 0.0)
        return 1.0 - k1 + k1 * radius * radius
    if calibration.model == "poly5":
        radius2 = radius * radius
        return 1.0 + values.get("k1", 0.0) * radius2 + values.get("k2", 0.0) * radius2 ** 2
    if calibration.model == "ptlens":
        a, b, c = values.get("a", 0.0), values.get("b", 0.0), values.get("c", 0.0)
        return ((a * radius + b) * radius + c) * radius + 1.0 - a - b - c
    return np.ones_like(radius, dtype=np.float32)


def _tca_ratio(calibration, channel, radius):
    values = calibration.value_map()
    if calibration.model == "linear":
        return values.get("kr" if channel == 0 else "kb", 1.0)
    if calibration.model == "poly3":
        colour = "r" if channel == 0 else "b"
        return (
            values.get(f"{colour}v", 1.0)
            + values.get(f"{colour}c", 0.0) * radius
            + values.get(f"{colour}b", 0.0) * radius * radius
        )
    return 1.0


def _sample_bilinear(image, x, y):
    """Bilinear sample of a 2D plane at (x, y), coordinates clamped to the image."""
    height, width = image.shape
    flat = np.ascontiguousarray(image).reshape(-1)
    return _sample_flat(flat, width, height, x, y)


def _sample_flat(flat, width, height, x, y):
    # Same result as clamping x0 + 1 / y0 + 1 at the border: the lower corner stops one
    # pixel before the edge and the fraction reaches 1 there.
    x = np.clip(x, 0, width - 1).astype(np.float32, copy=False)
    y = np.clip(y, 0, height - 1).astype(np.float32, copy=False)
    x0 = np.minimum(x.astype(np.int32), max(0, width - 2))
    y0 = np.minimum(y.astype(np.int32), max(0, height - 2))
    fx = x - x0
    fy = y - y0
    base = y0 * np.int32(width) + x0
    step_x = 1 if width > 1 else 0
    step_y = width if height > 1 else 0
    top = flat[base]
    top_right = flat[base + step_x]
    top_right -= top
    top_right *= fx
    top += top_right
    bottom = flat[base + step_y]
    bottom_right = flat[base + (step_y + step_x)]
    bottom_right -= bottom
    bottom_right *= fx
    bottom += bottom_right
    bottom -= top
    bottom *= fy
    top += bottom
    return top


_band_pool = None
_band_pool_lock = threading.Lock()


def _run_bands(height, rows, task):
    """Run task(top, bottom) over row bands on a shared thread pool (NumPy releases the GIL)."""
    global _band_pool
    bands = [(top, min(height, top + rows)) for top in range(0, height, rows)]
    if len(bands) <= 1:
        for band in bands:
            task(*band)
        return
    with _band_pool_lock:
        if _band_pool is None:
            _band_pool = ThreadPoolExecutor(
                max_workers=max(1, os.cpu_count() or 2),
                thread_name_prefix="lensfun-band",
            )
    for future in [_band_pool.submit(task, *band) for band in bands]:
        future.result()


def _radial_correction(width, height, settings):
    """radius in pixels -> (ratios of the 3 channels or None, vignetting gain or None)."""
    profile = settings.profile
    focal = settings.focal_length or 1.0
    aperture = settings.aperture or 8.0
    distance = settings.focus_distance / 1000 if settings.focus_distance else 1000.0
    available = profile_correction_availability(profile)
    camera_crop = (
        settings.camera.crop_factor
        if settings.camera and settings.camera.crop_factor > 0
        else 1.0
    )
    distortion = (
        _interpolate(profile.distortion, "focal", focal)
        if settings.distortion and available["distortion"] else None
    )
    tca = (
        _interpolate(profile.tca, "focal", focal)
        if settings.tca and available["tca"] else None
    )
    vignetting = (
        _select_vignetting(profile.vignetting, focal, aperture, distance)
        if settings.vignetting and available["vignetting"] else None
    )
    if distortion is None and tca is None and vignetting is None:
        return None

    image_diagonal = max(1.0, math.hypot(width, height))
    calibration_aspect = profile.aspect_ratio
    distortion_scale = (
        2.0 * profile.crop_factor * math.hypot(calibration_aspect, 1.0)
        / (camera_crop * image_diagonal)
    )
    vignette_scale = 2.0 * profile.crop_factor / (camera_crop * image_diagonal)
    needs_resampling = distortion is not None or tca is not None
    values = vignetting.value_map() if vignetting is not None else None

    def correction(radius):
        ratios = gain = None
        if needs_resampling:
            scaled = radius * distortion_scale
            base = _distortion_ratio(distortion, scaled) if distortion is not None else 1.0
            ratios = [
                base * _tca_ratio(tca, channel, scaled)
                if tca is not None and channel != 1 else base
                for channel in range(3)
            ]
        if values is not None:
            scaled = radius * vignette_scale
            radius2 = scaled * scaled
            attenuation = (
                1.0
                + radius2
                * (
                    values.get("k1", 0.0)
                    + radius2 * (values.get("k2", 0.0) + radius2 * values.get("k3", 0.0))
                )
            )
            gain = 1.0 / np.maximum(attenuation, 0.1)
        return ratios, gain

    correction.resamples = needs_resampling
    return correction


def apply_optical_correction(rgb, settings):
    """Apply selected Lensfun corrections in linear RGB, in bounded row chunks."""
    if not settings or not settings.enabled or settings.profile is None:
        return rgb
    image = np.asarray(rgb, dtype=np.float32)
    height, width = image.shape[:2]
    if width < 2 or height < 2:
        return image.copy()
    correction = _radial_correction(width, height, settings)
    if correction is None:
        return image

    result = np.empty_like(image)
    center_x = (width - 1) * 0.5
    center_y = (height - 1) * 0.5
    columns = np.arange(width, dtype=np.float32)[None, :]
    planes = (
        [np.ascontiguousarray(image[:, :, channel]).reshape(-1) for channel in range(3)]
        if correction.resamples else None
    )

    def band(top, bottom):
        rows = np.arange(top, bottom, dtype=np.float32)[:, None]
        dx = columns - center_x
        dy = rows - center_y
        ratios, gain = correction(np.sqrt(dx * dx + dy * dy))
        block = np.empty((bottom - top, width, 3), dtype=np.float32)
        if ratios is not None:
            for channel in range(3):
                block[..., channel] = _sample_flat(
                    planes[channel], width, height,
                    center_x + dx * ratios[channel],
                    center_y + dy * ratios[channel],
                )
        else:
            block[:] = image[top:bottom]
        if gain is not None:
            block *= gain[..., None]
        result[top:bottom] = block

    _run_bands(height, 64, band)
    return result


RADIAL_TABLE_SIZE = 4096


def radial_table(width, height, settings):
    """The correction of apply_optical_correction for a graphics card, or None.

    From the centre to the corner: position ratio of the red, green and blue channels, then
    vignetting gain. Both use _radial_correction, so there is one set of formulas.
    """
    if (not settings or not settings.enabled or settings.profile is None
            or width < 2 or height < 2):
        return None
    correction = _radial_correction(width, height, settings)
    if correction is None:
        return None
    radius = np.linspace(
        0.0, math.hypot((width - 1) * 0.5, (height - 1) * 0.5), RADIAL_TABLE_SIZE,
        dtype=np.float32,
    )
    table = np.ones((RADIAL_TABLE_SIZE, 4), dtype=np.float32)
    ratios, gain = correction(radius)
    if ratios is not None:
        for channel in range(3):
            table[:, channel] = ratios[channel]
    if gain is not None:
        table[:, 3] = gain
    return table
