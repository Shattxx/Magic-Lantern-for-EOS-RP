"""Preview of the CRX viewer on the graphics card, with plain OpenGL 3.3.

Nothing here depends on a brand of card: only core OpenGL 3.3 is used, through Qt's own
context, on whichever card Windows gives to the program. The card keeps the decoded RAW
mosaics in its memory and does the rest for each display: demosaicing, lens correction,
grading, tone table and LUT, in the same order and with the same tables as the export
(develop_raw), so changing a setting only draws the frame again.

A card too slow for the clip plays it at half resolution, and shows full resolution as soon
as playback stops. When a context cannot be made, probe() returns None and the viewer keeps its own rendering.
"""

import ctypes
import time
from dataclasses import dataclass

import numpy as np
from PySide6.QtCore import Signal
from PySide6.QtGui import QImage, QOffscreenSurface, QOpenGLContext, QSurfaceFormat
from PySide6.QtOpenGLWidgets import QOpenGLWidget

VRAM_CACHE_BYTES = 1024 ** 3        # RAW frames kept on the card, at most
FULL_FLOAT_PIXELS = 9_000_000       # larger photos are worked on in half precision
BACKGROUND = (13 / 255, 14 / 255, 16 / 255)

_TEXTURE_2D, _TEXTURE_3D, _FRAMEBUFFER = 0x0DE1, 0x806F, 0x8D40
_FLOAT, _USHORT, _UBYTE = 0x1406, 0x1403, 0x1401
_RED, _RED_INTEGER, _RGB, _RGBA = 0x1903, 0x8D94, 0x1907, 0x1908
_R16UI, _R32F, _RGB32F, _RGBA32F, _RGBA16F, _RGBA8 = 0x8234, 0x822E, 0x8815, 0x8814, 0x881A, 0x8058
_NEAREST, _LINEAR, _LINEAR_MIPMAP = 0x2600, 0x2601, 0x2703


class GpuError(RuntimeError):
    pass


_i, _u, _f, _p, _s = ctypes.c_int, ctypes.c_uint, ctypes.c_float, ctypes.c_void_p, ctypes.c_char_p
_FUNCTIONS = {
    "ActiveTexture": (None, _u), "AttachShader": (None, _u, _u),
    "BindFramebuffer": (None, _u, _u), "BindTexture": (None, _u, _u),
    "BindVertexArray": (None, _u), "CheckFramebufferStatus": (_u, _u),
    "Clear": (None, _u), "ClearColor": (None, _f, _f, _f, _f),
    "CompileShader": (None, _u), "CreateProgram": (_u,), "CreateShader": (_u, _u),
    "DeleteFramebuffers": (None, _i, _p), "DeleteProgram": (None, _u),
    "DeleteTextures": (None, _i, _p), "DeleteVertexArrays": (None, _i, _p),
    "Disable": (None, _u), "DrawArrays": (None, _u, _i, _i), "Finish": (None,),
    "FramebufferTexture2D": (None, _u, _u, _u, _u, _i),
    "GenFramebuffers": (None, _i, _p), "GenTextures": (None, _i, _p),
    "GenVertexArrays": (None, _i, _p), "GenerateMipmap": (None, _u), "GetError": (_u,),
    "GetIntegerv": (None, _u, _p),
    "GetProgramInfoLog": (None, _u, _i, _p, _p), "GetProgramiv": (None, _u, _u, _p),
    "GetShaderInfoLog": (None, _u, _i, _p, _p), "GetShaderiv": (None, _u, _u, _p),
    "GetString": (_s, _u), "GetTexImage": (None, _u, _i, _u, _u, _p),
    "GetUniformLocation": (_i, _u, _s), "LinkProgram": (None, _u),
    "PixelStorei": (None, _u, _i), "ColorMask": (None, *(ctypes.c_ubyte,) * 4),
    "ShaderSource": (None, _u, _i, _p, _p),
    "TexImage2D": (None, _u, _i, _i, _i, _i, _i, _u, _u, _p),
    "TexImage3D": (None, _u, _i, _i, _i, _i, _i, _i, _u, _u, _p),
    "TexParameteri": (None, _u, _u, _i),
    "TexSubImage2D": (None, _u, _i, _i, _i, _i, _i, _u, _u, _p),
    "Uniform1f": (None, _i, _f), "Uniform1i": (None, _i, _i),
    "Uniform2f": (None, _i, _f, _f), "Uniform2i": (None, _i, _i, _i),
    "Uniform3f": (None, _i, _f, _f, _f), "Uniform3fv": (None, _i, _i, _p),
    "UniformMatrix3fv": (None, _i, _i, ctypes.c_ubyte, _p),
    "UseProgram": (None, _u), "Viewport": (None, _i, _i, _i, _i),
}


class _Functions:
    """OpenGL functions of the current context (called without holding Python's lock)."""

    def __init__(self, context):
        prototype = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
        for name, (result, *arguments) in _FUNCTIONS.items():
            address = context.getProcAddress(b"gl" + name.encode())
            if not address:
                raise GpuError(f"gl{name}")
            setattr(self, name, prototype(result, *arguments)(int(address)))


