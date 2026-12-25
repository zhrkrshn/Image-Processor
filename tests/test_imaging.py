"""Metadata stripping and re-encoding (app.imaging.clean_image)."""

import io

import pytest
from PIL import Image, ImageCms, PngImagePlugin

from app.imaging import ImageTooLargeError, clean_image

LIMIT = 10_000_000
SECRET = "secret-marker-51.5007N-0.1246W"


def exif_with_secrets(orientation: int | None = None) -> Image.Exif:
    exif = Image.Exif()
    exif[0x010F] = SECRET  # Make
    exif[0x0131] = SECRET  # Software
    gps = {1: "N", 2: (51.0, 30.0, 2.5), 3: "W", 4: (0.0, 7.0, 28.0)}
    exif[0x8825] = gps  # GPS IFD
    if orientation:
        exif[0x0112] = orientation
    return exif


def encode(img: Image.Image, fmt: str, **kw) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kw)
    return buf.getvalue()


def assert_no_metadata(data: bytes) -> None:
    assert SECRET.encode() not in data
    with Image.open(io.BytesIO(data)) as im:
        assert not im.getexif(), dict(im.getexif())
        for key in ("exif", "xmp", "comment", "Author", "XML:com.adobe.xmp"):
            assert key not in im.info, key


@pytest.mark.parametrize(
    "fmt,kw",
    [
        ("JPEG", {"comment": SECRET.encode()}),
        ("PNG", {}),
        ("WEBP", {"xmp": f"<x>{SECRET}</x>".encode()}),
    ],
)
def test_strips_exif_gps_xmp_and_comments(fmt, kw):
    src = encode(Image.new("RGB", (40, 30), (10, 200, 30)), fmt, exif=exif_with_secrets(), **kw)
    assert SECRET.encode() in src  # the fixture really does carry metadata
    out = clean_image(src, LIMIT)
    assert out.format == fmt
    assert_no_metadata(out.data)


def test_strips_png_text_chunks():
    info = PngImagePlugin.PngInfo()
    info.add_text("Author", SECRET)
    info.add_itxt("XML:com.adobe.xmp", f"<x>{SECRET}</x>")
    src = encode(Image.new("RGBA", (8, 8)), "PNG", pnginfo=info)
    assert_no_metadata(clean_image(src, LIMIT).data)


def test_strips_gif_comment():
    src = encode(Image.new("P", (8, 8)), "GIF", comment=SECRET.encode())
    assert_no_metadata(clean_image(src, LIMIT).data)


def test_applies_exif_orientation_before_dropping_it():
    # A 40x20 sensor image tagged "rotate 90° clockwise to display" (orientation 6):
    # left half red, right half blue.
    img = Image.new("RGB", (40, 20), "blue")
    img.paste((255, 0, 0), (0, 0, 20, 20))
    src = encode(img, "JPEG", exif=exif_with_secrets(orientation=6), quality=100)

    out = clean_image(src, LIMIT)
    assert (out.width, out.height) == (20, 40)
    with Image.open(io.BytesIO(out.data)) as im:
        assert im.size == (20, 40)
        r, g, b = im.convert("RGB").getpixel((10, 5))  # red half is now on top
        assert r > 200 and b < 60
    assert_no_metadata(out.data)


def test_keeps_icc_colour_profile():
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    src = encode(Image.new("RGB", (8, 8)), "JPEG", icc_profile=icc, exif=exif_with_secrets())
    out = clean_image(src, LIMIT)
    with Image.open(io.BytesIO(out.data)) as im:
        assert im.info.get("icc_profile") == icc
    assert SECRET.encode() not in out.data


def test_keeps_png_transparency():
    img = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    img.putpixel((1, 1), (255, 0, 0, 255))
    out = clean_image(encode(img, "PNG"), LIMIT)
    with Image.open(io.BytesIO(out.data)) as im:
        assert im.getpixel((0, 0))[3] == 0
        assert im.getpixel((1, 1)) == (255, 0, 0, 255)


def test_keeps_gif_animation():
    frames = [Image.new("RGB", (10, 10), c) for c in ("red", "green", "blue")]
    src = encode(
        frames[0],
        "GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[50, 120, 200],
        loop=0,
        comment=SECRET.encode(),
    )
    out = clean_image(src, LIMIT)
    with Image.open(io.BytesIO(out.data)) as im:
        assert im.n_frames == 3
        durations = []
        for i in range(3):
            im.seek(i)
            durations.append(im.info["duration"])
        assert durations == [50, 120, 200]
    assert SECRET.encode() not in out.data


def test_lossless_webp_stays_lossless():
    img = Image.effect_noise((32, 32), 80).convert("RGB")
    out = clean_image(encode(img, "WEBP", lossless=True), LIMIT)
    with Image.open(io.BytesIO(out.data)) as im:
        assert im.convert("RGB").tobytes() == img.tobytes()


def test_multi_picture_jpeg_is_stored_as_plain_jpeg():
    a, b = Image.new("RGB", (16, 8), "red"), Image.new("RGB", (16, 8), "blue")
    src = encode(a, "MPO", save_all=True, append_images=[b], exif=exif_with_secrets())
    out = clean_image(src, LIMIT)
    assert (out.format, out.content_type, out.extension) == ("JPEG", "image/jpeg", "jpg")
    with Image.open(io.BytesIO(out.data)) as im:
        assert im.format == "JPEG"
        assert getattr(im, "n_frames", 1) == 1
    assert SECRET.encode() not in out.data


def test_animation_frames_count_toward_pixel_limit():
    frames = [Image.new("RGB", (10, 10), (c * 50, 0, 0)) for c in range(5)]
    src = encode(frames[0], "GIF", save_all=True, append_images=frames[1:])
    clean_image(src, 500)
    with pytest.raises(ImageTooLargeError, match="5 frames"):
        clean_image(src, 499)


def test_drops_trailing_bytes_after_image():
    src = encode(Image.new("RGB", (8, 8)), "PNG") + b"<?php " + SECRET.encode()
    assert SECRET.encode() not in clean_image(src, LIMIT).data
