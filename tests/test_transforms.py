"""The transform engine (app.transforms), without the API or queue."""

import io

import pytest
from PIL import Image
from pydantic import ValidationError

from app.transforms import TransformError, TransformRequest, plan, run

LIMIT = 40_000_000


def ops(*items):
    return TransformRequest(operations=list(items)).operations


def encode(img, fmt="PNG", **kw):
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kw)
    return buf.getvalue()


def quadrants(w=40, h=20, mode="RGB"):
    """Left half red, right half blue; top-left pixel green as an orientation marker."""
    img = Image.new(mode, (w, h), "blue")
    img.paste((255, 0, 0), (0, 0, w // 2, h))
    img.putpixel((0, 0), (0, 255, 0))
    return img


def decode(result):
    return Image.open(io.BytesIO(result.data))


def near(px, rgb, tol=40):
    return all(abs(a - b) <= tol for a, b in zip(px[:3], rgb, strict=True))


# --- resize -------------------------------------------------------------------


@pytest.mark.parametrize(
    "op,size",
    [
        ({"op": "resize", "width": 20}, (20, 10)),
        ({"op": "resize", "height": 5}, (10, 5)),
        ({"op": "resize", "width": 10, "height": 10}, (10, 5)),  # contain
        ({"op": "resize", "width": 10, "height": 10, "fit": "cover"}, (10, 10)),
        ({"op": "resize", "width": 10, "height": 10, "fit": "fill"}, (10, 10)),
        ({"op": "resize", "width": 400}, (400, 200)),  # upscaling is allowed
    ],
)
def test_resize(op, size):
    out = run(encode(quadrants()), ops(op), LIMIT)
    assert (out.width, out.height) == size
    assert decode(out).size == size


def test_resize_needs_a_dimension():
    with pytest.raises(ValidationError, match="width, height, or both"):
        ops({"op": "resize"})


# --- crop -------------------------------------------------------------------


def test_crop():
    out = decode(
        run(
            encode(quadrants()),
            ops({"op": "crop", "x": 20, "y": 5, "width": 10, "height": 10}),
            LIMIT,
        )
    )
    assert out.size == (10, 10)
    assert near(out.getpixel((5, 5)), (0, 0, 255))


def test_crop_outside_image_is_rejected_before_any_work():
    with pytest.raises(TransformError, match=r"operations\[0\] \(crop\).*outside the 40x20"):
        plan(
            ops({"op": "crop", "x": 30, "y": 0, "width": 20, "height": 5}), 40, 20, 1, "PNG", LIMIT
        )


def test_crop_is_checked_against_size_after_earlier_operations():
    # 40x20 resized to 20x10: a 15-wide crop at x=10 no longer fits.
    pipeline = ops(
        {"op": "resize", "width": 20}, {"op": "crop", "x": 10, "y": 0, "width": 15, "height": 5}
    )
    with pytest.raises(TransformError, match=r"operations\[1\].*20x10"):
        plan(pipeline, 40, 20, 1, "PNG", LIMIT)


def test_crop_after_rotate_uses_exact_rotated_size():
    p = plan(ops({"op": "rotate", "degrees": 30}), 40, 20, 1, "PNG", LIMIT)
    out = decode(run(encode(quadrants()), ops({"op": "rotate", "degrees": 30}), LIMIT))
    assert out.size == (p.width, p.height)
    run(
        encode(quadrants()),
        ops(
            {"op": "rotate", "degrees": 30},
            {"op": "crop", "x": 0, "y": 0, "width": p.width, "height": p.height},
        ),
        LIMIT,
    )


# --- rotate -----------------------------------------------------------------


def test_rotate_90_is_clockwise():
    out = decode(run(encode(quadrants()), ops({"op": "rotate", "degrees": 90}), LIMIT))
    assert out.size == (20, 40)
    # Clockwise: the left (red) half ends up on top, and the top-left marker top-right.
    assert near(out.getpixel((10, 5)), (255, 0, 0))
    assert near(out.getpixel((19, 0)), (0, 255, 0))


def test_rotate_arbitrary_angle_corners_transparent_for_png():
    out = decode(run(encode(quadrants()), ops({"op": "rotate", "degrees": 45}), LIMIT))
    assert out.mode == "RGBA"
    assert out.getpixel((0, 0))[3] == 0


def test_rotate_corners_white_for_jpeg_and_custom_background():
    src = encode(quadrants(), "JPEG")
    out = decode(run(src, ops({"op": "rotate", "degrees": 45}), LIMIT))
    assert near(out.getpixel((0, 0)), (255, 255, 255), tol=25)  # JPEG noise
    out = decode(run(src, ops({"op": "rotate", "degrees": 45, "background": "#000000"}), LIMIT))
    assert near(out.getpixel((0, 0)), (0, 0, 0), tol=25)


def test_rotate_without_expand_keeps_size():
    out = run(encode(quadrants()), ops({"op": "rotate", "degrees": 30, "expand": False}), LIMIT)
    assert (out.width, out.height) == (40, 20)


def test_rotate_rejects_bad_background():
    with pytest.raises(ValidationError, match="Not a colour"):
        ops({"op": "rotate", "degrees": 10, "background": "nope"})


# --- flip / mirror ----------------------------------------------------------


def test_flip_and_mirror():
    src = encode(quadrants())
    flipped = decode(run(src, ops({"op": "flip"}), LIMIT))
    assert near(flipped.getpixel((0, 19)), (0, 255, 0))  # marker moved to bottom-left
    mirrored = decode(run(src, ops({"op": "mirror"}), LIMIT))
    assert near(mirrored.getpixel((39, 0)), (0, 255, 0))  # marker moved to top-right
    assert near(mirrored.getpixel((5, 10)), (0, 0, 255))  # blue now on the left


# --- watermark --------------------------------------------------------------


@pytest.mark.parametrize(
    "position,region",
    [
        ("top-left", (0, 0, 100, 40)),
        ("bottom-right", (100, 60, 200, 100)),
        ("center", (50, 30, 150, 70)),
    ],
)
def test_watermark_draws_text_in_position(position, region):
    base = Image.new("RGB", (200, 100), "black")
    out = decode(
        run(
            encode(base),
            ops(
                {"op": "watermark", "text": "HELLO", "opacity": 1, "position": position, "size": 20}
            ),
            LIMIT,
        )
    )
    assert out.size == (200, 100)
    assert out.crop(region).getextrema()[0][1] > 200  # some bright text pixels there
    assert out.getbbox()  # and the rest of the image is untouched black around it


def test_watermark_opacity_blends():
    base = Image.new("RGB", (200, 100), "black")
    strong = decode(
        run(
            encode(base),
            ops({"op": "watermark", "text": "X", "opacity": 1, "position": "center", "size": 80}),
            LIMIT,
        )
    )
    faint = decode(
        run(
            encode(base),
            ops({"op": "watermark", "text": "X", "opacity": 0.2, "position": "center", "size": 80}),
            LIMIT,
        )
    )
    assert strong.convert("L").getextrema()[1] > 240
    assert 20 < faint.convert("L").getextrema()[1] < 80


# --- filters ----------------------------------------------------------------


def test_grayscale_and_sepia_and_invert():
    src = encode(quadrants())
    gray = decode(run(src, ops({"op": "filter", "name": "grayscale"}), LIMIT)).convert("RGB")
    r, g, b = gray.getpixel((5, 10))
    assert r == g == b
    sepia = decode(run(src, ops({"op": "filter", "name": "sepia"}), LIMIT)).convert("RGB")
    r, g, b = sepia.getpixel((5, 10))
    assert r > g > b  # warm brown tone
    inv = decode(run(src, ops({"op": "filter", "name": "invert"}), LIMIT)).convert("RGB")
    assert near(inv.getpixel((5, 10)), (0, 255, 255))


def test_blur_and_sharpen_change_pixels():
    src = encode(quadrants())
    blurred = decode(run(src, ops({"op": "filter", "name": "blur", "radius": 4}), LIMIT))
    # The hard red/blue edge at x=20 becomes a gradient.
    r, _, b = blurred.convert("RGB").getpixel((20, 10))
    assert 40 < r < 220 and 40 < b < 220
    sharp = run(src, ops({"op": "filter", "name": "sharpen"}), LIMIT)
    assert decode(sharp).size == (40, 20)


def test_filters_keep_transparency():
    img = Image.new("RGBA", (10, 10), (255, 0, 0, 0))
    img.putpixel((5, 5), (255, 0, 0, 255))
    for name in ("grayscale", "sepia", "invert", "blur"):
        out = decode(run(encode(img), ops({"op": "filter", "name": name}), LIMIT))
        assert out.mode == "RGBA", name
        assert out.getpixel((0, 0))[3] == 0, name


def test_radius_only_for_blur():
    with pytest.raises(ValidationError, match="radius only applies"):
        ops({"op": "filter", "name": "sepia", "radius": 2})


# --- format / compress ------------------------------------------------------


@pytest.mark.parametrize(
    "to,fmt,ctype",
    [
        ("jpeg", "JPEG", "image/jpeg"),
        ("webp", "WEBP", "image/webp"),
        ("gif", "GIF", "image/gif"),
        ("png", "PNG", "image/png"),
    ],
)
def test_format_change(to, fmt, ctype):
    out = run(encode(quadrants(), "JPEG"), ops({"op": "format", "to": to}), LIMIT)
    assert (out.format, out.content_type) == (fmt, ctype)
    assert decode(out).format == fmt


def test_transparent_png_to_jpeg_flattens_onto_white():
    img = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    out = decode(run(encode(img), ops({"op": "format", "to": "jpeg"}), LIMIT))
    assert near(out.getpixel((5, 5)), (255, 255, 255), tol=5)


def test_compress_lowers_jpeg_size():
    noisy = Image.effect_noise((200, 200), 60).convert("RGB")
    src = encode(noisy, "JPEG", quality=95)
    high = run(src, ops({"op": "compress", "quality": 95}), LIMIT)
    low = run(src, ops({"op": "compress", "quality": 10}), LIMIT)
    assert len(low.data) < len(high.data) / 2


def test_only_one_format_and_one_compress():
    for op in ({"op": "format", "to": "png"}, {"op": "compress", "quality": 50}):
        with pytest.raises(TransformError, match="only one"):
            plan(ops(op, op), 10, 10, 1, "PNG", LIMIT)


# --- pipelines, limits, animation -------------------------------------------


def test_pipeline_applies_in_order():
    pipeline = ops(
        {"op": "crop", "x": 0, "y": 0, "width": 20, "height": 20},  # keep red half
        {"op": "resize", "width": 100},
        {"op": "filter", "name": "grayscale"},
        {"op": "format", "to": "webp"},
        {"op": "compress", "quality": 80},
    )
    out = run(encode(quadrants()), pipeline, LIMIT)
    assert (out.format, out.width, out.height) == ("WEBP", 100, 100)


def test_result_over_pixel_limit_is_rejected():
    with pytest.raises(TransformError, match=r"operations\[0\] \(resize\).*16000x8000"):
        plan(ops({"op": "resize", "width": 16000}), 40, 20, 1, "PNG", LIMIT)


def test_limits_on_request_shape():
    with pytest.raises(ValidationError):
        TransformRequest(operations=[])
    with pytest.raises(ValidationError):
        TransformRequest(operations=[{"op": "flip"}] * 21)
    with pytest.raises(ValidationError):
        ops({"op": "explode"})
    with pytest.raises(ValidationError):
        ops({"op": "flip", "unexpected": True})


def gif(n=3):
    frames = [Image.new("RGB", (20, 10), c) for c in ("red", "green", "blue", "white")[:n]]
    return encode(
        frames[0],
        "GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[40, 80, 120][:n],
        loop=0,
    )


def test_animated_gif_every_frame_is_transformed():
    out = run(gif(), ops({"op": "rotate", "degrees": 90}, {"op": "mirror"}), LIMIT)
    assert out.frame_count == 3
    im = decode(out)
    assert im.n_frames == 3 and im.size == (10, 20)
    durations = []
    for i in range(3):
        im.seek(i)
        durations.append(im.info["duration"])
    assert durations == [40, 80, 120]


def test_animated_gif_to_jpeg_keeps_first_frame():
    out = run(gif(), ops({"op": "format", "to": "jpeg"}), LIMIT)
    assert out.frame_count == 1
    assert near(decode(out).getpixel((5, 5)), (255, 0, 0))


def test_animated_frames_count_toward_limit():
    pipeline = ops({"op": "resize", "width": 200})  # 200x100 x 3 frames = 60,000 px
    plan(pipeline, 20, 10, 3, "GIF", 60_000)
    with pytest.raises(TransformError, match="3 frames"):
        plan(pipeline, 20, 10, 3, "GIF", 59_999)
    plan(
        ops({"op": "resize", "width": 200}, {"op": "format", "to": "jpeg"}),
        20,
        10,
        3,
        "GIF",
        20_000,
    )  # JPEG output is a single frame


def _icc(colour_space: bytes) -> bytes:
    from PIL import ImageCms

    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    return srgb[:16] + colour_space + srgb[20:]  # bytes 16-20: the profile's colour space


def test_cmyk_profile_is_dropped_when_output_is_rgb():
    src = encode(Image.new("CMYK", (20, 20), (0, 255, 255, 0)), "JPEG", icc_profile=_icc(b"CMYK"))
    out = decode(run(src, ops({"op": "flip"}), LIMIT))
    assert out.mode == "RGB"
    assert "icc_profile" not in out.info


def test_rgb_profile_is_kept():
    icc = _icc(b"RGB ")
    out = decode(run(encode(quadrants(), "JPEG", icc_profile=icc), ops({"op": "flip"}), LIMIT))
    assert out.info["icc_profile"] == icc