_VERTEX = """#version 330 core
void main() {
    vec2 corner = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
    gl_Position = vec4(corner * 2.0 - 1.0, 0.0, 1.0);
}"""

_COMMON = """#version 330 core
precision highp float;
precision highp sampler2D;
precision highp usampler2D;
precision highp sampler3D;
uniform ivec2 size;
const vec3 LUMA = vec3(0.2126, 0.7152, 0.0722);
float max3(vec3 v) { return max(v.r, max(v.g, v.b)); }
float min3(vec3 v) { return min(v.r, min(v.g, v.b)); }
float ramp(float a, float b, float v) {
    float t = clamp((v - a) / (b - a), 0.0, 1.0);
    return t * t * (3.0 - 2.0 * t);
}
"""

# Bilinear demosaicing of the RGGB mosaic; the edge is mirrored, which keeps the colour order.
_DEMOSAIC = """
uniform RAW raw;
uniform float black;
uniform vec3 scale;
out vec4 result;
float at(ivec2 q) {
    q = abs(q);
    q = min(q, 2 * (size - 1) - q);
    return float(texelFetch(raw, q, 0).r);
}
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    float here = at(p);
    float sides = at(p + ivec2(-1, 0)) + at(p + ivec2(1, 0));
    float stack = at(p + ivec2(0, -1)) + at(p + ivec2(0, 1));
    float corners = at(p + ivec2(-1, -1)) + at(p + ivec2(1, -1))
                  + at(p + ivec2(-1, 1)) + at(p + ivec2(1, 1));
    vec3 rgb;
    if ((p.y & 1) == 0) {
        rgb = (p.x & 1) == 0 ? vec3(here, (sides + stack) * 0.25, corners * 0.25)
                             : vec3(sides * 0.5, here, stack * 0.5);
    } else {
        rgb = (p.x & 1) == 0 ? vec3(stack * 0.5, here, sides * 0.5)
                             : vec3(corners * 0.25, (sides + stack) * 0.25, here);
    }
    result = vec4((rgb - black) * scale, 1.0);
}"""

# Half resolution, one pixel per RGGB cell: four times less work for a slow card.
_CELLS = """
uniform RAW raw;
uniform float black;
uniform vec3 scale;
out vec4 result;
void main() {
    ivec2 p = 2 * ivec2(gl_FragCoord.xy);
    float green = float(texelFetch(raw, p + ivec2(1, 0), 0).r)
                + float(texelFetch(raw, p + ivec2(0, 1), 0).r);
    vec3 rgb = vec3(float(texelFetch(raw, p, 0).r), green * 0.5,
                    float(texelFetch(raw, p + ivec2(1, 1), 0).r));
    result = vec4((rgb - black) * scale, 1.0);
}"""

# Lens correction: the radial table gives, from the centre outwards, where each channel is
# read (r, g, b) and the vignetting gain (a).
_LENS = """
uniform sampler2D image;
uniform sampler2D radial;
uniform int radialSize;
out vec4 result;
float sampleAt(vec2 at, int channel) {
    at = clamp(at, vec2(0.0), vec2(size - 1));
    ivec2 low = min(ivec2(at), max(size - 2, 0));
    vec2 part = at - vec2(low);
    ivec2 next = min(low + 1, size - 1);
    float a = texelFetch(image, low, 0)[channel];
    float b = texelFetch(image, ivec2(next.x, low.y), 0)[channel];
    float c = texelFetch(image, ivec2(low.x, next.y), 0)[channel];
    float d = texelFetch(image, next, 0)[channel];
    return mix(mix(a, b, part.x), mix(c, d, part.x), part.y);
}
void main() {
    vec2 centre = vec2(size - 1) * 0.5;
    vec2 away = floor(gl_FragCoord.xy) - centre;
    float at = length(away) / max(length(centre), 1.0) * float(radialSize - 1);
    int low = clamp(int(at), 0, radialSize - 2);
    vec4 radialValue = mix(texelFetch(radial, ivec2(low, 0), 0),
                           texelFetch(radial, ivec2(low + 1, 0), 0), at - float(low));
    vec3 rgb;
    for (int c = 0; c < 3; c++) rgb[c] = sampleAt(centre + away * radialValue[c], c);
    result = vec4(rgb * radialValue.a, 1.0);
}"""

_SOURCE = """
uniform sampler2D image;
uniform bool hdr;
vec3 source(ivec2 p) {
    vec3 rgb = texelFetch(image, clamp(p, ivec2(0), size - 1), 0).rgb;
    return hdr ? max(rgb, 0.0) : clamp(rgb, 0.0, 1.0);
}
"""

_DENOISE = _SOURCE + """
uniform float amount;
out vec4 result;
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    vec3 centre = source(p), total = centre;
    float sigma = 0.01 + amount * 0.12, weights = 1.0;
    for (int y = -1; y <= 1; y++) for (int x = -1; x <= 1; x++) {
        if (x == 0 && y == 0) continue;
        vec3 other = source(p + ivec2(x, y)), apart = other - centre;
        float weight = exp(-dot(apart, apart) / (2.0 * sigma * sigma))
                     * (x != 0 && y != 0 ? 0.707 : 1.0);
        total += other * weight;
        weights += weight;
    }
    result = vec4(clamp(centre + amount * (total / weights - centre), 0.0, 1.0), 1.0);
}"""

