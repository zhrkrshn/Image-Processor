"""Pillow helpers shared by upload (M3) and transformations (M4)."""

import io
import warnings
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

# Formats we accept and can serve. Pillow format name -> (MIME type, file extension).
SUPPORTED_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": ("image/jpeg", "jpg"),
    "PNG": ("image/png", "png"),
    "WEBP": ("image/webp", "webp"),
    "GIF": ("image/gif", "gif"),
}

# We enforce our own pixel limit below; disable Pillow's global one so it can't
# fire first with a different message.
Image.MAX_IMAGE_PIXELS = None


class InvalidImageError(Exception):
    pass


class ImageTooLargeError(Exception):
    pass


@dataclass(frozen=True)
class ImageInfo:
    format: str
    content_type: str
    extension: str
    width: int
    height: int


def inspect_image(data: bytes, max_pixels: int) -> ImageInfo:
    """Identify an image from its bytes (never its filename or claimed type) and validate it."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as img:
                fmt = img.format
                width, height = img.size
                if fmt not in SUPPORTED_FORMATS:
                    raise InvalidImageError(f"Unsupported image format: {fmt}")
                if width * height > max_pixels:
                    raise ImageTooLargeError(
                        f"Image is {width}x{height}; the limit is {max_pixels} pixels"
                    )
                img.verify()  # checks the file's structure without decoding all pixels
    except (InvalidImageError, ImageTooLargeError):
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise InvalidImageError("File is not a valid image") from exc

    content_type, extension = SUPPORTED_FORMATS[fmt]
    return ImageInfo(fmt, content_type, extension, width, height)
