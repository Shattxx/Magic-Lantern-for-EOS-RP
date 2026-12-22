"""HDR video: merge a clip that alternates a normal and an under-exposed frame.

The EOS RP's HDR movie mode runs the sensor at twice the output rate and alternates two
exposures; the RAW recorder keeps every sensor frame. Here each normal frame is merged with
the under-exposed one next to it, on the linear Bayer mosaic, so everything after it (white
balance, colour, log, denoising) is the viewer's own.

HdrMlv wraps a CrxMlv and looks like one with half the frames: `white` stays the sensor
white of the normal exposure, and merged values go up to `headroom` times that range.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np

MIN_RATIO = 1.5           # smaller exposure steps are not treated as an HDR clip
MAX_RATIO = 32.0
MIN_SENSOR_FPS = 40.0     # HDR movie runs the sensor at 50 or 59.94 fps
PROBE_POINTS = 12
MAX_SHIFT = 0.12          # largest motion searched between the two frames, part of the size
TRANSITION = (0.60, 0.85) # part of the range where the under-exposed frame takes over


MERGE_SCALE = 8            # merged values keep 3 more bits than the recorded ones


_local = threading.local()


def _buffer(name, shape):
    """float32 working memory kept by each thread from one frame to the next.

    Getting several fresh megabytes from Windows for every step costs more than the
    arithmetic, and it is done one thread at a time.
    """
    buffers = _local.__dict__.setdefault("buffers", {})
    if name not in buffers or buffers[name].shape != tuple(shape):
        buffers[name] = np.empty(shape, dtype=np.float32)
    return buffers[name]


def _light(raw, black, name):
    light = _buffer(name, raw.shape)
    return np.subtract(raw, np.float32(black), out=light, dtype=np.float32)


def true_black(reader):
    """Black level of the light itself, a fraction below the recorded one.

    The camera makes 10 or 12-bit values by dropping the low bits of 14-bit ones, which
    lowers them by almost half a step on average (measured on the RP: 0.55 at 10-bit). Left
    alone it tints the shadows, differently at each sensor gain.
    """
    lost = 14 - getattr(reader, "bpp", 14)
    return reader.black - (0.5 * (1 - 2.0 ** -lost) if lost > 0 else 0.0)


def _smoothstep(edge0, edge1, value):
    amount = np.clip((value - edge0) / (edge1 - edge0), 0, 1)
    return amount * amount * (3 - 2 * amount)


def exposure_ratio(first, second, third, black, white):
    """(exposure of first/third over second, light it is based on), or None.

    Uses pixels that did not change. The more light, the less noise and a small black
    level error weigh in the ratio: the caller trusts the brightest places most.
    """
    span = float(white - black)
    a, b, c = (np.asarray(x, dtype=np.float32)[:, :] - black for x in (first, second, third))
    outer = (a + c) * 0.5
    bright, dark = (outer, b) if outer.mean() >= b.mean() else (b, outer)
    steady = np.abs(a - c) < 0.015 * span + 0.05 * outer
    # Chosen on the sum, so that noise does not favour one of the two frames.
    total = bright + dark
    usable = steady & (total > 0.06 * span) & (bright < 0.85 * span)
    if usable.sum() < 2000:
        return None
    light = float((bright[usable] ** 2).sum())
    ratio = float(bright[usable].sum() / max(float(dark[usable].sum()), 1.0))
    return (ratio if bright is outer else 1.0 / ratio), light


def detect_hdr(reader):
    """(ratio, parity of the normal frames' numbers) of an alternating clip, or None."""
    count = len(reader.frames)
    if reader.fps < MIN_SENSOR_FPS or count < 6:
        return None
    starts = sorted({int(i) for i in np.linspace(0, count - 3, min(PROBE_POINTS, count - 2))})

    def probe(start):
        numbers = [reader.frames[start + k].number for k in range(3)]
        if numbers[1] - numbers[0] != 1 or numbers[2] - numbers[1] != 1:
            return None
        try:
            raws = [reader._decode_raw(start + k)[0] for k in range(3)]
        except (OSError, ValueError, RuntimeError):
            return None
        measure = exposure_ratio(*raws, true_black(reader), reader.white)
        if measure is None:
            return None
        ratio, light = measure
        if ratio >= 1:
            return ratio, numbers[0] & 1, light
        return 1.0 / ratio, numbers[1] & 1, light

    with ThreadPoolExecutor(max_workers=4) as pool:
        found = [result for result in pool.map(probe, starts) if result]
    if not found:
        return None
    parities = {parity for _, parity, _ in found}
    found.sort()
    ratios = np.array([ratio for ratio, _, _ in found])
    lights = np.array([light for _, _, light in found])
    middle = np.searchsorted(np.cumsum(lights), 0.5 * lights.sum())
    ratio = float(ratios[min(int(middle), len(ratios) - 1)])   # median weighted by light
    # A flickering light or a moving subject does not give the same step everywhere.
    agree = np.abs(np.log2(ratios / ratio)) < 0.35
    if (len(parities) != 1 or not MIN_RATIO <= ratio <= MAX_RATIO
            or lights[agree].sum() < 0.8 * lights.sum()):
        return None
    return ratio, parities.pop()


def _greens(plane):
    return (plane[0::2, 1::2] + plane[1::2, 0::2]) * np.float32(0.5)


def _peak(surface):
    """Position of the maximum with sub-sample precision, wrapped around zero."""
    y, x = np.unravel_index(int(np.argmax(surface)), surface.shape)
    shift = []
    for axis, at in ((0, y), (1, x)):
        size = surface.shape[axis]
        before, after = (
            surface[(at - 1) % size, x] if axis == 0 else surface[y, (at - 1) % size],
            surface[(at + 1) % size, x] if axis == 0 else surface[y, (at + 1) % size],
        )
        bend = before - 2 * surface[y, x] + after
        offset = 0.5 * (before - after) / bend if bend < 0 else 0.0
        shift.append((at if at <= size // 2 else at - size) + float(np.clip(offset, -0.5, 0.5)))
    return shift


def find_shift(normal, under, span):
    """(dy, dx) in 2x2 cells to add to a normal-frame position to find it in under."""
    images = []
    ceiling = np.float32(0.8 * span)
    for mosaic in (normal, under):
        image = np.log2(np.clip(_greens(mosaic), 0, ceiling) + np.float32(0.02 * span))
        image = image[:image.shape[0] // 2 * 2, :image.shape[1] // 2 * 2]
        image = (image[0::2, 0::2] + image[1::2, 0::2] + image[0::2, 1::2] + image[1::2, 1::2])
        image -= image.mean()
        window = np.outer(np.hanning(image.shape[0]), np.hanning(image.shape[1]))
        images.append(np.fft.rfft2(image * window))
    height, width = image.shape
    cross = np.conj(images[0]) * images[1]
    cross /= np.abs(cross) + 1e-6
    # Keep the low and middle frequencies: the finest ones are mostly noise.
    fy = np.fft.fftfreq(height)[:, None]
    fx = np.fft.rfftfreq(width)[None, :]
    surface = np.fft.irfft2(cross * np.exp(-(fy ** 2 + fx ** 2) / (2 * 0.12 ** 2)), s=(height, width))
    reach_y, reach_x = int(height * MAX_SHIFT) + 1, int(width * MAX_SHIFT) + 1
    surface[reach_y:height - reach_y, :] = -1
    surface[:, reach_x:width - reach_x] = -1
    if surface.max() < 8 * surface[surface > -1].std():
        return 0.0, 0.0           # nothing to hold on to: leave the frame where it is
    dy, dx = _peak(surface)
    return 2 * dy, 2 * dx


def shift_mosaic(mosaic, dy, dx, box=None):
    """The mosaic read at +dy, +dx cells (bilinear inside each colour plane).

    `box` (top, bottom, left, right), in cells, limits the work to that part.
    """
    height, width = mosaic.shape
    top, bottom, left, right = box or (0, height // 2, 0, width // 2)
    if abs(dy) < 0.05 and abs(dx) < 0.05:
        return mosaic[2 * top:2 * bottom, 2 * left:2 * right]
    result = np.empty((2 * (bottom - top), 2 * (right - left)), dtype=mosaic.dtype)
    y0, x0 = int(np.floor(dy)), int(np.floor(dx))
    fy, fx = np.float32(dy - y0), np.float32(dx - x0)
    rows = np.arange(top, bottom)
    columns = np.arange(left, right)
    ya, yb = (np.clip(rows + y0 + k, 0, height // 2 - 1) for k in (0, 1))
    xa, xb = (np.clip(columns + x0 + k, 0, width // 2 - 1) for k in (0, 1))
    for oy in (0, 1):
        for ox in (0, 1):
            plane = mosaic[oy::2, ox::2]
            line = plane[ya] * (1 - fy)
            line += plane[yb] * fy
            part = np.take(line, xa, axis=1)
            part *= 1 - fx
            other = np.take(line, xb, axis=1)
            other *= fx
            part += other
            result[oy::2, ox::2] = part
    return result


def gain_change(first, second, black, white):
    """Uniform sensitivity change (EV) between two frames, or None if they just differ."""
    span = float(white - black)
    a, b = (np.asarray(x, dtype=np.float32) - np.float32(black) for x in (first, second))
    b = shift_mosaic(b, *find_shift(a, b, span))
    height, width = a.shape[0] & ~7, a.shape[1] & ~7
    a, b = (x[:height, :width].reshape(height // 8, 8, width // 8, 8).mean((1, 3)) for x in (a, b))
    usable = (np.minimum(a, b) > 0.004 * span) & (np.maximum(a, b) < 0.45 * span)
    if usable.sum() < 100:
        return None
    low, middle, high = np.percentile(np.log2(b[usable] / a[usable]), (25, 50, 75))
    return float(middle) if high - low < 0.35 else None


def find_gain_steps(reader, normals):
    """[(k, EV)]: sensitivity steps between normal frames k and k + 1.

    Canon's automatic exposure changes the sensor gain by whole stops and hides the step
    with a digital gain that is not in the RAW. A step shows in the size of the compressed
    frame (the noise doubles), so only the frames around a size step are decoded.
    """
    if len(normals) < 2:
        return []
    sizes = np.array([reader.frames[index].length for index in normals], dtype=np.float64)
    bits = np.diff(sizes) * 8 / (reader.width * reader.height)

    def measure(k):
        try:
            change = gain_change(
                reader._decode_raw(normals[k])[0], reader._decode_raw(normals[k + 1])[0],
                true_black(reader), reader.white,
            )
        except (OSError, ValueError, RuntimeError):
            return None
        if change is None or not 0.8 < abs(change) < 1.25:
            return None
        return int(k), change

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [step for step in pool.map(measure, np.nonzero(np.abs(bits) > 0.25)[0]) if step]


def smooth_steps(count, steps):
    """(state, wanted) per frame, in EV: the sensor gain as recorded, and without steps.

    `wanted` crosses each step half-way and runs straight between them, which is what
    Canon's digital gain does: the exposure still follows the scene, but gradually.
    """
    state = np.zeros(count)
    if not steps:
        return state, state
    for k, change in steps:
        state[k + 1:] += change
    at = [k + 0.5 for k, _ in steps]
    middle = [(state[k] + state[k + 1]) / 2 for k, _ in steps]
    return state, np.interp(np.arange(count), at, middle)


def _cells_max(mosaic):
    return np.maximum(
        np.maximum(mosaic[0::2, 0::2], mosaic[0::2, 1::2]),
        np.maximum(mosaic[1::2, 0::2], mosaic[1::2, 1::2]),
    )


def _filter3(image, combine):
    padded = np.pad(image, 1, mode="edge")
    line = combine(combine(padded[:-2], padded[1:-1]), padded[2:])
    return combine(combine(line[:, :-2], line[:, 1:-1]), line[:, 2:])


def _halve(image):
    height, width = image.shape[:2]
    image = np.pad(image, ((0, height & 1), (0, width & 1)) + ((0, 0),) * (image.ndim - 2), mode="edge")
    return (image[0::2, 0::2] + image[1::2, 0::2] + image[0::2, 1::2] + image[1::2, 1::2]) * np.float32(0.25)


def _double(image, shape):
    """Twice the size, linearly interpolated, cut to shape."""
    for axis in (0, 1):
        size = shape[axis]
        at = (np.arange(size, dtype=np.float32) - 0.5) / 2
        low = np.floor(at).astype(int)
        part = (at - low).reshape((-1, 1, 1) if axis == 0 else (1, -1, 1)).astype(np.float32)
        last = image.shape[axis] - 1
        image = (np.take(image, np.clip(low, 0, last), axis) * (1 - part)
                 + np.take(image, np.clip(low + 1, 0, last), axis) * part)
    return image


def _double_at(image, rows, columns):
    """The values _double would give at these cells only."""
    def line(at, size):
        at = (at.astype(np.float32) - np.float32(0.5)) / 2
        low = np.floor(at).astype(int)
        part = (at - low).astype(np.float32)[:, None]
        return np.clip(low, 0, size - 1), np.clip(low + 1, 0, size - 1), part

    top, bottom, down = line(rows, image.shape[0])
    left, right, across = line(columns, image.shape[1])
    first = image[top, left] * (1 - down) + image[bottom, left] * down
    second = image[top, right] * (1 - down) + image[bottom, right] * down
    return first * (1 - across) + second * across


def spread_colour(light, known, fallback, rows, columns):
    """Colour (R, G, B, largest = 1) of the cells asked for, from the nearest known light.

    A saturated cell has lost its colour. Filling it with a fixed white leaves a violet or
    yellow rim once the white balance is applied, so it takes the hue of the light around
    it: known cells are averaged over larger and larger areas until the holes are filled.
    """
    brightest = np.maximum(np.maximum(light[..., 0], light[..., 1]), light[..., 2])
    weight = (known * brightest)[..., None]
    total = np.multiply(light, known[..., None], out=_buffer("total", light.shape))
    levels = [(total, weight)]
    while min(levels[-1][0].shape[:2]) > 2:
        levels.append(tuple(_halve(part) for part in levels[-1]))
    total, weight = levels.pop()
    small = np.float32(1e-3)
    colour = np.where(weight > small, total / np.maximum(weight, small), fallback)
    if not levels:
        colour = colour[rows, columns]
    # The finest level is worked out only where it is wanted: the holes are small.
    while levels:
        total, weight = levels.pop()
        if levels:
            colour = _double(colour, total.shape)
        else:
            colour = _double_at(colour, rows, columns)
            total, weight = total[rows, columns], weight[rows, columns]
        share = weight / (weight + np.float32(4.0))
        colour += share * (total / np.maximum(weight, small) - colour)
    return colour / np.maximum(colour.max(axis=-1, keepdims=True), small)


def merge(
    normal, under, black, white, ratio, gains, level_gain=1.0, headroom=None,
    scale=1, black_out=None,
):
    """Merged uint16 mosaic: linear, up to ratio times the sensor range.

    The normal frame is kept as is except near saturation, where the under-exposed frame
    (aligned, brightened) takes over. All four photosites of a cell share one weight, so
    no colour appears along the transition. `gains` are the fixed camera gains (R, G, B),
    the colour of white when the whole image is saturated. `level_gain` is
    applied to the result; what the under-exposed frame cannot hold either becomes white
    at `headroom` times the range (default: ratio). Written as light x scale + black_out.
    """
    height, width = normal.shape[0] & ~1, normal.shape[1] & ~1
    span = np.float32(white - black)
    low = _light(normal[:height, :width], black, "low")
    high = _light(under[:height, :width], black, "high")
    high *= np.float32(ratio)
    level = _cells_max(low)
    if level.max() > TRANSITION[0] * span:
        # Only the surroundings of the bright cells change: the rest is left out.
        bright = level > TRANSITION[0] * span
        lines, columns = np.flatnonzero(bright.any(axis=1)), np.flatnonzero(bright.any(axis=0))
        top, bottom = max(0, lines[0] - 4), min(level.shape[0], lines[-1] + 5)
        left, right = max(0, columns[0] - 4), min(level.shape[1], columns[-1] + 5)
        level = level[top:bottom, left:right]
        high = shift_mosaic(high, *find_shift(low, high, span), (top, bottom, left, right))
        zone = low[2 * top:2 * bottom, 2 * left:2 * right]
        near = _filter3(level, np.maximum) / span
        weight = _filter3(_smoothstep(*TRANSITION, near), np.add) / np.float32(9)
        # Something that moved between the two frames: the under-exposed frame is dark
        # where the normal one is saturated. Show plain white there, not a dark ghost.
        high_level = _cells_max(high)
        seen = _filter3(high_level, np.add) / np.float32(9)
        expected = _filter3(np.minimum(level, span), np.add) / np.float32(9)
        trust = _smoothstep(0.55, 0.85, seen / np.maximum(expected, 1))
        full = _filter3(high_level, np.maximum) / (span * np.float32(ratio))
        burnt = weight * _filter3(_smoothstep(0.80, 0.95, full), np.add) / np.float32(9)
        blend = weight * trust
        for oy in (0, 1):
            for ox in (0, 1):
                plane = zone[oy::2, ox::2]
                plane += blend * (high[oy::2, ox::2] - plane)
        # Cells without a colour of their own: saturated in both frames, or saturated in
        # the normal one where something moved.
        lost = np.maximum(burnt, weight * (1 - trust) * _smoothstep(0.80, 0.95, near))
        rows, columns = np.nonzero(lost > 0)
        if len(rows):
            light = _buffer("light", (height // 2, width // 2, 3))
            light[..., 0] = low[0::2, 0::2]
            light[..., 1] = (low[0::2, 1::2] + low[1::2, 0::2]) * np.float32(0.5)
            light[..., 2] = low[1::2, 1::2]
            np.maximum(light, 0, out=light)
            known = np.ones(light.shape[:2], dtype=np.float32)
            known[rows + top, columns + left] = 0
            colour = spread_colour(
                light, known, np.array([min(gains) / gain for gain in gains], dtype=np.float32),
                rows + top, columns + left,
            )
            limit = span * np.float32((headroom or ratio) / level_gain)
            lost, burnt = lost[rows, columns], burnt[rows, columns]
            bright = light[rows + top, columns + left].max(axis=-1)
            bright += burnt * (np.maximum(bright, limit) - bright)
            for oy, ox, channel in ((0, 0, 0), (0, 1, 1), (1, 0, 1), (1, 1, 2)):
                plane = zone[oy::2, ox::2]
                value = plane[rows, columns]
                plane[rows, columns] = value + lost * (bright * colour[:, channel] - value)
    low *= np.float32(level_gain)
    return _store(low, normal.shape, scale, black if black_out is None else black_out)


def _store(light, shape, scale, black_out):
    height, width = light.shape
    merged = np.full(shape, round(black_out), dtype=np.uint16)
    light = np.multiply(light, np.float32(scale), out=_buffer("store", light.shape))
    light += np.float32(black_out + 0.5)        # the conversion below cuts the decimals
    np.clip(light, 0, 65535, out=light)
    merged[:height, :width] = light
    return merged


class HdrMlv:
    """An alternating-exposure clip seen as merged frames (same interface as CrxMlv)."""

    def __init__(self, reader, ratio, parity, gains):
        self.source = reader
        self._gains = gains
        position = {frame.number: index for index, frame in enumerate(reader.frames)}
        normals = [i for i, frame in enumerate(reader.frames) if frame.number & 1 == parity]
        self.frames = [reader.frames[i] for i in normals]
        self.gain_steps = find_gain_steps(reader, normals)
        state, wanted = smooth_steps(len(normals), self.gain_steps)
        self._pairs = []
        self._levels = []           # (exposure ratio of the pair, gain of the result)
        for k, index in enumerate(normals):
            number = reader.frames[index].number
            partner, under_state = position.get(number + 1), state[min(k + 1, len(state) - 1)]
            if partner is None:     # the new gain starts with the under-exposed frame
                partner, under_state = position.get(number - 1), state[k]
            self._pairs.append((index, partner))
            self._levels.append((
                float(ratio) * 2.0 ** (state[k] - under_state),
                2.0 ** (wanted[k] - state[k]),
            ))
        largest = max((gain for _, gain in self._levels), default=1.0)
        self.headroom = float(ratio) * largest
        self.fps = reader.fps / 2
        self.black = reader.black * MERGE_SCALE
        self.white = reader.white * MERGE_SCALE
        reader.defect_frames = normals

    def __getattr__(self, name):
        if name == "source" or name.startswith("__"):     # not set yet, or pickling
            raise AttributeError(name)
        return getattr(self.source, name)

    @property
    def repair_defects(self):
        return self.source.repair_defects

    @repair_defects.setter
    def repair_defects(self, enabled):
        self.source.repair_defects = enabled

    @property
    def clip_white(self):
        return self.black + self.headroom * (self.white - self.black)

    def decode(self, index, cancel_event=None):
        normal_index, under_index = self._pairs[index]
        normal, bits, encode_us = self.source.decode(normal_index, cancel_event)
        ratio, gain = self._levels[index]
        if under_index is None:   # its partner was dropped while recording
            light = (normal.astype(np.float32) - np.float32(true_black(self.source)))
            light *= np.float32(gain)
            return _store(light, normal.shape, MERGE_SCALE, self.black), bits, encode_us
        under = self.source.decode(under_index, cancel_event)[0]
        merged = merge(normal, under, true_black(self.source), self.source.white,
                       ratio, self._gains, gain, self.headroom, MERGE_SCALE, self.black)
        return merged, bits, encode_us