# Merged HDR clips: how close to a burnt area a pixel is (5x5 maximum, then 5x5 sum).
_RIM = _SOURCE + """
uniform sampler2D before;
uniform int step;
uniform vec3 cameraGains;
uniform float headroom;
out vec4 result;
float value(ivec2 p) {
    p = clamp(p, ivec2(0), size - 1);
    if (step > 0) return texelFetch(before, p, 0).r;
    return ramp(0.35, 0.65, max3(source(p) / cameraGains) / headroom);
}
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    ivec2 way = (step & 1) == 0 ? ivec2(0, 1) : ivec2(1, 0);
    float total = value(p - 2 * way);
    for (int k = -1; k <= 2; k++) {
        float other = value(p + k * way);
        total = step < 2 ? max(total, other) : total + other;
    }
    result = vec4(total, 0.0, 0.0, 1.0);
}"""

_GRADE = _SOURCE + """
uniform sampler2D rim;
uniform bool logOutput, useMatrix, tones, colour;
uniform mat3 matrix;
uniform vec3 gains;
uniform float peak, knee, contrast, saturation, vibrance;
uniform float shadows, highlights, blacks, whites;
out vec4 result;
float curve(float v) {
    float room = 1.0 - knee, top = (peak - knee) / room, over = max(v - knee, 0.0) / room;
    return v > knee ? knee + room * over * (1.0 + over / (top * top)) / (1.0 + over) : v;
}
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    vec3 rgb = source(p) * gains;
    if (hdr) {
        float white = min(texelFetch(rim, p, 0).r * (1.5 / 25.0), 1.0);
        rgb += white * (dot(rgb, LUMA) - rgb);
    }
    if (logOutput) { result = vec4(rgb, 1.0); return; }
    if (useMatrix) rgb = max(matrix * rgb, 0.0);
    if (hdr && peak > 1.0) {
        float level = max3(rgb);
        vec3 softened = vec3(curve(rgb.r), curve(rgb.g), curve(rgb.b));
        rgb *= curve(level) / max(level, 1e-6);
        rgb += 0.4 * (softened - rgb);
    }
    rgb = clamp((rgb - 0.18) * contrast + 0.18, 0.0, 1.0);
    if (tones) {
        float light = dot(rgb, LUMA);
        float low = 1.0 - ramp(0.05, 0.7, light), high = ramp(0.3, 0.95, light);
        rgb = clamp(rgb + shadows * 0.0025 * low + highlights * 0.0025 * high
                    + blacks * 0.0015 * low * low + whites * 0.0015 * high * high, 0.0, 1.0);
    }
    if (colour) {
        float light = dot(rgb, LUMA);
        float factor = saturation * (1.0 + vibrance * (1.0 - (max3(rgb) - min3(rgb))));
        rgb = (rgb - light) * factor + light;
    }
    result = vec4(rgb, 1.0);
}"""

