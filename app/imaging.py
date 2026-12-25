"""Pillow helpers shared by upload (M3) and transformations (M4)."""

import io
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

# Formats we accept and can serve. Pillow format name -> (MIME type, file extension).
SUPPORTED_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": ("image/jpeg", "jpg"),
    "PNG": ("image/png", "png"),
    "WEBP": ("image/webp", "webp"),
    "GIF": ("image/gif", "gif"),
}
# Multi-picture JPEGs (common from phone cameras) are stored as plain JPEG.
FORMAT_ALIASES = {"MPO": "JPEG"}

# Per-frame details needed to re-encode faithfully. Everything else Pillow read from
# the file (EXIF, XMP, comments, PNG text chunks, ...) is dropped.
_KEEP_INFO = {"transparency", "duration", "loop", "background", "disposal", "blend"}

JPEG_QUALITY = 95
WEBP_LOSSY_QUALITY = 90

# We enforce our own pixel limit below; disable Pillow's global one so it can't
# fire first with a different message.
Image.MAX_IMAGE_PIXELS = None


class InvalidImageError(Exception):
    pass


class ImageTooLargeError(Exception):
    pass


@dataclass(frozen=True)
class CleanImage:
    data: bytes
    format: str
    content_type: str
    extension: str
    width: int
    height: int
    frame_count: int


def _strip_info(frame: Image.Image) -> Image.Image:
    frame.info = {k: v for k, v in frame.info.items() if k in _KEEP_INFO}
    return frame


def _is_lossless_webp(data: bytes) -> bool:
    # Lossless WebP stores pixels in a "VP8L" chunk, lossy in "VP8 ".
    return b"VP8L" in data and b"VP8 " not in data


def _encode(img: Image.Image, fmt: str, source: bytes) -> bytes:
    icc = img.info.get("icc_profile")  # colour profile: kept so colours look the same
    animated = fmt in ("GIF", "PNG", "WEBP") and getattr(img, "n_frames", 1) > 1

    if animated:
        frames = [_strip_info(f.copy()) for f in ImageSequence.Iterator(img)]
        first, rest = frames[0], frames[1:]
        opts = {
            "save_all": True,
            "append_images": rest,
            "duration": [f.info.get("duration", 100) for f in frames],
            "loop": img.info.get("loop", 0),
        }
    else:
        img.seek(0)
        # Apply the EXIF orientation to the pixels before EXIF is dropped,
        # otherwise phone photos would show up sideways.
        first = _strip_info(ImageOps.exif_transpose(img))
        opts = {}

    if icc:
        opts["icc_profile"] = icc
    if fmt == "JPEG":
        opts.update(quality=JPEG_QUALITY, optimize=True)
    elif fmt == "WEBP":
        if _is_lossless_webp(source):
            opts["lossless"] = True
        else:
            opts["quality"] = WEBP_LOSSY_QUALITY

    out = io.BytesIO()
    first.save(out, format=fmt, **opts)
    return out.getvalue()


def clean_image(data: bytes, max_pixels: int) -> CleanImage:
    """Validate an uploaded image and re-encode it without metadata.

    The format is identified from the bytes, never from the filename or claimed type.
    Re-encoding also means we never store or serve the client's original bytes, so
    anything hidden in them (metadata, trailing payloads) is discarded.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as img:
                fmt = FORMAT_ALIASES.get(img.format, img.format)
                if fmt not in SUPPORTED_FORMATS:
                    raise InvalidImageError(f"Unsupported image format: {img.format}")
                width, height = img.size
                frames = getattr(img, "n_frames", 1) if fmt != "JPEG" else 1
                if width * height * frames > max_pixels:
                    raise ImageTooLargeError(
                        f"Image is {width}x{height}"
                        + (f" with {frames} frames" if frames > 1 else "")
                        + f"; the limit is {max_pixels} pixels"
                    )
                img.verify()  # cheap structural check before decoding everything
            with Image.open(io.BytesIO(data)) as img:
                cleaned = _encode(img, fmt, data)
            with Image.open(io.BytesIO(cleaned)) as out:
                width, height = out.size  # may have swapped if orientation was applied
                frame_count = getattr(out, "n_frames", 1)
    except (InvalidImageError, ImageTooLargeError):
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError) as exc:
        raise InvalidImageError("File is not a valid image") from exc

    content_type, extension = SUPPORTED_FORMATS[fmt]
    return CleanImage(cleaned, fmt, content_type, extension, width, height, frame_count)
