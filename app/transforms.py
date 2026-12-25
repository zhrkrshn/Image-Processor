"""Image transformations.

A transformation is an ordered list of operations. `plan()` checks the list against the
source image's size without touching pixels, so bad requests are rejected before a job is
queued. `run()` applies the operations with Pillow (in the worker) and encodes the result.
"""

import io
import math
from dataclasses import dataclass
from typing import Annotated, Literal

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageSequence
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from app.imaging import SUPPORTED_FORMATS

MAX_SIDE = 16_384  # largest width or height an operation may produce
MAX_OPERATIONS = 20
DEFAULT_QUALITY = 90  # JPEG / lossy WebP when no compress operation is given
_RESAMPLE = Image.Resampling.LANCZOS


class TransformError(ValueError):
    """The operations can't be applied to this image. The message is safe to show users."""


def _color(value: str) -> str:
    try:
        ImageColor.getrgb(value)
    except ValueError:
        raise ValueError(f"Not a colour: {value!r}") from None
    return value


# --- Operation schemas ------------------------------------------------------


class _Op(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Resize(_Op):
    """Resize to a width and/or height. With only one, the aspect ratio is kept.

    With both, `fit` decides: `contain` fits inside the box keeping the aspect ratio,
    `cover` fills the box and crops the overflow from the centre, `fill` stretches.
    """

    op: Literal["resize"]
    width: int | None = Field(None, ge=1, le=MAX_SIDE)
    height: int | None = Field(None, ge=1, le=MAX_SIDE)
    fit: Literal["contain", "cover", "fill"] = "contain"

    @model_validator(mode="after")
    def _need_a_dimension(self) -> "Resize":
        if self.width is None and self.height is None:
            raise ValueError("Give width, height, or both")
        return self

    def target(self, w: int, h: int) -> tuple[int, int]:
        if self.width and self.height:
            if self.fit == "contain":
                scale = min(self.width / w, self.height / h)
                return max(1, round(w * scale)), max(1, round(h * scale))
            return self.width, self.height
        if self.width:
            return self.width, max(1, round(h * self.width / w))
        return max(1, round(w * self.height / h)), self.height


class Crop(_Op):
    """Keep the rectangle whose top-left corner is (x, y)."""

    op: Literal["crop"]
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(ge=1)
    height: int = Field(ge=1)


class Rotate(_Op):
    """Rotate clockwise by `degrees`. With `expand` (default) the canvas grows to fit."""

    op: Literal["rotate"]
    degrees: float = Field(ge=-360, le=360)
    expand: bool = True
    # Colour for the uncovered corners. Default: transparent if the output format
    # supports it, otherwise white.
    background: str | None = None

    @field_validator("background")
    @classmethod
    def _check_background(cls, v: str | None) -> str | None:
        return v if v is None else _color(v)


class Watermark(_Op):
    """Draw text over the image."""

    op: Literal["watermark"]
    text: str = Field(min_length=1, max_length=200)
    position: Literal["top-left", "top-right", "bottom-left", "bottom-right", "center"] = (
        "bottom-right"
    )
    opacity: float = Field(0.5, ge=0, le=1)
    color: str = "#ffffff"
    # Font size in pixels. Default: 5% of the image width (at least 12px).
    size: int | None = Field(None, ge=6, le=2000)

    @field_validator("color")
    @classmethod
    def _check_color(cls, v: str) -> str:
        return _color(v)


class Flip(_Op):
    """Turn the image upside down (top <-> bottom)."""

    op: Literal["flip"]


class Mirror(_Op):
    """Reverse the image left <-> right."""

    op: Literal["mirror"]


class Compress(_Op):
    """Output quality, 1-100. Applies to JPEG and WebP. PNG and GIF are lossless, so for
    them this selects the strongest lossless compression instead."""

    op: Literal["compress"]
    quality: int = Field(ge=1, le=100)


class Format(_Op):
    """Change the file format of the result."""

    op: Literal["format"]
    to: Literal["jpeg", "png", "webp", "gif"]


class Filter(_Op):
    op: Literal["filter"]
    name: Literal["grayscale", "sepia", "blur", "sharpen", "invert"]
    # Only for blur: the blur radius in pixels.
    radius: float | None = Field(None, gt=0, le=100)

    @model_validator(mode="after")
    def _radius_only_for_blur(self) -> "Filter":
        if self.radius is not None and self.name != "blur":
            raise ValueError("radius only applies to the blur filter")
        return self


Operation = Annotated[
    Resize | Crop | Rotate | Watermark | Flip | Mirror | Compress | Format | Filter,
    Field(discriminator="op"),
]
operations_adapter = TypeAdapter(list[Operation])


class TransformRequest(BaseModel):
    operations: list[Operation] = Field(min_length=1, max_length=MAX_OPERATIONS)


# --- Planning (no pixels) ---------------------------------------------------


@dataclass(frozen=True)
class Plan:
    width: int
    height: int
    format: str  # Pillow format name
    quality: int | None  # from a compress operation
    frames: int  # how many frames will be processed and written


def rotated_size(w: int, h: int, degrees: float, expand: bool) -> tuple[int, int]:
    """The size Pillow's Image.rotate produces, computed the same way Pillow does."""
    angle = -degrees % 360.0  # Pillow rotates counter-clockwise; we expose clockwise
    if angle == 0 or angle == 180 or not expand:
        return w, h
    if angle in (90, 270):
        return h, w
    rad = -math.radians(angle)
    a, b = round(math.cos(rad), 15), round(math.sin(rad), 15)
    d, e = round(-math.sin(rad), 15), round(math.cos(rad), 15)
    cx, cy = w / 2, h / 2
    c = a * -cx + b * -cy + cx
    f = d * -cx + e * -cy + cy
    xs = [a * x + b * y + c for x, y in ((0, 0), (w, 0), (w, h), (0, h))]
    ys = [d * x + e * y + f for x, y in ((0, 0), (w, 0), (w, h), (0, h))]
    return math.ceil(max(xs)) - math.floor(min(xs)), math.ceil(max(ys)) - math.floor(min(ys))


def _label(i: int, op: _Op) -> str:
    return f"operations[{i}] ({op.op})"


def plan(
    ops: list[_Op], width: int, height: int, frames: int, source_format: str, max_pixels: int
) -> Plan:
    """Check that `ops` can run on a width x height image; raise TransformError if not."""
    out_format = source_format
    quality = None
    seen: set[str] = set()
    for i, op in enumerate(ops):
        if isinstance(op, Format | Compress):
            if op.op in seen:
                raise TransformError(f"{_label(i, op)}: only one {op.op} operation is allowed")
            seen.add(op.op)
        if isinstance(op, Format):
            out_format = op.to.upper()
        elif isinstance(op, Compress):
            quality = op.quality

    out_frames = frames if out_format in ("GIF", "PNG", "WEBP") else 1

    w, h = width, height
    for i, op in enumerate(ops):
        if isinstance(op, Resize):
            w, h = op.target(w, h)
        elif isinstance(op, Crop):
            if op.x + op.width > w or op.y + op.height > h:
                raise TransformError(
                    f"{_label(i, op)}: the box x={op.x}, y={op.y}, {op.width}x{op.height} "
                    f"goes outside the {w}x{h} image at that point"
                )
            w, h = op.width, op.height
        elif isinstance(op, Rotate):
            w, h = rotated_size(w, h, op.degrees, op.expand)
        if w > MAX_SIDE or h > MAX_SIDE or w * h * out_frames > max_pixels:
            raise TransformError(
                f"{_label(i, op)}: the result would be {w}x{h}"
                + (f" with {out_frames} frames" if out_frames > 1 else "")
                + f", over the limit of {max_pixels} pixels or {MAX_SIDE}px per side"
            )

    assert out_format in SUPPORTED_FORMATS
    return Plan(w, h, out_format, quality, out_frames)


# --- Applying ---------------------------------------------------------------


def _normalise(frame: Image.Image) -> Image.Image:
    if frame.mode in ("RGB", "RGBA"):
        return frame
    return frame.convert("RGBA" if frame.has_transparency_data else "RGB")


def _split_alpha(img: Image.Image) -> tuple[Image.Image, Image.Image | None]:
    if img.mode == "RGBA":
        return img.convert("RGB"), img.getchannel("A")
    return img, None


def _with_alpha(rgb: Image.Image, alpha: Image.Image | None) -> Image.Image:
    if alpha is None:
        return rgb
    rgb = rgb.convert("RGBA")
    rgb.putalpha(alpha)
    return rgb


def _apply_filter(img: Image.Image, op: Filter) -> Image.Image:
    if op.name == "blur":
        return img.filter(ImageFilter.GaussianBlur(op.radius or 2))
    if op.name == "sharpen":
        return img.filter(ImageFilter.SHARPEN)
    rgb, alpha = _split_alpha(img)
    if op.name == "grayscale":
        rgb = ImageOps.grayscale(rgb).convert("RGB")
    elif op.name == "sepia":
        rgb = ImageOps.colorize(ImageOps.grayscale(rgb), black="#2b1d0e", white="#fff4dc")
    elif op.name == "invert":
        rgb = ImageOps.invert(rgb)
    return _with_alpha(rgb, alpha)


_FONT_CACHE: dict[int, ImageFont.FreeTypeFont] = {}


def _apply_watermark(img: Image.Image, op: Watermark) -> Image.Image:
    size = op.size or max(12, img.width // 20)
    font = _FONT_CACHE.get(size) or _FONT_CACHE.setdefault(size, ImageFont.load_default(size))
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    left, top, right, bottom = draw.textbbox((0, 0), op.text, font=font)
    tw, th = right - left, bottom - top
    margin = max(4, size // 2)
    xs = {"left": margin, "right": img.width - tw - margin, "center": (img.width - tw) // 2}
    ys = {"top": margin, "bottom": img.height - th - margin, "center": (img.height - th) // 2}
    v, _, hz = op.position.partition("-")
    x, y = xs[hz or "center"], ys[v]
    r, g, b = ImageColor.getrgb(op.color)[:3]
    draw.text((x - left, y - top), op.text, font=font, fill=(r, g, b, round(255 * op.opacity)))
    out = Image.alpha_composite(img.convert("RGBA"), overlay)
    return out if img.mode == "RGBA" else out.convert(img.mode)


def _apply(img: Image.Image, op: _Op, out_format: str) -> Image.Image:
    if isinstance(op, Resize):
        size = op.target(*img.size)
        if op.width and op.height and op.fit == "cover":
            return ImageOps.fit(img, size, _RESAMPLE)
        return img.resize(size, _RESAMPLE)
    if isinstance(op, Crop):
        return img.crop((op.x, op.y, op.x + op.width, op.y + op.height))
    if isinstance(op, Rotate):
        if op.background:
            fill = ImageColor.getrgb(op.background)
        elif out_format == "JPEG":
            fill = (255, 255, 255)
        else:
            img, fill = img.convert("RGBA"), (0, 0, 0, 0)
        if img.mode == "RGB":
            fill = fill[:3]
        elif len(fill) == 3:
            fill = (*fill, 255)
        return img.rotate(
            -op.degrees, resample=Image.Resampling.BICUBIC, expand=op.expand, fillcolor=fill
        )
    if isinstance(op, Watermark):
        return _apply_watermark(img, op)
    if isinstance(op, Flip):
        return ImageOps.flip(img)
    if isinstance(op, Mirror):
        return ImageOps.mirror(img)
    if isinstance(op, Filter):
        return _apply_filter(img, op)
    return img  # Compress / Format only affect encoding


def _encode(
    frames: list[Image.Image], durations: list[int], loop: int, p: Plan, icc: bytes | None
) -> bytes:
    if p.format == "JPEG":
        frames = [_flatten(f) for f in frames]
    opts: dict = {}
    if len(frames) > 1:
        opts.update(save_all=True, append_images=frames[1:], duration=durations, loop=loop)
    if icc and p.format != "GIF":
        opts["icc_profile"] = icc
    if p.format in ("JPEG", "WEBP"):
        opts["quality"] = p.quality or DEFAULT_QUALITY
    if p.format == "JPEG":
        opts["optimize"] = True
    if p.format == "PNG" and p.quality is not None:
        opts.update(optimize=True, compress_level=9)
    if p.format == "GIF" and p.quality is not None:
        opts["optimize"] = True
    out = io.BytesIO()
    frames[0].save(out, format=p.format, **opts)
    return out.getvalue()


def _flatten(img: Image.Image) -> Image.Image:
    """JPEG has no transparency: composite onto white."""
    if img.mode != "RGBA":
        return img.convert("RGB")
    bg = Image.new("RGB", img.size, (255, 255, 255))
    bg.paste(img, mask=img.getchannel("A"))
    return bg


@dataclass(frozen=True)
class Result:
    data: bytes
    format: str
    content_type: str
    extension: str
    width: int
    height: int
    frame_count: int


def run(source: bytes, ops: list[_Op], max_pixels: int) -> Result:
    """Apply `ops` to the image in `source` and return the encoded result."""
    with Image.open(io.BytesIO(source)) as img:
        n_frames = getattr(img, "n_frames", 1)
        p = plan(ops, img.width, img.height, n_frames, img.format, max_pixels)
        # Frames are converted to RGB(A) below, so only an RGB colour profile still
        # describes them; a CMYK or grayscale one would make colours render wrongly.
        icc = img.info.get("icc_profile")
        if icc and icc[16:20] != b"RGB ":
            icc = None
        loop = img.info.get("loop", 0)
        frames, durations = [], []
        for frame in ImageSequence.Iterator(img):
            durations.append(frame.info.get("duration", 100))
            frames.append(_normalise(frame.copy()))
            if len(frames) == p.frames:
                break

    out_frames = []
    for frame in frames:
        for op in ops:
            frame = _apply(frame, op, p.format)
        out_frames.append(frame)

    data = _encode(out_frames, durations, loop, p, icc)
    content_type, extension = SUPPORTED_FORMATS[p.format]
    width, height = out_frames[0].size
    return Result(data, p.format, content_type, extension, width, height, len(out_frames))