_FINISH = """
uniform sampler2D image;
uniform sampler2D table;
uniform sampler3D lut;
uniform bool logOutput, detail, hsl, toning, useLut;
uniform mat3 matrix;
uniform float detailAmount, logHeadroom;
uniform vec3 hslShift[6];
uniform vec3 shadowTint, highlightTint;
uniform int lutSize;
uniform vec3 lutLow, lutSpan;
out vec4 result;
float light(ivec2 p) {
    return dot(texelFetch(image, clamp(p, ivec2(0), size - 1), 0).rgb, LUMA);
}
vec3 shiftHsl(vec3 rgb) {
    float top = max3(rgb), delta = top - min3(rgb), hue = 0.0;
    if (delta > 1e-8) {
        if (top == rgb.b) hue = (rgb.r - rgb.g) / delta + 4.0;
        else if (top == rgb.g) hue = (rgb.b - rgb.r) / delta + 2.0;
        else hue = mod((rgb.g - rgb.b) / delta, 6.0);
    }
    hue *= 60.0;
    float saturation = top > 1e-8 ? delta / top : 0.0;
    vec3 shift = vec3(0.0);
    if (saturation > 0.015) for (int k = 0; k < 6; k++) {
        float apart = mod(hue - float(k) * 60.0 + 180.0, 360.0) - 180.0;
        shift += exp(-0.5 * (apart / 30.0) * (apart / 30.0)) * hslShift[k];
    }
    hue = mod(hue + shift.x, 360.0) / 60.0;
    saturation = clamp(saturation * (1.0 + shift.y / 100.0), 0.0, 1.0);
    float value = clamp(top * (1.0 + shift.z / 100.0 * 0.5), 0.0, 1.0);
    float chroma = value * saturation, x = chroma * (1.0 - abs(mod(hue, 2.0) - 1.0));
    int sector = int(floor(hue)) % 6;
    vec3 pure = sector == 0 ? vec3(chroma, x, 0.0) : sector == 1 ? vec3(x, chroma, 0.0)
              : sector == 2 ? vec3(0.0, chroma, x) : sector == 3 ? vec3(0.0, x, chroma)
              : sector == 4 ? vec3(x, 0.0, chroma) : vec3(chroma, 0.0, x);
    return pure + value - chroma;
}
vec3 throughTable(vec3 rgb) {
    ivec3 index = ivec3(rgb * 65535.0 + 0.5);
    return vec3(texelFetch(table, ivec2(index.r & 255, index.r >> 8), 0).r,
                texelFetch(table, ivec2(index.g & 255, index.g >> 8), 0).g,
                texelFetch(table, ivec2(index.b & 255, index.b >> 8), 0).b);
}
vec3 throughLut(vec3 rgb) {
    vec3 at = clamp((rgb - lutLow) / lutSpan, 0.0, 1.0) * float(lutSize - 1);
    ivec3 low = min(ivec3(at), lutSize - 2);
    vec3 part = at - vec3(low), total = vec3(0.0);
    for (int k = 0; k < 8; k++) {
        ivec3 corner = ivec3(k & 1, (k >> 1) & 1, k >> 2);
        vec3 weight = mix(1.0 - part, part, vec3(corner));
        total += texelFetch(lut, low + corner, 0).rgb * weight.x * weight.y * weight.z;
    }
    return total;
}
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    vec3 rgb = texelFetch(image, p, 0).rgb;
    if (detail) {
        float here = light(p);
        float around = light(p + ivec2(0, -1)) + light(p + ivec2(0, 1))
                     + light(p + ivec2(-1, 0)) + light(p + ivec2(1, 0));
        rgb += (here - (here * 4.0 + around) / 8.0) * detailAmount;
    }
    if (logOutput) {
        rgb = clamp(matrix * rgb, 0.0, logHeadroom) / logHeadroom;
    } else {
        if (hsl) rgb = shiftHsl(clamp(rgb, 0.0, 1.0));
        if (toning) {
            float level = dot(rgb, LUMA);
            rgb += (1.0 - ramp(0.1, 0.7, level)) * shadowTint
                 + ramp(0.3, 0.9, level) * highlightTint;
        }
        rgb = clamp(rgb, 0.0, 1.0);
    }
    rgb = throughTable(rgb);
    if (useLut) rgb = floor(clamp(throughLut(rgb), 0.0, 1.0) * 255.0 + 0.5) / 255.0;
    result = vec4(rgb, 1.0);
}"""

# Reduced on screen: 16 readings spread over the area each screen pixel covers.
_SHOW = """
uniform sampler2D image;
uniform vec2 corner, extent;
uniform float level;
out vec4 result;
void main() {
    vec2 pixel = 1.0 / extent;
    vec2 at = (gl_FragCoord.xy - corner) * pixel;
    at.y = 1.0 - at.y;
    vec3 total = vec3(0.0);
    for (int y = 0; y < 4; y++) for (int x = 0; x < 4; x++)
        total += textureLod(image, at + (vec2(x, y) - 1.5) * 0.25 * pixel, level).rgb;
    result = vec4(total / 16.0, 1.0);
}"""


@dataclass
class Look:
    """Everything the shaders need besides the mosaic."""
    plan: object                # _RenderPlan of the export, for 8 bits
    black: float
    white: float
    camera_gains: tuple
    log_matrix: object
    log_headroom: float
    knee: float
    radial: object = None       # lens table (n, 4), float32, or None


@dataclass
class _Texture:
    name: int
    width: int
    height: int
    kind: int
    bytes: int


class GpuRenderer:
    """Draws mosaics with an OpenGL context that the caller has made current."""

    def __init__(self, context):
        self.gl = gl = _Functions(context)
        if context.format().version() < (3, 3):
            raise GpuError("OpenGL 3.3")
        self.device = (gl.GetString(0x1F01) or b"?").decode("ascii", "replace")
        limit = _i()
        gl.GetIntegerv(0x0D33, ctypes.byref(limit))
        self.largest = limit.value
        self._programs, self._places = {}, {}
        for name, source in (
            ("demosaic_int", "#define RAW usampler2D\n" + _DEMOSAIC),
            ("demosaic_float", "#define RAW sampler2D\n" + _DEMOSAIC),
            ("cells_int", "#define RAW usampler2D\n" + _CELLS),
            ("cells_float", "#define RAW sampler2D\n" + _CELLS),
            ("lens", _LENS), ("denoise", _DENOISE), ("rim", _RIM), ("grade", _GRADE),
            ("finish", _FINISH), ("show", _SHOW),
        ):
            self._programs[name] = self._program(_COMMON + source)
        self._vertices = self._generate(gl.GenVertexArrays)
        self._target = self._generate(gl.GenFramebuffers)
        self._work = {}             # intermediate images, by role
        self._frames = {}           # frames kept on the card, by index
        self._spare = []            # their textures, once free
        self._loose = None          # the shown frame, when it is not one of those
        self._table = self._radial = self._lut = None
        self._look = None
        self._sent = {}
        self.output = None
        self.bytes = 0
        self._check()

    # Small helpers

    def _generate(self, function):
        name = _u()
        function(1, ctypes.byref(name))
        return name.value

    def _check(self):
        error = self.gl.GetError()
        if error:
            while self.gl.GetError():
                pass
            raise GpuError(f"OpenGL 0x{error:04X}")

    def _program(self, fragment):
        gl = self.gl
        program = gl.CreateProgram()
        for kind, source in ((0x8B31, _VERTEX), (0x8B30, fragment)):
            shader = gl.CreateShader(kind)
            text = ctypes.c_char_p(source.encode("ascii"))
            gl.ShaderSource(shader, 1, ctypes.byref(text), None)
            gl.CompileShader(shader)
            self._built(shader, gl.GetShaderiv, gl.GetShaderInfoLog, 0x8B81)
            gl.AttachShader(program, shader)
        gl.LinkProgram(program)
        self._built(program, gl.GetProgramiv, gl.GetProgramInfoLog, 0x8B82)
        return program

    @staticmethod
    def _built(name, query, log, status):
        done = _i()
        query(name, status, ctypes.byref(done))
        if not done.value:
            text = ctypes.create_string_buffer(4096)
            log(name, 4096, None, text)
            raise GpuError(text.value.decode("utf-8", "replace"))

    def _texture(self, target, internal, size, layout, kind, data=None, smooth=False):
        gl = self.gl
        name = self._generate(gl.GenTextures)
        gl.BindTexture(target, name)
        for parameter, value in (
            (0x2801, _LINEAR_MIPMAP if smooth else _NEAREST),
            (0x2800, _LINEAR if smooth else _NEAREST),
            (0x2802, 0x812F), (0x2803, 0x812F), (0x8072, 0x812F),
        ):
            if parameter != 0x8072 or target == _TEXTURE_3D:
                gl.TexParameteri(target, parameter, value)
        if not smooth:
            gl.TexParameteri(target, 0x813D, 0)
        pointer = data.ctypes.data if data is not None else None
        create = gl.TexImage3D if target == _TEXTURE_3D else gl.TexImage2D
        create(target, 0, internal, *size, 0, layout, kind, pointer)
        try:
            self._check()
        except GpuError:
            self._delete(name)
            raise
        return name

    def _delete(self, name):
        if name:
            self.gl.DeleteTextures(1, ctypes.byref(_u(name)))

    def _draw(self, program, target, size, textures=(), **values):
        """Run a program over a whole image."""
        gl = self.gl
        gl.BindFramebuffer(_FRAMEBUFFER, self._target)
        gl.FramebufferTexture2D(_FRAMEBUFFER, 0x8CE0, _TEXTURE_2D, target, 0)
        if gl.CheckFramebufferStatus(_FRAMEBUFFER) != 0x8CD5:
            raise GpuError("framebuffer")
        gl.Viewport(0, 0, *size)
        self._run(program, textures, size=size, **values)

    def _run(self, program, textures, **values):
        gl = self.gl
        for capability in (0x0BE2, 0x0B71, 0x0C11, 0x0B90, 0x0B44, 0x8DB9):
            gl.Disable(capability)      # blending, depth, scissor, stencil, culling, sRGB
        gl.ColorMask(1, 1, 1, 1)
        number = self._programs[program]
        gl.UseProgram(number)
        for unit, (name, target, texture) in enumerate(textures):
            gl.ActiveTexture(0x84C0 + unit)
            gl.BindTexture(target, texture)
            values[name] = unit
        for name, value in values.items():
            key = (program, name)
            if key not in self._places:
                self._places[key] = gl.GetUniformLocation(number, name.encode("ascii"))
            place = self._places[key]
            if place < 0:
                continue
            if isinstance(value, np.ndarray):
                value = np.ascontiguousarray(value, dtype=np.float32)
                if value.shape == (3, 3):
                    gl.UniformMatrix3fv(place, 1, 1, value.ctypes.data)
                else:
                    gl.Uniform3fv(place, len(value), value.ctypes.data)
            elif isinstance(value, tuple):
                kind = "f" if any(isinstance(v, float) for v in value) else "i"
                getattr(gl, f"Uniform{len(value)}{kind}")(place, *value)
            elif isinstance(value, (bool, int, np.bool_)):
                gl.Uniform1i(place, int(value))
            else:
                gl.Uniform1f(place, float(value))
        gl.BindVertexArray(self._vertices)
        gl.DrawArrays(0x0004, 0, 3)
        gl.BindVertexArray(0)
        gl.UseProgram(0)
        gl.ActiveTexture(0x84C0)

    # Frames kept on the card

    def _mosaic(self, mosaic, spare=None):
        gl = self.gl
        whole = mosaic.dtype == np.uint16
        mosaic = np.ascontiguousarray(mosaic, dtype=np.uint16 if whole else np.float32)
        height, width = mosaic.shape
        kind = _USHORT if whole else _FLOAT
        if max(width, height) > self.largest:
            raise GpuError("size")
        gl.PixelStorei(0x0CF5, 1)
        if spare and (spare.width, spare.height, spare.kind) == (width, height, kind):
            gl.BindTexture(_TEXTURE_2D, spare.name)
            gl.TexSubImage2D(
                _TEXTURE_2D, 0, 0, 0, width, height,
                _RED_INTEGER if whole else _RED, kind, mosaic.ctypes.data,
            )
            self._check()
            return spare
        name = self._texture(
            _TEXTURE_2D, _R16UI if whole else _R32F, (width, height),
            _RED_INTEGER if whole else _RED, kind, mosaic,
        )
        if spare:
            self._delete(spare.name)
        return _Texture(name, width, height, kind, mosaic.nbytes)

    def keep(self, index, mosaic):
        """Keep a frame on the card; False when there is no room left for it."""
        self.drop(index)
        if self.bytes + mosaic.nbytes > VRAM_CACHE_BYTES:
            return False
        try:
            texture = self._mosaic(mosaic, self._spare.pop() if self._spare else None)
        except GpuError:
            return False
        self._frames[index] = texture
        self.bytes += texture.bytes
        return True

    def drop(self, index):
        texture = self._frames.pop(index, None)
        if texture:
            self.bytes -= texture.bytes
            self._spare.append(texture)

    def clear(self):
        for texture in (*self._frames.values(), *self._spare):
            self._delete(texture.name)
        self._frames.clear()
        self._spare.clear()
        self.bytes = 0

    def __contains__(self, index):
        return index in self._frames

    def read(self, index):
        """The mosaic of a kept frame, back from the card."""
        texture = self._frames[index]
        whole = texture.kind == _USHORT
        mosaic = np.empty((texture.height, texture.width), np.uint16 if whole else np.float32)
        self.gl.PixelStorei(0x0D05, 1)
        self.gl.BindTexture(_TEXTURE_2D, texture.name)
        self.gl.GetTexImage(
            _TEXTURE_2D, 0, _RED_INTEGER if whole else _RED, texture.kind, mosaic.ctypes.data
        )
        self._check()
        return mosaic

    # Rendering

    def set_look(self, look):
        self._look = look

    def _send_look(self):
        """Send the tables that changed since the last frame."""
        look, plan = self._look, self._look.plan
        self.gl.PixelStorei(0x0CF5, 1)
        if self._sent.get("table") is not plan.table:
            table = plan.table
            table = table.astype(np.float32) / (255 if table.dtype == np.uint8 else 1)
            self._delete(self._table)
            self._table = self._texture(
                _TEXTURE_2D, _RGB32F, (256, 256), _RGB, _FLOAT, np.ascontiguousarray(table)
            )
            self._sent["table"] = plan.table
        if plan.lut3d is not None and self._sent.get("lut") is not plan.lut3d:
            size = plan.lut3d.size_3d
            self._delete(self._lut)
            self._lut = self._texture(
                _TEXTURE_3D, _RGB32F, (size, size, size), _RGB, _FLOAT,
                np.ascontiguousarray(plan.lut3d.table, dtype=np.float32),
            )
            self._sent["lut"] = plan.lut3d
        if look.radial is not None and self._sent.get("radial") is not look.radial:
            self._delete(self._radial)
            self._radial = self._texture(
                _TEXTURE_2D, _RGBA32F, (len(look.radial), 1), _RGBA, _FLOAT,
                np.ascontiguousarray(look.radial, dtype=np.float32),
            )
            self._sent["radial"] = look.radial

    def _image(self, role, size, internal, smooth=False):
        """Intermediate image kept from one frame to the next."""
        held = self._work.get(role)
        if held and held[1:] == (size, internal):
            return held[0]
        if held:
            self._delete(held[0])
            del self._work[role]
        layout, kind = {
            _RGBA8: (_RGBA, _UBYTE), _R32F: (_RED, _FLOAT),
        }.get(internal, (_RGBA, _FLOAT))
        name = self._texture(_TEXTURE_2D, internal, size, layout, kind, smooth=smooth)
        self._work[role] = (name, size, internal)
        return name

    def render(self, frame, draft=False):
        """Develop a kept frame (its index) or a mosaic into the output image."""
        if isinstance(frame, np.ndarray):
            self._loose = self._mosaic(frame, self._loose)
            texture = self._loose
        else:
            texture = self._frames[frame]
        look, plan, gl = self._look, self._look.plan, self.gl
        grade = plan.grade
        self._send_look()
        size = (texture.width & ~1, texture.height & ~1)
        wide = _RGBA32F if size[0] * size[1] <= FULL_FLOAT_PIXELS else _RGBA16F
        if draft:
            size, wide = (size[0] // 2, size[1] // 2), _RGBA16F
        first, second = self._image("a", size, wide), self._image("b", size, wide)
        hdr = plan.headroom > 1.0
        gains = np.asarray(look.camera_gains, dtype=np.float32)
        span = max(1.0, float(look.white - look.black))
        self._draw(
            ("cells" if draft else "demosaic")
            + ("_int" if texture.kind == _USHORT else "_float"), first, size,
            [("raw", _TEXTURE_2D, texture.name)], black=float(look.black),
            scale=tuple(float(g) for g in gains / np.float32(span)),
        )
        if look.radial is not None:
            self._draw(
                "lens", second, size,
                [("image", _TEXTURE_2D, first), ("radial", _TEXTURE_2D, self._radial)],
                radialSize=len(look.radial),
            )
            first, second = second, first
        if grade.noise_reduction > 0 and plan.oidn_quality is None:
            self._draw(
                "denoise", second, size, [("image", _TEXTURE_2D, first)], hdr=hdr,
                amount=float(min(max(grade.noise_reduction / 100.0, 0.0), 1.0)),
            )
            first, second = second, first
        rim = 0
        if hdr:
            masks = [self._image(role, size, _R32F) for role in ("rim_a", "rim_b")]
            for step in range(4):
                self._draw(
                    "rim", masks[step & 1], size,
                    [("image", _TEXTURE_2D, first), ("before", _TEXTURE_2D, masks[~step & 1])],
                    step=step, hdr=True, headroom=plan.headroom,
                    cameraGains=tuple(float(g) for g in gains),
                )
            rim = masks[1]
        matrix = plan.matrix if plan.matrix is not None else np.eye(3, dtype=np.float32)
        self._draw(
            "grade", second, size, [("image", _TEXTURE_2D, first), ("rim", _TEXTURE_2D, rim)],
            hdr=hdr, logOutput=plan.log, useMatrix=plan.matrix is not None, matrix=matrix,
            gains=tuple(float(g) for g in plan.gains), knee=look.knee,
            peak=float(plan.headroom * float((gains * plan.gains).min())),
            contrast=float(grade.contrast), tones=plan.tones, colour=plan.colour,
            saturation=float(grade.saturation), vibrance=float(grade.vibrance),
            shadows=float(grade.shadows), highlights=float(grade.highlights),
            blacks=float(grade.blacks), whites=float(grade.whites),
        )
        first = second
        output = self._image("output", size, _RGBA8, smooth=True)
        tint = lambda colour, strength: tuple(
            float((value - 0.5) * strength * 0.01) for value in colour)
        textures = [("image", _TEXTURE_2D, first), ("table", _TEXTURE_2D, self._table)]
        lut = {"useLut": False}
        # A sampler of another kind may not share a unit: the LUT always has its own.
        textures.append(("lut", _TEXTURE_3D, self._lut or 0))
        if plan.lut3d is not None:
            low = np.broadcast_to(np.asarray(plan.lut3d.domain_min, dtype=np.float64), (3,))
            high = np.broadcast_to(np.asarray(plan.lut3d.domain_max, dtype=np.float64), (3,))
            lut = {
                "useLut": True, "lutSize": int(plan.lut3d.size_3d),
                "lutLow": tuple(float(v) for v in low),
                "lutSpan": tuple(float(v) for v in high - low),
            }
        self._draw(
            "finish", output, size, textures,
            logOutput=plan.log, matrix=look.log_matrix, logHeadroom=look.log_headroom,
            detail=plan.detail,
            detailAmount=float(grade.clarity * 0.04 + grade.sharpening * 0.025),
            hsl=plan.hsl, hslShift=np.asarray(grade.hsl, dtype=np.float32), toning=plan.toning,
            shadowTint=tint(grade.shadow_color, grade.shadow_toning),
            highlightTint=tint(grade.highlight_color, grade.highlight_toning), **lut,
        )
        gl.BindTexture(_TEXTURE_2D, output)
        gl.GenerateMipmap(_TEXTURE_2D)
        self._check()
        self.output = (output, size)

    def pixels(self):
        """The developed frame, full size: uint8 (height, width, 3)."""
        output, (width, height) = self.output
        image = np.empty((height, width, 3), dtype=np.uint8)
        self.gl.PixelStorei(0x0D05, 1)
        self.gl.BindTexture(_TEXTURE_2D, output)
        self.gl.GetTexImage(_TEXTURE_2D, 0, _RGB, _UBYTE, image.ctypes.data)
        self._check()
        return image

    def show(self, framebuffer, width, height, rectangle):
        """Draw the developed frame in a rectangle (x, y from the top, width, height)."""
        gl = self.gl
        gl.BindFramebuffer(_FRAMEBUFFER, framebuffer)
        gl.Viewport(0, 0, width, height)
        gl.Disable(0x0C11)
        gl.ClearColor(*BACKGROUND, 1.0)
        gl.Clear(0x4000)
        if not self.output or not rectangle:
            return
        output, (image_width, _) = self.output
        x, y, w, h = rectangle
        gl.Viewport(x, height - y - h, w, h)
        reduction = image_width / max(1, w)
        self._run(
            "show", [("image", _TEXTURE_2D, output)], corner=(float(x), float(height - y - h)),
            extent=(float(w), float(h)), level=max(0.0, float(np.log2(reduction)) - 2.0),
        )
        self._check()

    def close(self):
        self.clear()
        names = [held[0] for held in self._work.values()]
        names += [self._table, self._radial, self._lut, self._loose and self._loose.name]
        for name in names:
            self._delete(name)
        self._work.clear()
        self._table = self._radial = self._lut = self._loose = self.output = None
        self._sent.clear()
        for program in self._programs.values():
            self.gl.DeleteProgram(program)
        self._programs.clear()
        self.gl.DeleteFramebuffers(1, ctypes.byref(_u(self._target)))
        self.gl.DeleteVertexArrays(1, ctypes.byref(_u(self._vertices)))


def surface_format():
    wanted = QSurfaceFormat()
    wanted.setVersion(3, 3)
    wanted.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    # Playback has its own clock, and Windows already shows whole images: waiting for the
    # screen as well would hold the window up at each redraw.
    wanted.setSwapInterval(0)
    return wanted


class HiddenRenderer:
    """A renderer without a window, to try the card out and for the tests."""

    def __init__(self):
        self.context = QOpenGLContext()
        self.context.setFormat(surface_format())
        self.surface = QOffscreenSurface()
        self.surface.setFormat(self.context.format())
        self.surface.create()
        if not self.context.create() or not self.context.makeCurrent(self.surface):
            raise GpuError("OpenGL")
        self.renderer = GpuRenderer(self.context)

    def close(self):
        self.context.makeCurrent(self.surface)
        self.renderer.close()
        self.context.doneCurrent()
        self.surface.destroy()


def probe():
    """Name of the card when it can do the preview, else None."""
    try:
        hidden = HiddenRenderer()
        device = hidden.renderer.device
        hidden.close()
    except (GpuError, RuntimeError, OSError, ValueError):
        return None
    return device


class GpuView(QOpenGLWidget):
    """The monitor of the viewer, drawn by the card."""

    ready = Signal()
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFormat(surface_format())
        self.renderer = None
        self._shown = None          # index of a kept frame, or a mosaic
        self._size = None           # of the shown frame
        self._stale = False
        self._interval = 0.0        # seconds between two frames while playing, else 0
        self._late = 0              # playback frames in a row that took too long
        self.draft = False          # half resolution until playback stops

    def initializeGL(self):
        try:
            self.renderer = GpuRenderer(self.context())
        except GpuError as error:
            self._fail(error)
            return
        self.context().aboutToBeDestroyed.connect(self.release)
        self.ready.emit()

    def _fail(self, error):
        self.renderer = None
        self.failed.emit(str(error))

    def release(self):
        if self.renderer:
            self.makeCurrent()
            self.renderer.close()
            self.renderer = None
            self.doneCurrent()

    def set_look(self, look):
        if self.renderer:
            self.renderer.set_look(look)
            self._stale = True
            self.update()

    def keep(self, index, mosaic):
        if not self.renderer:
            return False
        self.makeCurrent()
        kept = self.renderer.keep(index, mosaic)
        self.doneCurrent()
        return kept

    def drop(self, index):
        if self.renderer:
            self.renderer.drop(index)

    def clear(self):
        if self.renderer:
            self.makeCurrent()
            self.renderer.clear()
            self.doneCurrent()
        self._shown = None          # the picture stays until the next one

    def set_playing(self, interval):
        """Seconds between two frames, or 0 when playback stops."""
        self._interval, self._late = interval, 0
        if self.draft:
            self.draft = False
            self._stale = True
            self.update()

    def show_frame(self, frame, width, height):
        self._shown, self._size, self._stale = frame, (width & ~1, height & ~1), True
        self.update()

    def read(self, index):
        self.makeCurrent()
        try:
            return self.renderer.read(index)
        finally:
            self.doneCurrent()

    def _render(self):
        if self._stale and self._shown is not None and self.renderer._look:
            if isinstance(self._shown, np.ndarray) or self._shown in self.renderer:
                started = time.perf_counter()
                self.renderer.render(self._shown, self.draft)
                if self._interval and not self.draft:
                    # The card must leave time for decoding and for the rest of the screen.
                    self.renderer.gl.Finish()
                    slow = time.perf_counter() - started > 0.4 * self._interval
                    self._late = self._late + 1 if slow else 0
                    self.draft = self._late >= 3
        self._stale = False

    def image(self):
        """The shown frame, full size, as a QImage; None before the first one."""
        if not self.renderer:
            return None
        self.set_playing(0.0)
        self.makeCurrent()
        try:
            self._render()
            if not self.renderer.output:
                return None
            pixels = self.renderer.pixels()
        finally:
            self.doneCurrent()
        height, width = pixels.shape[:2]
        return QImage(
            pixels.data, width, height, width * 3, QImage.Format.Format_RGB888
        ).copy()

    def picture_rectangle(self, ratio=1.0):
        """Where the frame is drawn: x, y, width, height."""
        if not self._size:
            return None
        width, height = round(self.width() * ratio), round(self.height() * ratio)
        scale = min(width / self._size[0], height / self._size[1])
        w, h = max(1, round(self._size[0] * scale)), max(1, round(self._size[1] * scale))
        return (width - w) // 2, (height - h) // 2, w, h

    def paintGL(self):
        if not self.renderer:
            return
        ratio = self.devicePixelRatioF()
        try:
            self._render()
            self.renderer.show(
                self.defaultFramebufferObject(), round(self.width() * ratio),
                round(self.height() * ratio), self.picture_rectangle(ratio),
            )
        except GpuError as error:
            self._fail(error)
